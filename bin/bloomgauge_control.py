"""I/O for queue-driven BloomGauge control: config, the BloomGauge client, the lease file and the
ledger. Design: queue_bloomgauge_control_design.md (2026-10-31). Decisions live in
bloomgauge_policy.py; bloomgauge_tick.py wires both into the queue daemon.

Transport: the app's own agent_mcp.py (inside the BloomGauge app bundle) is loaded as a module and
its functions are called in-process (get / set_manager / pick_model), so request shapes always
match the installed app. It talks to BloomGauge on 127.0.0.1 (BLOOMGAUGE_PORT, default 8765) with
the key the app keeps while More > Settings > Let your agent make changes is on. This module never
reads, stores or logs that key and never touches provider.toml. It runs darkbloom only in
reload_provider (the 'reload' action, owner 2026-11-30): `darkbloom status`, `sudo -n /usr/sbin/purge`
and one 1-token request to the local API; never restart, switch or --force.

Mode: QUEUE_BLOOMGAUGE_CONTROL=off|shadow|on (env wins when set), else the first word of
~/.ollama-dispatch/bloomgauge-control.mode, default off. The file ~/.ollama-dispatch/bloomgauge-control.off
forces off. shadow never POSTs: it only logs the calls it would make.
"""
import importlib.util
import json
import os
import re
import subprocess
from pathlib import Path

MCP_CANDIDATES = (
    "/Applications/BloomGauge Beta.app/Contents/Resources/agent_mcp.py",
    "/Applications/BloomGauge.app/Contents/Resources/agent_mcp.py",
)
WRITE_ACTIONS = ("mgr_off", "mgr_on", "pick", "reload")
DARKBLOOM = str(Path.home() / ".darkbloom" / "bin" / "darkbloom")


class ReloadRefused(Exception):
    """reload_provider found Darkbloom in a state a reload must not touch; nothing was run."""


LOAD_TIMEOUT_S = 300   # a cold load of the 35B on ingen takes ~20 s; a refused one answers HTTP 500 in ~6 s


def post_load(model, timeout=LOAD_TIMEOUT_S):
    """One 1-token chat request for `model` to Darkbloom's local API: a request is what loads a model that
    'loads on request'. Endpoint and key come from darkbloom_chat (local.json, re-read per call); the key
    is never logged. -> (HTTP status or None, short detail)."""
    import urllib.error
    import urllib.request
    import darkbloom_chat as dc
    base, key = dc.base_url(), dc.api_key()
    if not base or not key:
        return None, "local API not configured"
    body = json.dumps({"model": model, "messages": [{"role": "user", "content": "ok"}], "max_tokens": 1,
                       "chat_template_kwargs": {"enable_thinking": False}}).encode()
    req = urllib.request.Request(base + "/v1/chat/completions", data=body, method="POST",
                                 headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, ""
    except urllib.error.HTTPError as e:
        return e.code, " ".join(e.read(200).decode("utf-8", "replace").split())[:80]
    except (urllib.error.URLError, OSError) as e:
        return None, type(e).__name__


def _usable_gb(status):
    m = re.search(r"^Live load memory: ([\d.]+) GB usable", status or "", re.M)
    return float(m.group(1)) if m else None


def reload_provider(model, run=None, darkbloom=None, post=None):
    """The 'reload' action: `model` is selected but not loaded and Darkbloom is not loading it. Seen
    2026-11-30 on ingen: first a logged memory refusal (free == need, the shortfall macOS file cache),
    then from 20:15 every load dying ~6 s in with an empty HTTP 500 and no error logged, about 2 GB
    short with apps open (it loaded at 00:06 once apps were closed). Reads `darkbloom status` and
    refuses (ReloadRefused, nothing run) unless it shows 0 unfinished requests, no drain in progress
    ('Not serving'), no warm model, and `model` among the models that load on request. Then clears the
    file cache with `sudo -n /usr/sbin/purge` (the Mac allows only that, unattended) and sends one
    1-token request (post_load), which makes Darkbloom load it. Never restart, switch or --force: a
    `switch` only sets the selection ("loads on request"), and `switch --timeout 0` left admission
    closed on 2026-11-30 23:43. Raises RuntimeError when a command fails or the load still fails (with
    the GB usable, so the alert says what to free). -> short detail string."""
    run = run or subprocess.run
    db = darkbloom or DARKBLOOM
    post = post or post_load

    def _run(cmd, timeout):
        p = run(cmd, capture_output=True, text=True, timeout=timeout)
        out = " ".join(((p.stdout or "") + " " + (p.stderr or "")).split())
        if p.returncode != 0:
            raise RuntimeError(f"{' '.join(cmd[:3])} exited {p.returncode}: {out[-160:]}")
        return p.stdout or ""

    status = _run([db, "status"], 60)
    if re.search(r"^Not serving", status, re.M):
        raise ReloadRefused("Darkbloom is draining or not serving; not reloading")
    m = re.search(r"Model switch: [^;\n]*; (\d+) unfinished request", status)
    if not m or int(m.group(1)) != 0:
        raise ReloadRefused("Darkbloom has unfinished requests (or none reported); not reloading")
    warm = re.search(r"^Warm models: (.*)$", status, re.M)
    if not warm or "none loaded" not in warm.group(1):
        raise ReloadRefused("a model is warm; not reloading")
    on_request = re.search(r"^Not loaded \(loads on request\): (.*)$", status, re.M)
    if not on_request or model not in on_request.group(1).split(", "):
        raise ReloadRefused(f"{model} is not waiting to load; not reloading")
    _run(["sudo", "-n", "/usr/sbin/purge"], 180)
    code, detail = post(model)
    if code is not None and 200 <= code < 300:
        return f"file cache cleared; {model} loaded"
    try:
        usable = _usable_gb(_run([db, "status"], 60))
    except RuntimeError:
        usable = None
    room = f"; {usable:.1f} GB usable" if usable is not None else ""
    raise RuntimeError(f"load failed after cache clear ({code or detail}){room}; close apps on this Mac")
_LAST_LOGGED = {}   # ledger path -> (action, reason) of the last none/wait row written


def config(env=None, home=None):
    """-> dict of settings, read fresh on every call (no daemon restart needed). Keys: mode
    (off|shadow|on), home, lease_path, shadow_lease_path, ledger_path, mcp_path, picks_per_h (<= 2),
    mgr_per_h (<= 6), idle_s, quiet_s, yield_s, lease_ttl_s, tick_s, heartbeat_at, allow_picks
    (default on), allow_reload (default on; QUEUE_BG_ALLOW_RELOAD=0 or <home>/bloomgauge-reload.off
    turns it off), handback (always|prior). heartbeat_at is the mtime of <home>/session-heartbeat
    (touched by a Claude session hook), None when missing. Unknown or unreadable values fall back
    to the defaults; an unknown mode is off."""
    if env is None:
        env = os.environ

    # Determine home
    if home is not None:
        home = str(home)
    else:
        home = env.get("QUEUE_BG_HOME", str(Path.home() / ".ollama-dispatch"))
    home = str(home)

    # Determine mode
    mode = "off"  # default
    raw = str(env.get("QUEUE_BLOOMGAUGE_CONTROL") or "").strip().lower()
    if raw:
        # env wins when set: an unknown value is off; it never falls through to the mode file
        mode = raw if raw in ("off", "shadow", "on") else "off"
    else:
        # Try reading from file
        mode_file = Path(home) / "bloomgauge-control.mode"
        try:
            text = mode_file.read_text().strip()
            if text:
                first_word = text.split()[0].lower()
                if first_word in ("off", "shadow", "on"):
                    mode = first_word
        except Exception:
            pass

    # Check kill switch file
    off_file = Path(home) / "bloomgauge-control.off"
    if off_file.exists():
        mode = "off"

    # Paths
    lease_path = os.path.join(home, "bloomgauge-lease.json")
    shadow_lease_path = os.path.join(home, "bloomgauge-lease.shadow.json")
    ledger_path = os.path.join(home, "bloomgauge-control.jsonl")

    # mcp_path
    mcp_path = env.get("QUEUE_BG_MCP_PATH", "")

    # Numbers with defaults and clamping
    def safe_float(key, default):
        try:
            return float(env.get(key, str(default)))
        except (ValueError, TypeError):
            return default

    def clamp_int(key, default, lo, hi):
        try:
            val = int(float(env.get(key, str(default))))
            return max(lo, min(hi, val))
        except (ValueError, TypeError, OverflowError):   # "inf" overflows int(): a bad value, so the default
            return default

    picks_per_h = clamp_int("QUEUE_BG_PICKS_PER_H", 2, 0, 2)
    mgr_per_h = clamp_int("QUEUE_BG_MANAGER_PER_H", 4, 0, 6)
    idle_s = safe_float("QUEUE_BG_IDLE_MIN", 15.0) * 60
    quiet_s = safe_float("QUEUE_BG_QUIET_MIN", 15.0) * 60
    yield_s = safe_float("QUEUE_BG_YIELD_S", 7200.0)
    lease_ttl_s = safe_float("QUEUE_BG_LEASE_TTL_S", 600.0)
    tick_s = safe_float("QUEUE_BG_TICK_S", 30.0)

    # allow_picks: default True (env != "0")
    allow_picks = env.get("QUEUE_BG_ALLOW_PICKS", "1").strip() != "0"
    # allow_reload (2026-11-30): default True; env "0" or the file <home>/bloomgauge-reload.off turns it off
    allow_reload = (env.get("QUEUE_BG_ALLOW_RELOAD", "1").strip() != "0"
                    and not (Path(home) / "bloomgauge-reload.off").exists())

    # handback: "prior" when env == "prior", else "always"
    handback = "prior" if env.get("QUEUE_BG_HANDBACK", "").strip() == "prior" else "always"

    # heartbeat_at: mtime of session-heartbeat file, None when missing
    hb_file = Path(home) / "session-heartbeat"
    try:
        heartbeat_at = hb_file.stat().st_mtime
    except Exception:
        heartbeat_at = None

    return {
        "mode": mode,
        "home": home,
        "lease_path": lease_path,
        "shadow_lease_path": shadow_lease_path,
        "ledger_path": ledger_path,
        "mcp_path": mcp_path,
        "picks_per_h": picks_per_h,
        "mgr_per_h": mgr_per_h,
        "idle_s": idle_s,
        "quiet_s": quiet_s,
        "yield_s": yield_s,
        "lease_ttl_s": lease_ttl_s,
        "tick_s": tick_s,
        "heartbeat_at": heartbeat_at,
        "allow_picks": allow_picks,
        "allow_reload": allow_reload,
        "handback": handback,
    }


def studio_config(name, env=None, home=None):
    """config() for the control of another Mac: its files live in <dispatch dir>/bloomgauge-<name>, its mode is env
    QUEUE_BG_STUDIO_CONTROL, else the first word of <dispatch dir>/bloomgauge-studio.mode; missing or unknown = shadow. The
    kill switch bloomgauge-control.off stops it too. No reloads: they read this Mac's own log. window_home: where the
    windows' state files are."""
    env = os.environ if env is None else env
    main = config(env, home)["home"]
    mode = str(env.get("QUEUE_BG_STUDIO_CONTROL") or "").strip().lower()
    if not mode:
        try:
            mode = (Path(main) / "bloomgauge-studio.mode").read_text().split()[0].lower()
        except (OSError, IndexError):
            pass
    if mode not in ("off", "shadow", "on"):
        mode = "shadow"
    if (Path(main) / "bloomgauge-control.off").exists():
        mode = "off"
    cfg = config(dict(env, QUEUE_BLOOMGAUGE_CONTROL=mode, QUEUE_BG_ALLOW_RELOAD="0"), Path(main) / ("bloomgauge-" + name))
    return dict(cfg, window_home=main, studio=name)


def load_client(path=None):
    """Load BloomGauge's agent_mcp.py by path (path, else MCP_CANDIDATES in order) as a module.
    -> the module, or None when no candidate exists, it fails to load, or it lacks get /
    set_manager / pick_model / Unavailable. Never raises; never guesses routes."""
    candidates = [path] if path else MCP_CANDIDATES
    for cand in candidates:
        if not cand or not Path(cand).is_file():
            continue
        try:
            spec = importlib.util.spec_from_file_location("bloomgauge_agent_mcp", cand)
            if spec is None or spec.loader is None:
                continue
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            if all(hasattr(mod, name) for name in ("get", "set_manager", "pick_model", "Unavailable")):
                return mod
        except Exception:
            continue
    return None


def lease_load(path):
    """-> the lease dict, or None when the file is missing. A corrupt or non-dict file is treated
    as a lease with an unknown prior: {'state': 'DRAIN', 'idle_since': 0, 'prior_manager_on': True,
    'since': <file mtime>, 'corrupt': True}, so the next idle tick hands the Manager back."""
    try:
        with open(path, "r") as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        try:
            since = os.stat(path).st_mtime
        except OSError:
            since = 0.0
        return {"state": "DRAIN", "idle_since": 0, "prior_manager_on": True, "since": since, "corrupt": True}
    if isinstance(data, dict) and data.get("state") in ("HELD", "DRAIN", "HANDBACK"):
        return data
    try:
        since = os.stat(path).st_mtime
    except OSError:
        since = 0.0
    return {"state": "DRAIN", "idle_since": 0, "prior_manager_on": True, "since": since, "corrupt": True}


def lease_save(path, lease):
    """Write the lease atomically (tmp file + os.replace, sorted keys); lease None removes the
    file (missing is fine). Creates the parent dir."""
    p = Path(path)
    if lease is None:
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass
        return
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = str(p) + f".tmp{os.getpid()}"
    with open(tmp, "w") as f:
        f.write(json.dumps(lease, sort_keys=True))
    os.replace(tmp, str(p))


def _ledger_append(path, row):
    """Append row to the JSONL ledger at path as one line (json.dumps sort_keys=True + newline),
    creating the parent dir. Never truncates existing lines."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a") as f:
        f.write(json.dumps(row, sort_keys=True) + "\n")


def record_manual(ledger_path, manual_at, now, mode):
    """Append one {phase: 'manual', manual_at} row: a manual change the tick saw in the activity log,
    kept in the ledger so it still counts once it scrolls out of the log (bloomgauge_policy.budget
    reads the newest). Never a write to BloomGauge."""
    _ledger_append(ledger_path, {"ts": now, "phase": "manual", "action": "none", "model": None, "mode": mode,
                                 "manual_at": manual_at, "reason": "manual change seen in the activity log"})


def record_alert(ledger_path, kind, model, streak, now, mode, cause=None):
    """Append one {phase: 'alert', kind: pick|manager} row: the owner was alerted to a streak of failed
    writes of that kind (bloomgauge_tick.note_failure), so a later failure in the same streak, from the
    daemon or the stale-lease guard, does not alert again (bloomgauge_policy.budget *_alerted).
    Never a write to BloomGauge."""
    row = {"ts": now, "phase": "alert", "action": "none", "model": model, "mode": mode, "kind": kind,
           "streak": streak, "reason": f"alert raised: {streak} failed {kind} writes in a row"}
    if cause:
        row["cause"] = cause
    _ledger_append(ledger_path, row)


def op_id_of(resp):
    """The id of the Manager-on operation BloomGauge's answer to set-automatic names (its snapshot:
    operation {id, status, detail} and lastRequestId, both the request's requestId when it started a
    turn-on); None when the answer names none, or names a different newest request."""
    if not isinstance(resp, dict):
        return None
    op = resp.get("operation") if isinstance(resp.get("operation"), dict) else {}
    oid = op.get("id")
    if not isinstance(oid, str) or not oid:
        return None
    last = resp.get("lastRequestId")
    if isinstance(last, str) and last and last != oid:
        return None
    return oid


def record_outcome(ledger_path, attempt_ts, op_id, status, detail, now, mode):
    """Append one {phase: 'outcome', action: 'mgr_on', attempt_ts, op_id, status, detail} row: how
    BloomGauge settled the queue's answered Manager-on of attempt_ts (bloomgauge_tick.settle; status
    active, superseded, blocked, cancelled, timeout or lost). Never a write to BloomGauge. -> the row."""
    row = {"ts": now, "phase": "outcome", "action": "mgr_on", "model": None, "mode": mode,
           "attempt_ts": attempt_ts, "op_id": op_id, "status": status,
           "detail": " ".join(str(detail or "").split())[:200], "reason": f"turn-on {status}"}
    _ledger_append(ledger_path, row)
    return row



AP_STATE_NAME = "bloomgauge-autopilot-pause.json"
AP_RETRY_S = 300.0                # a failed `darkbloom autopilot pause` is retried at most this often
AP_MAX_PAUSE_S = 6 * 3600.0       # a pause of ours older than this is resumed (and alerted once)
AP_RESUME_ALERT_AFTER = 3         # failed resumes in a row before the one alert of the episode
AP_NONPAUSED_DROP = 2             # consecutive reads of a phase that is not "paused" before our ownership is dropped
AP_SKEW_S = 120.0                 # a persisted timestamp this far ahead of now is a clock that went back: treated as stale
AP_KEY_RESUME = "darkbloom-autopilot-resume"
AP_KEY_MAXAGE = "darkbloom-autopilot-maxage"
_AP_PAUSABLE = ("waiting", "shadow", "active", "transitioning", "recovering")   # phases a pause makes sense in


def _ap_mod(ap=None):
    if ap is not None:
        return ap
    import darkbloom_autopilot
    return darkbloom_autopilot


def ap_state_path(ledger_path):
    """The pause record sits next to the control ledger. Fields: ours (True | "pending" | False), ts (when we
    paused), hb (last heartbeat of whoever holds it), pid (that process, None when it runs for a remote queue),
    fails / alerted (failed resumes in a row, the one alert raised), last_try, err (a fixed code, never CLI text),
    aged_at / owner_resumed_at (hold off re-pausing until the queue has been idle)."""
    return os.path.join(os.path.dirname(str(ledger_path)) or ".", AP_STATE_NAME)


def _ap_read(ledger_path):
    try:
        with open(ap_state_path(ledger_path)) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _ap_write(ledger_path, rec):
    p = ap_state_path(ledger_path)
    if rec is None:
        try:
            os.unlink(p)
        except OSError:
            pass
        return
    tmp = p + f".tmp{os.getpid()}"
    with open(tmp, "w") as f:
        f.write(json.dumps(rec, sort_keys=True))
    os.replace(tmp, p)


def _ap_row(ledger_path, action, phase, reason, now, **extra):
    row = {"ts": now, "action": action, "model": None, "reason": reason, "mode": "on", "phase": phase}
    row.update(extra)
    _ledger_append(ledger_path, row)
    return row


def _ap_deliver(deliver, key, msg):
    try:
        if callable(deliver):
            deliver(key, msg)
    except Exception:
        pass


def ap_pause_enabled(env=None):
    """QUEUE_AUTOPILOT_PAUSE=0 / off turns the queue's own pausing off (a resume of our pause still runs)."""
    v = str((os.environ if env is None else env).get("QUEUE_AUTOPILOT_PAUSE", "")).strip().lower()
    return v not in ("0", "off", "false", "no")


def ts_elapsed(now, ts, default=None):
    """Seconds since a persisted timestamp, or None when it is missing / not a number. A timestamp more than
    AP_SKEW_S in the future (the clock went back, or the file came from a clock that ran ahead) reads as an age
    of infinity: stale, never "fresh forever"."""
    try:
        age = float(now) - float(ts)
    except (TypeError, ValueError):
        return default
    return float("inf") if age < -AP_SKEW_S else max(age, 0.0)


def autopilot_owned(ledger_path):
    """True while the record says the pause is ours (or a pause of ours may be in flight: "pending")."""
    return _ap_read(ledger_path).get("ours") in (True, "pending")


def autopilot_record(ledger_path):
    """True when any pause record exists (ours, pending, a failure note or a hold-off note)."""
    return bool(_ap_read(ledger_path))


def model_change_blocked(ap=None):
    """True while this Mac is enrolled in Darkbloom Autopilot or that cannot be told (fail closed): a pick or a
    reload then changes what Autopilot loads, so the control skips it (reason 'autopilot')."""
    try:
        return _ap_mod(ap).enrolled() is not False
    except Exception:
        return True


def autopilot_touch(ledger_path, now, pid=None):
    """Refresh the heartbeat of our pause (the stale-lease guard resumes one whose holder stopped beating)."""
    rec = _ap_read(ledger_path)
    if rec.get("ours") in (True, "pending"):
        rec.update(hb=now, pid=pid)
        _ap_write(ledger_path, rec)


def autopilot_hold(ledger_path, now, ap=None, run=None, pid=None, deliver=None):
    """The queue holds the GPU on this Mac: while enrolled, nothing else stops Autopilot from loading models, so
    pause it (`darkbloom autopilot pause`) and record that we did. Called on every busy tick; driven by the queue's
    own work, never by BloomGauge. Pauses only when enrolled is True, the phase is known and one of waiting / shadow /
    active / transitioning / recovering (never when it is paused already - that pause is the owner's - nor "off").
    The record is written as "pending" BEFORE the CLI runs; a timeout, a non-zero exit or a crash then counts as ours
    when the phase reads "paused". A pause of ours whose phase later reads anything but "paused" was undone by the
    owner: ownership is dropped and we do not re-pause until the queue has been idle (a pause the owner makes again
    while ours is active reads as ours and is resumed by us unless a tick saw the phase in between; ticks are 30 s
    apart, so that window is short and a resume of an owner's pause then is undone by Autopilot's own next pause
    at worst). A pause older than AP_MAX_PAUSE_S is resumed and alerted once.
    -> 'paused' | 'failed' | 'dropped: ...' | 'resumed: max age' | 'skip: <why>'."""
    ap = _ap_mod(ap)
    rec = _ap_read(ledger_path)
    ours = rec.get("ours")
    try:
        enr = ap.enrolled()
        ph = ap.phase()
    except Exception:
        return "skip: unreadable"
    if ours == "pending":
        if ph == "paused":                       # the pause took effect (timeout, crash between pause and record)
            rec["ours"] = True
            rec.pop("np", None)
            _ap_write(ledger_path, rec)
            ours = True
        elif ph is None:
            return "skip: pending, phase unknown"
        else:
            # the same two-reads-in-a-row rule as for a pause that took hold: one odd read must not drop the record
            np_ = int(rec.get("np") or 0) + 1
            if np_ < AP_NONPAUSED_DROP:
                rec["np"] = np_
                _ap_write(ledger_path, rec)
                return "skip: pending pause not paused yet (%d of %d reads)" % (np_, AP_NONPAUSED_DROP)
            _ap_write(ledger_path, {"ours": False, "last_try": now, "err": "unconfirmed"})
            return "skip: pending pause not in effect"
    if ours is True:
        if ph is not None and ph != "paused":
            # one odd read (a daemon-state.json caught mid-write, a phase flicker) must not cost us the pause: ownership
            # is dropped only after AP_NONPAUSED_DROP reads in a row (persisted count)
            np_ = int(rec.get("np") or 0) + 1
            if np_ >= AP_NONPAUSED_DROP:
                _ap_write(ledger_path, {"ours": False, "owner_resumed_at": now})
                _ap_row(ledger_path, "autopilot_pause", "dropped", "autopilot: phase no longer paused, ownership dropped", now)
                return "dropped: owner resumed"
            rec["np"] = np_
            _ap_write(ledger_path, rec)
            return "skip: phase not paused (%d of %d reads)" % (np_, AP_NONPAUSED_DROP)
        if rec.get("np"):
            rec.pop("np", None)
        age = ts_elapsed(now, rec.get("ts"), 0.0)
        if age == float("inf"):
            # a pause stamped in the future (the clock went back): its age is unknown, not "6 h old"; start counting now
            rec["ts"] = now
            age = 0.0
        if age >= AP_MAX_PAUSE_S:
            if not rec.get("aged_alerted"):
                rec["aged_alerted"] = True
                _ap_write(ledger_path, rec)
                _ap_deliver(deliver, AP_KEY_MAXAGE, "The queue has held Darkbloom Autopilot paused for over %d hours; "
                            "resuming it now (Autopilot picks the models again)." % int(AP_MAX_PAUSE_S // 3600))
            res = autopilot_release(ledger_path, now, ap=ap, run=run, why="max-age", deliver=deliver)
            if not autopilot_owned(ledger_path):
                _ap_write(ledger_path, {"ours": False, "aged_at": now})
            return "resumed: max age" if res == "resumed" else res
        rec.update(hb=now, pid=pid)
        _ap_write(ledger_path, rec)
        return "skip: already ours"
    if rec.get("aged_at") is not None or rec.get("owner_resumed_at") is not None:
        return "skip: held off until the queue is idle"
    if enr is not True:
        return "skip: not enrolled" if enr is False else "skip: enrollment unknown"
    if not ap_pause_enabled():
        return "skip: pause disabled"
    if ph is None:
        return "skip: phase unknown"
    if ph == "paused":
        return "skip: already paused"
    if ph not in _AP_PAUSABLE:
        return "skip: phase %s" % ph
    if rec.get("last_try") is not None and (ts_elapsed(now, rec["last_try"], AP_RETRY_S) or 0.0) < AP_RETRY_S:
        return "skip: retry later"
    _ap_write(ledger_path, {"ours": "pending", "ts": now, "hb": now, "pid": pid})
    _ap_row(ledger_path, "autopilot_pause", "attempt", "autopilot: pause Autopilot while the queue holds the GPU", now)
    try:
        ok, code = ap.pause(run=run) if run else ap.pause()
    except Exception:
        ok, code = False, "error"
    code = _ap_mod().scrub(code)
    if not ok:
        try:
            ok = ap.phase() == "paused"          # a timeout or an odd exit that still paused it
        except Exception:
            ok = False
    if ok:
        _ap_write(ledger_path, {"ours": True, "ts": now, "hb": now, "pid": pid, "err": None if code == "ok" else code})
        _ap_row(ledger_path, "autopilot_pause", "result", "autopilot: paused", now, result="ok", err=None if code == "ok" else code)
        return "paused"
    _ap_write(ledger_path, {"ours": False, "last_try": now, "err": code})
    _ap_row(ledger_path, "autopilot_pause", "result", "autopilot: pause failed", now, result="failed", err=code)
    return "failed"


def autopilot_release(ledger_path, now, ap=None, run=None, why="idle", deliver=None):
    """Resume Autopilot (`darkbloom autopilot resume`) when the record says the pause is ours (or "pending"),
    never a pause we did not make. Retried by every caller until it works (the record stays on a failure); the third
    failure in a row raises one alert (deliver(key, msg)) for the episode. When the phase reads anything but
    "paused" the pause is already gone (the owner resumed, or it never took effect): drop the record, run nothing.
    With no record of ours it only clears a failure / hold-off note. -> 'resumed' | 'failed' | 'skip: <why>'."""
    rec = _ap_read(ledger_path)
    if rec.get("ours") not in (True, "pending"):
        if rec:
            _ap_write(ledger_path, None)         # a failed-pause or hold-off note: the queue is idle, start afresh
        return "skip: not ours"
    ap = _ap_mod(ap)
    try:
        ph = ap.phase()
    except Exception:
        ph = None
    if ph is not None and ph != "paused":
        # the same two-reads-in-a-row rule as the hold: one odd phase read must not cost us the pause
        np_ = int(rec.get("np") or 0) + 1
        if np_ < AP_NONPAUSED_DROP:
            rec["np"] = np_
            _ap_write(ledger_path, rec)
            return "skip: phase not paused (%d of %d reads)" % (np_, AP_NONPAUSED_DROP)
        _ap_write(ledger_path, None)
        _ap_row(ledger_path, "autopilot_resume", "dropped", "autopilot: phase is not paused, nothing to resume", now)
        return "skip: not paused"
    if rec.get("np"):
        rec.pop("np", None)
    _ap_row(ledger_path, "autopilot_resume", "attempt", "autopilot: resume Autopilot (our pause, %s)" % why, now)
    try:
        ok, code = ap.resume(run=run) if run else ap.resume()
    except Exception:
        ok, code = False, "error"
    code = _ap_mod().scrub(code)
    if ok:
        _ap_write(ledger_path, None)
        _ap_row(ledger_path, "autopilot_resume", "result", "autopilot: resumed", now, result="ok", err=None)
        return "resumed"
    rec["fails"] = int(rec.get("fails") or 0) + 1
    rec.update(last_try=now, err=code)
    if rec["fails"] >= AP_RESUME_ALERT_AFTER and not rec.get("alerted"):
        rec["alerted"] = True
        _ap_deliver(deliver, AP_KEY_RESUME, "Darkbloom Autopilot is still paused by the queue: `darkbloom autopilot "
                    "resume` failed %d times in a row (last: %s). The queue keeps retrying; run it by hand if it keeps "
                    "failing." % (rec["fails"], code))
    _ap_write(ledger_path, rec)
    _ap_row(ledger_path, "autopilot_resume", "result", "autopilot: resume failed", now, result="failed", err=code)
    return "failed"


def autopilot_deadman(ledger_path, now, ttl=600.0, alive=None, ap=None, run=None, deliver=None):
    """For the stale-lease guard: a pause of ours (or a pending one) whose holder stopped beating (heartbeat older
    than ttl and its pid not alive; no pid = a remote queue's service, the heartbeat alone) is resumed - with or
    without a lease. -> autopilot_release's answer, or None when there is nothing to do."""
    rec = _ap_read(ledger_path)
    if rec.get("ours") not in (True, "pending"):
        return None
    age = ts_elapsed(now, rec.get("hb") or rec.get("ts") or 0)
    if age == float("inf"):
        # a heartbeat stamped in the future (the clock went back): its age is unknown, not "infinitely stale". Do
        # nothing this time and re-stamp it, so a busy remote queue (no pid) is not resumed under for a tick
        rec["hb"] = now
        _ap_write(ledger_path, rec)
        return None
    if age is not None and age < ttl:
        return None
    if alive is not None and rec.get("pid") is not None and alive(rec.get("pid")):
        return None
    return autopilot_release(ledger_path, now, ap=ap, run=run, why="holder gone", deliver=deliver)


def apply(decision, client, mode, ledger_path, now, reloader=None, ap=None):
    """Carry out one decision and log it to the JSONL ledger. Write actions (mgr_off, mgr_on,
    pick, reload): mode 'shadow' appends one row {phase: 'shadow'} and sends nothing; mode 'on' appends
    {phase: 'attempt'} BEFORE calling client.set_manager / client.pick_model / reloader(model) (default
    reload_provider; so a crash still counts it), then {phase: 'result', result: ok|failed, err}; a
    reload's result row also carries detail. An answered Manager-on's result row
    also carries op_id (op_id_of its answer, None when it names none), which the tick follows until
    BloomGauge settles it. Other actions append a
    {phase: 'decision'} row only when (action, reason) differs from the last one logged to that
    ledger. Every row carries ts, action, model, reason, mode (and cause when the decision has
    one). Rows are written with _ledger_append.
    -> {'ok': bool, 'posted': bool, 'err': str|None, 'op_id': str|None}."""
    act = decision["action"]
    lp = str(ledger_path)

    row = {"ts": now, "action": act, "model": decision.get("model"),
           "reason": decision.get("reason"), "mode": mode}
    cause = decision.get("cause")
    if cause:
        row["cause"] = cause

    if act in WRITE_ACTIONS:
        _LAST_LOGGED.pop(lp, None)
        if mode != "on":
            row["phase"] = "shadow"
            _ledger_append(ledger_path, row)
            return {"ok": True, "posted": False, "err": None, "op_id": None}
        elif act in ("pick", "reload") and model_change_blocked(ap):
            # enrolled (or unknown): Autopilot decides what loads; a pick or a reload would fight it
            row["phase"] = "skip"
            row["reason"] = "autopilot"
            row["wanted"] = decision.get("reason")
            _ledger_append(ledger_path, row)
            return {"ok": True, "posted": False, "err": None, "op_id": None, "skipped": "autopilot"}
        else:
            row["phase"] = "attempt"
            _ledger_append(ledger_path, row)
            try:
                detail = None
                if act == "pick":
                    client.pick_model({"model": decision.get("model")})
                    oid = None
                elif act == "reload":
                    detail = (reloader or reload_provider)(decision.get("model"))
                    oid = None
                else:
                    resp = client.set_manager({"on": act == "mgr_on"})
                    oid = op_id_of(resp) if act == "mgr_on" else None
                result_row = dict(row)
                result_row["phase"] = "result"
                result_row["result"] = "ok"
                result_row["err"] = None
                if act == "mgr_on":
                    result_row["op_id"] = oid
                if act == "reload":
                    result_row["detail"] = str(detail or "")[:200]
                _ledger_append(ledger_path, result_row)
                return {"ok": True, "posted": True, "err": None, "op_id": oid}
            except Exception as e:
                err = f"{type(e).__name__}: {e}"[:120]
                result_row = dict(row)
                result_row["phase"] = "result"
                result_row["result"] = "failed"
                result_row["err"] = err
                _ledger_append(ledger_path, result_row)
                return {"ok": False, "posted": True, "err": err, "op_id": None}
    else:
        key = (act, decision.get("reason"))
        last = _LAST_LOGGED.get(lp)
        if last != key:
            _LAST_LOGGED[lp] = key
            row["phase"] = "decision"
            _ledger_append(ledger_path, row)
        return {"ok": True, "posted": False, "err": None, "op_id": None}
