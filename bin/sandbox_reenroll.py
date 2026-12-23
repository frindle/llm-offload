"""sandbox_reenroll -- automatic re-enroll recovery for the Darkbloom Sandbox add-on, called from sandbox-watch.py's tick.

Failure (2026-12-01): after a reboot the App Attest key stops signing. agent.log shows `session_proof_failed ...
key_cannot_sign`, then `app_attest_key_unusable`, and no session; restarting the agent never helps. The only fix is
the installer: `darkbloom sandbox setup --yes --no-browser --linux-slots L --macos-slots M`, which prints a device
link that the owner must approve in a browser, then enrolls the Mac as a new host and restarts the agent.

Per Mac (Ingen locally, the Studios over ssh) one `Reenroller.step()` per 60 s tick:
  detect   app_attest_key_unusable after the last agent_starting/enrollment_finished and no session_established
           after that point, held for >= HOLD_S across ticks (reset when a session appears)
  launch   setup detached (nohup, all fds redirected) with the slots passed through, output to
           ~/.darkbloom/sandbox-reenroll.log on that Mac; one at a time per Mac (pgrep on that Mac)
  notify   the device link once per code; success once; slot mismatch / daily cap / stuck alerts
  retry    setup exited without "Enrolled": new try after COOLDOWN_S, at most MAX_TRIES per 24 h per Mac
Never: --force, `darkbloom start`, io.darkbloom.provider, report/uninstall/pause. Studios get read-only commands
plus the one detached setup launch. Scripts go to `/bin/zsh -s` on stdin (ssh joins argv, so never as arguments).
"""
import json
import os
import re
import subprocess
import time

HOLD_S = 300
COOLDOWN_S = 30 * 60
MAX_TRIES = 6
WINDOW_S = 24 * 3600
ENROLLED_WAIT_S = 20 * 60     # enrolled but still no session after this long: alert
RUN_MARKER_S = 600
LOG_TAIL = 524288

PROBE = r"""
echo "@@RUNNING"; pgrep -f 'darkbloom sandbox setup' >/dev/null 2>&1 && echo yes || echo no
printf "\\n@@AGENTJSON\\n"; cat ~/DarkbloomSandbox/agent/agent.json 2>/dev/null
printf "\\n@@LOG\\n"; tail -c %d ~/DarkbloomSandbox/agent/agent.log 2>/dev/null
printf "\\n@@REENROLL\\n"; cat ~/.darkbloom/sandbox-reenroll.log 2>/dev/null
printf "\\n@@ENROLLJSON\\n"; cat ~/DarkbloomSandbox/agent/enroll.json 2>/dev/null
printf "\\n@@STATUS\\n"; cat ~/DarkbloomSandbox/agent/status.json 2>/dev/null
printf "\\n@@CLAIM\\n"
if [ -e ~/.darkbloom/sandbox-healer.json ] || [ -L ~/.darkbloom/sandbox-healer.json ]; then
  if [ -f ~/.darkbloom/sandbox-healer.json ] && [ -r ~/.darkbloom/sandbox-healer.json ]; then
    n=$(head -c 65537 ~/.darkbloom/sandbox-healer.json | wc -c)
    if [ "$n" -gt 65536 ]; then echo "@@CLAIMERR"
    else head -c 65537 ~/.darkbloom/sandbox-healer.json | LC_ALL=C tr '\r' '\n' | LC_ALL=C sed 's/^@@/ @@/'; fi
  else echo "@@CLAIMERR"; fi
else echo "@@CLAIMNONE"; fi
printf "\\n@@END\\n"
""" % LOG_TAIL

LAUNCH = r"""
if pgrep -f 'darkbloom sandbox setup' >/dev/null 2>&1; then echo BUSY; exit 0; fi
mkdir -p ~/.darkbloom
nohup ~/.darkbloom/bin/darkbloom sandbox setup --yes --no-browser --linux-slots %d --macos-slots %d \
  > ~/.darkbloom/sandbox-reenroll.log 2>&1 < /dev/null &
disown 2>/dev/null
echo LAUNCHED
"""

# Drift fix (no enroll, no approval): the same agent.json edit + agent restart that ~/.darkbloom/sandbox-slots.sh uses on
# Ingen. Only with 0 jobs and a fresh status.json. Prints APPLIED | JOBS | STALE | BUSY | ERROR.
# (used with % (linux, macos): literal percent signs must be doubled)
FIXSLOTS = r"""
R=$HOME/DarkbloomSandbox; B=$R/app/DarkbloomSandbox.app/Contents/MacOS/darkbloom-sandbox
CFG=$R/agent/agent.json; JOB=gui/$(id -u)/io.darkbloom.sandbox.agent
if pgrep -f 'darkbloom sandbox setup' >/dev/null 2>&1; then echo BUSY; exit 0; fi
st=$(/usr/bin/python3 -c 'import json,os,sys,time; p=sys.argv[1]; print(int(json.load(open(p)).get("jobs_running",0)), int(time.time()-os.path.getmtime(p)))' $R/agent/status.json 2>/dev/null)
read -r jobs age <<<"$st"
case "$jobs" in (*[!0-9]*|"") echo STALE; exit 0;; esac
[ "$jobs" -ne 0 ] && { echo JOBS; exit 0; }
case "$age" in (*[!0-9]*|"") echo STALE; exit 0;; esac
[ "$age" -gt 300 ] && { echo STALE; exit 0; }
/usr/bin/python3 - "$CFG" %d %d <<'EOFJ' || { echo ERROR; exit 0; }
import json, os, sys, tempfile
path, linux, mac = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
cfg = json.load(open(path))
if linux + mac == 0 or min(linux, mac) < 0:
    sys.exit("need at least one platform")
for plat, n in (("linux_arm64", linux), ("macos_arm64", mac)):
    if n == 0:
        cfg["workers"].pop(plat, None)       # the agent rejects slots 0: zero means no workers entry
        if plat == "linux_arm64":            # as the 1.4.2 installer writes it: agent sessions keep only their macOS images
            (cfg.get("agent_sessions") or {}).pop("images_root", None)
    elif plat in cfg["workers"]:
        cfg["workers"][plat]["slots"] = n
    else:
        sys.exit("no workers entry for " + plat)
disks = cfg.get("disks") or []
if disks:
    if len(disks) != 1:
        sys.exit("not splitting slots across several disks")
    disks[0]["linux_slots"] = linux
    disks[0]["macos_slots"] = mac
mode = os.stat(path).st_mode & 0o7777
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".agent.json.")
try:
    with os.fdopen(fd, "w") as fh:
        json.dump(cfg, fh, indent=2); fh.write("\n")
    os.chmod(tmp, mode); os.replace(tmp, path)
except BaseException:
    os.unlink(tmp); raise
EOFJ
pid=$(pgrep -f "^$B agent " | head -1)
if [ -n "$pid" ]; then
  pkill -TERM -f "^$B agent "
  for i in {1..30}; do kill -0 "$pid" 2>/dev/null || break; sleep 1; done
  kill -0 "$pid" 2>/dev/null && { echo ERROR; exit 0; }
fi
launchctl kickstart "$JOB" >/dev/null 2>&1
for i in {1..60}; do new=$(pgrep -f "^$B agent " | head -1); [ -n "$new" ] && [ "$new" != "$pid" ] && { echo APPLIED; exit 0; }; sleep 1; done
echo ERROR
"""

DESIRED_PATH = os.path.join(os.path.dirname(os.path.realpath(__file__)), "sandbox_desired.json")
DRIFT_COOLDOWN_S = 30 * 60

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
LINK_RE = re.compile(r"(https?://\S+/device\?code=([A-Za-z0-9-]+))")
ENROLLED_RE = re.compile(r"(?m)^\W*Enrolled\b")


# ---------------------------------------------------------------- pure parsing
def parse_probe(text):
    """Splits the PROBE output into sections. Returns None if the output is not complete."""
    if not text or "@@END" not in text:
        return None
    sec, cur, claim_on = {}, None, False
    for ln in text.split("\n"):
        key = ln[2:].strip() if ln.startswith("@@") else None
        if key in ("CLAIMNONE", "CLAIMERR") and not claim_on:
            key = None                      # honoured only after the probe's own @@CLAIM marker, never from earlier output
        if key == "CLAIM":
            claim_on = True
            sec.pop("CLAIMNONE", None)      # a forged copy earlier in the log must not survive the real marker
            sec.pop("CLAIMERR", None)
        if key is not None:
            cur = key
            sec[cur] = []
        elif cur:
            sec[cur].append(ln)
    out = {k: "\n".join(v) for k, v in sec.items()}
    out["RUNNING"] = out.get("RUNNING", "").strip() == "yes"
    return out


HEALERS = ("bin", "ledger", "bloomgauge")


CLAIM_NAMES = "healer claim names "


def healer_claim(f):
    """(ok, why) from a parsed probe: may this tool act on the Mac? The claim file is ~/.darkbloom/sandbox-healer.json
    {"healer": "bin"|"ledger"|"bloomgauge"}. No claim file (or a probe without the section): ok, today's behaviour.
    Claim `bin`: ok. Another healer, or an unreadable / invalid claim: not ok (fail closed), `why` says which."""
    if "CLAIM" not in f:
        return True, ""
    if "CLAIMNONE" in f and not f["CLAIM"].strip():     # only when it is the whole section (the probe escapes file lines)
        return True, ""
    if "CLAIMERR" in f:
        return False, "healer claim unreadable"
    try:
        healer = json.loads(f["CLAIM"])["healer"]
    except (ValueError, KeyError, TypeError):
        return False, "healer claim invalid"
    if healer == "bin":
        return True, ""
    if healer in HEALERS:
        return False, CLAIM_NAMES + healer
    return False, "healer claim invalid (healer=%r)" % (healer,)


def log_state(text):
    """{'bad': bool, 'healthy': bool} from an agent.log tail (no timestamps: line order only).
    Segment starts at the last agent_starting / enrollment_finished."""
    lines = text.splitlines()
    start = 0
    for i, ln in enumerate(lines):
        if " agent_starting " in ln or " enrollment_finished " in ln:
            start = i
    seg = lines[start:]
    bad_i = [i for i, ln in enumerate(seg) if "app_attest_key_unusable" in ln]
    ok_i = [i for i, ln in enumerate(seg) if " session_established " in ln]
    last_bad, last_ok = (bad_i or [-1])[-1], (ok_i or [-1])[-1]
    return {"bad": last_bad > last_ok, "healthy": last_ok > last_bad}


def parse_slots(agent_json_text):
    """(linux, macos) from agent.json workers.*.slots, or None."""
    try:
        w = json.loads(agent_json_text)["workers"]
        lin = int(w["linux_arm64"]["slots"]) if "linux_arm64" in w else 0   # missing platform = 0 slots
        mac = int(w["macos_arm64"]["slots"]) if "macos_arm64" in w else 0
        if lin < 0 or mac < 0 or lin + mac == 0:
            return None
        return lin, mac
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def load_desired(path=None):
    """{mac name: (linux, macos)} from sandbox_desired.json. Entries without integer linux+macos (Ingen: slots are
    dynamic, managed by sandbox-slots.sh) are not enforced."""
    try:
        raw = json.loads(open(path or DESIRED_PATH).read())
    except (OSError, ValueError):
        return {}
    out = {}
    for name, v in (raw.get("macs") or {}).items():
        try:
            lin, mac = int(v["linux"]), int(v["macos"])
        except (KeyError, TypeError, ValueError):
            continue
        if lin >= 0 and 0 <= mac <= 2 and lin + mac > 0:
            out[name] = (lin, mac)
    return out


def drift(desired, cur):
    """The (linux, macos) to apply when live slots `cur` differ from `desired`; None when equal or either is unknown."""
    if not desired or not cur:
        return None
    return tuple(desired) if tuple(desired) != tuple(cur) else None


def parse_jobs(status_text):
    """jobs_running from status.json text, or None."""
    try:
        return int(json.loads(status_text)["jobs_running"])
    except (ValueError, KeyError, TypeError):
        return None


def enroll_link(text):
    """The live approval link from the agent's enroll.json while it waits for approval, else ''."""
    try:
        d = json.loads(text or "")
    except ValueError:
        return ""
    if not isinstance(d, dict) or d.get("state") != "waiting_for_approval":
        return ""
    return str(d.get("verification_uri_complete") or "")


def parse_reenroll_log(text):
    text = ANSI_RE.sub("", text or "")
    links = []
    for m in LINK_RE.finditer(text):
        if m.group(2) not in [c for c, _ in links]:
            links.append((m.group(2), m.group(1)))
    return {"links": links, "enrolled": bool(ENROLLED_RE.search(text))}


# ---------------------------------------------------------------- targets
class Target:
    """One Mac. `runner(script) -> stdout` executes a zsh script on it (stdin to `/bin/zsh -s`)."""
    def __init__(self, name, label, runner, local=False):
        self.name, self.label, self.runner, self.local = name, label, runner, local

    def fetch(self):
        try:
            return parse_probe(self.runner(PROBE))
        except Exception:
            return None

    def fix_slots(self, linux, macos):
        out = self.runner(FIXSLOTS % (int(linux), int(macos)))
        for w in ("APPLIED", "JOBS", "STALE", "BUSY"):
            if w in out:
                return w
        return "ERROR"

    def launch(self, linux, macos):
        out = self.runner(LAUNCH % (int(linux), int(macos)))
        return "BUSY" if "BUSY" in out else ("LAUNCHED" if "LAUNCHED" in out else "ERROR")


def local_runner(script, run=subprocess.run):
    # New session: launchd kills a StartInterval job's whole process group when the tick exits (no
    # AbandonProcessGroup in com.example.sandbox-watch.plist), which would take the detached setup with it.
    r = run(["/bin/zsh", "-s"], input=script, capture_output=True, text=True, timeout=60, start_new_session=True)
    return r.stdout


def ssh_argv(peer, host):
    argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-o", "IdentitiesOnly=yes"]
    if peer.get("key"):
        argv += ["-i", os.path.expanduser(peer["key"])]
    if peer.get("host_key_alias"):
        argv += ["-o", "HostKeyAlias=" + peer["host_key_alias"]]
    return argv + ["%s@%s" % (peer.get("user", ""), host), "/bin/zsh", "-s"]


def make_ssh_runner(peer, run=subprocess.run):
    def runner(script):
        err = None
        for host in peer.get("hosts") or []:
            try:
                r = run(ssh_argv(peer, host), input=script, capture_output=True, text=True, timeout=90)
            except (subprocess.TimeoutExpired, OSError) as e:
                err = e
                continue
            if r.returncode == 255:      # ssh itself failed: try the next host
                err = RuntimeError("ssh failed")
                continue
            return r.stdout
        raise RuntimeError("unreachable: %s" % err)
    return runner


def real_targets(peers_path=None, run=subprocess.run):
    ts = [Target("ingen", "Ingen", local_runner, local=True)]
    try:
        peers = json.loads(open(os.path.expanduser(peers_path or "~/.config/model-pool/peers.json")).read())
    except (OSError, ValueError):
        peers = []
    labels = {"sorna": "Isla Sorna", "nublar": "Isla Nublar"}
    for p in peers:
        if p.get("name") in labels:
            ts.append(Target(p["name"], labels[p["name"]], make_ssh_runner(p, run)))
    return ts


# ---------------------------------------------------------------- the state machine
class Reenroller:
    """step(now) once per tick. `notify(title, message, url=None, dedupe_key=None)`; `marker` = (set_fn, clear_fn,
    read_fn) hooks for the local watcher's maintenance marker (read_fn() -> truthy when a foreign marker is active)."""
    def __init__(self, targets, state, notify, marker_active=None, set_run_marker=None, clear_run_marker=None,
                 out=print, desired=None):
        self.desired = desired or {}
        self.targets, self.state, self.notify = targets, state, notify
        self.marker_active = marker_active or (lambda: False)
        self.set_run_marker = set_run_marker or (lambda: None)
        self.clear_run_marker = clear_run_marker or (lambda: None)
        self.out = out

    def step(self, now, dry_run=False):
        root = self.state.setdefault("reenroll", {})
        for t in self.targets:
            try:
                self._one(t, root.setdefault(t.name, {}), now, dry_run)
            except Exception as e:                     # one Mac must never break the others or the tick
                self.out("reenroll[%s]: error: %s" % (t.name, e))

    def _alert(self, t, st, key, title, msg, dry_run, url=None, dedupe_s=86400):
        if dry_run:
            return
        self.notify(title, msg, url=url, dedupe_key="sandbox-reenroll-%s-%s" % (t.name, key))

    def _one(self, t, st, now, dry_run):
        f = t.fetch()
        if f is None:
            self.out("reenroll[%s]: unreachable or incomplete probe, skipped" % t.name)
            return
        ok, why = healer_claim(f)
        if not ok:      # another healer owns this Mac (or the claim is unusable): no detect, launch or drift fix
            st.pop("bad_since", None)           # time spent skipped must not count toward HOLD_S
            if why.startswith(CLAIM_NAMES):     # handed over: state from before must not survive a flip back.
                had_run = st.pop("run", None)   # An unusable claim (maybe mid-rewrite) keeps it: one bad tick
                st.pop("bad_since", None)       # must not end our own run tracking.
                if had_run and t.local and not dry_run:
                    self.clear_run_marker()
            if st.get("skip_why") != why:       # log on change only: the log file is never rotated
                st["skip_why"] = why
                self.out("reenroll[%s]: skipped, %s (only a claim of bin, or none, lets ~/bin act)" % (t.name, why))
            return
        st.pop("skip_why", None)
        ls = log_state(f.get("LOG", ""))
        cur = parse_slots(f.get("AGENTJSON", ""))
        run = st.get("run")
        st["tries"] = [x for x in st.get("tries", []) if now - x < WINDOW_S]

        if ls["healthy"] and not run:
            st.pop("bad_since", None)
            want = self.desired.get(t.name)
            if want:
                st["good_slots"] = list(want)
            elif cur and sum(cur) > 0:
                st["good_slots"] = list(cur)
            if not st["tries"]:
                st.pop("cap_alerted", None)
            self._drift(t, st, f, cur, now, dry_run)
            return

        if run:
            self._active_run(t, st, run, f, ls, cur, now, dry_run)
            return

        # --- detection, no run in flight
        if not ls["bad"]:
            st.pop("bad_since", None)
            return
        st.setdefault("bad_since", now)
        held = now - st["bad_since"]
        if held < HOLD_S:
            self.out("reenroll[%s]: app_attest_key_unusable seen, holding (%d/%d s)" % (t.name, held, HOLD_S))
            return
        if self.marker_active():
            self.out("reenroll[%s]: held by maintenance marker" % t.name)
            return
        if f["RUNNING"]:
            self.out("reenroll[%s]: a darkbloom sandbox setup is already running there, not starting another" % t.name)
            return
        last = max([x for x in (st.get("last_try"), st.get("last_fail")) if x] or [0])
        if len(st["tries"]) >= MAX_TRIES:
            self.out("reenroll[%s]: daily cap (%d) reached" % (t.name, MAX_TRIES))
            if not st.get("cap_alerted"):
                st["cap_alerted"] = now
                self._alert(t, st, "cap", "Sandbox re-enroll gave up: " + t.label,
                            "%s: %d re-enroll tries in 24 h did not work (code expired or error). Automatic recovery is "
                            "paused for this Mac; check ~/.darkbloom/sandbox-reenroll.log there and run "
                            "`~/.darkbloom/bin/darkbloom sandbox setup --yes --no-browser` by hand." % (t.label, MAX_TRIES),
                            dry_run)
            return
        if last and now - last < COOLDOWN_S:
            self.out("reenroll[%s]: cooldown, next try in %d min" % (t.name, (COOLDOWN_S - (now - last)) // 60 + 1))
            return
        lg = st.get("good_slots")
        # Ingen's slot count is dynamic (sandbox-slots.sh): pass the current values. Studios: last known good first.
        want = self.desired.get(t.name)      # the desired file always wins, on every setup we start
        if want:
            slots = tuple(want)
        else:
            slots = (cur or (tuple(lg) if lg else None)) if t.local else ((tuple(lg) if lg else None) or cur)
        if not slots:
            self.out("reenroll[%s]: no slot values known (agent.json unreadable), not starting" % t.name)
            return
        if dry_run:
            self.out("reenroll[%s]: would start setup with linux=%d macos=%d" % (t.name, slots[0], slots[1]))
            return
        res = t.launch(slots[0], slots[1])
        st["tries"].append(now)
        st["last_try"] = now
        self.out("reenroll[%s]: launch -> %s (linux=%d macos=%d, try %d/%d in 24 h)" %
                 (t.name, res, slots[0], slots[1], len(st["tries"]), MAX_TRIES))
        if res == "LAUNCHED":
            st["run"] = {"launched_at": now, "slots": list(slots), "codes": [], "enrolled": False}
            if t.local:
                self.set_run_marker()
        else:
            st["last_fail"] = now

    def _drift(self, t, st, f, cur, now, dry_run):
        """Ready Mac whose live slots differ from the desired file: re-apply (same marker, cooldown and daily cap)."""
        want = drift(self.desired.get(t.name), cur)
        if not want:
            st.pop("drift_alerted", None)
            return
        dt = st["drift_tries"] = [x for x in st.get("drift_tries", []) if now - x < WINDOW_S]
        tag = "linux %d / macos %d, want linux %d / macos %d" % (cur[0], cur[1], want[0], want[1])
        if self.marker_active():
            self.out("reenroll[%s]: slots drift (%s), held by maintenance marker" % (t.name, tag))
            return
        if f["RUNNING"]:
            self.out("reenroll[%s]: slots drift (%s), setup running, waiting" % (t.name, tag))
            return
        if dry_run:
            self.out("reenroll[%s]: would fix slots drift (%s)" % (t.name, tag))
            return
        if len(dt) >= MAX_TRIES:
            self._drift_alert(t, st, now, "gave up after %d tries in 24 h" % MAX_TRIES, tag)
            return
        last = st.get("drift_last")
        if last and now - last < DRIFT_COOLDOWN_S:
            self.out("reenroll[%s]: slots drift (%s), cooldown" % (t.name, tag))
            return
        jobs = parse_jobs(f.get("STATUS", ""))
        if jobs is None or jobs > 0:             # never restart the agent under a running job
            self.out("reenroll[%s]: slots drift (%s), waiting for 0 jobs (jobs=%s)" % (t.name, tag, jobs))
            return
        res = t.fix_slots(*want)
        if res in ("JOBS", "STALE", "BUSY"):     # not attempted: does not count as a try
            self.out("reenroll[%s]: slots drift fix deferred: %s" % (t.name, res))
            return
        dt.append(now)
        st["drift_last"] = now
        self.out("reenroll[%s]: slots drift fix (%s) -> %s (try %d/%d in 24 h)" % (t.name, tag, res, len(dt), MAX_TRIES))
        if res != "APPLIED":
            self._drift_alert(t, st, now, "the fix failed (%s)" % res, tag)

    def _drift_alert(self, t, st, now, why, tag):
        if st.get("drift_alerted"):
            return
        st["drift_alerted"] = now
        self._alert(t, st, "drift", "Sandbox settings drifted: " + t.label,
                    "%s: slots %s; %s. Check ~/DarkbloomSandbox/agent/agent.json there." % (t.label, tag, why), False)

    def _active_run(self, t, st, run, f, ls, cur, now, dry_run):
        # setup block-buffers stdout into the log, so its link lands there only when setup exits (12-20: six
        # Sorna runs expired unseen); the agent writes the same link to enroll.json live
        rl = parse_reenroll_log(f.get("REENROLL", "") + "\n" + enroll_link(f.get("ENROLLJSON")))
        if t.local:
            self.set_run_marker()
        for code, url in rl["links"]:
            if code not in run["codes"]:
                run["codes"].append(code)
                self._alert(t, st, "link-" + code, "Approve %s in your browser" % t.label,
                            "%s needs to be re-enrolled (App Attest key stopped signing). Open the link, check the Mac "
                            "shown, press Approve. Code %s. Slots will be restored to linux %d / macos %d." %
                            (t.label, code, run["slots"][0], run["slots"][1]), dry_run, url=url)
        if rl["enrolled"] and not run["enrolled"]:
            run["enrolled"] = True
            run["enrolled_at"] = now
        if run["enrolled"] and ls["healthy"]:
            msg = "%s re-enrolled and has a session again." % t.label
            if cur and tuple(cur) != tuple(run["slots"]):
                msg += (" Slots are linux %d / macos %d, not the linux %d / macos %d that were passed: check them." %
                        (cur[0], cur[1], run["slots"][0], run["slots"][1]))
                title = "Sandbox re-enrolled, slots differ: " + t.label
            else:
                msg += " Slots restored to linux %d / macos %d." % tuple(run["slots"])
                title = "Sandbox re-enrolled: " + t.label
            self._alert(t, st, "done-%d" % run["launched_at"], title, msg, dry_run)
            self.out("reenroll[%s]: success" % t.name)
            if self.desired.get(t.name):
                st["good_slots"] = list(self.desired[t.name])
            elif cur and sum(cur) > 0:
                st["good_slots"] = list(cur)
            for k in ("run", "bad_since", "last_fail", "cap_alerted"):
                st.pop(k, None)
            if t.local:
                self.clear_run_marker()
            return
        if f["RUNNING"]:
            self.out("reenroll[%s]: setup running, %d link(s) sent" % (t.name, len(run["codes"])))
            return
        # the setup process is gone
        if not run["enrolled"]:
            self.out("reenroll[%s]: setup exited without Enrolled, retry after cooldown" % t.name)
            st["last_fail"] = now
            st.pop("run")
            st.pop("bad_since", None)
            if t.local:
                self.clear_run_marker()
            return
        if now - run.get("enrolled_at", now) > ENROLLED_WAIT_S:
            self._alert(t, st, "nosession-%d" % run["launched_at"], "Sandbox re-enrolled but no session: " + t.label,
                        "%s enrolled but still has no session after %d min. Check agent.log there." %
                        (t.label, ENROLLED_WAIT_S // 60), dry_run)
            st.pop("run")
            st.pop("bad_since", None)
            if t.local:
                self.clear_run_marker()
