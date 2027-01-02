#!/usr/bin/env python3
"""Queue cluster lease: pair the two Studios for jobs that need both (a model whose catalog min_ram_gb is more
than one Mac holds), and hand them back afterwards. Used by ollama-queue.py (hook, hold, route); policy is pure.

Mode file ~/.ollama-dispatch/cluster-control.mode: off (default, nothing here has any effect) | shadow (decides and
logs, changes nothing, routes nothing) | on. Kill file cluster-control.off forces off. Env QUEUE_CLUSTER_CONTROL.
Thresholds live in ~/.config/model-pool/cluster.json under "lease" (bloom_pair.DEFAULTS).

  pair  when >= min_jobs pair-only jobs wait, or the oldest has waited >= oldest_wait_s (and cooldown_s passed
        since the last solo)  -> `bloom-mode big --apply --model M` in the background
  solo  when no pair-only job runs or waits for idle_gap_s, or max_window_s is over (with 300 s for a running
        job to finish)  -> `bloom-mode solo --apply`
  hold  a pair-only job has no lane while the pair is not big; normal jobs are never touched
  route a pair-only job goes to the leader's cluster API (saved by bloom-mode in cluster-api.json)
A queue away from the Mac (container) cannot ssh to the Studios: queue-agent.py runs hook() on the Mac from the queue's
job list (lease tick) and serves endpoint() to the container, which then holds and routes through that answer.
The lease file (cluster-lease.json: since, heartbeat, daemon_pid) is what bloom_pair_guard.py watches."""
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
import bloom_pair as bp  # noqa: E402

GRACE_S = 300
MLX = "mlx-dist"
WINDOWS = {MLX: "mlx_dist", "exo-window": "exo_window"}   # backend (its executable here) -> its cluster.json section
_CACHE = {"ids": set(), "at": 0.0}
_CHILD = {"p": None}
_LAST = {"key": None}


def _last_seg(m):
    return str(m or "").split("/")[-1].lower()


def refresh_ids(cfg, now, ttl=600, loader=None):
    """Refresh the cached pair-only model ids (catalog read: never call under the queue's state lock)."""
    if now - _CACHE["at"] < ttl and _CACHE["at"]:
        return _CACHE["ids"]
    try:
        import resource  # noqa: F401
        gb = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 2 ** 30
    except (OSError, ValueError, ImportError):
        gb = 0
    try:
        ids = (loader or bp.pair_only_now)(cfg, gb) if loader is None else loader(cfg, gb)
    except Exception:
        ids = []
    ids = (list(mlx_models(cfg)) if is_mlx(cfg) else list(ids) + bp.huge_models(cfg))   # exo-only models are held and routed the same way; mlx-dist: only its declared models
    if ids or not _CACHE["ids"]:
        _CACHE["ids"] = set(ids)
    _CACHE["at"] = now
    return _CACHE["ids"]


def is_pair_only(model, ids=None):
    ids = _CACHE["ids"] if ids is None else ids
    if not model or not ids:
        return False
    lows = {i.lower() for i in ids} | {_last_seg(i) for i in ids}
    return str(model).lower() in lows or _last_seg(model) in lows


def pair_only_model(model, cfg=None, mode=None):
    """True when the lease is on and cluster.json's window backend declares `model` (no catalog or ssh read: cheap enough
    for a lane deciding which model to try)."""
    cfg = cfg or bp.load_config()
    return (mode or bp.control_mode()) == "on" and is_mlx(cfg) and is_pair_only(model, set(mlx_models(cfg)))


def _backend(cfg):
    return str((cfg or {}).get("backend") or "").lower()


def is_mlx(cfg):
    """True when cluster.json names a window backend (mlx-dist, exo-window) that opens and closes a serving window
    itself; default: bloom-mode."""
    return _backend(cfg) in WINDOWS


def mlx_models(cfg):
    """{pair-only model id: what the backend serves (mlx-dist: staged dir; exo-window: HF id)} from the backend's
    section, e.g. "mlx_dist": {"enabled": bool, "models": {...}}. Empty unless that section is enabled."""
    m = (cfg or {}).get(WINDOWS.get(_backend(cfg), "")) or {}
    if not is_mlx(cfg) or not m.get("enabled"):
        return {}
    return {str(k): str(v) for k, v in (m.get("models") or {}).items()}


def mlx_phase(cfg, phase):
    """mlx-dist never writes bloom-pair.json: a live cluster-api.json from mlx-dist means the pair is up."""
    if is_mlx(cfg):
        rec = bp.api_load()
        return "big" if rec and rec.get("backend") == _backend(cfg) else "solo"
    return phase


def go_argv(cfg, act, model=None, exe_dir=None):
    """The command for 'go big' (act pair) / 'go solo'. mlx-dist: `mlx-dist up --model DIR --json` / `down`;
    else the bloom-mode path, unchanged."""
    d = Path(exe_dir or _HERE)
    if is_mlx(cfg):
        exe = str(d / _backend(cfg))
        if act != "pair":
            return [sys.executable, exe, "down"]
        mm = mlx_models(cfg)
        key = next((k for k in mm if _last_seg(k) == _last_seg(model)), None)
        return [sys.executable, exe, "up", "--model", mm.get(key, model), "--json"]
    exe = str(d / "bloom-mode")
    if act != "pair":
        return [sys.executable, exe, "solo", "--apply"]
    return [sys.executable, exe, kind_for(cfg, model), "--apply", "--model", model]


def kind_for(cfg, model):
    """Which pairing serves `model`: huge (exo) when huge.models lists it, else big (Darkbloom cluster)."""
    return "huge" if bp.is_huge_model(cfg, model) else "big"


def _age(iso, now):
    try:
        return max(0.0, now - datetime.fromisoformat(str(iso)).astimezone(timezone.utc).timestamp())
    except (TypeError, ValueError):
        return 0.0


def pair_window(spec, now):
    """spec "HH:MM-HH:MM" (local time, may cross midnight) -> (inside, secs): seconds left when inside, seconds since
    the window ended when outside. No spec: (True, inf), the clock gate is off. Unreadable spec: (False, inf), fail closed."""
    if not spec:
        return True, float("inf")
    m = re.fullmatch(r"([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)", str(spec))
    if not m:
        return False, float("inf")
    a, b = [int(m[i]) * 3600 + int(m[i + 1]) * 60 for i in (1, 3)]
    t = datetime.fromtimestamp(now)
    t = t.hour * 3600 + t.minute * 60 + t.second
    inside = a <= t < b if a < b else (t >= a or t < b)
    return (True, (b - t) % 86400) if inside else (False, (t - b) % 86400)


TAIL_S = 1800   # inside pair_hours no pair-only job may START in the last TAIL_S s: a night fix try is capped at 1800 s, so it ends inside the window plus GRACE_S
MIN_LEFT_S = TAIL_S + 900   # no new pairing with less of the pair window than this left: it keeps 15 min of job starts (else every job would be held, a drain for nothing)


def in_tail(cfg, now):
    """True inside pair_hours with less than TAIL_S left."""
    inside, secs = pair_window(((cfg or {}).get("lease") or {}).get("pair_hours"), now)
    return inside and secs < TAIL_S


def decide(L, phase, since, waiting, oldest_wait, running, idle_since, last_solo_at, now, child_alive=False):
    """PURE. L = cfg['lease'] thresholds. -> (action, reason, idle_since) with action pair | solo | None."""
    if child_alive or phase == "switching":
        return None, "a bloom-mode run is in progress", idle_since
    if phase == "broken":
        return None, "pair is broken: the guard retries the hand-back", idle_since
    inside, secs = pair_window(L.get("pair_hours"), now)
    why_hours = "outside pair hours %s" % L.get("pair_hours") if secs != float("inf") else "unreadable pair_hours %r" % (L.get("pair_hours"),)
    if phase not in bp.PAIRED_PHASES:
        if not waiting:
            return None, "no pair-only job waiting", None
        if not inside or secs < MIN_LEFT_S:
            return None, why_hours, None
        if now - float(last_solo_at or 0) < float(L["cooldown_s"]):
            return None, "cooling down after the last solo", None
        if waiting >= int(L["min_jobs"]):
            return "pair", "%d pair-only jobs waiting" % waiting, None
        if oldest_wait >= float(L["oldest_wait_s"]):
            return "pair", "oldest pair-only job waited %.0f s" % oldest_wait, None
        return None, "%d waiting, oldest %.0f s: below the thresholds" % (waiting, oldest_wait), None
    if not inside and not (running and secs < GRACE_S):
        return "solo", why_hours, idle_since
    if inside and secs < TAIL_S and not running:
        return "solo", "pair window tail: no pair-only job running", idle_since
    if now - float(since or now) >= float(L["max_window_s"]) + (0 if not running else GRACE_S):
        return "solo", "max window %.0f s over" % float(L["max_window_s"]), idle_since
    if running or waiting:
        return None, "pair in use", None
    idle_since = idle_since or now
    if now - idle_since >= float(L["idle_gap_s"]):
        return "solo", "idle %.0f s" % (now - idle_since), idle_since
    return None, "idle %.0f s of %.0f" % (now - idle_since, float(L["idle_gap_s"])), idle_since


def _spawn(argv):
    log = open(bp.home_dir() / "bloom-pair-run.log", "a")
    _CHILD["p"] = subprocess.Popen(argv, stdout=log, stderr=log, start_new_session=True)
    return _CHILD["p"]


def autopilot_block(ap=None):
    """-> why a pairing must not start now, else None. The members are the Studios, whose enrollment bloom_pair reads
    over ssh (do_big / do_huge refuse and note it); this only keeps the hook from respawning a refused pairing every
    tick. ap (tests): a callable returning the reason or None."""
    return ap() if ap is not None else bp.autopilot_refused_recent()


def hook(jobs, now=None, mode=None, cfg=None, spawn=None, ids=None, pid=None, locked=False, ap=None):
    """One daemon tick. jobs = the queue's job dicts. -> the decision dict, or None when mode is off (no read, no
    write). locked=True (called under the state lock): only the cached ids are used."""
    mode = mode or bp.control_mode()
    if mode == "off":
        return None
    now = time.time() if now is None else now
    cfg = cfg or bp.load_config()
    if ids is None:
        ids = _CACHE["ids"] if locked else refresh_ids(cfg, now)
    pend = [j for j in jobs if j.get("status") == "pending" and is_pair_only(j.get("model"), ids)]
    run = [j for j in jobs if j.get("status") == "running" and is_pair_only(j.get("model"), ids)]
    s = dict(bp.state_load())
    s["phase"] = mlx_phase(cfg, s.get("phase"))
    if is_mlx(cfg):
        s["since"] = s.get("since") or (bp.lease_load() or {}).get("since")
    lease = bp.lease_load() or {}
    child = _CHILD["p"]
    alive = child is not None and child.poll() is None
    oldest = max([_age(j.get("enqueued_at"), now) for j in pend] or [0.0])
    act, why, idle = decide(cfg["lease"], s.get("phase"), s.get("since"), len(pend), oldest, len(run),
                            lease.get("idle_since"), s.get("last_solo_at"), now, alive)
    if act is None and s.get("phase") in bp.PAIRED_PHASES and not run and not alive and mode != "off":
        if any(route(j.get("model"), "on") is None for j in pend):     # a waiting model the loaded pair/window cannot serve (exo-window: GLM up, MiMo waiting)
            act, why = "solo", "kind switch: waiting job needs another pair"
    d = {"mode": mode, "action": act, "reason": why, "waiting": len(pend), "running": len(run), "phase": s.get("phase")}
    if s.get("phase") in bp.PAIRED_PHASES and mode == "on":
        bp.lease_save({**lease, "heartbeat": now, "daemon_pid": pid or os.getpid(), "since": lease.get("since") or s.get("since") or now,
                       "idle_since": idle})
    elif s.get("phase") == "solo" and lease and mode == "on":
        bp.lease_clear()
    req = request_take(now=now) if (mode != "off" and not locked) else None
    if req:
        if mode == "on" and not alive:
            act = "pair" if req["want"] == "pair" else "solo"
            why = "dashboard %s request" % req["want"]
            if act == "pair":
                m = req.get("model")
                pend_models = [j.get("model") for j in pend]
                pick = m or (pend_models[0] if pend_models else None) or next(iter(sorted(i for i in ids if is_pair_only(i, ids))), None)
                if not pick:
                    act = None
                else:
                    pend = [{"model": pick, "enqueued_at": ""}] + pend
            d.update(action=act, reason=why)
        else:
            bp.log("cluster request ignored (mode %s, child alive %s)" % (mode, alive), want=req["want"])
    key = (act, why if act else None, mode)
    if act and mode == "shadow":
        if _LAST["key"] != key:
            bp.log("SHADOW cluster lease: would %s" % act, reason=why, waiting=len(pend), running=len(run))
        _LAST["key"] = key
        return d
    _LAST["key"] = key
    if act == "pair" and mode == "on" and not is_mlx(cfg):    # mlx-dist pauses Autopilot itself
        why_ap = autopilot_block(ap)
        if why_ap:
            # a pairing runs `darkbloom cluster` / stops Darkbloom: Autopilot owns the models on an enrolled Mac
            d.update(action=None, reason="autopilot: " + why_ap)
            akey = ("autopilot", why_ap)
            if _LAST.get("ap") != akey:
                bp.log("cluster lease: pair skipped", reason="autopilot: " + why_ap)
            _LAST["ap"] = akey
            return d
    # Opening takes the Macs' models away, so other queue work there finishes first. "next" closes the Macs to new work
    # meanwhile (endpoint), and stays on while the window starts: until Darkbloom stops, its lanes still look open.
    others = [j for j in jobs if j.get("status") == "running" and not is_pair_only(j.get("model"), ids)
              and str(j.get("lane") or j.get("host_pref") or "").startswith("studio-db")]
    _LAST["next"] = mode == "on" and (act == "pair" or (alive and bool(_LAST.get("next"))))
    if act == "pair" and mode == "on" and others:
        if req:
            request_write("pair", req.get("model"), now)   # the button's request waits too
        why = "the cluster is next: waiting for %d job(s) already on the Macs" % len(others)
        if d["reason"] != why:
            d.update(action=None, reason=why)
        return d
    if act and mode == "on":
        if act == "pair":
            model = (sorted(pend, key=lambda j: j.get("enqueued_at") or "")[0]).get("model")
            full = next((i for i in ids if i.lower() == str(model).lower() or _last_seg(i) == _last_seg(model)), model)
            bp.lease_save({"since": now, "heartbeat": now, "daemon_pid": pid or os.getpid(), "model": full, "idle_since": None})
        argv = go_argv(cfg, act, full if act == "pair" else None)
        bp.log("cluster lease: %s" % act, reason=why)
        (spawn or _spawn)(argv)
    return d


def route(model, mode=None):
    """-> {'base','api_key','model'} (base has no /v1) when mode is on, the pair is big and the saved API record
    is for that model; None otherwise (no effect when mode is not on)."""
    mode = mode or bp.control_mode()
    if mode != "on" or not is_pair_only(model):
        return None
    cfg = bp.load_config()
    if mlx_phase(cfg, bp.state_load().get("phase")) not in bp.PAIRED_PHASES:
        return None
    rec = bp.api_load()
    served = [m for m in (rec.get("models") or [rec.get("model")]) if m] if rec else []
    # generic: any mode's record (darkbloom cluster, exo, ...) serves the models it lists
    if rec and rec.get("backend") in WINDOWS:     # a window backend: matched by what it serves, called by its request alias
        names = {_last_seg(v) for k, v in mlx_models(cfg).items() if _last_seg(k) == _last_seg(model)}
        hit = rec.get("model") if model and _last_seg(rec.get("serves")) in names else None
    else:
        hit = next((m for m in served if _last_seg(m) == _last_seg(model)), None) if model else None
    if not rec or not hit:
        return None
    base = rec["base_url"].rstrip("/")
    return {"base": base[:-3] if base.endswith("/v1") else base, "api_key": rec.get("api_key") or "", "model": hit}   # mlx server has no auth: key is ""


def route_for_url(url, mode=None):
    """The route record when `url` is the cluster API base (a launch lane), else None."""
    mode = mode or bp.control_mode()
    if mode != "on":
        return None
    rec = bp.api_load()
    if not rec:
        return None
    base = rec["base_url"].rstrip("/")
    base = base[:-3] if base.endswith("/v1") else base
    if str(url or "").rstrip("/").removesuffix("/v1") != base:
        return None
    return {"base": base, "api_key": rec.get("api_key"), "model": rec.get("model")}


def endpoint(mode=None, now=None):
    """What a queue away from the Mac needs, for queue-agent's GET /v1/cluster-endpoint: the mode, whether the pair
    serves now, the pair-only model ids and, per id the pair serves, the request alias. Never the key, never a URL
    (the agent adds its relay base). Mode not on: no ids, nothing serving."""
    mode = mode or bp.control_mode()
    out = {"mode": mode, "serving": False, "models": [], "routes": {}, "serves": None, "tail": False, "next": bool(_LAST.get("next"))}
    if mode != "on":
        return out
    cfg, now = bp.load_config(), time.time() if now is None else now
    ids = sorted(refresh_ids(cfg, now))
    out["tail"] = in_tail(cfg, now)
    routes = {i: {"model": r["model"]} for i in ids for r in [route(i, mode)] if r}
    rec = bp.api_load() or {}
    out.update(serving=bool(routes), models=ids, routes=routes, serves=rec.get("serves") if routes else None)
    return out


def api_target(mode=None):
    """(host, port) of the live cluster API record while mode is on and the pair serves, else None. The agent's
    cluster relay connects here per connection, so it refuses when nothing serves."""
    mode = mode or bp.control_mode()
    if mode != "on" or mlx_phase(bp.load_config(), bp.state_load().get("phase")) not in bp.PAIRED_PHASES:
        return None
    rec = bp.api_load()
    if not rec:
        return None
    try:
        from urllib.parse import urlsplit
        u = urlsplit(str(rec["base_url"]))
        return (u.hostname, u.port or (443 if u.scheme == "https" else 80)) if u.hostname else None
    except (ValueError, KeyError):
        return None


def held(model, mode=None, now=None):
    """True when a pair-only job must wait (mode on, pair not serving it, or the pair window is in its tail)."""
    mode = mode or bp.control_mode()
    return mode == "on" and is_pair_only(model) and (route(model, mode) is None or in_tail(bp.load_config(), time.time() if now is None else now))


# ------------------------------------------------------------------ dashboard: manual pair / unpair + status
def request_path():
    return bp.home_dir() / "cluster-request.json"


def request_write(want, model=None, now=None):
    """The dashboard's Pair/Unpair button. The queue daemon (on the Mac) takes it on its next tick."""
    if want not in ("pair", "unpair"):
        raise ValueError("want must be pair or unpair")
    d = {"want": want, "model": model, "at": time.time() if now is None else now}
    p = request_path()
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(d))
    os.replace(tmp, p)
    return d


def request_take(max_age_s=300, now=None):
    """-> the pending request (and removes it) or None. A request older than max_age_s is dropped, not run."""
    p = request_path()
    try:
        d = json.loads(p.read_text())
        p.unlink()
    except (OSError, ValueError):
        return None
    now = time.time() if now is None else now
    if not isinstance(d, dict) or d.get("want") not in ("pair", "unpair") or now - float(d.get("at") or 0) > max_age_s:
        return None
    return d


EXO_STATE = Path.home() / ".ollama-dispatch" / "mlx-dist-state.json"  # same file mlx-dist's STATE names
_EXO_CACHE = {"at": 0.0, "val": None}


def _exo_label(name):
    n = str(name or "").replace("\u2019", "'")
    n = n.split("'s ", 1)[1] if "'s " in n else n
    n = n.removeprefix("Mac Studio").strip()
    return n or "Ingen"   # the one Mac exo names plain "Mac Studio"


def exo_start_step(st, ingen):
    """(what a window that is still starting is doing, [Macs still finishing their own work]); (None, []) once it serves or its start died."""
    if st.get("stage") != "handoff" or not _pid_alive(st.get("up_pid")):
        return None, []
    left = [n.capitalize() for n, r in [*(st.get("studios") or {}).items(), ("ingen", ingen)] if not (r or {}).get("t_off")]
    if len(st.get("studios") or {}) < 2:
        return "getting the three Macs ready", left
    return ("waiting for work already running on %s" % ", ".join(left) if left else "loading the model on all three Macs"), left


def _pid_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except PermissionError:
        return True
    except (OSError, TypeError, ValueError):
        return False


def exo_window(now=None):
    """The open exo cluster window for the dashboard, or None. Needs the state file (absent in the queue container,
    so free there); the exo /state fetch is cached ~10 s. No IPs, node ids or raw names ever leave here."""
    now = time.time() if now is None else now
    try:
        st = json.loads(EXO_STATE.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(st, dict) or st.get("mode") != "exo":
        return None
    c = _EXO_CACHE
    if c["val"] is not None and now - c["at"] < 10 and c["key"] == (st.get("t0"), st.get("deadline")):
        return c["val"]
    out = {"model": str(st.get("model") or "").split("/")[-1].split("-MLX")[0], "t0": st.get("t0"), "deadline": st.get("deadline"),
           "nodes": [], "busy": {}, "error": None, "step": None, "left": []}
    try:
        ingen = json.loads(EXO_STATE.with_name("exo-window-ingen.json").read_text())
    except (OSError, ValueError):
        ingen = {}
    out["step"], out["left"] = exo_start_step(st, ingen)
    try:
        import urllib.request
        base = os.environ.get("EXO_API_URL", "http://127.0.0.1:52415").rstrip("/")
        with urllib.request.urlopen(base + "/state", timeout=2) as r:
            d = json.loads(r.read())
        if not d.get("instances"):  # exo up but between placements (e.g. reloading after a runner crash)
            c.update(at=now, val=dict(out, error=None if out["step"] else "model not placed"), key=(st.get("t0"), st.get("deadline")))
            return c["val"]
        inst = next(iter(next(iter(d["instances"].values())).values()))  # {"MlxRingInstance": {...}}
        sa = inst["shardAssignments"]
        for nid, rid in sa["nodeToRunner"].items():
            sh = next(iter(sa["runnerToShard"][rid].values()))
            rs = next(iter(d["runners"].get(rid) or {"Unknown": 0}))
            ram = ((d.get("nodeMemory") or {}).get(nid) or {}).get("ramAvailable", {}).get("inBytes")
            out["nodes"].append({"label": _exo_label((d["nodeIdentities"].get(nid) or {}).get("friendlyName")),
                                 "layers": [sh["startLayer"], sh["endLayer"]], "n_layers": sh["nLayers"],
                                 "status": rs.removeprefix("Runner"),
                                 "ram_free_gb": round(ram / 2**30, 1) if ram else None})
        out["nodes"].sort(key=lambda n: n["layers"][0])
        for t in (d.get("tasks") or {}).values():
            typ, body = next(iter(t.items()))
            if "Warmup" not in typ and isinstance(body, dict) and body.get("taskStatus") in ("Pending", "Running"):
                out["busy"][typ] = out["busy"].get(typ, 0) + 1
    except Exception:
        out.update(nodes=[], busy={}, error=None if out["step"] else "exo api unreachable")   # no API yet is normal while it starts
    c.update(at=now, val=out, key=(st.get("t0"), st.get("deadline")))
    return out


def status(now=None):
    """What the dashboard shows. Never includes the API key."""
    now = time.time() if now is None else now
    s, rec, mode = bp.state_load(), bp.api_load() or {}, bp.control_mode()
    req = None
    try:
        req = json.loads(request_path().read_text())
    except (OSError, ValueError):
        pass
    return {"mode": mode, "phase": s.get("phase") or "solo", "since": s.get("since"), "model": s.get("model"),
            "api_url": rec.get("base_url") if s.get("phase") in bp.PAIRED_PHASES else None,
            "error": s.get("error"), "request": req, "now": now, "exo": exo_window(now)}


def apply_request(want, model=None, spawn=None, ids=None, cfg=None, mode=None):
    """Act on a pair/unpair request now (the Mac-side queue-agent calls this; the queue daemon's hook does the same
    from the request file). -> {'ok', 'started', 'error'?}. Nothing is started unless the mode is on and no pair
    command of ours is still running."""
    mode = mode or bp.control_mode()
    if want not in ("pair", "unpair"):
        return {"ok": False, "error": "want must be pair or unpair"}
    if mode != "on":
        return {"ok": False, "error": "cluster-control is %s; set it to on first" % mode}
    ch = _CHILD["p"]
    if ch is not None and ch.poll() is None:
        return {"ok": False, "error": "a pair change is already running"}
    cfg = cfg or bp.load_config()
    if want == "unpair":
        argv = go_argv(cfg, "solo")
    else:
        ids = ids if ids is not None else refresh_ids(cfg, time.time())
        pick = model or next(iter(sorted(i for i in ids if is_pair_only(i, ids))), None)
        if not pick:
            return {"ok": False, "error": "no pair-only model known"}
        argv = go_argv(cfg, "pair", pick)
        bp.lease_save({"since": time.time(), "heartbeat": time.time(), "daemon_pid": os.getpid(), "model": pick, "idle_since": None})
    bp.log("cluster %s request" % want, model=model)
    (spawn or _spawn)(argv)
    return {"ok": True, "started": want}
