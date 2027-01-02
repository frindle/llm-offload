#!/usr/bin/env python3
"""local_llm_influx -- one InfluxDB point per finished local-LLM job (stdlib only).

Measurement `local_llm_job` (bucket `metrics`, org `home`, ns timestamp at job finish):
  tags    machine  system name of the endpoint the job called: Ingen | Isla Nublar | Isla Sorna | Unraid | unknown
                   (host URL -> name via LOCAL_LLM_MACHINES="host=Name,..." over the queue config; never guessed from the lane)
          model    model name exactly as sent to / served by the endpoint (the Darkbloom/BloomGauge name on that lane)
          lane     enum: darkbloom | studio | unraid | peer | other   (derived from the host URL, never the URL itself)
          kind     enum: coding | research | other
  fields  prompt_tokens, completion_tokens (int), duration_ms (int), load_ms (int, only when known), ok (bool)

Measurement `local_llm_request` (same tags/privacy rules, one point per model REQUEST):
  fields  ttft_ms (int, only when measured: streams = first content/reasoning delta; non-streaming Ollama =
          load_duration + prompt_eval_duration), duration_ms, prompt_tokens, completion_tokens (int),
          cached_tokens (int, only when the server sent usage.prompt_tokens_details.cached_tokens), ok (bool)

Privacy: nothing but the four enum/name tags and the numeric/bool fields can reach the line. No prompt, output,
path, title, repo, user name or URL is ever read here; lane/kind are clamped to their enums and machine/model
are length-capped and stripped of control characters.

Safety: record_job() never raises and never takes longer than WRITE_BUDGET_S. The write runs in a worker thread
that is joined with a timeout; a stuck write is abandoned (the process is exiting anyway). Failures are counted
in a small state file next to the worker logs and reported through the caller's log function. With no token
on the host the write is skipped and that is logged once. Reuses bloom_influx.influx_write / Ctx.token()
(BLOOM_INFLUX_TOKEN, else Keychain `influxdb-home`); the token is never printed.
Kill switch: LOCAL_LLM_INFLUX=0.
"""
import json
import math
import os
import re
import sys
import threading
import time
from pathlib import Path

MEASUREMENT = "local_llm_job"
REQ_MEASUREMENT = "local_llm_request"
LANES = ("darkbloom", "studio", "unraid", "peer", "other")
KINDS = ("coding", "research", "other")
WRITE_BUDGET_S = 3.0          # hard cap on how long record_job can hold the process
REQ_BUDGET_S = 0.5            # per-request cap: a slow Influx must not add seconds to every model call
HTTP_TIMEOUT_S = 2.5
# System names (the only machine tag values besides "unknown"). Peer config names -> system names.
PEER_NAMES = {"nublar": "Isla Nublar", "sorna": "Isla Sorna"}
INGEN, UNRAID, UNKNOWN = "Ingen", "Unraid", "unknown"
_CTRL = re.compile(r"[\x00-\x1f\x7f]")


def _clean(s, cap=80):
    return _CTRL.sub("", str(s if s is not None else "")).strip()[:cap]


def esc_tag(s):
    return (str(s).replace("\\", "/").replace(",", "\\,").replace("=", "\\=").replace(" ", "\\ "))


def _int(v):
    try:
        if isinstance(v, bool) or v is None:
            return None
        f = float(v)
        if math.isnan(f) or math.isinf(f) or f < 0:
            return None
        return int(f)
    except (TypeError, ValueError):
        return None


def lane_for_host(host, darkbloom_hosts=(), studio_url="", unraid_url="", peer_hosts=()):
    """Enum lane from a host URL. The URL itself is never emitted."""
    def norm(u):
        u = str(u or "").strip().rstrip("/")
        return u[:-3] if u.endswith("/v1") else u
    h = norm(host)
    if h and h in {norm(x) for x in peer_hosts}:
        return "peer"
    if h and h in {norm(x) for x in darkbloom_hosts}:
        return "darkbloom"
    if h and norm(studio_url) and h == norm(studio_url):
        return "studio"
    if h and norm(unraid_url) and h == norm(unraid_url):
        return "unraid"
    return "other"


def norm_host(u):
    u = str(u or "").strip().rstrip("/")
    u = u[:-3] if u.endswith("/v1") else u
    return u.rstrip("/").lower()


def parse_machines_env(raw):
    """LOCAL_LLM_MACHINES="http://h:1=Name,h2:2=Other" -> {norm host: name}. Bad entries are skipped."""
    out = {}
    for part in re.split(r"[,\n]", raw or ""):
        h, sep, n = part.rpartition("=")
        h, n = h.strip(), _clean(n, 60)
        if sep and h and n:
            out[norm_host(h)] = n
    return out


def default_host_map(env=None):
    """({norm host: system name}, set of peer hosts) from the existing config. Never raises; empty on failure.
    Ingen = the Darkbloom endpoint(s) the queue config names (relay / local API); Unraid = ollama.unraid_url;
    peers = the Studio relays the queue forwards per EXTRA_DARKBLOOM_LANES order (queue_lanes.forward_port / EXTRA_LANE_URL_<NAME>)."""
    env = os.environ if env is None else env
    m, peers = {}, set()
    try:
        import queue_config as qc
        if not qc.in_container():
            m["http://127.0.0.1:8000"] = INGEN        # loopback means this machine only outside the container
            m["http://localhost:8000"] = INGEN
            su = qc.studio_url()               # default is this Mac's own Ollama (loopback :11434)
            if su and re.match(r"https?://(127\.\d+\.\d+\.\d+|localhost|\[::1\])(:\d+)?/?$", su.strip(), re.I):
                m[norm_host(su)] = INGEN
        for h in (qc.darkbloom_default_base(), qc.darkbloom_endpoint()[0]):
            if h:
                m[norm_host(h)] = INGEN
        u = qc.get_str("ollama.unraid_url", "", env="OLLAMA_UNRAID_URL")
        if u:
            m[norm_host(u)] = UNRAID
    except Exception:
        pass
    try:
        import queue_lanes as ql
        for i, n in enumerate(ql.enabled_extra_lanes(env)):
            key = "EXTRA_LANE_URL_" + re.sub(r"[^A-Za-z0-9]", "_", n).upper()
            url = (env.get(key) or "").strip() or ql.base_url(ql.forward_port(i, env))
            if n in PEER_NAMES:
                m[norm_host(url)] = PEER_NAMES[n]
                peers.add(norm_host(url))
    except Exception:
        pass
    return m, peers


def resolve_machine(host, env=None, defaults=None):
    """System name for the endpoint the job actually called, or "unknown". Env LOCAL_LLM_MACHINES overrides the
    defaults. Never guesses from the lane."""
    env = os.environ if env is None else env
    h = norm_host(host)
    if not h:
        return UNKNOWN
    user = parse_machines_env(env.get("LOCAL_LLM_MACHINES"))
    if h in user:
        return user[h]
    d = defaults if defaults is not None else default_host_map(env)[0]
    return d.get(h) or UNKNOWN


def build_line(machine, model, lane, kind, prompt_tokens, completion_tokens, duration_ms=None, load_ms=None,
               ok=False, ts_ns=None):
    """Line protocol for one job, or None when there is nothing numeric to record. Pure; never raises on bad input."""
    pt, ct = _int(prompt_tokens), _int(completion_tokens)
    if not pt and not ct:
        return None
    lane = lane if lane in LANES else "other"
    kind = kind if kind in KINDS else "other"
    tags = {"machine": _clean(machine, 60) or "unknown", "model": _clean(model, 80) or "unknown",
            "lane": lane, "kind": kind}
    fields = [f"prompt_tokens={pt or 0}i", f"completion_tokens={ct or 0}i"]
    d, l = _int(duration_ms), _int(load_ms)
    if d is not None:
        fields.append(f"duration_ms={d}i")
    if l is not None:
        fields.append(f"load_ms={l}i")
    fields.append(f"ok={'t' if ok else 'f'}")
    ts = int(ts_ns) if ts_ns is not None else time.time_ns()
    tagstr = ",".join(f"{k}={esc_tag(v)}" for k, v in sorted(tags.items()))
    return f"{MEASUREMENT},{tagstr} {','.join(fields)} {ts}"


def build_request_line(machine, model, lane, kind, ttft_ms=None, duration_ms=None, prompt_tokens=None,
                       completion_tokens=None, cached_tokens=None, ok=False, ts_ns=None):
    """Line protocol for one model request. Pure; never raises on bad input. Unknown numbers are omitted, not 0."""
    tags = {"machine": _clean(machine, 60) or "unknown", "model": _clean(model, 80) or "unknown",
            "lane": lane if lane in LANES else "other", "kind": kind if kind in KINDS else "other"}
    fields = []
    for k, v in (("ttft_ms", ttft_ms), ("duration_ms", duration_ms), ("prompt_tokens", prompt_tokens),
                 ("completion_tokens", completion_tokens), ("cached_tokens", cached_tokens)):
        v = _int(v)
        if v is not None:
            fields.append(f"{k}={v}i")
    fields.append(f"ok={'t' if ok else 'f'}")
    ts = int(ts_ns) if ts_ns is not None else time.time_ns()
    tagstr = ",".join(f"{k}={esc_tag(v)}" for k, v in sorted(tags.items()))
    return f"{REQ_MEASUREMENT},{tagstr} {','.join(fields)} {ts}"


def line_from_metrics(metrics, kind, host, machine=None, lane=None, ts_ns=None, env=None, defaults=None):
    """Build the line from the worker's dispatch-metrics dict. Only numeric/enum keys are read."""
    m = metrics if isinstance(metrics, dict) else {}
    lane = lane or "other"
    wall = m.get("wall_time_s")
    wall = float(wall) if isinstance(wall, (int, float)) and not isinstance(wall, bool) else None
    ok = m.get("status") == "converged" and m.get("verify_passed") is not False
    return build_line(machine or resolve_machine(host, env, defaults), m.get("model"), lane, kind,
                      m.get("sum_prompt_tokens"), m.get("sum_completion_tokens"),
                      None if wall is None else wall * 1000.0, None, ok, ts_ns)


def _state_path(state_dir):
    return Path(state_dir) / "local-llm-influx.json"


def _bump(state_dir, key):
    """Best-effort persisted counter; returns the new count, or None."""
    if not state_dir:
        return None
    p = _state_path(state_dir)
    try:
        try:
            d = json.loads(p.read_text())
        except (OSError, ValueError):
            d = {}
        if not isinstance(d, dict):
            d = {}
        d[key] = int(d.get(key, 0)) + 1
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(d))
        return d[key]
    except Exception:
        return None


def _default_write(line):
    """-> (kind, detail). kind in ok|skip|fail. Imports bloom_influx lazily so a missing module only skips."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import bloom_influx as bi
    except ImportError:
        return "skip", "bloom_influx is not on this host"
    ctx = bi.Ctx()
    if not ctx.token():
        return "skip", "no InfluxDB token on this host"
    r = bi.influx_write(ctx, line + "\n", timeout=HTTP_TIMEOUT_S)
    if r.kind == "ok":
        return "ok", ""
    return "fail", f"{r.kind} {r.code or ''}".strip()


def record_job(metrics, kind, host, log=print, state_dir=None, write=None, machine=None, lane=None,
               darkbloom_hosts=(), studio_url="", unraid_url="", _logged_skip=[False], host_map=None):
    """Write one point for a finished job. Never raises; returns True when a point was accepted."""
    try:
        if os.environ.get("LOCAL_LLM_INFLUX", "1").strip() == "0":
            return False
        hm, peers = host_map if host_map is not None else default_host_map()
        lane = lane or lane_for_host(host, darkbloom_hosts, studio_url, unraid_url, peers)
        line = line_from_metrics(metrics, kind, host, machine, lane, defaults=hm)
        if not line:
            return False
        return _send(line, log, state_dir, write, _logged_skip)
    except BaseException:                     # noqa: BLE001
        return False


def cached_from_usage(u):
    """usage.prompt_tokens_details.cached_tokens, or None when the server did not send it."""
    try:
        return _int((u.get("prompt_tokens_details") or {}).get("cached_tokens"))
    except Exception:
        return None


_HM = [0.0, None]


def _cached_host_map():
    if _HM[1] is None or time.monotonic() - _HM[0] > 300:
        _HM[:] = [time.monotonic(), default_host_map()]
    return _HM[1]


def record_request(host, model, kind=None, lane=None, machine=None, log=print, state_dir=None, write=None,
                   darkbloom_hosts=(), studio_url="", unraid_url="", host_map=None, ttft_ms=None,
                   duration_ms=None, prompt_tokens=None, completion_tokens=None, cached_tokens=None, ok=False):
    """Write one local_llm_request point. Never raises, bounded by WRITE_BUDGET_S, LOCAL_LLM_INFLUX=0 disables."""
    try:
        if os.environ.get("LOCAL_LLM_INFLUX", "1").strip() == "0":
            return False
        hm, peers = host_map if host_map is not None else _cached_host_map()
        lane = lane or lane_for_host(host, darkbloom_hosts, studio_url, unraid_url, peers)
        line = build_request_line(machine or resolve_machine(host, None, hm), model, lane, kind, ttft_ms,
                                  duration_ms, prompt_tokens, completion_tokens, cached_tokens, ok)
        return _send(line, log, state_dir, write, budget=REQ_BUDGET_S)
    except BaseException:                     # noqa: BLE001
        return False


def _send(line, log, state_dir, write, _logged_skip=[False], budget=None):
    """Write one line in a worker thread with the time budget. Never raises; True when accepted."""
    try:
        box = {}

        def run():
            try:
                box["r"] = (write or _default_write)(line)
            except BaseException as e:        # noqa: BLE001 - a metrics write must never escape
                box["r"] = ("fail", type(e).__name__)
        t = threading.Thread(target=run, name="local-llm-influx", daemon=True)
        t.start()
        budget = WRITE_BUDGET_S if budget is None else budget
        t.join(budget)
        res = box.get("r")
        if res is None:
            n = _bump(state_dir, "fail")
            log(f"[worker] local-llm-influx: write timed out after {budget}s (abandoned; failures so far: {n})")
            return False
        k, detail = res
        if k == "ok":
            return True
        if k == "skip":
            if not _logged_skip[0]:
                _logged_skip[0] = True
                log(f"[worker] local-llm-influx: skipped ({detail}); not logged again this run")
            return False
        n = _bump(state_dir, "fail")
        log(f"[worker] local-llm-influx: write failed ({_clean(detail, 60)}); failures so far: {n}")
        return False
    except BaseException:                     # noqa: BLE001
        return False
