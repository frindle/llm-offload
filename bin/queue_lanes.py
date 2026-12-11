"""Lane health, extra Darkbloom lanes on other Macs, and the local-work log. PURE where it can be: no network, no
queue state; ollama-queue.py does the I/O and passes the results in.

1. Lane health (stall detection). A lane is DOWN when
     - stalled:   a job has run on it with no log progress for LANE_STALL_MIN minutes (default 15), or
     - no-model:  its Darkbloom reports no warm model and no loaded model for NOWARM_GRACE_S (default 120), or
     - unreachable: an extra (remote) lane's Mac could not be probed for UNREACH_GRACE_S (default 180).
   Down lanes get no new work (their jobs stay pending, never failed), `status` shows "lane down: <reason>", and
   one alert fires per down episode. The lane comes back by itself: model warm again / probe answers / progress
   resumed. A stall-down waits LANE_RECOVER_COOLDOWN_S (default 600) before it may recover on "model warm" alone,
   so a lane that is warm but hanging does not loop. Nothing here restarts or reloads Darkbloom: detect and route
   around only.

2. Extra lanes: EXTRA_DARKBLOOM_LANES=<peer>[,<peer>] (off when unset). Each name must be in the peers file
   (EXTRA_LANES_PEERS, default ~/.config/model-pool/peers.json: name, hosts[], user, key, host_key_alias). The
   queue reaches that Mac's Darkbloom local API through an ssh port-forward bound to 127.0.0.1 on the queue host
   (local port EXTRA_LANE_PORT_BASE + index, default 18100). The remote port and api key are read from that Mac's
   own ~/.darkbloom/local.json over the same ssh; the key lives in memory only. Hosts, users, ports: all config.
   Direct LAN mode: when that Mac's local.json base_url host is not loopback, the queue calls it directly and starts
   no forward (direct_base). The probe is queue-peer-probe.sh (PROBE_SCRIPT is read from it); a restricted key may
   run it as a forced command (no forwards; command and stdin ignored). Peer field "known_hosts" adds
   -o UserKnownHostsFile. MAC_ROUTER=1 adds capacity-aware routing (queue_mac_router.py).
   A lane may instead be pointed at an already-running forward or relay with EXTRA_LANE_URL_<PEER>
   (EXTRA_LANE_KEY_<PEER> for its key).

   EXTRA_LANES_MODE (default "overflow" = today's behaviour: an extra lane takes a too-big job, or a prompt job
   after the local Darkbloom lane). EXTRA_LANES_MODE=fallback: the extra lanes get work ONLY while the local
   Darkbloom lane is DOWN (lane health: stalled / no-model, or its endpoint is unreachable), for ordinary queue
   jobs and for prompt jobs (tried before the Unraid lane). When the local lane is back, new work goes there
   again; a job already running on an extra lane finishes there. The paid-first wait (item 3) stays in force.
   "The local lane is down" also includes its own reachability probe (GET /v1/models) failing continuously for
   EXTRA_LANES_DOWN_GRACE_S (default 300); it is up again on the first success. A single failed probe is not down.

   Private rows (docsum runs, prompt jobs: they carry documents / app emails) go to an extra lane only when that
   peer's peers-file entry has "private_ok": true (default false). Other rows go to any enabled extra lane.

   EXTRA_LANE_MODELS_OK: JSON {"<job model>": ["<lane model>", ...]}. A job may run on an extra lane whose warm
   model is a listed substitute (e.g. a better model), not only an exact match; the id the local lane would serve
   for the job's tag (its mapped id) counts as the job's model too. Case-insensitive; an unknown
   model on either side is refused unless listed. The model actually used is recorded on the job as
   "model_used". Prompt jobs keep taking whatever model the lane has loaded.

3. Paid-first on a remote Mac (conservative, see remote_paid_wait): Darkbloom status is the only signal there. We
   take work only when the status parses, the daemon runs, a model is warm and nothing is unfinished, and then
   yield EXTRA_LANE_PAID_COOLDOWN_S (default 60) after the "Requests served" counter moves while none of our
   jobs ran. Gap: a paid request that arrives mid-job is not detected or preempted, and `unfinished` does not
   say whether a request is paid or ours.

4. Local-work log (for bloom-ledger): one JSONL line per finished job,
     {"start": epoch_s, "end": epoch_s, "purpose": "business"|"personal"|"unclassified", "label": "..."}
   one file per Mac. Default path LOCAL_WORK_LOG_DIR/local-work-<mac>.jsonl (default
   ~/.local/state/ollama-queue); LOCAL_WORK_LOG_<MAC> overrides one Mac's path. Remote Macs have their
   intervals recorded on the queue host, keyed by the peer name (the work is dispatched from here, so this is the
   only place that knows it). LOCAL_WORK_PURPOSES is a JSON object {"<label prefix>": purpose} replacing the
   default {"resell-": business, "bloom-": business, "plex-": personal}; anything else is "unclassified".
"""
import json
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

LOCAL_MAC = "local"
LANE_PREFIX = "studio-db-"

STALL_MIN_DEFAULT = 15.0
NOWARM_GRACE_S = 120.0
UNREACH_GRACE_S = 180.0
RECOVER_COOLDOWN_S = 600.0
PAID_COOLDOWN_S = 60.0
PORT_BASE_DEFAULT = 18100
DOWN_GRACE_DEFAULT_S = 300.0

DEFAULT_PURPOSES = {"resell-": "business", "bloom-": "business", "plex-": "personal"}
PURPOSES = ("business", "personal", "unclassified")


def _f(env, key, default):
    try:
        return float(env.get(key) or default)
    except (TypeError, ValueError):
        return default


def stall_min(env=None):
    return _f(os.environ if env is None else env, "LANE_STALL_MIN", STALL_MIN_DEFAULT)


# ---------------------------------------------------------------------------------------------- extra lanes
def enabled_extra_lanes(env=None):
    """Peer names from EXTRA_DARKBLOOM_LANES (comma/space separated), in order, de-duplicated."""
    env = os.environ if env is None else env
    out = []
    for n in re.split(r"[,\s]+", env.get("EXTRA_DARKBLOOM_LANES") or ""):
        n = n.strip().lower()
        if n and re.fullmatch(r"[a-z0-9_-]+", n) and n not in out:
            out.append(n)
    return out


def extra_lanes_mode(env=None):
    """"fallback" or "overflow" (default; anything else is overflow)."""
    env = os.environ if env is None else env
    return "fallback" if (env.get("EXTRA_LANES_MODE") or "").strip().lower() == "fallback" else "overflow"


def models_ok(env=None):
    """{lower job model: [lower lane models]} from EXTRA_LANE_MODELS_OK; {} when unset or malformed."""
    env = os.environ if env is None else env
    try:
        raw = json.loads(env.get("EXTRA_LANE_MODELS_OK") or "{}")
    except (TypeError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out = {}
    for k, v in raw.items():
        vals = [v] if isinstance(v, str) else v if isinstance(v, list) else []
        out[str(k).strip().lower()] = [str(x).strip().lower() for x in vals if isinstance(x, str) and x.strip()]
    return out


def model_accepted(want, have, ok=None, mapped=None):
    """True when a lane serving `have` may run a job for model `want`: exact (case-insensitive) or a listed
    substitute. `mapped` is the id the local Darkbloom lane would really serve for that job tag (the queue's
    _darkbloom_model(tag)); a lane serving it, or a listed substitute of it, is accepted too. An empty model on
    either side is refused; substitution is one-way."""
    want, have = str(want or "").strip().lower(), str(have or "").strip().lower()
    if not want or not have:
        return False
    ok = models_ok() if ok is None else ok
    for w in dict.fromkeys([want, str(mapped or "").strip().lower()]):
        if w and (w == have or have in ok.get(w, [])):
            return True
    return False


# Private rows: docsum runs and prompt jobs (they carry app emails / documents). A peer may take them only when its
# peers-file entry has "private_ok": true (default false). The extra lane is a loopback ssh forward, so the
# runners' own local-only guards cannot tell it from this Mac.
PRIVATE_RUNNERS = ("docsum_run.py", "prompt-json-runner.py")


def is_private_row(job):
    """PURE. True for a row that must stay on trusted lanes: a docsum run or a prompt job."""
    if not isinstance(job, dict):
        return False
    return os.path.basename(str(job.get("runner") or "")) in PRIVATE_RUNNERS or job.get("host_pref") == "prompt"


def peer_takes_row(job, cfg):
    """PURE. May the peer with peers-file entry `cfg` run this row? Non-private rows: yes. Private rows: only when
    cfg["private_ok"] is true (a bool; a string or missing key is false)."""
    return (not is_private_row(job)) or bool((cfg or {}).get("private_ok") is True)


def down_grace_s(env=None):
    """EXTRA_LANES_DOWN_GRACE_S (default 300): how long the local lane's own probe must fail continuously before
    fallback mode treats it as down."""
    return _f(os.environ if env is None else env, "EXTRA_LANES_DOWN_GRACE_S", DOWN_GRACE_DEFAULT_S)


def reach_step(st, ok, now):
    """PURE. State of a lane's own reachability probe: {} while it answers, {"bad_since": t} while it fails."""
    if ok:
        return {}
    return {"bad_since": (st or {}).get("bad_since", now)}


def reach_down(st, now, grace):
    """PURE. True once the probe has failed continuously for `grace` seconds."""
    t = (st or {}).get("bad_since")
    return t is not None and now - t >= grace


def lane_for_peer(name):
    return LANE_PREFIX + name


def peer_for_lane(lane):
    return lane[len(LANE_PREFIX):] if isinstance(lane, str) and lane.startswith(LANE_PREFIX) else None


def peers_path(env=None):
    env = os.environ if env is None else env
    return Path(env.get("EXTRA_LANES_PEERS") or Path.home() / ".config/model-pool/peers.json")


def load_peers(path=None, env=None):
    """{name: cfg} from the peers file; {} when missing or unreadable."""
    try:
        data = json.loads(Path(path or peers_path(env)).read_text())
    except (OSError, ValueError):
        return {}
    if isinstance(data, dict):
        data = data.get("peers") or []
    return {str(p["name"]).lower(): p for p in data if isinstance(p, dict) and p.get("name")}


def forward_port(index, env=None):
    env = os.environ if env is None else env
    try:
        return int(env.get("EXTRA_LANE_PORT_BASE") or PORT_BASE_DEFAULT) + index
    except ValueError:
        return PORT_BASE_DEFAULT + index


def base_url(port):
    return "http://127.0.0.1:%d" % int(port)


def _abs_path(p, what):
    """An absolute path (after ~ expansion) with no whitespace/control characters: it goes into argv as ONE item, and
    ssh -o would split a value with spaces. A relative or odd path raises ValueError (the probe then fails visibly)."""
    q = os.path.expanduser(str(p))
    if not os.path.isabs(q) or any(c.isspace() or ord(c) < 32 for c in q):
        raise ValueError("peer %s must be an absolute path without spaces" % what)
    return q


def ssh_argv(cfg, extra=()):
    """ssh command prefix for a peer (same options model-pool-sync.py uses; key and alias from the peer entry)."""
    argv = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=5",
            "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4"]
    if cfg.get("key"):
        argv += ["-i", _abs_path(cfg["key"], "key"), "-o", "IdentitiesOnly=yes"]
    if cfg.get("known_hosts"):       # a container's ssh home is not persistent: the peers file points at a mapped folder
        argv += ["-o", "UserKnownHostsFile=" + _abs_path(cfg["known_hosts"], "known_hosts")]
    if cfg.get("host_key_alias"):
        argv += ["-o", "HostKeyAlias=" + cfg["host_key_alias"]]
    return argv + list(extra)


def dest(cfg, host):
    return "%s@%s" % (cfg["user"], host) if cfg.get("user") else host


def ssh_forward_cmd(cfg, host, lport, rport):
    """The port-forward process: bound to loopback only, dies when the forward cannot be set up."""
    spec = "127.0.0.1:%d:127.0.0.1:%d" % (int(lport), int(rport))
    return ssh_argv(cfg, ["-N", "-o", "ExitOnForwardFailure=yes", "-L", spec]) + [dest(cfg, host)]


def ssh_probe_cmd(cfg, host):
    """The probe: the script goes on stdin (ssh joins its args, so never pass a script as args)."""
    return ssh_argv(cfg) + [dest(cfg, host), "bash -s"]


PROBE_SCRIPT_FILE = Path(__file__).resolve().parent / "queue-peer-probe.sh"


def _read_probe_script():
    """The probe script text, read from queue-peer-probe.sh (the same file a restricted ssh key runs on the peer).
    "" when it cannot be read: every probe then fails visibly instead of the queue failing to import."""
    try:
        return PROBE_SCRIPT_FILE.read_text()
    except OSError:
        return ""


PROBE_SCRIPT = _read_probe_script()


LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1", "0.0.0.0", "")


def is_loopback_host(host):
    """PURE. True for every loopback / unspecified spelling: localhost (with or without a trailing dot, any case),
    127/8, ::1, ::, 0.0.0.0, a bare "0", IPv4-mapped forms of those, and the old numeric/short IPv4 forms (inet_aton)."""
    import ipaddress
    import socket
    h = str(host or "").strip().strip("[]").lower().rstrip(".")
    if h in ("", "localhost") or h.endswith(".localhost"):
        return True
    cands = [h]
    try:
        cands.append(socket.inet_ntoa(socket.inet_aton(h)))       # "0", "127.1", "2130706433"
    except (OSError, ValueError):
        pass
    for c in cands:
        try:
            ip = ipaddress.ip_address(c.split("%")[0])
        except ValueError:
            continue
        if getattr(ip, "ipv4_mapped", None):
            ip = ip.ipv4_mapped
        if ip.is_loopback or ip.is_unspecified:
            return True
    return False


def direct_base(base_url, allowed_hosts=()):
    """PURE. The Darkbloom base (no trailing /v1) the queue may call DIRECTLY, or None. Direct LAN mode: when a Mac's
    local.json base_url names a LAN host, no ssh -L forward is needed. The host must be EXACTLY one of allowed_hosts (the
    host the probe ssh'd to, and that peer's hosts in the peers file); a loopback/unspecified form, userinfo, or any other
    host gives None (the caller keeps the ssh forward)."""
    try:
        u = urlsplit(str(base_url or "").strip())
        host = (u.hostname or "").lower()
        if u.scheme not in ("http", "https") or not host or "@" in u.netloc or is_loopback_host(host):
            return None
        allowed = {str(h).strip().strip("[]").lower() for h in (allowed_hosts or ()) if h}
        if host not in allowed:
            return None
        u.port                                                  # a bad port raises ValueError -> None
        base = "%s://%s" % (u.scheme, u.netloc.lower())
        path = u.path.rstrip("/")
        if path.endswith("/v1"):
            path = path[:-3]
        return (base + path).rstrip("/")
    except ValueError:
        return None


def parse_probe(text, status_parser):
    """Probe output -> {"port", "base_url", "api_key", "loaded": [ids], "status": dict, "ram_gb", "pinned": [ids]|None (union of
    live+configured pinned_models from @@autopilot; None when unknown)}. Missing parts are absent/empty.
    The api key is returned to the caller for in-memory use only."""
    parts, cur = {}, None
    for line in (text or "").splitlines(keepends=True):
        m = re.match(r"(.*?)@@(local|loaded|status|ram|autopilot)\s*$", line, re.S)
        if m:
            if m.group(1) and cur:  # a file without a final newline (Darkbloom's local.json) runs into the next marker
                parts[cur] += m.group(1)
            cur = m.group(2)
            parts[cur] = ""
        elif cur:
            parts[cur] += line
    out = {"loaded": [], "status": {}}
    try:
        lj = json.loads(parts.get("local") or "{}")
        if isinstance(lj, dict):
            if lj.get("port"):
                out["port"] = int(lj["port"])
            if lj.get("base_url"):
                out["base_url"] = str(lj["base_url"]).strip()
                if "port" not in out:
                    try:
                        out["port"] = int(urlsplit(out["base_url"]).port or 0) or None
                    except ValueError:
                        pass
                    if out.get("port") is None:
                        out.pop("port", None)
            key = lj.get("api_key") or lj.get("apiKey") or lj.get("key")
            key = str(key).strip() if key else ""        # a stray CR/LF would make http.client quote the Bearer header
            if key and not any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in key):
                out["api_key"] = key
    except (ValueError, TypeError):
        pass
    try:
        lm = json.loads(parts.get("loaded") or "null")
        items = lm.get("models") if isinstance(lm, dict) else lm
        for it in items or []:
            mid = it.get("id") or it.get("model") if isinstance(it, dict) else it
            if mid:
                out["loaded"].append(str(mid))
    except (ValueError, TypeError, AttributeError):
        pass
    try:
        b = int((parts.get("ram") or "").strip().split()[0])         # hw.memsize, bytes
        if b > 0:
            out["ram_gb"] = round(b / float(1 << 30), 1)
    except (ValueError, IndexError):
        pass
    out["pinned"] = None                  # None = unknown (no/invalid autopilot status): the router then pins nothing there
    try:
        ap = json.loads(parts.get("autopilot") or "null")
        if isinstance(ap, dict):
            seen = []
            for sec in ("live", "configured"):
                for x in (ap.get(sec) or {}).get("pinned_models") or []:
                    if isinstance(x, str) and x and x not in seen:
                        seen.append(x)
            out["pinned"] = seen
            # .live.placement_exclusions: models Darkbloom refuses to place on this Mac (strings, or objects with a model id)
            exc = []
            pe = (ap.get("live") or {}).get("placement_exclusions")
            for x in pe if isinstance(pe, list) else []:
                if isinstance(x, dict):
                    x = x.get("model") or x.get("model_id") or x.get("id")
                if isinstance(x, str) and x.strip() and x.strip() not in exc:
                    exc.append(x.strip())
            out["excluded"] = exc
    except (ValueError, TypeError, AttributeError):
        pass
    out["status"] = status_parser(parts.get("status") or "") or {}
    return out


def remote_paid_wait(obs, last_served, our_running, now, last_paid_at, cooldown=PAID_COOLDOWN_S, allow_cold=False):
    """PURE. Paid-first rule for a remote Mac. -> (skip_reason or None, new_last_paid_at).
    obs is the parsed probe ({"status": {...}}) or None; last_served the counter at the previous probe;
    our_running True when one of our jobs runs on that lane (then served moving is ours). allow_cold: no warm model is
    not a reason to wait (the Mac router loads one itself); the unfinished-request and cooldown checks still apply."""
    st = (obs or {}).get("status") or {}
    if not st:
        return "no Darkbloom status from that Mac (waiting: paid work cannot be ruled out)", last_paid_at
    if st.get("daemon_running") is False:
        return "Darkbloom daemon not running there", last_paid_at
    if not st.get("warm") and not allow_cold:
        return "no warm model there", last_paid_at
    if st.get("unfinished", 0) > 0:
        return "%d unfinished request(s) there (paid work first)" % st["unfinished"], last_paid_at
    served = st.get("served")
    if served is not None and last_served is not None and served > last_served and not our_running:
        last_paid_at = now
    if last_paid_at and now - last_paid_at < cooldown:
        return "paid requests served %ds ago (yielding)" % int(now - last_paid_at), last_paid_at
    return None, last_paid_at


# ---------------------------------------------------------------------------------------------- health
def stalled_jobs(running, now, idle_min, mtime=None):
    """PURE. [(job, idle_s)] for running jobs whose progress file has not moved for idle_min minutes.
    Progress = mtime of live_log_path/log_path, else launched_at. `mtime(path)` is injectable."""
    def _mt(p):
        try:
            return os.path.getmtime(p)
        except OSError:
            return None
    mtime = mtime or _mt
    out = []
    for j in running:
        t = None
        for k in ("live_log_path", "log_path"):
            if j.get(k):
                t = mtime(j[k])
                if t is not None:
                    break
        if t is None:
            t = j.get("launched_epoch")
        if t is None:
            continue
        idle = now - t
        if idle >= idle_min * 60:
            out.append((j, idle))
    return out


def health_step(h, obs, now, grace_nowarm=NOWARM_GRACE_S, grace_unreach=UNREACH_GRACE_S,
                cooldown=RECOVER_COOLDOWN_S):
    """PURE state machine for one lane. h = {"down": bool, "kind", "reason", "since", "bad_since": {kind: t}}.
    obs = {"stalled": bool|None, "stall_reason": str, "model": "warm"|"none"|"unknown",
           "reachable": bool|None, "progress": bool}.
    Returns (new_h, events) with events a list of ("down", kind, reason) / ("up", kind)."""
    h = dict(h or {})
    bad = dict(h.get("bad_since") or {})
    events = []

    def mark(kind, on):
        if on:
            bad.setdefault(kind, now)
        else:
            bad.pop(kind, None)

    mark("no-model", obs.get("model") == "none")
    mark("unreachable", obs.get("reachable") is False)
    if obs.get("stalled"):
        bad.setdefault("stalled", now)
    elif obs.get("progress"):
        bad.pop("stalled", None)
    # kinds in force now, in priority order
    force = None
    if obs.get("stalled"):
        force = ("stalled", obs.get("stall_reason") or "job has made no progress")
    elif "unreachable" in bad and now - bad["unreachable"] >= grace_unreach:
        force = ("unreachable", "Mac not reachable")
    elif "no-model" in bad and now - bad["no-model"] >= grace_nowarm:
        force = ("no-model", "no model loaded in Darkbloom")
    if not h.get("down"):
        if force:
            h.update(down=True, kind=force[0], reason=force[1], since=now)
            events.append(("down", force[0], force[1]))
    else:
        if force:
            if force[0] != h.get("kind"):
                h.update(kind=force[0], reason=force[1])
        else:
            kind = h.get("kind")
            ok = True
            if kind == "stalled":
                # cooldown first; then the model must look healthy (or progress resumed)
                ok = now - h.get("since", now) >= cooldown and obs.get("model") != "none" \
                    and obs.get("reachable") is not False
                if obs.get("progress"):
                    ok = True
            elif kind == "no-model":
                ok = obs.get("model") == "warm"
            elif kind == "unreachable":
                ok = obs.get("reachable") is True
            if ok:
                events.append(("up", kind))
                h.update(down=False, kind=None, reason=None, since=now)
    h["bad_since"] = bad
    return h, events


def down_reason(h):
    return (h or {}).get("reason") if (h or {}).get("down") else None


# ---------------------------------------------------------------------------------------------- local-work log
def purposes(env=None):
    env = os.environ if env is None else env
    raw = env.get("LOCAL_WORK_PURPOSES")
    if raw:
        try:
            m = json.loads(raw)
            if isinstance(m, dict):
                return {str(k): str(v) for k, v in m.items() if str(v) in PURPOSES}
        except ValueError:
            pass
    return dict(DEFAULT_PURPOSES)


def classify(label, bundle=None, env=None):
    """Purpose from the job label, then its bundle name; longest matching prefix wins."""
    pm = purposes(env)
    for name in (label, bundle):
        name = (name or "").lower()
        best = max((p for p in pm if name.startswith(p.lower())), key=len, default=None)
        if best:
            return pm[best]
    return "unclassified"


def mac_for_lane(lane):
    """Which Mac ran a lane's work: peer name for an extra lane, "local" for the queue host's own Darkbloom."""
    return peer_for_lane(lane) or LOCAL_MAC


def work_log_path(mac, env=None):
    env = os.environ if env is None else env
    key = "LOCAL_WORK_LOG_" + re.sub(r"[^A-Za-z0-9]", "_", mac).upper()
    if env.get(key):
        return Path(env[key]).expanduser()
    base = Path(env.get("LOCAL_WORK_LOG_DIR") or Path.home() / ".local/state/ollama-queue").expanduser()
    return base / ("local-work-%s.jsonl" % mac)


def work_record(job, end, env=None):
    start = job.get("work_started_epoch")
    if start is None:
        start = job.get("launched_epoch")
    if start is None:
        return None
    return {"start": int(start), "end": int(max(end, start)),
            "purpose": classify(job.get("label"), job.get("bundle"), env), "label": str(job.get("label") or "")}


def append_work(job, lane, end, env=None):
    """Append one JSONL line for a finished job on a Darkbloom lane. Never raises; returns the record or None."""
    try:
        rec = work_record(job, end, env)
        if not rec:
            return None
        p = work_log_path(mac_for_lane(lane), env)
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a") as f:
            f.write(json.dumps(rec, separators=(",", ":")) + "\n")
        return rec
    except Exception:
        return None
