"""The pieces of ollama-queue.py as of f0170ab (the queue before the Mac router) that test_queue_mac_router.py compares
the flag-off behaviour against: the extra-lane probe, base and route code, and the Ingen lane tick. Copied verbatim
(top-level imports plus the functions and tables they need); no other code, no data."""

import os as _qc_os, sys as _qc_sys


import queue_config


import argparse


import copy


import errno


import fcntl


import importlib.util


import inspect


import json


from collections import Counter


import os


import re


import shutil


import signal


import subprocess


import sys


import threading


import time


import urllib.request


import uuid


from datetime import datetime, timezone


from pathlib import Path


DARKBLOOM_DEFAULT_MODEL = os.environ.get("DARKBLOOM_DEFAULT_MODEL",
                                         "qwen3.6-35b-a3b-vl-mtp-mxfp8")


DARKBLOOM_LOCAL_JSON = Path.home() / ".darkbloom" / "local.json"


_STATE_LOCK_DEPTH = 0


def _darkbloom_record():
    try:
        rec = json.loads(DARKBLOOM_LOCAL_JSON.read_text())
        rec = rec if isinstance(rec, dict) else {}
    except (OSError, ValueError):
        rec = {}
    # Unchanged unless DARKBLOOM_BASE_URL / DARKBLOOM_API_KEY is set or QUEUE_AGENT_URL names a Mac status service
    # (container). No network under the state lock: there the cached agent answer stands.
    return queue_config.darkbloom_apply_env(rec, refresh=_STATE_LOCK_DEPTH <= 0)


def _darkbloom_default_base():
    """Read live (not at import): a base cleared on the Settings page must not come back from the container env."""
    return queue_config.darkbloom_default_base()


def _darkbloom_base_from_record(rec):
    """PURE. base_url when present, else DARKBLOOM_DEFAULT_BASE when the record
    carries an api_key, else None."""
    rec = rec if isinstance(rec, dict) else {}
    base = str(rec.get("base_url") or "").strip().rstrip("/")
    if not base and rec.get("api_key"):
        base = _darkbloom_default_base()
    if base.endswith("/v1"):
        base = base[:-3]
    return base if base.startswith("http") else None


def _sticky_s_from_env(v, default=60.0):
    """PURE. A mis-set kill switch must never take the daemon down at import (adversarial review
    2026-10-13: DARKBLOOM_STICKY_S=off / '' raised ValueError on module load). off/false/no/disable
    -> 0 (off); unset/blank/garbage/negative -> the default (60s)."""
    s = str(v if v is not None else "").strip().lower()
    if s in ("off", "false", "no", "disable", "disabled"):
        return 0.0
    try:
        f = float(s)
    except ValueError:
        return default
    return f if f >= 0 and f == f else default


DARKBLOOM_STICKY_S = _sticky_s_from_env(os.environ.get("DARKBLOOM_STICKY_S"))


_DARKBLOOM_URL_GOOD = [None, 0.0]      # [url, monotonic time of the last good read]


def _darkbloom_record_transient():
    """True when local.json EXISTS but is empty / not parseable (a restart rewrite in flight)."""
    try:
        txt = DARKBLOOM_LOCAL_JSON.read_text()
    except OSError:
        return False
    if not txt.strip():
        return True
    try:
        return not isinstance(json.loads(txt), dict)
    except ValueError:
        return True


def _darkbloom_url():
    """Darkbloom's local endpoint root (no /v1), or None when not running in
    local/unified mode (no local.json record with a base_url or api_key)."""
    cur = _darkbloom_base_from_record(_darkbloom_record())
    if cur:
        _DARKBLOOM_URL_GOOD[0], _DARKBLOOM_URL_GOOD[1] = cur, time.monotonic()
        return cur
    if (DARKBLOOM_STICKY_S > 0 and _DARKBLOOM_URL_GOOD[0]
            and time.monotonic() - _DARKBLOOM_URL_GOOD[1] < DARKBLOOM_STICKY_S
            and _darkbloom_record_transient()):
        return _DARKBLOOM_URL_GOOD[0]
    return None


DARKBLOOM_LOADED_JSON = Path.home() / ".darkbloom" / "loaded-models.json"


_AGENT_LANE_FACTS = {"at": 0.0, "facts": None, "tried": None, "snapshot": None}


AGENT_FACTS_TTL_S = 10.0


def _agent_lane_facts(refresh=True):
    """The Mac status service's /v1/lane-plan `facts` (provider.toml / loaded-models.json contents), cached
    AGENT_FACTS_TTL_S. Only fetched outside the state lock (no network I/O under it): under the lock the last answer
    stands. None when the agent is unset or has never answered."""
    now = time.monotonic()
    c = _AGENT_LANE_FACTS
    # "tried" also counts failed asks: while the Mac does not answer, each lookup must not wait out another 3 s
    # timeout (a poll makes several), so a failure is retried only after the same TTL as a success.
    if (refresh and _STATE_LOCK_DEPTH <= 0 and (c["facts"] is None or now - c["at"] >= AGENT_FACTS_TTL_S)
            and (c.get("tried") is None or not 0 <= now - c["tried"] < AGENT_FACTS_TTL_S)):
        c["tried"] = now
        doc = queue_config.agent_get("/v1/lane-plan", timeout=3)
        f = doc.get("facts") if isinstance(doc, dict) else None
        if isinstance(f, dict):
            c["facts"], c["at"] = f, now
            c["snapshot"] = doc.get("snapshot") if isinstance(doc.get("snapshot"), dict) else None
        elif c["facts"] is not None and now - c["at"] >= DARKBLOOM_STICKY_S:
            c["facts"] = c["snapshot"] = None   # an agent that stays silent past the sticky window = "no files"
    return c["facts"]


DARKBLOOM_STATUS_TTL = float(os.environ.get("DARKBLOOM_STATUS_TTL", "10"))


_DARKBLOOM_STATUS_CACHE = {}     # "v" -> (expires_at, parsed-or-None)


def parse_darkbloom_status(text):
    """PURE. `darkbloom status` text -> dict (keys present only when found):
    version, daemon_running, unfinished, usable_gb, served, warm (list),
    concurrency ({model_lower: cap}), default_cap."""
    out = {}
    if not text:
        return out
    m = re.search(r"^darkbloom\s+(\d+\.\d+\.\d+)", text, re.M)
    if m:
        out["version"] = m.group(1)
    m = re.search(r"^Daemon:\s*(\w+)", text, re.M)
    if m:
        out["daemon_running"] = m.group(1).lower() == "running"
    m = re.search(r"(\d+)\s+unfinished request", text)
    if m:
        out["unfinished"] = int(m.group(1))
    m = re.search(r"Live load memory:\s*([\d.]+)\s*GB usable", text)
    if m:
        out["usable_gb"] = float(m.group(1))
    m = re.search(r"Requests served:\s*(\d+)", text)
    if m:
        out["served"] = int(m.group(1))
    m = re.search(r"^Warm models:\s*(.+)$", text, re.M)
    if m:
        out["warm"] = [w.strip() for w in m.group(1).split(",") if w.strip()]
    m = re.search(r"^Serving concurrency:(.*)$", text, re.M)
    if m:
        line = m.group(1)
        d = re.search(r"operator cap\s+(\d+)", line)
        if d:
            out["default_cap"] = int(d.group(1))
        out["concurrency"] = {k.lower(): int(v) for k, v in
                              re.findall(r"([A-Za-z0-9._\-]+)=(\d+)", line)}
    return out


_DARKBLOOM_BIN_CANDIDATES = (
    Path.home() / ".darkbloom" / "bin" / "darkbloom",
    Path.home() / ".darkbloom" / "Darkbloom.app" / "Contents" / "MacOS" / "darkbloom",
    Path("/Applications/Darkbloom.app/Contents/MacOS/darkbloom"),
)


def _darkbloom_bin(which=None):
    """The darkbloom CLI. NOT just PATH: the installer puts it in ~/.darkbloom/bin,
    which launchd jobs (the daemon, detached slice advances) do not have -- live
    2026-10-01 the derived ctx ceiling silently fell back to 65536 in exactly
    those processes while an interactive shell saw 131072 (Rivian s1)."""
    import shutil
    hit = (which or shutil.which)("darkbloom")
    if hit:
        return hit
    for p in _DARKBLOOM_BIN_CANDIDATES:
        if os.access(str(p), os.X_OK):
            return str(p)
    return None


def _darkbloom_status_cli(timeout=8):
    if queue_config.agent_url():
        # container: the Mac status service runs the CLI (GET /v1/darkbloom-status). Unreachable = "" = CLI failed.
        t = queue_config.agent_get("/v1/darkbloom-status", timeout=min(timeout, 5), text=True)
        try:
            return str((json.loads(t) or {}).get("text") or "") if t else ""
        except ValueError:
            return ""
    b = _darkbloom_bin()
    if not b:
        return ""
    r = subprocess.run([b, "status"], capture_output=True, text=True,
                       timeout=timeout)
    return r.stdout or ""


def darkbloom_status(now=None, run=None, cache=None):
    """Parsed `darkbloom status`, cached DARKBLOOM_STATUS_TTL (10s). {} when the
    CLI is missing/slow/garbled -- callers degrade, never raise. Skipped (cache
    only) while the state flock is held: no subprocess under the lock."""
    cache = _DARKBLOOM_STATUS_CACHE if cache is None else cache
    now = time.time() if now is None else now
    hit = cache.get("v")
    if hit is not None and now < hit[0]:
        return hit[1]
    if _STATE_LOCK_DEPTH > 0:
        return hit[1] if hit is not None else {}
    try:
        parsed = parse_darkbloom_status((run or _darkbloom_status_cli)())
    except Exception:
        parsed = {}
    if parsed.get("usable_gb") is not None and run is None:
        parsed["usable_gb_peak"] = _darkbloom_usable_peak(parsed, now)
    cache["v"] = (now + DARKBLOOM_STATUS_TTL, parsed)
    return parsed


DARKBLOOM_PEAK_PATH = Path.home() / ".ollama-dispatch" / "darkbloom-usable-peak.json"


DARKBLOOM_PEAK_MAX_AGE_S = 7 * 86400


def darkbloom_usable_peak_update(rec, warm_key, gb, now, max_age=DARKBLOOM_PEAK_MAX_AGE_S):
    """PURE. New peak record given the old one and an observation."""
    rec = rec if isinstance(rec, dict) else {}
    if (rec.get("warm") != warm_key or now - float(rec.get("at") or 0) > max_age
            or gb >= float(rec.get("gb") or 0)):
        return {"warm": warm_key, "gb": gb, "at": now}
    return rec


def _darkbloom_usable_peak(st, now, path=None):
    path = path or DARKBLOOM_PEAK_PATH
    warm = ",".join(sorted(w.lower() for w in st.get("warm") or []))
    try:
        old = json.loads(path.read_text())
    except (OSError, ValueError):
        old = {}
    new = darkbloom_usable_peak_update(old, warm, float(st["usable_gb"]), now)
    if new != old:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(new))
            os.replace(tmp, path)
        except OSError:
            pass
    return float(new["gb"])


def darkbloom_served_ids(timeout=5):
    """Ids /v1/models lists right now, or None when unreachable (never raises)."""
    url = _darkbloom_url()
    if url is None:
        return None
    try:
        req = urllib.request.Request(
            f"{url}/v1/models",
            headers={"Authorization": "Bearer " + str(_darkbloom_record().get("api_key") or "")})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return [m.get("id") for m in json.loads(resp.read()).get("data", [])]
    except Exception:
        return None


DB_SERVED_FRESH_S = 90.0


_DB_SERVED = {"at": None, "ids": None}


import threading as _threading_unsat


_QL_MOD = [None]


_XL = {"obs": {}, "health": {}, "procs": {}, "probe_at": {}, "probing": set(), "served": {}, "paid_at": {},
       "ours": {}, "host": {}, "names": (None, 0.0, []), "local_reach": {}}


_XL_LOCK = threading.Lock()


def _ql():
    if _QL_MOD[0] is None:
        _dir = str(Path(__file__).resolve().parent)
        if _dir not in sys.path:
            sys.path.insert(0, _dir)
        import queue_lanes as _m
        _QL_MOD[0] = _m
    return _QL_MOD[0]


def _xl_enabled():
    try:
        return _ql().enabled_extra_lanes()
    except Exception:
        return []


def _xl_env(kind, name):
    return (os.environ.get("EXTRA_LANE_%s_%s" % (kind, re.sub(r"[^A-Za-z0-9]", "_", name).upper())) or "").strip()


def _xl_base(name, idx):
    return (_xl_env("URL", name) or _ql().base_url(_ql().forward_port(idx))).rstrip("/")


def _xl_model(name):
    o = _XL["obs"].get(name) or {}
    return prompt_db_model(list(o.get("loaded") or o.get("status", {}).get("warm") or []))


def _extra_lane_route(url):
    """{lane, peer, base, model, api_key} when `url` is an enabled extra lane's endpoint, else None. Cache-only."""
    u = str(url or "").rstrip("/")
    if not u:
        return None
    for i, n in enumerate(_xl_enabled()):
        base = _xl_base(n, i)
        if u == base:
            o = _XL["obs"].get(n) or {}
            return {"lane": _ql().lane_for_peer(n), "peer": n, "base": base, "model": _xl_model(n),
                    "api_key": _xl_env("KEY", n) or o.get("api_key")}
    for _rl, _rc in _resident_lanes().items():       # residency routing lanes (only with a URL configured)
        if _rc["url"] and u == _rc["url"]:
            return {"lane": _rl, "peer": _rl, "base": _rc["url"], "model": None, "resident": True,
                    "api_key": _rc["key"]}
    return None


def _routing_mod():
    _dir = str(Path(__file__).resolve().parent)
    if _dir not in sys.path:
        sys.path.insert(0, _dir)
    import darkbloom_routing
    return darkbloom_routing


def _resident_cfg():
    try:
        return _routing_mod().resident_config()
    except Exception:
        return None


def _resident_lanes():
    """{lane: {"url", "key"}} for the routing lanes that have a URL configured. {} otherwise. Never raises."""
    try:
        cfg = _resident_cfg()
        if not cfg or not cfg["enabled"]:
            return {}
        rm = _routing_mod()
        return {l: {"url": v["url"], "key": rm.lane_key(v["key_file"])} for l, v in cfg["lanes"].items() if v["url"]}
    except Exception:
        return {}


def _xl_forward(name, idx, cfg, host, rport):
    """Keep one ssh port-forward (127.0.0.1 only) per extra lane alive, pointed at the Mac's own Darkbloom port."""
    if _xl_env("URL", name):
        return                      # a forward/relay the operator runs: not ours to manage
    lport = _ql().forward_port(idx)
    cur = _XL["procs"].get(name)
    if cur and cur[0].poll() is None and cur[1] == (host, rport):
        return
    if cur and cur[0].poll() is None:
        try:
            cur[0].terminate()
        except Exception:
            pass
    argv = _ql().ssh_forward_cmd(cfg, host, lport, rport)
    p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    _XL["procs"][name] = (p, (host, rport))
    import atexit
    atexit.register(lambda pp=p: pp.poll() is None and pp.terminate())


def _xl_probe(name, idx, cfg, now, run=None):
    """One probe of a peer's Darkbloom over ssh (script on stdin). Stores the observation; never raises."""
    ql = _ql()
    run = run or (lambda argv, script: subprocess.run(argv, input=script, capture_output=True, text=True, timeout=25))
    obs = {"at": now, "ok": False}
    try:
        hosts = list(cfg.get("hosts") or [])
        last = _XL["host"].get(name)
        if last in hosts:
            hosts.remove(last)
            hosts.insert(0, last)
        for host in hosts:
            try:
                r = run(ql.ssh_probe_cmd(cfg, host), ql.PROBE_SCRIPT)
            except Exception:
                continue
            if r.returncode != 0 or not (r.stdout or "").strip():
                continue
            o = ql.parse_probe(r.stdout, parse_darkbloom_status)
            if not (o.get("port") or o.get("status") or o.get("loaded")):
                continue
            obs.update(o, ok=True, host=host)
            _XL["host"][name] = host
            if o.get("port"):
                _xl_forward(name, idx, cfg, host, o["port"])
            break
        if not obs["ok"]:
            obs["why"] = "ssh probe failed"
    except Exception as e:  # noqa: BLE001
        obs["why"] = type(e).__name__
    st = obs.get("status") or {}
    why, paid_at = ql.remote_paid_wait(obs if obs["ok"] else None, _XL["served"].get(name), bool(_XL["ours"].get(name)),
                                       now, _XL["paid_at"].get(name, 0))
    _XL["paid_at"][name] = paid_at
    if obs["ok"] and st.get("served") is not None:
        _XL["served"][name] = st["served"]
    with _XL_LOCK:
        _XL["obs"][name] = obs
        _XL["probing"].discard(name)


def local_lane_tick(now=None):
    """Pre-lock: the local Darkbloom's status + loaded models for the health check (the CLI may run here)."""
    try:
        now = time.time() if now is None else now
        _XL["obs"]["local"] = {"at": now, "ok": True, "status": darkbloom_status(now) or {},
                               "loaded": _darkbloom_loaded_ids()}
    except Exception:
        pass
    _local_reach_tick(now)


LOCAL_REACH_EVERY_S = 10.0


def _local_reach_tick(now, probe=None):
    """Pre-lock, fallback mode only: probe the local Darkbloom lane's own /v1/models (answers = reachable; no endpoint
    or no answer = failure) and keep the continuous-failure state _local_db_down reads. Never raises."""
    try:
        if _ql().extra_lanes_mode() != "fallback" or not _xl_enabled() or _STATE_LOCK_DEPTH > 0:
            return
        r = _XL["local_reach"]
        if r.get("at") is not None and 0 <= now - r["at"] < LOCAL_REACH_EVERY_S:
            return
        if probe is None and _darkbloom_url() is not None and _DB_SERVED.get("at") is not None \
                and 0 <= now - _DB_SERVED["at"] <= DB_SERVED_FRESH_S:
            ids = _DB_SERVED.get("ids")          # the view prime_darkbloom_view already fetched this tick
        else:
            ids = (probe or darkbloom_served_ids)()
        _XL["local_reach"] = {**_ql().reach_step(r, ids is not None, now), "at": now}
    except Exception:
        pass


def _darkbloom_loaded_ids():
    """Model ids Darkbloom has LOADED now (loaded-models.json; in the container via the Mac status service's facts),
    exact casing. [] when unknown. Never raises."""
    try:
        if queue_config.agent_url():
            lm = (_agent_lane_facts() or {}).get("loaded_models")
            ids = lm.get("models") if isinstance(lm, dict) else None
        else:
            ids = json.loads(DARKBLOOM_LOADED_JSON.read_text()).get("models")
    except (OSError, ValueError, AttributeError):
        ids = None
    return [str(x) for x in (ids or []) if x]


def prompt_db_model(loaded=None):
    """The Darkbloom model a prompt job uses: the default when it is loaded, else the first loaded one, else None
    (then the Darkbloom lane is skipped: a prompt job never makes Darkbloom load or switch a model)."""
    loaded = _darkbloom_loaded_ids() if loaded is None else loaded
    if not loaded:
        return None
    for m in loaded:
        if m.lower() == str(DARKBLOOM_DEFAULT_MODEL).lower():
            return m
    return loaded[0]

