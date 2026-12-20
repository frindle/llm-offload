#!/usr/bin/env python3
"""darkbloom-provider-watch -- tell the owner fast when a Mac's Darkbloom provider is not serving, with the likely why.

Darkbloom's own watchdog (io.darkbloom.watchdog) and com.example.darkbloom-boot-start already restart the provider;
this watches and alerts (12-08: a Studio crash-looped ~15 h unnoticed). The only darkbloom subcommands ever run are
`status --json` and, via the self-heal below, `restart`; nothing is started with a model, forced, updated or set up.

Targets: this Mac and the peers in ~/.config/model-pool/peers.json (same structure model-pool-sync.py reads:
name, hosts tried in order, user, key, host_key_alias). Each Mac gets one bash script on stdin (locally via
`bash -s`, remotely via ssh). A Mac is "serving" when the provider pid is alive and `status --json` says
daemon == "running". Not serving for DOWN_ALERT_S (900) -> one alert via notify-operator.py with the reason
(crash loop, version quarantined/rolled back, model folder unreadable, attestation/key error); unreachable over ssh
for that long -> its own alert. When it is serving again: one "recovered" message with the downtime.
No stopped-on-purpose marker exists in the Darkbloom code here, so none is honoured.

State ~/.ollama-dispatch/provider-watch.json (atomic). Log ~/Library/Logs/darkbloom-provider-watch.log: one line
per state change, peer NAME only (never hosts/IPs/keys).

Self-heal (this file's only mutation): when a Mac is not serving, its NVMe volume (DARKBLOOM_NVME_VOLUME, default
/Volumes/NVMe-Models; a peers.json entry may set "nvme_volume"; "~/" is that Mac's home) has been mounted for >= 2 min
and no guard is visible, run `darkbloom restart` (and nothing else), backing off 5/10/20/40 min, at most 4 per 6 h per
Mac. Volume missing: no action, the alert says "waiting for disk". app_attest_key_unusable / key_cannot_sign in the
provider log, or as the newest signal line in ~/DarkbloomSandbox/agent/agent.log (probe section @@AGENT, filtered on
the Mac to those tokens + session_established): no restart (the re-enrol watcher owns that), alert "re-register needed (identity key)" <= once per 4 h.
DARKBLOOM_PROVIDER_HEAL=off disables restarts (alerts stay). Heal state lives in state["heal"][NAME] (survives reloads).
Env (tests): PW_PEERS, PW_STATE, PW_LOG, PW_NOTIFY, PW_DOWN_ALERT_S, PW_LOCAL_NAME, PW_NOW, PW_NO_LOCAL.
"""
import calendar
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import zlib
from pathlib import Path

E = os.environ.get
HOME = Path.home()
HERE = Path(__file__).resolve().parent
PEERS_FILE = Path(E("PW_PEERS", str(HOME / ".config/model-pool/peers.json")))
STATE_FILE = Path(E("PW_STATE", str(HOME / ".ollama-dispatch/provider-watch.json")))
LOG_FILE = Path(E("PW_LOG", str(HOME / "Library/Logs/darkbloom-provider-watch.log")))
NOTIFY = E("PW_NOTIFY", str(HERE / "notify-operator.py"))
DOWN_ALERT_S = float(E("PW_DOWN_ALERT_S", "900"))
MLX_STATE = Path(E("PW_MLX_STATE", str(HOME / ".ollama-dispatch/mlx-dist-state.json")))
MLX_WINDOW_MAX_S = 7200                            # an mlx-dist window older than this (a crashed run) holds nothing
LOCAL_NAME = E("PW_LOCAL_NAME", "this-mac")
CMD_TIMEOUT_S = 60

VOLUME_DEFAULT = "/Volumes/NVMe-Models"
HEAL_MOUNT_MIN_S = 120
HEAL_OUTAGE_MIN_S = 600                            # not serving this long, continuously, before any restart
HEAL_GAP_S = 600                                   # a longer gap between a target's own probes forgets disk_since / bad_since
CLOCK_SLACK_S = 5                                  # timestamps further in the future than this mean the clock stepped back
HEAL_BACKOFF_S = (300, 600, 1200, 2400)
HEAL_MAX, HEAL_WINDOW_S = 4, 6 * 3600
IDENTITY_ALERT_S = 4 * 3600
OK_RESET_S = 3600                                  # serving this long: the backoff ladder starts over
IDENTITY_REASON = "re-register needed (identity key)"
WAITING_DISK = "waiting for disk (NVMe volume not mounted)"
IDENTITY_RX = re.compile(r"app_attest_key_unusable|key_cannot_sign")
# The only place a guard is visible to us is the watchdog.log tail. A quarantine / crash-loop guard is "active" when its
# newest line is <= GUARD_FRESH_S old and no later line clears, releases or ends it. A guard line without a parsable
# timestamp does not block (logged once). Darkbloom's own guard state files are not read.
GUARD_RX = re.compile(r"quarantin|crash-loop", re.I)
CLEAR_RX = re.compile(r"cleared|clearing|released|releasing|\bends?\b|\bended\b|lifted|expired", re.I)
GUARD_FRESH_S = 3600
TS_RX = re.compile(r"(\d{4})-(\d\d)-(\d\d)[T ](\d\d):(\d\d):(\d\d)(Z|[+-]\d\d:?\d\d)?")


def mlx_window_open(t):
    """True while an mlx-dist window (Darkbloom off on purpose so exo has the Macs) is open: no restart, no down alert."""
    try:
        t0 = float(json.loads(MLX_STATE.read_text())["t0"])
    except (OSError, ValueError, TypeError, KeyError):
        return False
    return -CLOCK_SLACK_S <= t - t0 < MLX_WINDOW_MAX_S


def heal_enabled():
    return E("DARKBLOOM_PROVIDER_HEAL", "on").strip().lower() != "off"


def volume_for(cfg):
    return (cfg or {}).get("nvme_volume") or E("DARKBLOOM_NVME_VOLUME") or VOLUME_DEFAULT


def probe_script(volume):
    v = volume
    q = '"$HOME"' + shlex.quote(v[1:]) if v.startswith("~/") else shlex.quote(v)
    return PROBE_HEAD + (
        "\nV=%s\nprintf '@@DISK\\n'\n"
        'case "$V" in /Volumes/*) mount | grep -F " on $V " >/dev/null 2>&1 && [ -d "$V" ] && echo mounted || echo missing;;\n'
        '*) [ -d "$V" ] && ls "$V" >/dev/null 2>&1 && echo mounted || echo missing;;\nesac\n' % q) + PROBE_TAIL


PROBE_HEAD = r'''
D="$HOME/.darkbloom"
printf '@@PID\n'
p=$(cat "$D/provider.pid" 2>/dev/null)
if [ -n "$p" ] && kill -0 "$p" 2>/dev/null; then echo running; else echo stopped; fi
printf '@@STATUS\n'
"$D/bin/darkbloom" status --json 2>/dev/null
printf '\n@@LOG\n'
tail -n 200 "$D/provider.log" 2>/dev/null
printf '\n@@WDOG\n'
tail -n 60 "$D/watchdog.log" 2>/dev/null
printf '\n@@AGENT\n'
tail -n 200 "$HOME/DarkbloomSandbox/agent/agent.log" 2>/dev/null | grep -E 'key_cannot_sign|app_attest_key_unusable|session_established' | tail -n 200
'''
PROBE_TAIL = "printf '\\n@@END\\n'\n"
PROBE = PROBE_HEAD + PROBE_TAIL                     # default-volume-less form kept for reference
RESTART_SCRIPT = '"$HOME/.darkbloom/bin/darkbloom" restart\n'

# the one darkbloom subcommand allowed; the tests assert nothing else appears in a script
READ_ONLY_SUBCOMMANDS = ("status",)
MUTATING_SUBCOMMANDS = ("restart",)


def now():
    return float(E("PW_NOW")) if E("PW_NOW") else time.time()


def run(argv, stdin=None, timeout=CMD_TIMEOUT_S):
    p = subprocess.run(argv, input=stdin, capture_output=True, text=True, errors="replace", timeout=timeout)
    return p.returncode, p.stdout, p.stderr


# ------------------------------------------------------------------------------------------------ probing
def ssh_argv(cfg, host):
    if E("PW_SSH"):
        base = [E("PW_SSH")]
    else:
        base = ["ssh", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none",
                "-o", "ConnectTimeout=5"]
        if cfg.get("key"):
            base += ["-i", os.path.expanduser(cfg["key"])]
        if cfg.get("host_key_alias"):
            base += ["-o", "HostKeyAlias=" + cfg["host_key_alias"]]
    target = "%s@%s" % (cfg["user"], host) if cfg.get("user") else host
    return base + [target, "bash -s"]


def split_sections(text):
    out, cur = {}, None
    for line in text.splitlines():
        m = re.fullmatch(r"@@([A-Z]+)", line.strip())
        if m:
            cur = m.group(1)
            out[cur] = []
        elif cur:
            out[cur].append(line)
    return {k: "\n".join(v).strip("\n") for k, v in out.items()}


def parse_probe(text):
    """-> {'pid_alive', 'daemon', 'version', 'log', 'wdog'} or None when the output is not a probe reply."""
    s = split_sections(text)
    if "PID" not in s or "END" not in s:
        return None
    daemon = version = None
    try:
        st = json.loads(s.get("STATUS") or "")
        if isinstance(st, dict):
            daemon = st.get("daemon") if isinstance(st.get("daemon"), str) else None
            version = st.get("version") if isinstance(st.get("version"), str) else None
    except ValueError:
        pass
    disk = {"mounted": True, "missing": False}.get(s.get("DISK", "").strip())     # None = not reported
    return {"pid_alive": s["PID"].strip() == "running", "daemon": daemon, "version": version,
            "log": s.get("LOG", ""), "wdog": s.get("WDOG", ""), "agent": s.get("AGENT", ""), "disk": disk}


def serving(p):
    if not p["pid_alive"]:
        return False
    return p["daemon"] in (None, "running")        # status unreadable but the process is alive: not an outage


def probe_local(runner):
    try:
        rc, out, _ = runner(["bash", "-s"], probe_script(volume_for(None)), CMD_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return None
    return parse_probe(out) if rc == 0 else None


def probe_peer(cfg, runner):
    """First host that answers wins (Thunderbolt first). None = unreachable at every host."""
    for host in cfg.get("hosts") or []:
        try:
            rc, out, _ = runner(ssh_argv(cfg, host), probe_script(volume_for(cfg)), CMD_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            continue
        if rc == 0:
            p = parse_probe(out)
            if p:
                p["host"] = host                   # in memory only, never logged or stored
                return p
    return None


# ------------------------------------------------------------------------------------------------ reasons
RULES = (
    ("version quarantined / rolled back", re.compile(r"quarantin|automatic rollback|rolled back|rollback after", re.I)),
    ("attestation / key error", re.compile(r"app.?attest[^\n]*(fail|error|unusable|invalid)|session_proof_failed|"
                                           r"key_cannot_sign|attestation[^\n]*(fail|error)|keychain[^\n]*(fail|error)|"
                                           r"secure enclave[^\n]*(fail|error)", re.I)),
    ("model folder unreadable", re.compile(r"(no such file|permission denied|not permitted|cannot read|unreadable|"
                                           r"failed to (read|open))[^\n]*(model|safetensors|snapshots|blobs|hub)|"
                                           r"(model|safetensors|snapshots|blobs)[^\n]*(no such file|permission denied|"
                                           r"not permitted|unreadable)", re.I)),
)
STARTUP = re.compile(r"App Attest entitlement evidence \(startup\)|provider (starting|started)\b", re.I)
CRASH_WD = re.compile(r"crash-loop|short-uptime|failed starts?", re.I)


def identity_problem(probe):
    """Provider log mentions the identity-key failure, or the newest sandbox-agent signal line is a failure."""
    if IDENTITY_RX.search(probe.get("log") or ""):
        return True
    sig = [l for l in (probe.get("agent") or "").splitlines()
           if IDENTITY_RX.search(l) or "session_established" in l]
    return bool(sig) and "session_established" not in sig[-1]


def classify(log, wdog=""):
    """Likely reasons, most specific first, from the provider.log tail and the watchdog.log tail."""
    text = (log or "") + "\n" + (wdog or "")
    reasons = [name for name, rx in RULES if rx.search(text)]
    if len(STARTUP.findall(log or "")) >= 5 or CRASH_WD.search(wdog or ""):
        reasons.append("crash loop (many restarts)")
    return reasons or ["unknown (provider not running)"]


# ------------------------------------------------------------------------------------------------ state, log, notify
def load_state():
    try:
        d = json.loads(STATE_FILE.read_text())
        if isinstance(d, dict) and isinstance(d.get("macs"), dict):
            if not isinstance(d.get("heal"), dict):
                d["heal"] = {}
            return d
        return {"macs": {}, "heal": {}}
    except (OSError, ValueError):
        return {"macs": {}, "heal": {}}


def save_state(state):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(STATE_FILE.parent), prefix=".provider-watch.")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(state, f, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, STATE_FILE)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def log(msg):
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, "a") as f:
            f.write("%s %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now())), msg))
    except OSError:
        pass


def notify(title, message, key, dedupe_s):
    try:
        subprocess.run([sys.executable, NOTIFY, title, message, "--dedupe-key", key, "--dedupe-s", str(int(dedupe_s))],
                       capture_output=True, timeout=60)
    except Exception:
        pass


def fmt_dur(s):
    s = int(s)
    return "%dh %dm" % (s // 3600, s % 3600 // 60) if s >= 3600 else "%dm" % max(1, s // 60)


# ------------------------------------------------------------------------------------------------ one pass
def observe(name, probe):
    """-> (status, reason): status in ok | down | unreachable."""
    if probe is None:
        return "unreachable", "unreachable over ssh"
    if serving(probe):
        return "ok", ""
    if probe.get("disk") is False:
        return "down", WAITING_DISK + "; " + "; ".join(classify(probe["log"], probe["wdog"]))
    if identity_problem(probe):
        return "down", IDENTITY_REASON
    return "down", "; ".join(classify(probe["log"], probe["wdog"]))


def step(state, name, status, reason, t, notify_fn=notify):
    heal = state.setdefault("heal", {}).setdefault(name, {})
    m = state["macs"].setdefault(name, {})
    if isinstance(m.get("bad_since"), (int, float)) and m["bad_since"] > t + CLOCK_SLACK_S:
        m.pop("bad_since")                        # clock stepped backward
    last = m.get("status")
    if status == "ok":
        if m.get("alerted"):
            dur = fmt_dur(t - m["bad_since"])
            notify_fn("Darkbloom provider recovered: %s" % name,
                      "%s is serving again after %s down." % (name, dur), "provider-watch-recovered-" + name, 60)
        if last != "ok":
            log("%s: ok%s" % (name, " (recovered)" if m.get("bad_since") else ""))
        state["macs"][name] = {"status": "ok"}
        return
    if status != last and not (m.get("alerted") and last in ("down", "unreachable")):
        m["bad_since"] = t                        # a new outage kind restarts the timer unless already alerted
    m.setdefault("bad_since", t)
    if mlx_window_open(t):
        m["bad_since"] = t                        # down on purpose: the outage clock starts when the window closes
    if status != last or reason != m.get("reason"):
        log("%s: %s (%s)" % (name, status, reason))
    m["status"], m["reason"] = status, reason
    identity_held = reason == IDENTITY_REASON and t - heal.get("identity_alert_at", -1e18) < IDENTITY_ALERT_S
    again = reason == IDENTITY_REASON and m.get("alerted") and not identity_held      # still unfixed: remind every 4 h
    if (not m.get("alerted") or again) and t - m["bad_since"] >= DOWN_ALERT_S and not identity_held:
        if reason == IDENTITY_REASON:
            heal["identity_alert_at"] = t
        what = "unreachable over ssh" if status == "unreachable" else "not serving"
        notify_fn("Darkbloom provider: %s %s" % (name, what),
                  "%s has been %s for %s. Likely: %s." % (name, what, fmt_dur(t - m["bad_since"]), reason),
                  ("provider-watch-identity-" if reason == IDENTITY_REASON else "provider-watch-") + name, 3600)
        m["alerted"] = True


def line_epoch(line):
    m = TS_RX.search(line)
    if not m:
        return None
    y, mo, d, hh, mi, ss, tz = m.groups()
    try:
        e = calendar.timegm((int(y), int(mo), int(d), int(hh), int(mi), int(ss)))
    except (ValueError, OverflowError):
        return None
    if tz and tz != "Z":
        sign = 1 if tz[0] == "+" else -1
        z = tz[1:].replace(":", "")
        e -= sign * (int(z[:2]) * 3600 + int(z[2:]) * 60)
    return e


def guard_active(probe, h, t, name="?"):
    """True when the newest guard line is fresh (<= 60 min) and nothing later clears/releases/ends it."""
    last = None
    for l in (probe.get("wdog") or "").splitlines():
        if GUARD_RX.search(l):
            last = None if CLEAR_RX.search(l) else l
    if last is None:
        h.pop("guard_unparsed", None)
        return False
    e = line_epoch(last)
    if e is None:
        tag = "%08x" % (zlib.crc32(last.encode("utf-8", "replace")) & 0xffffffff)
        if h.get("guard_unparsed") != tag:
            h["guard_unparsed"] = tag
            log("%s: guard line in watchdog.log has no parsable timestamp; not treating it as blocking" % name)
        return False
    h.pop("guard_unparsed", None)
    return t - e <= GUARD_FRESH_S


def heal_step(state, name, probe, cfg, runner, t):
    """Track the volume's mounted-since time and, when every condition holds, run `darkbloom restart`. Returns True if run."""
    h = state.setdefault("heal", {}).setdefault(name, {})
    last_probe = h.get("last_probe")
    h["last_probe"] = t
    for k, slack in (("bad_since", 0), ("disk_since", 0), ("ok_since", 0), ("next_at", max(HEAL_BACKOFF_S))):
        if isinstance(h.get(k), (int, float)) and h[k] > t + slack + CLOCK_SLACK_S:      # clock stepped backward
            h.pop(k)
    if isinstance(h.get("restarts"), list):
        h["restarts"] = [x for x in h["restarts"] if isinstance(x, (int, float)) and x <= t + CLOCK_SLACK_S]
    if probe is None or (last_probe is not None and not 0 <= t - last_probe <= HEAL_GAP_S):
        h.pop("disk_since", None)                      # e.g. a reboot in the gap: the old times prove nothing
        h.pop("bad_since", None)
    if mlx_window_open(t):
        h.pop("bad_since", None)                       # down on purpose: the outage clock starts when the window closes
        return False
    if probe is None:                                  # unreachable: nothing known, nothing to do
        return False
    if serving(probe):
        h.pop("bad_since", None)
        h.setdefault("ok_since", t)
        if t - h["ok_since"] >= OK_RESET_S:
            h["attempt"] = 0
    else:
        h.pop("ok_since", None)
        h.setdefault("bad_since", t)
    if probe.get("disk") is True:
        h.setdefault("disk_since", t)
    elif probe.get("disk") is False:
        h.pop("disk_since", None)
        return False                                   # waiting for disk: never restart
    if serving(probe) or probe.get("disk") is not True:
        return False
    if not heal_enabled():
        return False
    if t - h.get("disk_since", t) < HEAL_MOUNT_MIN_S or t - h.get("bad_since", t) < HEAL_OUTAGE_MIN_S:
        return False
    if identity_problem(probe) or guard_active(probe, h, t, name):
        return False
    recent = [x for x in h.get("restarts", []) if t - x < HEAL_WINDOW_S]
    h["restarts"] = recent
    if len(recent) >= HEAL_MAX or t < h.get("next_at", 0):
        return False
    n = h.get("attempt", 0)
    before = {k: h.get(k) for k in ("attempt", "next_at")}
    h["attempt"] = n + 1
    h["restarts"].append(t)
    h["next_at"] = t + HEAL_BACKOFF_S[min(n, len(HEAL_BACKOFF_S) - 1)]
    try:                                               # the record must be on disk BEFORE the restart runs
        save_state(state)
    except Exception as e:
        h["restarts"].pop()
        for k, v in before.items():
            if v is None:
                h.pop(k, None)
            else:
                h[k] = v
        log("%s: heal: cannot save state (%s); not restarting" % (name, type(e).__name__))
        return False
    log("%s: heal: darkbloom restart (attempt %d)" % (name, n + 1))
    try:
        argv = ["bash", "-s"] if cfg is None else ssh_argv(cfg, probe["host"])
        runner(argv, RESTART_SCRIPT, CMD_TIMEOUT_S)
    except Exception:
        pass
    return True


def main(runner=run, peers=None):
    t = now()
    state = load_state()
    targets = []
    if not E("PW_NO_LOCAL"):
        targets.append((LOCAL_NAME, None))
    peers_ok = True
    if peers is None:
        try:
            peers = json.loads(PEERS_FILE.read_text())
            if not isinstance(peers, list):
                raise ValueError("not a list")
        except (OSError, ValueError):
            peers, peers_ok = [], False
    targets += [(p["name"], p) for p in peers if isinstance(p, dict) and isinstance(p.get("name"), str)]
    for name, cfg in targets:
        probe = probe_local(runner) if cfg is None else probe_peer(cfg, runner)
        status, reason = observe(name, probe)
        step(state, name, status, reason, t)
        heal_step(state, name, probe, cfg, runner, t)
    if peers_ok:                                  # unreadable peers.json: keep every peer's state (restart cap, backoff)
        state.pop("peers_unreadable", None)
        for gone in set(state["macs"]) - {n for n, _ in targets}:
            del state["macs"][gone]
        for gone in set(state.get("heal", {})) - {n for n, _ in targets}:
            del state["heal"][gone]
    elif not state.get("peers_unreadable"):
        state["peers_unreadable"] = t
        log("peers file %s unreadable; peers not probed, their state kept" % PEERS_FILE)
        notify("Darkbloom provider watch: peers unreadable", "%s cannot be read; only this Mac is watched." % PEERS_FILE,
               "provider-watch-peers-file", 3600)
    save_state(state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
