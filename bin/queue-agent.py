#!/usr/bin/env python3
"""queue-agent -- the small Mac status service for the queue that runs in Docker on Unraid.

Serves what only the Mac knows (Darkbloom add-on hold state, screen lock, memory, lane_plan's vendor-file
facts), runs the Mac notify path on request, and (when asked to) mirrors queue events and escalations back to
the Mac files the Claude Code hooks read. Stdlib only. Details, sources of truth and the container-side
routes the mirror needs: queue-agent.md.

  GET  /health           open, no secrets
  GET  /v1/hold          Darkbloom add-on hold: the queue's own darkbloom_view() plus inputs and ages
  GET  /v1/mac           screen locked, memory (vm_stat/sysctl), load average
  GET  /v1/lane-plan     lane_plan's vendor-file and pid facts (no keys)
  GET  /v1/darkbloom-endpoint  Darkbloom's current local key (+ the relay address when the relay runs); with the relay
                         on, only the relay's allow-listed peers get it. The queue container reads it so it needs no
                         DARKBLOOM_API_KEY of its own.
  POST /v1/notify        notify-operator.py with validated, rate-limited input
  GET  /v1/cluster       Studio pair status (cluster_lease.status(), never the key)
  POST /v1/cluster       {"action": "pair"|"unpair", "model"?}: start bloom-mode big/solo here (only when cluster-control is on)
  GET  /v1/cluster-endpoint  for the container: lease mode, whether the Studio pair serves, pair-only model ids, routes, relay base
  POST /v1/bloomgauge-tick  run the queue's BloomGauge control step here (the app is on this Mac's loopback)
  GET  /v1/bloomgauge-tick  that step's mode, last run and alerts not yet taken

Everything but /health needs `Authorization: Bearer <token>`. Config: TOML at $QUEUE_CONFIG or
~/.config/ollama-queue/config.toml, table [queue_agent]: bind, port, mirror_url, mirror_interval_s,
mirror_token_file, notify_per_hour, cluster_tick_s, cluster_relay, cluster_relay_port, cluster_relay_allow. Token: ~/.config/ollama-queue/agent-token (0600).

Darkbloom relay (off unless darkbloom_relay = true): BloomGauge turns its Manager on (and pre-warms) only while
Darkbloom's [local] bind is loopback, so Darkbloom stays on 127.0.0.1 and this service relays plain TCP from
<bind>:darkbloom_relay_port (default 8000) to darkbloom_relay_target (default 127.0.0.1:8000). Only peers listed in
darkbloom_relay_allow (exact IPs, required) get through; Darkbloom still checks its own token. /health shows whether
it listens and its counts.

Prompt guard (darkbloom_relay_max_prompt_tokens, 0 = off): when set, the relay reads each HTTP request's head
and refuses a body over that many tokens (estimated at RELAY_BYTES_PER_TOKEN bytes each) with an OpenAI-style 400
context_length_exceeded, before Darkbloom sees it. 2026-12-01: an agent run's context grew 21k -> 31k tokens and
Darkbloom died three times in one night with "Failed to create Metal shared event" (MLX); after each relaunch the
run resumed at the same size and crashed it again. Requests it lets through go with Connection: close, so each
request is checked. A request without Content-Length, or bytes that are not HTTP, are relayed as before.

Cluster lease (docs: queue-agent.md): with mirror_url set, a tick thread reads the queue's jobs (GET <mirror_url>/api/state)
every cluster_tick_s (default 20, 0 = off) and runs cluster_lease.hook here, where the ssh keys are; inert while
cluster-control is off, log-only in shadow. A queue in the container holds and routes pair-only jobs from
/v1/cluster-endpoint; cluster_relay = true relays <bind>:cluster_relay_port (default 8801) to the live cluster API
record (refused while nothing serves), peers in cluster_relay_allow only. No key is ever served or logged.

Never run as a test server on the Mac. Tests: test_queue_agent.py (claude-sandbox).
"""
import hashlib
import hmac
import importlib.util
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

HERE = Path(os.environ.get("QUEUE_AGENT_CODE_DIR") or Path(__file__).resolve().parent)
DEFAULT_BIND = "127.0.0.1"
DEFAULT_PORT = 7691
MAX_BODY = 8192
NOTIFY_PER_HOUR = 30
TITLE_MAX = 120
BODY_MAX = 1000
URL_MAX = 300
KEY_MAX = 120
MIRROR_DEFAULT_INTERVAL_S = 15.0
MIRROR_EVENT_BATCH = 200
EVENTS_MAX_BYTES = 1_000_000      # same rotation size as queue-event-log.py:30 (QEL_MAX_BYTES)
LOOPBACK = ("127.0.0.1", "::1", "localhost")
RELAY_DEFAULT_PORT = 8000
RELAY_DEFAULT_TARGET = "127.0.0.1:8000"
RELAY_MAX_CONNS = 32
RELAY_CONNECT_TIMEOUT_S = 5.0
RELAY_RETRY_S = 10.0
RELAY_BUF = 65536
RELAY_BYTES_PER_TOKEN = 3.5      # chat JSON: ~3-4 bytes/token for English and code; low end, so the estimate is high
RELAY_HEAD_MAX = 65536           # an HTTP request head longer than this is not guarded (relayed as plain TCP)
RELAY_DRAIN_MAX = 64 * 1024 * 1024
RELAY_HEAD_TIMEOUT_S = 30.0
CLUSTER_TICK_DEFAULT_S = 20.0
CLUSTER_RELAY_DEFAULT_PORT = 8801
STATE_MAX_BYTES = 32_000_000


def _now():
    return time.time()


# ------------------------------------------------------------------ config and token
def config_path():
    return Path(os.environ.get("QUEUE_CONFIG") or Path.home() / ".config" / "ollama-queue" / "config.toml")


def token_path():
    return Path(os.environ.get("QUEUE_AGENT_TOKEN_FILE") or Path.home() / ".config" / "ollama-queue" / "agent-token")


def load_config(path=None):
    """The [queue_agent] table as a dict (nested table, or flat 'queue_agent.x' keys). {} when absent/unreadable."""
    p = Path(path) if path else config_path()
    try:
        data = tomllib.loads(p.read_text())
    except (OSError, ValueError):
        return {}
    out = {}
    sub = data.get("queue_agent")
    if isinstance(sub, dict):
        out.update(sub)
    for k, v in data.items():
        if k.startswith("queue_agent.") and not isinstance(v, dict):
            out[k.split(".", 1)[1]] = v
    return out


def read_token(path=None):
    try:
        return Path(path or token_path()).read_text().strip() or None
    except OSError:
        return None


def is_loopback(bind):
    return str(bind) in LOOPBACK


def check_startup(cfg, token):
    """-> error string or None. No token is fine only on loopback."""
    bind = str(cfg.get("bind") or DEFAULT_BIND)
    if not token and not is_loopback(bind):
        return f"no token at {token_path()}: refusing to bind {bind} without one"
    return None


def auth_ok(header, token):
    """Constant-time Bearer check. No token configured (loopback only) = everything passes."""
    if not token:
        return True
    if not isinstance(header, str) or not header.startswith("Bearer "):
        return False
    return hmac.compare_digest(header[7:].strip().encode(), token.encode())


# ------------------------------------------------------------------ lazy imports of the queue's own code
_mods = {}
_mods_lock = threading.Lock()


def _load_module(key, filename, modname):
    """Import HERE/<filename> once by path (the queue's API does the same for ollama-queue.py). Raises on failure."""
    with _mods_lock:
        if key in _mods:
            m = _mods[key]
            if isinstance(m, Exception):
                raise m
            return m
        try:
            path = HERE / filename
            if str(HERE) not in sys.path:
                sys.path.insert(0, str(HERE))
            spec = importlib.util.spec_from_file_location(modname, str(path))
            m = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(m)
        except Exception as e:  # noqa: BLE001
            _mods[key] = RuntimeError(f"cannot load {filename}: {type(e).__name__}")
            print(f"[queue-agent] cannot load {filename}: {e!r}", file=sys.stderr)
            raise _mods[key]
        _mods[key] = m
        return m


def queue_mod():
    return _load_module("queue", "ollama-queue.py", "ollama_queue_lib")


def cpu_lane_mod():
    return _load_module("cpu_lane", "cpu_lane.py", "cpu_lane")


def infra_mod():
    return _load_module("infra", "infra_incidents.py", "infra_incidents")


def lane_plan_mod():
    return _load_module("lane_plan", "lane_plan.py", "lane_plan")


def notify_mod():
    return _load_module("notify", "notify-operator.py", "notify_operator")


# ------------------------------------------------------------------ file facts
def file_fact(path, now=None):
    """{"path", "exists", "mtime", "age_s", "size"} for one input file. Never raises, never reads contents."""
    now = _now() if now is None else now
    p = Path(path)
    try:
        st = p.stat()
        return {"path": str(p), "exists": True, "mtime": round(st.st_mtime, 3),
                "age_s": round(max(0.0, now - st.st_mtime), 1), "size": st.st_size}
    except OSError:
        return {"path": str(p), "exists": False, "mtime": None, "age_s": None, "size": None}


# ------------------------------------------------------------------ /v1/hold
class HoldTracker:
    """hold_since for a view. The queue daemon keeps this in its own _DB_TRANS (ollama-queue.py:6177-6185) because
    it primes the view every tick; this agent is asked on demand, so it keeps the same transition itself: set on the
    first held view, cleared on the first readable not-held one."""

    def __init__(self):
        self.since = None
        self.lock = threading.Lock()

    def apply(self, view, now):
        with self.lock:
            if view.get("hold"):
                if self.since is None:
                    self.since = now
                view["hold_since"] = self.since
            elif not view.get("unreadable"):
                self.since = None


HOLD = HoldTracker()
_hold_call_lock = threading.Lock()


def hold_payload(model=None, now=None):
    """The Darkbloom hold state exactly as the queue computes it: q.darkbloom_view() (ollama-queue.py:6045), the
    CPU lane's model_hold() (cpu_lane.py:322-340) and, when `model` is given, darkbloom_hold_wait() (ollama-queue.py:
    6087). Policy stays fail-open: an unreadable log is not held. Raises only when the queue module cannot load."""
    q = queue_mod()
    now = _now() if now is None else now
    view = dict(q.darkbloom_view(now))
    if view.get("cause") == "model-cache-unreadable":
        try:
            view["locked"] = infra_mod().screen_locked()
        except Exception:  # noqa: BLE001
            view["locked"] = None
    HOLD.apply(view, now)
    held, cause = bool(view.get("hold")), str(view.get("cause") or "")[:120] if view.get("hold") else ""
    try:  # the CPU lane's own answer, from the same view (no second read of the log)
        cl = cpu_lane_mod()
        with _hold_call_lock:
            saved = cl.HOLD_VIEW
            cl.HOLD_VIEW = lambda: view
            try:
                held, cause = cl.model_hold(fresh=True)
            finally:
                cl.HOLD_VIEW = saved
    except Exception:  # noqa: BLE001
        pass
    out = {
        "generated_at": now,
        "policy": "fail-open",
        "hold": held,
        "cause": cause,
        "view": view,
        "sandbox_hold_wait_enabled": bool(q.SANDBOX_HOLD_WAIT),
        "inputs": {
            "provider_log": dict(file_fact(q.DARKBLOOM_PROVIDER_LOG, now), tail_bytes=q.DB_LOG_TAIL_BYTES),
            "sandbox_slots_log": file_fact(q.DARKBLOOM_SLOTS_LOG, now),
        },
        "freshness_s": {
            "hold_stale": q.DB_HOLD_STALE_S,       # ollama-queue.py:5942 a live hold renews its lease in the log
            "view_fresh": q.DB_VIEW_FRESH_S,       # :5943 the launch loop trusts a view at most this old
            "slots_fresh": q.DB_SLOTS_FRESH_S,     # :5946 sandbox-slots.log last line valid this long
            "hold_ttl_cpu_lane": getattr(_mods.get("cpu_lane"), "HOLD_TTL_S", None),
        },
    }
    if model:
        try:
            out["hold_wait"] = q.darkbloom_hold_wait(str(model)[:120], now, view=view)
        except Exception:  # noqa: BLE001
            out["hold_wait"] = None
    return out


# ------------------------------------------------------------------ /v1/mac
_VM_PAGE_RE = re.compile(r"page size of (\d+) bytes")


def parse_vm_stat(vm_stat_text, page_size, total_bytes):
    """(used_gb, total_gb) from vm_stat text, same arithmetic as ollama-queue-api.py:5097-5122 (_parse_vm_stat):
    used = total - (free + inactive + speculative + purgeable) pages. (None, None) when unparseable."""
    rx = re.compile(r'^"?([A-Za-z][A-Za-z0-9 ()"/-]*?)"?:\s+(\d+)\.?\s*$')
    pages = {}
    for line in str(vm_stat_text).splitlines():
        m = rx.match(line.strip())
        if m:
            pages[m.group(1).strip().lower()] = int(m.group(2))
    if not pages or page_size <= 0 or total_bytes <= 0:
        return (None, None), pages
    reclaim = sum(pages.get(k, 0) for k in ("pages free", "pages inactive", "pages speculative", "pages purgeable"))
    used = min(max(0, total_bytes - reclaim * page_size), total_bytes)
    return (round(used / 1e9, 1), round(total_bytes / 1e9, 1)), pages


def _run(cmd, timeout=3):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, shell=False).stdout


def memory_facts(run=_run):
    """{"used_gb", "total_gb", "page_size", "pages": {...}} from `sysctl -n hw.memsize` + `vm_stat`
    (ollama-queue-api.py:5125-5138). All None on any failure (Linux, no vm_stat)."""
    try:
        total = int(run(["sysctl", "-n", "hw.memsize"]).strip())
        out = run(["vm_stat"])
        m = _VM_PAGE_RE.search(out)
        ps = int(m.group(1)) if m else 4096
        (used, tot), pages = parse_vm_stat(out, ps, total)
        keep = {k: v for k, v in pages.items() if k in ("pages free", "pages active", "pages inactive",
                                                          "pages speculative", "pages purgeable", "pages wired down")}
        return {"used_gb": used, "total_gb": tot, "page_size": ps, "pages": keep}
    except Exception:  # noqa: BLE001
        return {"used_gb": None, "total_gb": None, "page_size": None, "pages": {}}


def mac_payload(now=None, run=_run):
    now = _now() if now is None else now
    try:
        locked = infra_mod().screen_locked()      # ioreg, cached 30 s (infra_incidents.py:90-118)
    except Exception:  # noqa: BLE001
        locked = None
    try:
        load = [round(x, 2) for x in os.getloadavg()]
    except OSError:
        load = None
    return {"generated_at": now, "screen_locked": locked, "memory": memory_facts(run), "load_avg": load}


# ------------------------------------------------------------------ /v1/lane-plan
def _json_file(path):
    try:
        o = json.loads(Path(path).read_text())
        return o if isinstance(o, dict) else None
    except (OSError, ValueError):
        return None


def autopilot_enrolled(toml_path, state_path):
    """darkbloom_autopilot.enrolled() on THIS Mac's files: True / False / None (cannot tell). The container-side queue
    has no Darkbloom files of its own, so it asks for this fact. Never raises (None)."""
    try:
        v = _load_module("dba", "darkbloom_autopilot.py", "darkbloom_autopilot").enrolled(toml_path, state_path)
        return v if isinstance(v, bool) else None
    except Exception:  # noqa: BLE001
        return None


def lane_plan_payload(now=None, sources=None, pid_alive=None):
    """The facts lane_plan.take_snapshot reads (lane_plan.py:183-190, 328-330, 345-460), WITHOUT local.json's api_key:
    file facts (age/size), the parsed non-secret fields, the pid and whether it is alive, and the snapshot the same
    function builds (its public() form never holds the key)."""
    lp = lane_plan_mod()
    now = _now() if now is None else now
    src = sources or lp.Sources()
    alive = pid_alive or lp._pid_alive
    names = {"local_json": src.local_json, "daemon_state": src.daemon_state, "loaded_models": src.loaded_models,
             "provider_pid": src.provider_pid, "provider_toml": src.provider_toml, "hosts_json": src.hosts_json,
             "bonsai_host": src.bonsai_host}
    files = {k: file_fact(v, now) for k, v in names.items()}
    loc = _json_file(src.local_json) or {}
    ds = _json_file(src.daemon_state) or {}
    pi = ds.get("process_identity") if isinstance(ds.get("process_identity"), dict) else {}
    try:
        pid = int(Path(src.provider_pid).read_text().strip())
    except (OSError, ValueError):
        pid = None
    try:
        toml_txt = Path(src.provider_toml).read_text()
    except OSError:
        toml_txt = ""
    hosts = {}
    for name, h in ((_json_file(src.hosts_json) or {}).get("hosts") or {}).items():
        if isinstance(h, dict) and lp.norm_url(h.get("url")):
            hosts[str(name)] = {"url": lp.norm_url(h["url"]), "usable_bytes": h.get("usable_bytes")}
    try:
        bonsai = lp.norm_url(Path(src.bonsai_host).read_text().strip()) or None
    except OSError:
        bonsai = None
    facts = {
        "local_json": {"base_url": lp.norm_url(loc.get("base_url")) or None, "has_api_key": bool(loc.get("api_key")),
                       "pid": loc.get("pid"), "version": loc.get("version"), "updated_at": loc.get("updated_at")},
        "daemon_state": {"pid": pi.get("pid"), "start_time_micros": pi.get("start_time_micros"),
                         "version": ds.get("version"),
                         "advertised_models": [str(x) for x in ds.get("advertised_models") or [] if x]
                         if isinstance(ds.get("advertised_models"), list) else []},
        "loaded_models": _json_file(src.loaded_models),
        "autopilot": {"enrolled": autopilot_enrolled(src.provider_toml, src.daemon_state)},
        "provider_toml_served": lp.served_from_texts(toml_txt, None),
        "provider_pid": {"pid": pid, "alive": (alive(pid) if pid else None)},
        "hosts": hosts,
        "bonsai_url": bonsai,
    }
    try:
        snap = lp.take_snapshot(sources=src, pid_alive=alive).public()
    except Exception:  # noqa: BLE001
        snap = None
    return {"generated_at": now, "files": files, "facts": facts, "snapshot": snap}


# ------------------------------------------------------------------ /v1/darkbloom-status
DARKBLOOM_STATUS_TTL_S = 10.0
DARKBLOOM_STATUS_CLI_TIMEOUT_S = 4
_status_cache = {"at": 0.0, "text": ""}
_status_lock = threading.Lock()


def darkbloom_status_payload(now=None, run=None):
    """Raw `darkbloom status` text (the queue parses it itself: parse_darkbloom_status), run through the queue's own
    CLI finder with a 4 s timeout (under the container client's 5 s) and cached 10 s. "text" is "" when the CLI is missing, slow or fails, which is
    what the queue treats as "CLI failed". The text holds no key."""
    now = _now() if now is None else now
    with _status_lock:
        if now - _status_cache["at"] >= DARKBLOOM_STATUS_TTL_S:
            try:
                # 4 s, not the queue's 8 s: the container's client gives up after 5 s, so a slower CLI answer would
                # arrive after nobody is listening while later requests wait on this lock
                txt = (run or (lambda: queue_mod()._darkbloom_status_cli(timeout=DARKBLOOM_STATUS_CLI_TIMEOUT_S)))()
            except Exception:  # noqa: BLE001
                txt = ""
            _status_cache.update(at=now, text=str(txt or ""))
        return {"generated_at": now, "text": _status_cache["text"], "cached_s": round(now - _status_cache["at"], 1)}


# ------------------------------------------------------------------ /v1/darkbloom-endpoint
def darkbloom_endpoint_payload(relay=None, local_json=None):
    """The current local endpoint record: {"api_key": ...} straight from ~/.darkbloom/local.json (Darkbloom rewrites
    it on provider restarts), plus {"base_url": "http://<relay bind>:<port>"} when the relay runs (local.json names
    the loopback address, which is no use to the container). Keys that are not there are left out."""
    p = Path(local_json or os.environ.get("DARKBLOOM_LOCAL_JSON") or Path.home() / ".darkbloom" / "local.json")
    try:
        rec = json.loads(p.read_text())
    except (OSError, ValueError):
        rec = {}
    out = {"generated_at": _now()}
    if isinstance(rec, dict) and isinstance(rec.get("api_key"), str) and rec["api_key"].strip():
        out["api_key"] = rec["api_key"].strip()
    if relay is not None:
        out["base_url"] = f"http://{relay.listen[0]}:{relay.listen[1]}"
    return out


# ------------------------------------------------------------------ /v1/darkbloom-model-configs
MODEL_CONFIG_MAX_BYTES = 262144
MODEL_CONFIGS_MAX = 64


def darkbloom_model_configs_payload(now=None, root=None):
    """config.json of each model in Darkbloom's HF cache, keyed by its cache folder name (models--<id>), the way the
    queue looks them up (_darkbloom_model_config): the container sizes Darkbloom windows and second slots from them.
    First readable snapshot per model, files over MODEL_CONFIG_MAX_BYTES skipped, at most MODEL_CONFIGS_MAX models.
    Model metadata only (no weights, no keys). Read-only; {} when the cache is not configured or unreadable."""
    now = _now() if now is None else now
    if root is None:
        root = queue_mod()._darkbloom_cache_dir()
    out = {}
    try:
        dirs = sorted(Path(root).iterdir()) if root is not None else []
    except OSError:
        dirs = []
    for d in dirs:
        if len(out) >= MODEL_CONFIGS_MAX:
            break
        try:
            if not (d.name.lower().startswith("models--") and d.is_dir() and (d / "snapshots").is_dir()):
                continue
            cfgs = sorted((d / "snapshots").glob("*/config.json"))
        except OSError:
            continue
        for cfg in cfgs:
            try:
                if cfg.stat().st_size > MODEL_CONFIG_MAX_BYTES:
                    continue
                v = json.loads(cfg.read_text())
            except (OSError, ValueError):
                continue
            if isinstance(v, dict):
                out[d.name] = v
                break
    return {"generated_at": now, "configs": out}


# ------------------------------------------------------------------ /v1/bloomgauge-ledger
LEDGER_TAIL_BYTES = 262144


def bloomgauge_ledger_payload(now=None, cfg=None, tail_bytes=LEDGER_TAIL_BYTES):
    """What escalation_index_janitor reads to close BloomGauge control alerts: the control mode and the tail of the
    bloomgauge_control ledger (bloomgauge-control.jsonl). The ledger is written on the Mac (the control tick and the
    lease guard talk to BloomGauge there). rows: the raw JSON lines of the last `tail_bytes`, without a cut first
    line. ledger: "ok" | "missing" | "unreadable". studios: the same three for each Studio's control. Read-only."""
    now = _now() if now is None else now
    studios = {}
    if cfg is None:
        try:
            bp = _load_module("bloom_pair", "bloom_pair.py", "bloom_pair")
            ctl = _load_module("bgc", "bloomgauge_control.py", "bloomgauge_control")
            studios = {n: bloomgauge_ledger_payload(now, ctl.studio_config(n), tail_bytes) for n in bp.studios(bp.load_config())}
        except Exception as e:  # noqa: BLE001
            print(f"[queue-agent] bloomgauge-ledger studios: {type(e).__name__}", file=sys.stderr)
        cfg = _load_module("bgc", "bloomgauge_control.py", "bloomgauge_control").config()
    path = cfg.get("ledger_path")
    rows, state = [], "missing"
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - tail_bytes))
            data = fh.read()
        lines = data.decode("utf-8", "replace").splitlines()
        if size > tail_bytes and lines:
            lines = lines[1:]
        rows, state = [ln for ln in lines if ln.strip()], "ok"
    except FileNotFoundError:
        pass
    except OSError:
        state = "unreadable"
    return {"generated_at": now, "mode": str(cfg.get("mode") or "off"), "ledger": state, "rows": rows,
            **({"studios": studios} if studios else {})}


# ------------------------------------------------------------------ /v1/bloomgauge-tick
# The queue's BloomGauge control step (bloomgauge_tick.tick) talks to the BloomGauge app on 127.0.0.1, so for a queue
# that runs elsewhere it runs here: the queue POSTs {busy, why, target, ack, epoch} every few seconds; this service
# keeps bloomgauge_tick's own throttle (one step per tick_s, never two at once), keeps the alerts the step raises
# until the queue acks them (it writes the ESCALATIONS.md rows, which the mirror brings back) and sends each one
# through the Mac notify path at once (the container has no desktop). Its mode (bloomgauge_control.config: env
# QUEUE_BLOOMGAUGE_CONTROL over the mode file) is the authority, also for /v1/bloomgauge-ledger.
BG_ALERTS_MAX = 50
BG_CATALOG_EVERY_S = 60.0
BG_WHY_MAX = 300
BG_MSG_MAX = 600
_BG_TARGET_RE = re.compile(r"^[A-Za-z0-9._/:@+-]{1,200}$")


def validate_bg_work(body):
    """-> (work, ack, epoch, None) or (None, None, None, error text). why is made plain (control characters to
    spaces, at most BG_WHY_MAX); target is a model id or null."""
    if not isinstance(body, dict):
        return None, None, None, "body must be a JSON object"
    busy, why, target = body.get("busy"), body.get("why", ""), body.get("target")
    if not isinstance(busy, bool):
        return None, None, None, "busy must be true or false"
    if not isinstance(why, str):
        return None, None, None, "why must be text"
    if target is not None and (not isinstance(target, str) or not _BG_TARGET_RE.match(target)):
        return None, None, None, "target must be a model id or null"
    ack = body.get("ack", 0)
    if isinstance(ack, bool) or not isinstance(ack, int) or ack < 0:
        return None, None, None, "ack must be a whole number >= 0"
    epoch = body.get("epoch")
    if epoch is not None and (not isinstance(epoch, str) or len(epoch) > 64):
        return None, None, None, "epoch must be short text or null"
    why = " ".join(_CTRL_RE.sub(" ", why).split())[:BG_WHY_MAX]
    gpu_busy = body.get("gpu_busy")
    if gpu_busy is not None and not isinstance(gpu_busy, bool):
        return None, None, None, "gpu_busy must be true, false or null"
    work = {"busy": busy, "why": why, "target": target}
    if gpu_busy is not None:
        work["gpu_busy"] = gpu_busy
    return work, ack, epoch, None


def studio_wants(body):
    """body["studios"] {Mac name: {"model", "why"} | null} -> {name: {"model", "why"}}: the model a job waits for on that
    Mac. "shadow": True marks what a Studio in shadow would be asked: never acted on by one that is on. A bad entry is dropped, never the request: Ingen's control must not stop over it."""
    raw, out = body.get("studios") if isinstance(body, dict) else None, {}
    for name, w in (raw.items() if isinstance(raw, dict) else ()):
        if w is None:
            continue
        model = w.get("model") if isinstance(w, dict) else None
        if not isinstance(model, str) or not _BG_TARGET_RE.match(model):
            print("[queue-agent] bloomgauge-tick: a Studio want without a model id was dropped", file=sys.stderr)
            continue
        out[str(name)] = {"model": model, "why": " ".join(_CTRL_RE.sub(" ", str(w.get("why") or "")).split())[:BG_WHY_MAX],
                          **({"shadow": True} if w.get("shadow") else {})}
    return out


class BloomTick:
    """Runs bloomgauge_tick for a queue that runs elsewhere, and the same step for every Studio over ssh. bgt/ctl: the
    bloomgauge_tick / bloomgauge_control modules (loaded from HERE when None); notify: do_notify's notify function (tests)."""

    def __init__(self, bgt=None, ctl=None, notify=None, clock=time.time):
        self._bgt, self._ctl, self.notify, self.clock = bgt, ctl, notify, clock
        self.epoch = f"{os.getpid()}-{int(time.time() * 1000)}"
        self.lock, self.run_lock = threading.Lock(), threading.Lock()
        self.alerts, self.seq = [], 0
        self.cat, self.cat_busy = {}, {}     # Mac name -> its last BloomGauge model list; Mac name -> the thread reading it

    def refresh_catalog(self, name, get_client, mode="off", now=None):
        """Read BloomGauge's own list of models for Mac `name` (GET only) on a daemon thread, at most every
        BG_CATALOG_EVERY_S, never inside handle(): ssh to a Studio can hang. get_client() -> the client or None."""
        now = self.clock() if now is None else now
        with self.lock:
            th, cur = self.cat_busy.get(name), self.cat.get(name) or {}
            if (th is not None and th.is_alive()) or 0 <= now - float(cur.get("tried") or 0) < BG_CATALOG_EVERY_S:
                return False
            self.cat[name] = dict(cur, tried=now)

        def work():
            try:
                client = get_client()
                mc = client.get("/api/model-control") if client is not None else None
                cat = _load_module("bgp", "bloomgauge_policy.py", "bloomgauge_policy").catalog(mc)
            except Exception as e:  # noqa: BLE001
                print(f"[queue-agent] bloomgauge catalog {name}: {type(e).__name__}", file=sys.stderr)
                return
            if cat is not None:
                with self.lock:
                    self.cat[name] = dict(self.cat.get(name) or {}, **cat, at=now)
        th = threading.Thread(target=work, name="bloomgauge-catalog-" + name, daemon=True)
        with self.lock:
            self.cat_busy[name] = th
        th.start()
        return True

    def macs(self, modes, now=None):
        """The `macs` reply key: per Mac, its list as BloomGauge gave it, how old that read is (age_s: failed reads leave
        the last list, and the queue's clock is another machine's), the control mode there and why no switch can start there
        now (blocked, None = it can; Studios only)."""
        now = self.clock() if now is None else now
        with self.lock:
            return {n: {"age_s": max(0.0, round(now - c["at"], 1)), "mode": modes.get(n) or c.get("mode") or "off",
                        "blocked": c.get("blocked"),
                        "allowed": list(c.get("allowed") or []), "refused": dict(c.get("refused") or {}),
                        "never": list(c.get("never") or []), "can_switch": list(c.get("can_switch") or [])}
                    for n, c in self.cat.items() if c.get("at") is not None}

    def studio_tick(self, wants, now):
        """One control step for each configured Studio, each on its own thread with its own bloomgauge_tick (its throttle and
        _STATE): a Studio that hangs or is off never delays Ingen or the other one."""
        bp = _load_module("bloom_pair", "bloom_pair.py", "bloom_pair")
        pair = bp.load_config()
        for name, m in bp.studios(pair).items():
            bgt = _load_module("bgt-" + name, "bloomgauge_tick.py", "bloomgauge_tick")
            bgt._STATE["deliver"] = lambda key, msg, n=name: self.deliver(f"{key}-{n}", f"{n}: {msg}")
            w = wants.get(name) or {}
            cfg = dict(self.ctl().studio_config(name), owner_pid=None)
            if w.get("shadow") and cfg["mode"] == "on":
                w = {}
            work = {"busy": bool(w), "why": w.get("why", ""), "target": w.get("model"), "hold": None}
            bgt.run_async(work, now, cfg,
                          fn=lambda wk, t, c, b=bgt, n=name, mm=m: self.studio_step(b, n, bp.RemoteBloom(mm, pair), wk, t, c))

    def studio_step(self, bgt, name, client, work, now, cfg):
        """The list and state of one Studio, read at most every BG_CATALOG_EVERY_S while nothing goes on there, and
        bloomgauge_tick.tick ONLY while a job needs a model that is not served there or a lease is still to be handed back:
        otherwise BloomGauge alone manages it. Control that could not end in a pick does not start."""
        import bloom_window
        ctl, bp = self.ctl(), _load_module("bloom_pair", "bloom_pair.py", "bloom_pair")
        policy = _load_module("bgp", "bloomgauge_policy.py", "bloomgauge_policy")
        mode = cfg["mode"]
        lease = ctl.lease_load(cfg["lease_path"]) or (ctl.lease_load(cfg["shadow_lease_path"]) if mode == "shadow" else None)
        busy = work["busy"] and mode != "off"
        with self.lock:
            cur = dict(self.cat.get(name) or {}, mode=mode)
        if bloom_window.window_open(now, cfg["window_home"], studios=True):
            bgt.tick(work, now, cfg, client=client, ap=client)          # keeps a lease beating, reads and changes nothing
            with self.lock:
                self.cat[name] = dict(cur, blocked="a cluster window is open")
            return None
        if not busy and lease is None and 0 <= now - float(cur.get("tried") or 0) < BG_CATALOG_EVERY_S:
            return None
        view, events, ledger = bgt.read_inputs(client, cfg, lease, mode, policy)
        bud = policy.budget(ledger, events, now, cfg)
        cat = None
        if view is not None:
            cat = policy.catalog(client.get("/api/model-control"))
        blocked = None
        if mode == "off":
            blocked = "Studio control is off"
        elif view is None:
            blocked = "BloomGauge there is not answering"
        elif not view["agent_on"]:
            blocked = "agent changes are off in BloomGauge there"
        elif client.enrolled() is not False:
            blocked = "Darkbloom Autopilot picks the model there"
        elif events is None:
            blocked = "BloomGauge's activity log there is unreadable"
        elif bud["manual_at"] is not None and now - bud["manual_at"] < cfg["yield_s"]:
            blocked = "a manual change there less than 2 h ago"
        elif bud["picks_left"] <= 0 or now < (bud["pick_retry_at"] or 0):
            blocked = "no model pick left there this hour"
        elif lease is None and view["manager_on"] and (
                bud["mgr_left"] < 2 or now < (bud["mgr_retry_at"] or 0)
                or not bp.manager_budget_ok(client.m, client.cfg, bp.state_load(), extra=2)):
            blocked = "no Manager changes left there this hour"
        with self.lock:
            self.cat[name] = dict(cur, **(dict(cat, at=now) if cat else {}), tried=now, blocked=blocked)
        if lease is None and (not busy or blocked or work["target"] in (view["serving"] if view else ())):
            return None
        return bgt.tick(work, now, cfg, client=client, ap=client)

    def bgt(self):
        return self._bgt or _load_module("bgt", "bloomgauge_tick.py", "bloomgauge_tick")

    def ctl(self):
        return self._ctl or _load_module("bgc", "bloomgauge_control.py", "bloomgauge_control")

    def deliver(self, key, msg):
        """bloomgauge_tick's _STATE['deliver']: keep the alert for the queue, notify on the Mac now. Never raises."""
        key = re.sub(r"[^\w.:/@+-]", "-", str(key or "bloomgauge-control"))[:KEY_MAX]
        msg = " ".join(_CTRL_RE.sub(" ", str(msg)).split())[:BG_MSG_MAX]
        with self.lock:
            self.seq += 1
            self.alerts.append({"seq": self.seq, "key": key, "msg": msg, "at": _now()})
            del self.alerts[:-BG_ALERTS_MAX]
        print(f"[queue-agent] !!! bloomgauge-control: {msg}", file=sys.stderr)
        try:
            clean, bad = validate_notify({"title": "BloomGauge control", "body": f"{key}: {msg}"[:BODY_MAX],
                                          "dedupe_key": key, "dedupe_s": 3600})
            if not bad:
                do_notify(clean, self.notify)
        except Exception as e:  # noqa: BLE001
            print(f"[queue-agent] bloomgauge-control notify failed: {e!r}", file=sys.stderr)

    def _pending(self):
        with self.lock:
            return [dict(a) for a in self.alerts]

    def status(self, mode=None, wanted=None, started=None):
        bgt = self.bgt()
        if mode is None:
            ctl = self.ctl()
            cfg = ctl.config()
            mode = str(cfg.get("mode") or "off")
            wanted = bool(bgt.wanted(cfg, ctl))
        st = getattr(bgt, "_STATE", None)
        st = st if isinstance(st, dict) else {}
        th = st.get("thread")
        return {"generated_at": _now(), "epoch": self.epoch, "mode": mode, "wanted": wanted, "started": started,
                "running": bool(th is not None and th.is_alive()), "last_step_at": st.get("last") or None,
                "alerts": self._pending(), "macs": self.macs({"local": mode})}

    def handle(self, body, now=None):
        """POST body -> (answer, None) or (None, error text)."""
        work, ack, epoch, bad = validate_bg_work(body)
        if bad:
            return None, bad
        if epoch == self.epoch and ack:
            with self.lock:
                self.alerts = [a for a in self.alerts if a["seq"] > ack]
        ctl, bgt = self.ctl(), self.bgt()
        cfg = ctl.config()
        mode = str(cfg.get("mode") or "off")
        wanted = bool(bgt.wanted(cfg, ctl))
        started = False
        self.refresh_catalog("local", lambda: ctl.load_client(cfg.get("mcp_path")), mode, now)
        if wanted:
            with self.run_lock:
                st = getattr(bgt, "_STATE", None)
                if isinstance(st, dict):
                    st["deliver"] = self.deliver
                # owner_pid None: this service outlives the queue, so the lease must not name its pid (the
                # stale-lease guard then goes by the heartbeat, which stops when the queue stops posting).
                started = bool(bgt.run_async(work, self.clock() if now is None else now, dict(cfg, owner_pid=None)))
            st = getattr(bgt, "_STATE", None)
            left = st.pop("alert", None) if isinstance(st, dict) else None
            if isinstance(left, dict) and left.get("msg"):
                self.deliver(left.get("key"), left["msg"])
        try:
            with self.run_lock:
                self.studio_tick(studio_wants(body), self.clock() if now is None else now)
        except Exception as e:  # noqa: BLE001
            print(f"[queue-agent] bloomgauge studios: {type(e).__name__}: {e}", file=sys.stderr)
        return self.status(mode=mode, wanted=wanted, started=started), None


# ------------------------------------------------------------------ /v1/notify
_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")      # control characters except \n and \t


class RateLimiter:
    """At most `limit` hits per sliding `window_s`."""

    def __init__(self, limit=NOTIFY_PER_HOUR, window_s=3600.0):
        self.limit, self.window_s, self.hits, self.lock = limit, window_s, [], threading.Lock()

    def take(self, now=None):
        """-> (allowed, retry_after_s)."""
        now = time.monotonic() if now is None else now
        with self.lock:
            self.hits = [t for t in self.hits if now - t < self.window_s]
            if len(self.hits) >= self.limit:
                return False, max(1, int(self.window_s - (now - self.hits[0])) + 1)
            self.hits.append(now)
            return True, 0


def validate_notify(body):
    """-> (clean dict, None) or (None, error text). title/body are plain text with length caps; nothing here
    reaches a shell (notify-operator runs osascript with an argv list and escapes its own strings)."""
    if not isinstance(body, dict):
        return None, "body must be a JSON object"
    title, text = body.get("title"), body.get("body", body.get("message"))
    if not isinstance(title, str) or not title.strip():
        return None, "title is required"
    if not isinstance(text, str) or not text.strip():
        return None, "body is required"
    if len(title) > TITLE_MAX:
        return None, f"title longer than {TITLE_MAX}"
    if len(text) > BODY_MAX:
        return None, f"body longer than {BODY_MAX}"
    if _CTRL_RE.search(title) or "\n" in title or _CTRL_RE.search(text):
        return None, "control characters not allowed"
    url = body.get("url")
    if url is not None:
        if not isinstance(url, str) or len(url) > URL_MAX or not re.match(r"^https?://[^\s]+$", url):
            return None, "url must be an http(s) URL"
    key = body.get("dedupe_key")
    if key is not None:
        if not isinstance(key, str) or not key or len(key) > KEY_MAX or not re.match(r"^[\w.:/@+-]+$", key):
            return None, "dedupe_key must be 1-120 plain characters"
    secs = body.get("dedupe_s", 3600)
    if isinstance(secs, bool) or not isinstance(secs, int) or not 1 <= secs <= 7 * 86400:
        return None, "dedupe_s must be 1..604800"
    return {"title": title.strip(), "body": text.strip(), "url": url, "dedupe_key": key, "dedupe_s": secs}, None


def do_notify(clean, notify=None):
    """Run the existing notify path (notify-operator.py notify()): Pushover or desktop, log line, dedupe. -> channel."""
    fn = notify or notify_mod().notify
    return fn(clean["title"], clean["body"], clean["url"], clean["dedupe_key"], clean["dedupe_s"])


# ------------------------------------------------------------------ mirror (queue events and escalations -> Mac files)
def events_dir():
    return Path(os.environ.get("QEL_DIR") or Path.home() / ".ollama-dispatch")


def escalations_dir():
    return events_dir() / "escalations"


ESCALATION_FILES = ("ESCALATIONS.md", "READY-TO-LAND.md")


def last_local_seq(d):
    """Highest seq in queue-events.jsonl (and .1), as queue-event-log.py:last_seq() reads it."""
    best = 0
    for fn in ("queue-events.jsonl", "queue-events.jsonl.1"):
        try:
            with open(Path(d) / fn, "rb") as f:
                f.seek(0, 2)
                f.seek(max(0, f.tell() - 65536))
                for ln in f.read().splitlines():
                    try:
                        best = max(best, int(json.loads(ln).get("seq") or 0))
                    except Exception:  # noqa: BLE001
                        pass
        except OSError:
            pass
    return best


def _write_atomic(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def apply_events(d, events, max_bytes=EVENTS_MAX_BYTES):
    """Append events with seq above the local last seq to <d>/queue-events.jsonl, same line format and rotation as
    queue-event-log.py:345-362. Returns how many were written."""
    d = Path(d)
    d.mkdir(parents=True, exist_ok=True)
    have = last_local_seq(d)
    fresh = []
    for e in sorted((e for e in events if isinstance(e, dict)), key=lambda e: int(e.get("seq") or 0)):
        try:
            if int(e.get("seq")) > have:
                fresh.append(e)
                have = int(e["seq"])
        except (TypeError, ValueError):
            continue
    if not fresh:
        return 0
    lp = d / "queue-events.jsonl"
    try:
        if lp.stat().st_size > max_bytes:
            os.replace(lp, str(lp) + ".1")
    except OSError:
        pass
    lead = ""
    try:
        with open(lp, "rb") as f:
            f.seek(-1, 2)
            if f.read(1) != b"\n":
                lead = "\n"
    except OSError:
        pass
    with open(lp, "a") as f:
        f.write(lead + "".join(json.dumps(e) + "\n" for e in fresh))
    return len(fresh)


def apply_escalations(d, files):
    """Write ESCALATIONS.md / READY-TO-LAND.md from {name: text|None}. A missing (None) file is left alone.
    Returns the names written. Only the two names the hooks read are accepted."""
    wrote = []
    for name in ESCALATION_FILES:
        text = (files or {}).get(name)
        if not isinstance(text, str):
            continue
        p = Path(d) / name
        try:
            if p.read_text() == text:
                continue
        except OSError:
            pass
        _write_atomic(p, text)
        wrote.append(name)
    return wrote


def apply_failed_snapshot(d, snap):
    """queue-events.failed.json (queue-event-log.py:364), the file queue-events-deliver.py:365 reads."""
    if isinstance(snap, dict) and isinstance(snap.get("failed"), list):
        _write_atomic(Path(d) / "queue-events.failed.json", json.dumps(snap))
        return True
    return False


def _http_json(url, token, timeout=10, limit=4_000_000):
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read(limit))


def _host_port(s, default_port):
    """'host:port' or 'host' -> (host, port). Brackets allowed for IPv6 ('[::1]:8000')."""
    s = str(s).strip()
    if s.startswith("["):
        host, _, rest = s[1:].partition("]")
        return host, int(rest[1:]) if rest.startswith(":") else default_port
    if s.count(":") == 1:
        host, port = s.split(":")
        return host, int(port)
    return s, default_port


def relay_config(cfg):
    """-> (settings dict, None) when the relay should run, (None, None) when it is off, (None, error) when it is
    on but misconfigured. It never listens on loopback (Darkbloom itself is there) and needs an allow list."""
    if cfg.get("darkbloom_relay") is not True:
        return None, None
    bind = str(cfg.get("bind") or DEFAULT_BIND)
    if is_loopback(bind) or bind in ("0.0.0.0", "::", ""):
        return None, f"darkbloom_relay needs bind set to this Mac's LAN address, not {bind!r}"
    try:
        port = int(cfg.get("darkbloom_relay_port") or RELAY_DEFAULT_PORT)
        thost, tport = _host_port(cfg.get("darkbloom_relay_target") or RELAY_DEFAULT_TARGET, RELAY_DEFAULT_PORT)
    except (TypeError, ValueError):
        return None, "darkbloom_relay_port / darkbloom_relay_target are not valid"
    if not is_loopback(thost):
        return None, f"darkbloom_relay_target must be a loopback address, not {thost!r}"
    allow = cfg.get("darkbloom_relay_allow")
    if isinstance(allow, str):
        allow = [allow]
    allow = [str(a).strip() for a in (allow or []) if str(a).strip()]
    if not allow:
        return None, "darkbloom_relay_allow is empty: list the IPs that may reach Darkbloom"
    try:
        cap = max(0, int(cfg.get("darkbloom_relay_max_prompt_tokens") or 0))
    except (TypeError, ValueError):
        return None, "darkbloom_relay_max_prompt_tokens is not a whole number"
    return {"listen": (bind, port), "target": (thost, tport), "allow": frozenset(allow),
            "max_conns": int(cfg.get("darkbloom_relay_max_conns") or RELAY_MAX_CONNS),
            "max_prompt_tokens": cap}, None


class DarkbloomRelay:
    """Plain TCP relay <bind>:port -> loopback Darkbloom, allow-listed peers only. run() keeps retrying the
    listen (Darkbloom may still hold the port on 0.0.0.0 until it restarts with the loopback bind)."""

    def __init__(self, settings, retry_s=RELAY_RETRY_S, log=None):
        self.listen = settings["listen"]
        self._target = settings["target"]
        self.allow = settings["allow"]
        self.slots = threading.BoundedSemaphore(settings["max_conns"])
        self.max_prompt_tokens = int(settings.get("max_prompt_tokens") or 0)
        self.retry_s = retry_s
        self.log = log or (lambda m: print(f"[queue-agent] relay: {m}", file=sys.stderr, flush=True))
        self.sock = None
        self.stopping = threading.Event()
        self.ready = threading.Event()
        self.lock = threading.Lock()
        self.counts = {"active": 0, "relayed": 0, "refused_peer": 0, "busy": 0, "target_down": 0,
                       "refused_too_long": 0}
        self.last_error = None
        self.last_refused = None

    @property
    def target(self):
        """(host, port) to relay to, or None (ClusterRelay: nothing serves now)."""
        return self._target

    @property
    def status(self):
        with self.lock:
            return {"listening": self.ready.is_set(), "port": self.listen[1], **self.counts,
                    "max_prompt_tokens": self.max_prompt_tokens, "last_refused": self.last_refused,
                    "last_error": self.last_error}

    def _count(self, key, n=1):
        with self.lock:
            self.counts[key] += n

    def _open(self):
        fam = socket.AF_INET6 if ":" in self.listen[0] else socket.AF_INET
        s = socket.socket(fam, socket.SOCK_STREAM)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(self.listen)
            s.listen(64)
        except OSError:
            s.close()
            raise
        return s

    def run(self):
        logged = None
        while not self.stopping.is_set():
            try:
                self.sock = self._open()
            except OSError as e:
                msg = f"cannot listen on {self.listen[0]}:{self.listen[1]} ({e.strerror or e}); retrying"
                with self.lock:
                    self.last_error = msg
                if msg != logged:
                    self.log(msg)
                    logged = msg
                self.stopping.wait(self.retry_s)
                continue
            with self.lock:
                self.last_error = None
            self.ready.set()
            self.log(f"listening on {self.listen[0]}:{self.listen[1]}" + (" -> the live cluster API" if self._target is None
                     else f" -> {self._target[0]}:{self._target[1]}"))
            self._accept_loop()
            return

    def _accept_loop(self):
        while not self.stopping.is_set():
            try:
                client, peer = self.sock.accept()
            except OSError:
                if self.stopping.is_set():
                    return
                time.sleep(0.2)
                continue
            if peer[0] not in self.allow:
                self._count("refused_peer")
                _close(client)
                continue
            if not self.slots.acquire(blocking=False):
                self._count("busy")
                _close(client)
                continue
            threading.Thread(target=self._serve, args=(client,), name="relay-conn", daemon=True).start()

    def _serve(self, client):
        self._count("active")
        upstream = None
        try:
            first, head, clen = b"", None, None
            if self.max_prompt_tokens:
                first, head, clen = _read_request_head(client)
                if head is not None and clen is not None:
                    est = int(clen / RELAY_BYTES_PER_TOKEN)
                    if est > self.max_prompt_tokens:
                        self._refuse_too_long(client, first, head, clen, est)
                        return
            try:
                tgt = self.target
                if tgt is None:
                    raise OSError("no target")
                upstream = socket.create_connection(tgt, timeout=RELAY_CONNECT_TIMEOUT_S)
            except OSError:
                self._count("target_down")
                return
            upstream.settimeout(None)
            client.settimeout(None)
            self._count("relayed")
            if head is not None and clen is not None:
                # one request per connection: Darkbloom closes after the answer, the client reconnects for the
                # next one, and every request passes the size check.
                body = first[len(head):]
                upstream.sendall(_with_connection_close(head) + body[:clen])
                _copy_n(client, upstream, clen - min(len(body), clen))
                _pump(upstream, client)
                return
            if first:
                upstream.sendall(first)
            back = threading.Thread(target=_pump, args=(upstream, client), name="relay-back", daemon=True)
            back.start()
            _pump(client, upstream)
            back.join()
        finally:
            _close(client)
            if upstream is not None:
                _close(upstream)
            self._count("active", -1)
            self.slots.release()

    def _refuse_too_long(self, client, first, head, clen, est):
        """Read and drop the body (so the client is not cut off mid-send and does read the answer), then answer
        400 context_length_exceeded and close. Logs the method, path and sizes only, never the body."""
        try:
            client.settimeout(RELAY_HEAD_TIMEOUT_S)
            left = clen - (len(first) - len(head))
            if 0 < left <= RELAY_DRAIN_MAX:
                _copy_n(client, None, left)
            msg = (f"This request is about {est} tokens (estimated from its size); this host takes at most "
                   f"{self.max_prompt_tokens} per request. Longer prompts crash its Darkbloom provider "
                   f"(MLX Metal), so the relay refuses them. Shorten the context or run it on a larger host.")
            body = json.dumps({"error": {"message": msg, "type": "invalid_request_error", "param": "messages",
                                         "code": "context_length_exceeded"}}).encode()
            client.sendall(b"HTTP/1.1 400 Bad Request\r\nContent-Type: application/json\r\nContent-Length: "
                           + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body)
        except OSError:
            pass
        line = head.split(b"\r\n", 1)[0].decode("latin-1", "replace").rsplit(" ", 1)[0][:80]
        with self.lock:
            self.counts["refused_too_long"] += 1
            self.last_refused = {"ts": round(_now()), "request": line, "est_tokens": est,
                                 "cap": self.max_prompt_tokens}
        self.log(f"refused {line}: about {est} tokens, cap {self.max_prompt_tokens}")

    def stop(self):
        self.stopping.set()
        if self.sock is not None:
            _close(self.sock)


def cluster_relay_config(cfg):
    """-> (settings, None) when the cluster relay should run, (None, None) when off, (None, error) when on but
    misconfigured. Off unless cluster_relay = true; needs the LAN bind and cluster_relay_allow (exact peer IPs)."""
    if cfg.get("cluster_relay") is not True:
        return None, None
    bind = str(cfg.get("bind") or DEFAULT_BIND)
    if is_loopback(bind) or bind in ("0.0.0.0", "::", ""):
        return None, f"cluster_relay needs bind set to this Mac's LAN address, not {bind!r}"
    try:
        port = int(cfg.get("cluster_relay_port") or CLUSTER_RELAY_DEFAULT_PORT)
    except (TypeError, ValueError):
        return None, "cluster_relay_port is not valid"
    allow = cfg.get("cluster_relay_allow")
    if isinstance(allow, str):
        allow = [allow]
    allow = [str(a).strip() for a in (allow or []) if str(a).strip()]
    if not allow:
        return None, "cluster_relay_allow is empty: list the IPs that may reach the cluster API"
    return {"listen": (bind, port), "target": None, "allow": frozenset(allow), "max_conns": RELAY_MAX_CONNS}, None


class ClusterRelay(DarkbloomRelay):
    """Same relay, but the target is the live cluster API record (from cluster_lease.api_target), read per
    connection: with nothing serving the connection is closed (counted target_down). It holds no key."""

    @property
    def target(self):
        try:
            return _cluster().api_target()
        except Exception:  # noqa: BLE001
            return None


def cluster_endpoint_payload(relay=None, now=None):
    """GET /v1/cluster-endpoint: cluster_lease.endpoint() plus `base`, the URL the container reaches the pair on
    (the relay's listen address; null when the relay is off). Never a key."""
    d = dict(_cluster().endpoint(now=now))
    d["base"] = f"http://{relay.listen[0]}:{relay.listen[1]}" if relay is not None else None
    d["generated_at"] = _now()
    return d


class ClusterTick:
    """Lease tick: the queue daemon in the container cannot ssh to the Studios, so this Mac-side loop reads the
    queue's jobs from the queue API (like the mirror) and runs cluster_lease.hook here. Inert while the lease mode
    is off; log-only in shadow (the hook does that). Never raises."""

    def __init__(self, base_url, token=None, interval_s=CLUSTER_TICK_DEFAULT_S, fetch=None, cl=None, clock=time.time):
        self.base = str(base_url).rstrip("/")
        self.token, self.interval_s, self.clock = token, interval_s, clock
        self.fetch = fetch or (lambda url, tok: _http_json(url, tok, limit=STATE_MAX_BYTES))
        self.cl = cl
        self.stop = threading.Event()

    def once(self):
        cl = self.cl or _cluster()
        if cl.bp.control_mode() == "off":
            return None
        jobs = (self.fetch(f"{self.base}/api/state", self.token) or {}).get("jobs") or []
        return cl.hook(jobs, self.clock())

    def run(self):
        while not self.stop.is_set():
            try:
                self.once()
            except Exception as e:  # noqa: BLE001
                print(f"[queue-agent] cluster tick failed: {type(e).__name__}", file=sys.stderr, flush=True)
            self.stop.wait(self.interval_s)


_HTTP_METHODS = (b"GET ", b"POST ", b"PUT ", b"PATCH ", b"DELETE ", b"HEAD ", b"OPTIONS ")


def _read_request_head(sock):
    """Read up to the end of an HTTP request head. -> (bytes read, head incl. the blank line or None, Content-Length
    or None). head is None when the bytes are not an HTTP request, the head is over RELAY_HEAD_MAX, or the peer
    stops first; the bytes read are still returned so the caller can relay them. Content-Length is None when the
    head has none (or has chunked transfer encoding)."""
    buf = b""
    sock.settimeout(RELAY_HEAD_TIMEOUT_S)
    try:
        while b"\r\n\r\n" not in buf and len(buf) <= RELAY_HEAD_MAX:
            if len(buf) >= 8 and not buf.startswith(_HTTP_METHODS):
                return buf, None, None
            b = sock.recv(RELAY_BUF)
            if not b:
                return buf, None, None
            buf += b
    except OSError:
        return buf, None, None
    finally:
        try:
            sock.settimeout(None)
        except OSError:
            pass
    end = buf.find(b"\r\n\r\n")
    if end < 0 or end > RELAY_HEAD_MAX or not buf.startswith(_HTTP_METHODS):
        return buf, None, None
    head = buf[:end + 4]
    clen = None
    for ln in head.split(b"\r\n")[1:]:
        k, _, v = ln.partition(b":")
        k = k.strip().lower()
        if k == b"transfer-encoding" and v.strip().lower() != b"identity":
            return buf, head, None
        if k == b"content-length":
            try:
                clen = int(v.strip())
            except ValueError:
                return buf, head, None
    return buf, head, (clen if clen is not None and clen >= 0 else None)


def _with_connection_close(head):
    """The same request head with any Connection / Keep-Alive header replaced by Connection: close."""
    lines = head[:-4].split(b"\r\n")
    keep = [lines[0]] + [ln for ln in lines[1:]
                         if ln.partition(b":")[0].strip().lower() not in (b"connection", b"keep-alive")]
    return b"\r\n".join(keep + [b"Connection: close"]) + b"\r\n\r\n"


def _copy_n(src, dst, n):
    """Copy exactly n bytes src -> dst (dst None: read and drop). Stops early if src ends."""
    while n > 0:
        b = src.recv(min(RELAY_BUF, n))
        if not b:
            return
        if dst is not None:
            dst.sendall(b)
        n -= len(b)


def _pump(src, dst):
    """Copy src -> dst until src ends, then end dst's write side so the far end sees EOF too."""
    try:
        while True:
            b = src.recv(RELAY_BUF)
            if not b:
                break
            dst.sendall(b)
    except OSError:
        pass
    try:
        dst.shutdown(socket.SHUT_WR)
    except OSError:
        pass


def _close(s):
    try:
        s.close()
    except OSError:
        pass


class Mirror:
    """Pull loop. Routes it calls on the container API are defined in queue-agent.md (section Mirror routes)."""

    def __init__(self, base_url, token=None, interval_s=MIRROR_DEFAULT_INTERVAL_S, fetch=_http_json,
                 edir=None, esc_dir=None):
        self.base = str(base_url).rstrip("/")
        self.token, self.interval_s, self.fetch = token, interval_s, fetch
        self.edir = Path(edir) if edir else events_dir()
        self.esc_dir = Path(esc_dir) if esc_dir else self.edir / "escalations"
        self.stop = threading.Event()
        self.status = {"last_ok": None, "last_error": None, "events_written": 0}

    def once(self):
        """One pull. Raises on a transport error; the loop catches it."""
        after = last_local_seq(self.edir)
        ev = self.fetch(f"{self.base}/api/mirror/events?after={after}&limit={MIRROR_EVENT_BATCH}", self.token)
        n = apply_events(self.edir, ev.get("events") or [])
        while n and len(ev.get("events") or []) >= MIRROR_EVENT_BATCH:      # more waiting: keep paging
            ev = self.fetch(f"{self.base}/api/mirror/events?after={last_local_seq(self.edir)}"
                            f"&limit={MIRROR_EVENT_BATCH}", self.token)
            n += apply_events(self.edir, ev.get("events") or [])
        apply_failed_snapshot(self.edir, ev.get("failed"))
        esc = self.fetch(f"{self.base}/api/mirror/escalations", self.token)
        apply_escalations(self.esc_dir, esc.get("files") or {})
        self.status.update(last_ok=_now(), last_error=None, events_written=self.status["events_written"] + n)
        return n

    def run(self):
        while not self.stop.is_set():
            try:
                self.once()
            except Exception as e:  # noqa: BLE001
                self.status["last_error"] = f"{type(e).__name__}"
                print(f"[queue-agent] mirror pull failed: {e!r}", file=sys.stderr)
            self.stop.wait(self.interval_s)


# ------------------------------------------------------------------ HTTP
class Ctx:
    """What the handler needs. Tests build their own."""

    def __init__(self, token=None, notify_limiter=None, notify=None, mirror=None, hold=None, mac=None, lane=None,
                 dbstatus=None, ledger=None, bgtick=None, dbconfigs=None, relay=None, dbendpoint=None,
                 cluster_relay=None, clusterep=None):
        self.token = token
        self.relay = relay
        self.cluster_relay = cluster_relay
        self.clusterep = clusterep or (lambda: cluster_endpoint_payload(self.cluster_relay))
        self.limiter = notify_limiter or RateLimiter()
        self.notify = notify
        self.mirror = mirror
        self.hold = hold or hold_payload
        self.mac = mac or mac_payload
        self.lane = lane or lane_plan_payload
        self.dbstatus = dbstatus or darkbloom_status_payload
        self.dbconfigs = dbconfigs or darkbloom_model_configs_payload
        self.dbendpoint = dbendpoint or (lambda: darkbloom_endpoint_payload(self.relay))
        self.ledger = ledger or bloomgauge_ledger_payload
        self.bgtick = bgtick or BloomTick(notify=notify)


def _cluster():
    """The Studio-pair module, loaded from this file's directory on first use (it needs bloom_pair.py beside it)."""
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    import cluster_lease
    return cluster_lease


def make_handler(ctx):
    class H(BaseHTTPRequestHandler):
        server_version = "queue-agent"
        sys_version = ""

        def log_message(self, fmt, *args):        # no request lines: paths carry no secrets, but keep logs small
            pass

        def _send(self, code, obj, headers=None):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            for k, v in (headers or {}).items():
                self.send_header(k, str(v))
            self.end_headers()
            self.wfile.write(body)

        def _err(self, code, msg, headers=None):
            self._send(code, {"error": msg, "status": code, "generated_at": _now()}, headers)

        def _authed(self):
            if auth_ok(self.headers.get("Authorization"), ctx.token):
                return True
            self._err(401, "unauthorized", {"WWW-Authenticate": "Bearer"})
            return False

        def do_GET(self):
            u = urlsplit(self.path)
            try:
                if u.path == "/health":
                    return self._send(200, {"ok": True, "service": "queue-agent", "generated_at": _now(),
                                            "mirror": (ctx.mirror.status if ctx.mirror else None),
                                            "darkbloom_relay": (ctx.relay.status if ctx.relay else None),
                                            "cluster_relay": (ctx.cluster_relay.status if ctx.cluster_relay else None)})
                if not self._authed():
                    return
                if u.path == "/v1/hold":
                    q = parse_qs(u.query)
                    return self._send(200, ctx.hold(model=(q.get("model") or [None])[0]))
                if u.path == "/v1/mac":
                    return self._send(200, ctx.mac())
                if u.path == "/v1/lane-plan":
                    return self._send(200, ctx.lane())
                if u.path == "/v1/darkbloom-status":
                    return self._send(200, ctx.dbstatus())
                if u.path == "/v1/darkbloom-endpoint":
                    # the key leaves this Mac only to the peers that may use the relay anyway
                    if ctx.relay is not None and self.client_address[0] not in ctx.relay.allow:
                        return self._err(403, "peer not allowed")
                    return self._send(200, ctx.dbendpoint())
                if u.path == "/v1/darkbloom-model-configs":
                    return self._send(200, ctx.dbconfigs())
                if u.path == "/v1/bloomgauge-ledger":
                    return self._send(200, ctx.ledger())
                if u.path == "/v1/bloomgauge-tick":
                    return self._send(200, ctx.bgtick.status())
                if u.path == "/v1/cluster":
                    return self._send(200, _cluster().status())
                if u.path == "/v1/cluster-endpoint":
                    if ctx.cluster_relay is not None and self.client_address[0] not in ctx.cluster_relay.allow:
                        return self._err(403, "peer not allowed")
                    return self._send(200, ctx.clusterep())
                return self._err(404, "not found")
            except Exception as e:  # noqa: BLE001
                print(f"[queue-agent] GET {u.path} failed: {e!r}", file=sys.stderr)
                return self._err(503, "source unavailable")

        def do_POST(self):
            u = urlsplit(self.path)
            try:
                if not self._authed():
                    return
                if u.path not in ("/v1/notify", "/v1/bloomgauge-tick", "/v1/cluster"):
                    return self._err(404, "not found")
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    return self._err(400, "bad Content-Length")
                if n <= 0 or n > MAX_BODY:
                    return self._err(413 if n > MAX_BODY else 400, "body size")
                try:
                    body = json.loads(self.rfile.read(n))
                except ValueError:
                    return self._err(400, "body is not JSON")
                if u.path == "/v1/cluster":
                    if not isinstance(body, dict) or body.get("action") not in ("pair", "unpair") \
                            or not isinstance(body.get("model", ""), (str, type(None))):
                        return self._err(400, "action must be pair or unpair")
                    ans = _cluster().apply_request(body["action"], body.get("model") or None)
                    return self._send(200 if ans.get("ok") else 409, ans)
                if u.path == "/v1/bloomgauge-tick":
                    ans, bad = ctx.bgtick.handle(body)
                    return self._err(400, bad) if bad else self._send(200, ans)
                clean, bad = validate_notify(body)
                if bad:
                    return self._err(400, bad)
                ok, retry = ctx.limiter.take()
                if not ok:
                    return self._err(429, "rate limit", {"Retry-After": retry})
                channel = do_notify(clean, ctx.notify)
                return self._send(200, {"ok": True, "channel": channel, "generated_at": _now()})
            except Exception as e:  # noqa: BLE001
                print(f"[queue-agent] POST {u.path} failed: {e!r}", file=sys.stderr)
                return self._err(503, "notify failed" if u.path == "/v1/notify" else "control step failed")

    return H


def build_server(cfg, token, **ctx_kw):
    bind = str(cfg.get("bind") or DEFAULT_BIND)
    port = int(cfg["port"]) if cfg.get("port") is not None else DEFAULT_PORT
    limit = int(cfg.get("notify_per_hour") or NOTIFY_PER_HOUR)
    ctx = Ctx(token=token, notify_limiter=RateLimiter(limit), **ctx_kw)
    srv = ThreadingHTTPServer((bind, port), make_handler(ctx))
    srv.daemon_threads = True
    return srv, ctx


def main():
    # This service IS the Mac side. With QUEUE_AGENT_URL inherited, the queue code it loads would ask the agent (itself)
    # for the vendor files instead of reading them, and /v1/darkbloom-status would wait on its own lock.
    os.environ.pop("QUEUE_AGENT_URL", None)
    cfg = load_config()
    token = read_token()
    bad = check_startup(cfg, token)
    if bad:
        print(f"[queue-agent] {bad}", file=sys.stderr)
        return 2
    mirror = None
    if cfg.get("mirror_url"):
        mt = read_token(cfg.get("mirror_token_file") or Path.home() / ".config" / "ollama-queue" / "queue-api-token")
        mirror = Mirror(cfg["mirror_url"], mt, float(cfg.get("mirror_interval_s") or MIRROR_DEFAULT_INTERVAL_S))
        threading.Thread(target=mirror.run, name="mirror", daemon=True).start()
    relay = None
    rset, rbad = relay_config(cfg)
    if rbad:
        print(f"[queue-agent] darkbloom relay off: {rbad}", file=sys.stderr, flush=True)
    elif rset:
        relay = DarkbloomRelay(rset)
        threading.Thread(target=relay.run, name="darkbloom-relay", daemon=True).start()
    if cfg.get("mirror_url") and float(cfg.get("cluster_tick_s", CLUSTER_TICK_DEFAULT_S)) > 0:
        tick = ClusterTick(cfg["mirror_url"], mt, float(cfg.get("cluster_tick_s", CLUSTER_TICK_DEFAULT_S)))
        threading.Thread(target=tick.run, name="cluster-tick", daemon=True).start()
    crelay = None
    cset, cbad = cluster_relay_config(cfg)
    if cbad:
        print(f"[queue-agent] cluster relay off: {cbad}", file=sys.stderr, flush=True)
    elif cset:
        crelay = ClusterRelay(cset)
        threading.Thread(target=crelay.run, name="cluster-relay", daemon=True).start()
    srv, _ = build_server(cfg, token, mirror=mirror, relay=relay, cluster_relay=crelay)
    print(f"[queue-agent] listening on {srv.server_address[0]}:{srv.server_address[1]}"
          f" (mirror {'on' if mirror else 'off'}, darkbloom relay {'on' if relay else 'off'},"
          f" cluster relay {'on' if crelay else 'off'})",
          file=sys.stderr, flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
