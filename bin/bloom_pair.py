#!/usr/bin/env python3
"""Pair two Mac Studios for a big Darkbloom model, and take them apart again (library behind `bloom-mode`).

Roles: a leader (sorna) and a follower (nublar), reached over ssh from the queue Mac. Nothing here runs
darkbloom on THIS Mac. Day to day only:
  big   BloomGauge Manager off on both Studios, `darkbloom cluster local <model> --bind <ip>` on the
        leader, wait until the pair serves, save the leader's API address + key (0600) for the queue.
  solo  `darkbloom cluster stop` on the leader (then per Mac `--local-only` if a Mac is still up), then the
        Manager back on for both Studios. Never `darkbloom start --model`: BloomGauge picks each Mac's model.
  status  solo | big | switching | broken, with per-Mac details.
Pairing itself (`darkbloom cluster` at each Mac's own screen, sorna first) is a one-time owner step; a Mac
that is not paired makes `big` stop before touching anything.

The BloomGauge key never leaves a Mac: it is read inside a script sent over ssh stdin and used against that
Mac's 127.0.0.1:8765. Any failed step in `big` rolls back to solo with the Managers on.

Config: ~/.config/model-pool/cluster.json (env BPAIR_CONFIG). State/log/lock/api files live in
~/.ollama-dispatch (env BPAIR_HOME). Fakes for tests: BPAIR_SSH (a program called `<prog> <mac name> bash -s`
with the script on stdin), BPAIR_DARKBLOOM (local darkbloom for the catalog), BPAIR_NOW (clock)."""
import fcntl
import getpass
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HOME = Path.home()
SSH_OPTS = ["-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
DEFAULTS = {
    "leader": "sorna", "follower": "nublar",
    "macs": {},                      # name -> {hosts:[...], user, key, host_key_alias, ram_gb, bind_ip, darkbloom, store}
    "store_dir_name": "darkbloom-cluster-models",
    "api_access": "direct",          # direct: the leader binds its Thunderbolt address; tunnel: ssh -L from here
    "manager_changes_per_hour": 6,   # BloomGauge limit per Mac
    "serve_timeout_s": 900, "poll_s": 10, "step_timeout_s": 600,
    "model": None,                   # default pair-only model id; the CLI --model wins
    "huge": {                        # `bloom-mode huge` (exo across the Macs), see do_huge
        "exo_config": None,          # exo-cluster config (default: env EXO_CLUSTER_CONFIG or ~/.config/model-pool/exo.json)
        "allow_two_node": False,     # False: any exo.json node with host null means "not ready" (exit 3)
        "models": [],                # exo model ids (org/name) that only the exo cluster serves (queue routes them to exo)
        "hf_cache": "~/.cache/huggingface/hub",   # default HF cache on a node (a node's own hf_cache wins)
        "stage_mode": "link",        # link (symlinks) | clone (cp -c); there is no byte-copy mode
        "sharding": "Pipeline", "instance_meta": "MlxRing",   # exo defaults; Tensor + MlxJaccl needs RDMA
        "up_wait_s": 120, "place_timeout_s": 1800,
    },
    "lease": {                       # queue cluster lease thresholds (cluster_lease.py) and the deadman guard
        "min_jobs": 2,               # pair when this many pair-only jobs are waiting ...
        "oldest_wait_s": 1800,       # ... or the oldest has waited this long
        "idle_gap_s": 600,           # go solo after this long with no pair-only job running or waiting
        "max_window_s": 7200,        # never stay paired longer than this
        "lease_ttl_s": 600,          # guard: heartbeat older than this + dead daemon = hand back
        "cooldown_s": 900,           # after going solo, wait this long before pairing again
    },
}


def now():
    return float(os.environ.get("BPAIR_NOW") or time.time())


def home_dir():
    p = Path(os.environ.get("BPAIR_HOME") or HOME / ".ollama-dispatch")
    p.mkdir(parents=True, exist_ok=True)
    return p


def load_config(path=None):
    p = Path(path or os.environ.get("BPAIR_CONFIG") or HOME / ".config" / "model-pool" / "cluster.json")
    cfg = json.loads(json.dumps(DEFAULTS))
    try:
        user = json.loads(p.read_text())
    except (OSError, ValueError):
        user = {}
    if isinstance(user, dict):
        cfg.update({k: v for k, v in user.items() if k not in ("macs", "lease", "huge")})
        if isinstance(user.get("huge"), dict):
            cfg["huge"].update(user["huge"])
        if isinstance(user.get("lease"), dict):
            cfg["lease"].update(user["lease"])
        cfg["macs"] = user.get("macs") if isinstance(user.get("macs"), dict) else {}
    return cfg


def control_mode(home=None):
    """off | shadow | on for the queue's cluster lease (default off). Env QUEUE_CLUSTER_CONTROL, else the first
    word of ~/.ollama-dispatch/cluster-control.mode; the kill file cluster-control.off forces off."""
    base = Path(home) if home else home_dir()
    if (base / "cluster-control.off").exists():
        return "off"
    v = (os.environ.get("QUEUE_CLUSTER_CONTROL") or "").strip().lower()
    if not v:
        try:
            v = (base / "cluster-control.mode").read_text().split()[0].lower()
        except (OSError, IndexError):
            v = ""
    return v if v in ("off", "shadow", "on") else "off"


def lease_path():
    return home_dir() / "cluster-lease.json"


def lease_load():
    try:
        d = json.loads(lease_path().read_text())
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def lease_save(d):
    p = lease_path()
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, sort_keys=True))
    os.replace(tmp, p)


def lease_clear():
    try:
        lease_path().unlink()
    except OSError:
        pass


def mac(cfg, role):
    name = cfg[role]
    m = dict(cfg["macs"].get(name) or {})
    m["name"] = name
    m["role"] = role
    return m


# ------------------------------------------------------------------ log, state, lock
def log(msg, **kv):
    row = {"at": round(now(), 1), "msg": msg, **kv}
    try:
        with open(home_dir() / "bloom-pair.log", "a") as f:
            f.write(json.dumps(row, sort_keys=True) + "\n")
    except OSError:
        pass
    print("[bloom-mode] " + msg + ("  " + json.dumps(kv, sort_keys=True) if kv else ""), file=sys.stderr)


def state_load():
    try:
        s = json.loads((home_dir() / "bloom-pair.json").read_text())
        return s if isinstance(s, dict) else {}
    except (OSError, ValueError):
        return {}


def state_save(s):
    p = home_dir() / "bloom-pair.json"
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(s, indent=1, sort_keys=True))
    os.replace(tmp, p)


class Lock:
    """Exclusive non-blocking flock; `held` is False when another run has it."""
    def __init__(self):
        self.path = home_dir() / "bloom-pair.lock"
        self.f = None
        self.held = False

    def __enter__(self):
        self.f = open(self.path, "w")
        try:
            fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.held = True
        except OSError:
            self.held = False
        return self

    def __exit__(self, *a):
        if self.held:
            fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()


def lock_busy():
    with Lock() as lk:
        return not lk.held


# ------------------------------------------------------------------ Autopilot gate
def autopilot_enrolled(m):
    """Is that Mac enrolled in Darkbloom Autopilot? True / False / None (cannot tell). Runs darkbloom_autopilot's own
    check on the Mac (its source goes over the same ssh stdin; python3 there, no files written)."""
    try:
        src = (Path(__file__).resolve().parent / "darkbloom_autopilot.py").read_text()
    except OSError:
        return None
    rc, out, err = run_on(m, PATH_FIX + _enrolled_script(src), 60)
    return _enrolled_answer(out) if rc == 0 else None


def _enrolled_script(src):
    return ("python3 - <<'AP_PY_EOF'\n" + src + "\n_r = enrolled()\n"
            "print('AUTOPILOT=' + ('1' if _r is True else '0' if _r is False else '?'))\nAP_PY_EOF\n")


def _enrolled_answer(out):
    lines = [ln.strip() for ln in (out or "").splitlines() if ln.strip().startswith("AUTOPILOT=")]
    return {"AUTOPILOT=1": True, "AUTOPILOT=0": False}.get(lines[-1]) if lines else None


AP_REFUSED_NAME = "bloom-pair-autopilot-refused.json"


def autopilot_note_refusal(why):
    """Remember a refused pairing so the queue's lease hook does not respawn it every tick (cluster_lease)."""
    try:
        (home_dir() / AP_REFUSED_NAME).write_text(json.dumps({"at": now(), "why": why}))
    except OSError:
        pass


def autopilot_refused_recent(window_s=900.0):
    """-> the refusal reason when a pairing was refused for Autopilot less than window_s ago, else None."""
    try:
        d = json.loads((home_dir() / AP_REFUSED_NAME).read_text())
        return d.get("why") or "autopilot" if now() - float(d.get("at") or 0) < window_s else None
    except (OSError, ValueError, TypeError):
        return None


def autopilot_refusal(macs):
    """Preflight for a pairing (`darkbloom cluster` / stopping Darkbloom changes what the Macs serve): the first Mac
    that is enrolled in Autopilot, or whose state cannot be read (fail closed), as 'name (enrolled|unknown)'; else None."""
    for m in macs:
        enr = autopilot_enrolled(m)
        if enr is not False:
            return "%s (%s)" % (m["name"], "enrolled" if enr else "unknown")
    return None


def autopilot_probe(macs):
    """Both Macs' enrollment, every one read: -> (names enrolled in Autopilot, names whose state could not be read)."""
    enrolled_, unknown = [], []
    for m in macs:
        enr = autopilot_enrolled(m)
        if enr is None:
            unknown.append(m["name"])
        elif enr:
            enrolled_.append(m["name"])
    return enrolled_, unknown


def studios(cfg):
    """{name: entry} of the configured Macs that are reached over ssh (every one but the queue Mac itself)."""
    return {n: dict(m, name=n) for n, m in cfg["macs"].items() if isinstance(m, dict) and not m.get("local")}


def manager_budget_ok(m, cfg, s, extra=1):
    """True when `extra` more Manager changes on this Mac stay inside BloomGauge's hourly limit."""
    recent = [t for t in (s.get("mgr_changes") or {}).get(m["name"], []) if now() - t < 3600]
    return len(recent) + extra <= int(cfg["manager_changes_per_hour"])


def manager_note(m, s):
    s.setdefault("mgr_changes", {}).setdefault(m["name"], []).append(now())
    s["mgr_changes"][m["name"]] = [t for t in s["mgr_changes"][m["name"]] if now() - t < 3600]


# ------------------------------------------------------------------ transport
def run_on(m, script, timeout=120):
    """(rc, stdout, stderr) of `bash -s` on that Mac with `script` on stdin. rc 255 = unreachable."""
    fake = os.environ.get("BPAIR_SSH")
    if fake:
        argv = [fake, m["name"], "bash -s"]
    elif m.get("local"):                 # the queue Mac itself (ingen): no ssh
        argv = ["bash", "-s"]
    else:
        hosts = m.get("hosts") or []
        if not hosts:
            return 255, "", "no address configured for %s" % m["name"]
        opts = list(SSH_OPTS)
        if m.get("key"):
            opts += ["-i", os.path.expanduser(m["key"])]
        if m.get("host_key_alias"):
            opts += ["-o", "HostKeyAlias=" + m["host_key_alias"]]
        argv = ["ssh"] + opts + ["%s@%s" % (m.get("user") or getpass.getuser(), hosts[0]), "bash -s"]
    try:
        p = subprocess.run(argv, input=script, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "timeout after %ss" % timeout
    except OSError as e:
        return 255, "", str(e)


def _darkbloom(m):
    return m.get("darkbloom") or "darkbloom"


PATH_FIX = 'export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$HOME/.darkbloom/bin:$PATH"\n'

# Sent over ssh stdin. Reads this Mac's BloomGauge key on this Mac, talks to 127.0.0.1:8765 only.
BLOOM_PY = r'''
import json, urllib.request, uuid, sys
WANT = %(want)s            # "on" | "off" | "read"
BASE = "http://127.0.0.1:8765"
def call(path, body=None, key=None, action=None):
    h = {"Content-Type": "application/json"}
    if key: h["X-Bloom-Agent"] = key
    if action: h["X-Bloom-Action"] = action
    r = urllib.request.Request(BASE + path, data=None if body is None else json.dumps(body).encode(), headers=h)
    with urllib.request.urlopen(r, timeout=20) as f:
        return json.loads(f.read() or b"{}")
def out(**kw):
    print(json.dumps(kw)); sys.exit(0)
def why(e):   # only a refused connection means BloomGauge is not running; a timeout or the like is not "nothing to turn off"
    return "bloomgauge_down" if isinstance(getattr(e, "reason", e), ConnectionRefusedError) else "bloomgauge_timeout"
try:
    acc = call("/api/agent-access")
except Exception as e:
    out(ok=False, refused=why(e), detail=str(e)[:120])
try:
    oc = call("/api/optimizer/control")
except Exception as e:
    out(ok=False, refused=why(e), detail=str(e)[:120])
auto = oc.get("automatic") if isinstance(oc.get("automatic"), dict) else {}
on = auto.get("mode") not in (None, "", "manual")
op = oc.get("operation") if isinstance(oc.get("operation"), dict) else {}   # a Manager-on reads "on" while it is still pending
if WANT == "read":
    out(ok=True, manager_on=on, op_id=op.get("id"), op_status=op.get("status"), provider_running=bool(oc.get("providerRunning")),
        agent_access=bool(acc.get("enabled") and isinstance(acc.get("keyPath"), str)))
if (WANT == "on") == on:
    out(ok=True, manager_on=on, changed=False)
if not acc.get("enabled") or not isinstance(acc.get("keyPath"), str):
    out(ok=False, refused="agent_access_off", detail="agent access is off in BloomGauge on this Mac")
key = open(acc["keyPath"]).read().strip()
body = {"action": "set-automatic", "enabled": WANT == "on", "requestId": str(uuid.uuid4()),
        "expectedControl": oc.get("controlVersion") or ""}
if WANT == "on" and not oc.get("providerRunning"):
    body["expectedProvider"] = oc.get("providerVersion")
try:
    ans = call("/api/optimizer/control", body, key, "optimizer")
except Exception as e:
    out(ok=False, refused="post_failed", detail=str(e)[:160])
if isinstance(ans, dict) and ans.get("status") == "session":
    out(ok=False, refused="agent_access_off", detail="BloomGauge answered session: agents are off")
aop = ans.get("operation") if isinstance(ans, dict) and isinstance(ans.get("operation"), dict) else {}
out(ok=True, manager_on=(WANT == "on"), changed=True, op_id=aop.get("id") or body["requestId"])
'''


def bloom_manager(m, want, cfg, s):
    """Set or read the Manager on that Mac. want 'on'|'off'|'read'. -> dict with ok, refused/detail.
    A change counts against the hourly budget; no budget left -> refused 'budget' without a call."""
    if want != "read" and not manager_budget_ok(m, cfg, s):
        return {"ok": False, "refused": "budget", "detail": "BloomGauge hourly Manager change limit reached here"}
    script = "python3 - <<'PYEOF'\n" + (BLOOM_PY % {"want": json.dumps(want)}) + "\nPYEOF\n"

    def call():
        rc, out, err = run_on(m, script, 90)
        try:
            return json.loads(out.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return {"ok": False, "refused": "unreachable" if rc in (255, 124) else "bad_answer",
                    "detail": (err or out or "no answer")[-160:]}
    if want == "read" or m.get("local"):
        r = call()
    else:            # in the queue's ledger for that Mac, or its policy takes the change for the owner's
        import bloom_window
        r = bloom_window.ledger_change(want, call, mac=m["name"])
    if want != "read" and r.get("changed"):
        manager_note(m, s)
    return r


# Sent over ssh stdin. Uses the app's own agent_mcp.py on that Mac, so the key is read there by the app's code and never
# printed: only a BloomGauge answer, its own error text, or an exception's type name comes back.
REMOTE_BLOOM_PY = r"""
import importlib.util, json, os, sys
WANT, CANDIDATES, LOG = json.loads(%(want)r), json.loads(%(candidates)r), json.loads(%(log)r)
def out(**kw):
    print(json.dumps(kw)); sys.exit(0)
c = None
for p in CANDIDATES:
    if os.path.isfile(p):
        spec = importlib.util.spec_from_file_location("bloomgauge_agent_mcp", p)
        c = importlib.util.module_from_spec(spec); spec.loader.exec_module(c)
        break
if c is None:
    out(ok=False, err="agent_mcp.py not found")
def err(e):
    return " ".join(str(e).split())[:160] if isinstance(e, c.Unavailable) else type(e).__name__
if WANT["op"] == "read":
    doc, errs = {}, {}
    for path, params in (("/api/model-control", None), ("/api/optimizer/control", None), ("/api/agent-access", None),
                         ("/api/activity/log", LOG)):
        try:
            doc[path] = c.get(path, params)
        except Exception as e:
            errs[path] = err(e)
    acc = doc.get("/api/agent-access")
    if isinstance(acc, dict):          # the key file's path stays on that Mac
        doc["/api/agent-access"] = {"enabled": bool(acc.get("enabled")), "keyPath": "set" if isinstance(acc.get("keyPath"), str) else None}
    out(ok=True, doc=doc, errs=errs)
try:
    if WANT["op"] == "manager":
        a = c.set_manager({"on": WANT["on"]})
        a = a if isinstance(a, dict) else {}
        out(ok=True, answer={k: a[k] for k in ("operation", "lastRequestId", "status") if k in a})
    rows = c.get("/api/model-control").get("models") or []
    row = next((r for r in rows if isinstance(r, dict) and r.get("id") == WANT["model"]), {})
    if not (row.get("available") and not row.get("retired") and row.get("canSwitch") is True):
        out(ok=False, err="not picked: " + " ".join(str(row.get("switchReason") or row.get("reason") or "BloomGauge does not allow it now").split())[:120])
    post = c.post                      # the app's own pick asks for a memory override when short of memory: never from here
    c.post = lambda path, body: post(path, {k: v for k, v in body.items() if k != "memoryOverride"})
    c.pick_model({"model": WANT["model"]})
    out(ok=True, answer={})
except Exception as e:
    out(ok=False, err=err(e))
"""


class RemoteBloom:
    """BloomGauge on another Mac, with the names the control uses of the app's agent_mcp.py: get, set_manager, pick_model,
    Unavailable; and enrolled(), what bloomgauge_control.apply asks of darkbloom_autopilot. All reads come from ONE ssh
    call, made at the first of them, so one object is one control step. A Manager change is taken from the per-Mac hourly
    budget the pair and the exo window use too (manager_budget_ok), before it is sent: a lost answer counts as spent."""
    READ_S, WRITE_S = 25, 40

    class Unavailable(Exception):
        pass

    def __init__(self, m, cfg):
        self.m, self.cfg, self.snap = m, cfg, None
        self.lost_answer = False        # a write was sent and its answer never came: it may have gone through

    def _run(self, want, timeout, more=""):
        import bloomgauge_control as ctl
        import bloomgauge_tick as bgt
        py = REMOTE_BLOOM_PY % {"want": json.dumps(want), "candidates": json.dumps(ctl.MCP_CANDIDATES),
                                "log": json.dumps({"kind": "manager", "limit": bgt.LOG_LIMIT})}
        rc, out, _err = run_on(self.m, PATH_FIX + "python3 - <<'RB_PY_EOF'\n" + py + "\nRB_PY_EOF\n" + more, timeout)
        if rc in (255, 124):
            self.lost_answer = True
            raise self.Unavailable("%s is not answering over ssh" % self.m["name"])
        ans = None
        for ln in (out or "").splitlines():
            if ln.startswith("{"):
                try:
                    ans = json.loads(ln)
                except ValueError:
                    pass
        if not isinstance(ans, dict):
            self.lost_answer = True
            raise self.Unavailable("%s gave no readable answer" % self.m["name"])
        if not ans.get("ok"):
            raise self.Unavailable("%s: %s" % (self.m["name"], ans.get("err")))
        return ans, out

    def _snapshot(self):
        if self.snap is None:
            try:
                src, more = Path(__file__).resolve().parent / "darkbloom_autopilot.py", ""
                if src.is_file():
                    more = _enrolled_script(src.read_text())
                ans, out = self._run({"op": "read"}, self.READ_S, more)
                self.snap = (ans.get("doc") or {}, ans.get("errs") or {}, _enrolled_answer(out))
            except self.Unavailable as e:
                self.snap = e           # the next get() must not wait out ssh again
        if isinstance(self.snap, Exception):
            raise self.snap
        return self.snap

    def get(self, path, params=None):
        doc, errs, _enr = self._snapshot()
        if path not in doc:
            raise self.Unavailable(errs.get(path) or "BloomGauge gave no answer for " + path)
        return doc[path]

    def enrolled(self):
        return self._snapshot()[2]

    def set_manager(self, args):
        on = bool(args["on"])
        with Lock() as lk:
            if not lk.held:
                raise self.Unavailable("a pair switch is running")
            s = state_load()
            if not manager_budget_ok(self.m, self.cfg, s, extra=1 if on else 2):       # off needs room for the later on
                raise self.Unavailable("the shared hourly Manager budget is used")
            manager_note(self.m, s)
            state_save(s)
        self.lost_answer = False
        return self._run({"op": "manager", "on": on}, self.WRITE_S)[0].get("answer")

    def pick_model(self, args):
        return self._run({"op": "pick", "model": args["model"]}, self.WRITE_S)[0].get("answer")


# `darkbloom cluster status` exit codes (Darkbloom docs/provider/cli-reference.md, "darkbloom cluster status").
# Docs: 3 covers loading/not_serving/unknown; with no JSON we cannot tell them apart, so 3 -> not_serving.
RC_STATE = {0: "serving", 3: "not_serving", 4: "stopped", 5: "other_mac_away", 6: "not_paired", 7: "pairing_unreadable"}
# States where this Mac may be in a pair: never act as if unpaired when we cannot read it (7).
PAIRED_STATES = ("serving", "loading", "not_serving", "stopped", "other_mac_away", "pairing_unreadable")
# States where a `cluster stop --local-only` is still needed to hand the Mac back.
LOCAL_STOP_STATES = ("serving", "loading", "not_serving", "other_mac_away", "pairing_unreadable")


def _reloading(st):
    """Darkbloom's own {"state": "unknown"} with exit 3: the docs show it while the pair reloads."""
    return st.get("state") == "unknown" and st.get("_rc") == 3


def needs_local_stop(st):
    return st.get("state") in LOCAL_STOP_STATES or _reloading(st)


def wait_fails_fast(st):
    """While waiting for serving: a readable stopped/unpaired state ends the wait early.
    Exit 3 with no JSON may still be loading, so it never does."""
    return (st.get("state") in ("stopped", "not_serving", "other_mac_away", "not_paired")
            and st.get("detail") != "from exit status 3")


def may_be_paired(st):
    """True/False from a readable state; None when the Mac or its status could not be read."""
    if st.get("state") in PAIRED_STATES or _reloading(st):
        return True
    if st.get("state") == "not_paired":
        return False
    return None


def cluster_status(m):
    """-> dict from `darkbloom cluster status --json` plus '_rc'; {'state': 'unreachable'} when the Mac is."""
    rc, out, err = run_on(m, PATH_FIX + _darkbloom(m) + " cluster status --json 2>/dev/null; echo \"__rc=$?\"", 60)
    if rc in (255, 124):
        return {"state": "unreachable", "detail": err[-120:]}
    lines = out.strip().splitlines()
    code = None
    if lines and lines[-1].startswith("__rc="):
        try:
            code = int(lines[-1][5:])
        except ValueError:
            pass
        lines = lines[:-1]
    try:
        d = json.loads("\n".join(lines))
        if not isinstance(d, dict):
            raise ValueError
    except ValueError:
        if code in RC_STATE:     # no usable JSON: Darkbloom's documented exit status still says the state
            return {"state": RC_STATE[code], "_rc": code, "detail": "from exit status %d" % code}
        return {"state": "unknown", "_rc": code, "detail": "unreadable cluster status"}
    d["_rc"] = code
    return d


def leader_local(m):
    """-> {'base_url','api_key','port'} from `darkbloom local --json` on the leader, or {}."""
    rc, out, err = run_on(m, PATH_FIX + _darkbloom(m) + " local --json", 60)
    try:
        d = json.loads(out)
        return d if isinstance(d, dict) else {}
    except ValueError:
        return {}


def store_dir(m, cfg):
    return m.get("store") or ("$HOME/.cache/huggingface/" + cfg["store_dir_name"])


def store_has(m, cfg, last_seg):
    """True when the Mac's cluster store has a folder for that model (folder = <last segment>-<version>)."""
    rc, out, _ = run_on(m, 'ls -d %s/%s-* 2>/dev/null | head -1' % (store_dir(m, cfg), last_seg), 30)
    return rc == 0 and bool(out.strip())


# ------------------------------------------------------------------ pair-only models (from data)
def pair_only_models(catalog, single_max_gb, pair_gb):
    """PURE. Catalog ids whose min_ram_gb is more than any single Mac holds and no more than the pair holds."""
    out = []
    for e in catalog if isinstance(catalog, list) else []:
        try:
            need = float(e.get("min_ram_gb"))
        except (TypeError, ValueError, AttributeError):
            continue
        if single_max_gb < need <= pair_gb and e.get("id") and e.get("active", True):
            out.append(e["id"])
    return out


def ram_limits(cfg, extra_single_gb=0):
    """(largest single Mac gb, pair gb). Pair = leader + follower; a follower with no ram_gb counts as the leader."""
    L = float((mac(cfg, "leader")).get("ram_gb") or 0)
    F = float((mac(cfg, "follower")).get("ram_gb") or L)
    return max(L, F, float(extra_single_gb or 0)), L + F


def local_catalog():
    prog = os.environ.get("BPAIR_DARKBLOOM") or (str(HOME / ".darkbloom/bin/darkbloom") if (HOME / ".darkbloom/bin/darkbloom").exists() else "darkbloom")
    try:
        p = subprocess.run([prog, "models", "catalog", "--json"], capture_output=True, text=True, timeout=60)
        d = json.loads(p.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    if isinstance(d, dict):
        d = d.get("models") or d.get("catalog") or []
    return d if isinstance(d, list) else []


def pair_only_now(cfg, extra_single_gb=0):
    single, pair = ram_limits(cfg, extra_single_gb)
    return pair_only_models(local_catalog(), single, pair)


# ------------------------------------------------------------------ the API record the queue reads
def api_path():
    return home_dir() / "cluster-api.json"


def api_load():
    try:
        d = json.loads(api_path().read_text())
        return d if isinstance(d, dict) and d.get("base_url") else None
    except (OSError, ValueError):
        return None


def api_save(d):
    p = api_path()
    tmp = p.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(d, f)
    os.replace(tmp, p)


def api_clear():
    try:
        api_path().unlink()
    except OSError:
        pass


def api_probe(base_url, key, timeout=8):
    """True when GET <base>/v1/models answers 200 with the key."""
    try:
        r = urllib.request.Request(base_url.rstrip("/") + "/v1/models", headers={"Authorization": "Bearer " + str(key or "")})
        with urllib.request.urlopen(r, timeout=timeout) as f:
            return f.status == 200
    except Exception:
        return False


# ------------------------------------------------------------------ reusable pieces (any pairing mode)
# A pairing mode ("big" = darkbloom cluster; a later "huge" = exo-cluster) plugs in through:
#   UP_MODES[name](cfg, model, apply) -> result dict   the mode's own bring-up, built from the helpers below
#   DOWN_HOOKS[name](cfg, s, why)     -> [(step, ok, detail)]  stops that mode's service; run by solo_steps BEFORE the
#                                     Managers go back on, every one of them, so any mode's pair is taken down
# and uses managers_off / managers_on / begin / finish / rollback / api_save(kind=...) unchanged.
UP_MODES = {}
PAIRED_PHASES = ("big", "huge")   # state phases that mean "a pair is up"; a new mode adds its phase name here
DOWN_HOOKS = {}


def pair_macs(cfg, s=None):
    """The Macs whose Manager a pairing takes over (leader first). A running huge pairing records its members in the
    state (s['members']); otherwise cfg['macs_in_pair'] or the leader + follower."""
    names = (s or {}).get("members") or cfg.get("macs_in_pair") or [cfg["leader"], cfg["follower"]]
    return [dict(cfg["macs"].get(n) or {}, name=n, role="leader" if n == cfg["leader"] else "member") for n in names]


def managers_off(cfg, s, macs=None):
    """BloomGauge Manager off on every Mac. -> (ok, failed_step, detail). Stops at the first refusal."""
    for m in (macs or pair_macs(cfg, s)):
        r = bloom_manager(m, "off", cfg, s)
        if not r.get("ok"):
            return False, "manager off (%s)" % m["name"], (r.get("refused", "") + " " + r.get("detail", "")).strip()
        log("ok manager off (%s)" % m["name"], changed=r.get("changed"))
    return True, None, ""


def managers_on(cfg, s, macs=None):
    """Manager back on everywhere; every Mac is tried. -> [(step, ok, detail)]."""
    res = []
    for m in (macs or pair_macs(cfg, s)):
        r = bloom_manager(m, "on", cfg, s)
        res.append(("manager on (%s)" % m["name"], bool(r.get("ok")),
                    "" if r.get("ok") else (r.get("refused", "") + " " + r.get("detail", "")).strip()))
    return res


def begin(target, model=None, **extra):
    s = state_load()
    s.update(phase="switching", since=now(), target=target, model=model)
    if target in UP_MODES:
        s["kind"] = target                 # which pairing a rollback / solo has to take down
    s.update(extra)
    state_save(s)
    return s


def finish(s, phase, model=None, error=None):
    s.update(phase=phase, since=now(), model=model, error=error)
    if phase == "solo":
        s["last_solo_at"] = now()
        for k in ("kind", "members", "huge_started"):
            s.pop(k, None)
    state_save(s)


def rollback(cfg, s, step, detail):
    """A step failed: take everything down, Managers on, state solo (or broken when the hand-back also failed)."""
    log("FAILED " + step + ": rolling back to solo", detail=str(detail)[:200])
    res = solo_steps(cfg, s, "rollback after " + step)
    ok = all(o for _, o, _ in res)
    finish(s, "solo" if ok else "broken", None, {"step": step, "detail": str(detail)[:200]})
    return {"ok": False, "failed_step": step, "detail": detail, "rolled_back": ok}


# ------------------------------------------------------------------ big / solo
RETRY_STEP = "cluster stop (not run: enrollment unknown)"


def solo_steps(cfg, s, why):
    """Take the pair down and hand every Manager back. Every step runs even when an earlier one failed.
    -> list of (step, ok, detail)."""
    res = []
    L, F = mac(cfg, "leader"), mac(cfg, "follower")
    ap_on, ap_unknown = autopilot_probe((L, F)) if s.get("kind") != "huge" else ([], [])
    if ap_unknown:
        # An enrollment we cannot read (one ssh hiccup) is NOT a reason to call the stop done: the cluster may still run.
        # The step fails (retryable); nothing that records "solo" or forgets the API record happens (see do_solo).
        res.append((RETRY_STEP, False, "autopilot: enrollment unknown on " + ", ".join(ap_unknown) + "; will retry"))
    elif ap_on:
        # `darkbloom cluster stop` changes what the Macs serve: Autopilot owns that on an enrolled Mac. A pairing is
        # never started on one (do_big / do_huge refuse), so there is none to stop.
        res.append(("cluster stop (skipped)", True, "autopilot: %s (enrolled)" % ap_on[0]))
    elif s.get("kind") != "huge":          # a huge (exo) pairing never started a Darkbloom cluster
        rc, out, err = run_on(L, PATH_FIX + _darkbloom(L) + " cluster stop 2>&1", int(cfg["step_timeout_s"]))
        res.append(("cluster stop (leader)", rc == 0, (out or err)[-120:]))
        for m in (L, F):
            st = cluster_status(m)
            if needs_local_stop(st):
                rc, out, err = run_on(m, PATH_FIX + _darkbloom(m) + " cluster stop --local-only 2>&1", int(cfg["step_timeout_s"]))
                res.append(("cluster stop --local-only (%s)" % m["name"], rc == 0, (out or err)[-120:]))
    for name, hook in sorted(DOWN_HOOKS.items()):
        try:
            res.extend(hook(cfg, s, why))
        except Exception as e:  # noqa: BLE001 - a mode's own stop must not keep the Managers off
            res.append(("stop %s" % name, False, "%s: %s" % (type(e).__name__, e)))
    res.extend(managers_on(cfg, s))
    if not ap_unknown:
        api_clear()                # the cluster may still be up when its stop was not run: keep the record that names it
    for step, ok, d in res:
        log(("ok " if ok else "FAILED ") + step, why=why, detail=d)
    return res


def do_solo(cfg, apply, why="solo"):
    if not apply:
        log("dry run: solo would stop the pair on %s, then Manager on for %s and %s" % (cfg["leader"], cfg["leader"], cfg["follower"]))
        return {"ok": True, "dry_run": True, "steps": ["cluster stop (leader)", "cluster stop --local-only (any Mac still up)",
                                                       "manager on (leader)", "manager on (follower)", "remove saved API record"]}
    with Lock() as lk:
        if not lk.held:
            return {"ok": False, "error": "another bloom-mode run is in progress"}
        prev = state_load()
        s = begin("solo")
        res = solo_steps(cfg, s, why)
        if any(a == RETRY_STEP for a, _, _ in res):
            state_save(prev)         # not solo: the cluster stop did not run, so the next run (the guard's retry) redoes it
            return {"ok": False, "retry": True, "steps": [{"step": a, "ok": b, "detail": c} for a, b, c in res]}
        ok = all(o for _, o, _ in res)
        finish(s, "solo" if ok else "broken", None, None if ok else [x for x in res if not x[1]])
        return {"ok": ok, "steps": [{"step": a, "ok": b, "detail": c} for a, b, c in res]}


def do_big(cfg, model, apply):
    L, F = mac(cfg, "leader"), mac(cfg, "follower")
    model = model or cfg.get("model")
    if not model:
        cands = pair_only_now(cfg)
        model = cands[0] if cands else None
    if not model:
        return {"ok": False, "error": "no model given and none in the catalog needs the pair"}
    plan = ["preflight: both Macs paired, model in both cluster stores",
            "manager off on %s and %s" % (cfg["leader"], cfg["follower"]),
            "darkbloom cluster local %s --bind <leader address> on %s" % (model, cfg["leader"]),
            "wait for both Macs to serve, then the leader API",
            "save the API address and key for the queue (0600)"]
    if not apply:
        log("dry run: big would run: " + "; ".join(plan))
        return {"ok": True, "dry_run": True, "model": model, "steps": plan}
    with Lock() as lk:
        if not lk.held:
            return {"ok": False, "error": "another bloom-mode run is in progress"}
        prev = state_load().get("phase")
        s = begin("big", model)

        def fail(step, detail):
            return rollback(cfg, s, step, detail)

        # 1. preflight (changes nothing)
        why = autopilot_refusal((L, F))
        if why:
            finish(s, prev if prev in ("solo", "broken") else "solo", s.get("model_before"), {"step": "preflight", "detail": "autopilot: " + why})
            log("preflight stop: autopilot: %s; nothing changed" % why)
            autopilot_note_refusal(why)
            return {"ok": False, "failed_step": "preflight", "detail": "autopilot: " + why, "rolled_back": False, "nothing_changed": True}
        for m in (L, F):
            st = cluster_status(m)
            if st.get("state") in ("unreachable", "not_paired", "unknown", "pairing_unreadable"):
                finish(s, prev if prev in ("solo", "broken") else "solo", s.get("model_before"), {"step": "preflight", "detail": "%s: %s" % (m["name"], st.get("state"))})
                log("preflight stop: %s is %s; nothing changed" % (m["name"], st.get("state")))
                return {"ok": False, "failed_step": "preflight", "detail": "%s is %s" % (m["name"], st.get("state")),
                        "rolled_back": False, "nothing_changed": True}
            if not store_has(m, cfg, model.split("/")[-1]):
                finish(s, "solo", None, {"step": "preflight", "detail": "model not in the cluster store on " + m["name"]})
                log("preflight stop: model not in the cluster store on " + m["name"])
                return {"ok": False, "failed_step": "preflight", "detail": "model not in the cluster store on " + m["name"],
                        "rolled_back": False, "nothing_changed": True}
        # 2. managers off
        ok, step, detail = managers_off(cfg, s)
        if not ok:
            return fail(step, detail)
        state_save(s)
        # 3. cluster local on the leader
        bind = L.get("bind_ip") or (L.get("hosts") or [""])[0]
        cmd = _darkbloom(L) + " cluster local " + model + (" --bind " + bind if bind and cfg["api_access"] == "direct" else "")
        rc, out, err = run_on(L, PATH_FIX + cmd + " 2>&1", int(cfg["step_timeout_s"]))
        if rc != 0:
            return fail("cluster local", (out or err)[-200:])
        log("ok cluster local", detail=out[-120:])
        # 4. wait for serving
        end = time.time() + float(cfg["serve_timeout_s"])
        st = {}
        while True:
            st = cluster_status(L)
            if st.get("state") == "serving":
                break
            if wait_fails_fast(st) and time.time() > end - float(cfg["serve_timeout_s"]) + 60:
                return fail("wait serving", "leader state %s" % st.get("state"))
            if time.time() > end:
                return fail("wait serving", "timeout, last state %s" % st.get("state"))
            time.sleep(float(cfg["poll_s"]))
        # 5. API record
        loc = leader_local(L)
        if not loc.get("api_key") or not loc.get("port"):
            return fail("read leader API", "darkbloom local --json had no key or port")
        host = bind or (L.get("hosts") or ["127.0.0.1"])[0]
        base = "http://%s:%s" % (host, loc["port"])
        if cfg["api_access"] == "tunnel":
            base = "http://127.0.0.1:%s" % loc["port"]
            log("tunnel mode: run `ssh -N -L %s:127.0.0.1:%s %s@%s` from the queue Mac" % (loc["port"], loc["port"], L.get("user") or getpass.getuser(), (L.get("hosts") or ["?"])[0]))
        if not api_probe(base, loc["api_key"]):
            return fail("probe leader API", "no answer from %s/v1/models" % base)
        api_save({"kind": "darkbloom-cluster", "base_url": base + "/v1", "api_key": loc["api_key"], "model": model,
                  "models": [model], "port": loc["port"], "since": now()})
        finish(s, "big", model)
        log("big: pair serving %s" % model, url=base + "/v1")
        return {"ok": True, "model": model, "url": base + "/v1", "api_record": str(api_path())}


UP_MODES["big"] = lambda cfg, model, apply: do_big(cfg, model, apply)


# ------------------------------------------------------------------ huge: exo across the Macs
EXIT_NOT_READY = 3


def macof(cfg, name):
    return dict(cfg["macs"].get(name) or {}, name=name)


def exo_config_path(cfg):
    return os.path.expanduser(cfg["huge"].get("exo_config") or os.environ.get("EXO_CLUSTER_CONFIG")
                              or str(HOME / ".config" / "model-pool" / "exo.json"))


def exo_config(cfg):
    """-> (exo.json dict or None, error)."""
    try:
        d = json.loads(Path(exo_config_path(cfg)).read_text())
    except (OSError, ValueError) as e:
        return None, "cannot read exo config %s: %s" % (exo_config_path(cfg), e)
    return (d, None) if isinstance(d, dict) and isinstance(d.get("nodes"), list) else (None, "exo config has no nodes list")


def huge_ready(cfg):
    """Read-only readiness. -> (ok, detail, members) with members = exo node dicts that have a host. Not ready while any
    (non-disabled) exo.json node has a null host, unless huge.allow_two_node (or exo.json allow_two_node) says a 2-node run is fine."""
    ex, err = exo_config(cfg)
    if ex is None:
        return False, err, []
    nodes = [n for n in ex["nodes"] if not n.get("disabled")]
    members = [n for n in nodes if n.get("host")]
    missing = [n["name"] for n in nodes if not n.get("host")]
    allow = bool(cfg["huge"].get("allow_two_node") or ex.get("allow_two_node"))
    if missing and not allow:
        return False, "not ready: no host for %s in %s (set huge.allow_two_node to run without it)" % (", ".join(missing), exo_config_path(cfg)), members
    if len(members) < 2:
        return False, "not ready: exo needs at least 2 nodes with a host, have %d" % len(members), members
    nomac = [n["name"] for n in members if n["name"] not in cfg["macs"]]
    if nomac:
        return False, "not ready: %s has no entry in cluster.json macs (BloomGauge Manager cannot be reached)" % ", ".join(nomac), members
    return True, "", members


def huge_models(cfg):
    return [str(m) for m in (cfg["huge"].get("models") or [])]


def is_huge_model(cfg, model):
    seg = str(model or "").split("/")[-1].lower()
    return any(m.split("/")[-1].lower() == seg for m in huge_models(cfg))


def exo_cluster_run(cfg, *args, timeout=900):
    """Run exo-cluster. -> (rc, parsed JSON or None, stderr). Fake for tests: env BPAIR_EXO_CLUSTER."""
    exe = os.environ.get("BPAIR_EXO_CLUSTER") or str(Path(__file__).resolve().parent / "exo-cluster")
    argv = [sys.executable, exe] if not os.environ.get("BPAIR_EXO_CLUSTER") else [exe]
    cp = cfg["huge"].get("exo_config")
    if cp:
        argv += ["--config", os.path.expanduser(cp)]
    argv += list(args) + ["--json"]
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 124, None, str(e)
    try:
        d = json.loads(p.stdout)
    except ValueError:
        d = None
    return p.returncode, d, p.stderr[-200:]


def exo_http(method, url, body=None, timeout=15):
    data = None if body is None else json.dumps(body).encode()
    r = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(r, timeout=timeout) as f:
        return json.loads(f.read() or b"null")


def _exo_instance_status(state, model):
    """-> ('none'|'loading'|'ready'|'failed', detail) for the instance serving `model` in exo's /state."""
    seg = model.split("/")[-1].lower()
    for iid, inst in (state.get("instances") or {}).items():
        body = next(iter(inst.values())) if isinstance(inst, dict) and len(inst) == 1 else inst
        sa = (body or {}).get("shardAssignments") or (body or {}).get("shard_assignments") or {}
        mid = str(sa.get("modelId") or sa.get("model_id") or "")
        if mid.split("/")[-1].lower() != seg:
            continue
        rids = list((sa.get("nodeToRunner") or sa.get("node_to_runner") or {}).values())
        names = []
        for r in rids:
            st = (state.get("runners") or {}).get(r)
            names.append(next(iter(st)) if isinstance(st, dict) and st else str(st))
        if any(n == "RunnerFailed" for n in names):
            return "failed", ",".join(names)
        if rids and all(n in ("RunnerReady", "RunnerRunning") for n in names):
            return "ready", ",".join(names)
        return "loading", ",".join(names)
    return "none", ""


def exo_place_and_wait(cfg, base, model, n_members):
    """Place the model through exo's API and wait until every runner is ready. -> (ok, detail). Never downloads: exo runs
    --offline --no-downloads and the weights must already be staged (exo_stage)."""
    hc = cfg["huge"]
    known = {m.get("id") for m in (exo_http("GET", base + "/models", timeout=10) or {}).get("data", [])}
    if model not in known:
        return False, "exo has no model card for %s (offline: it cannot fetch one). Add a custom card first" % model
    end = time.time() + float(hc["place_timeout_s"])
    st, _ = _exo_instance_status(exo_http("GET", base + "/state"), model)
    if st == "none":
        body = {"model_id": model, "sharding": hc["sharding"], "instance_meta": hc["instance_meta"], "min_nodes": n_members}
        exo_http("POST", base + "/place_instance", body, timeout=30)
    while True:
        st, detail = _exo_instance_status(exo_http("GET", base + "/state"), model)
        if st == "ready":
            return True, detail
        if st == "failed":
            return False, "exo runner failed: " + detail
        if time.time() > end:
            return False, "timeout waiting for the instance (%s %s)" % (st, detail)
        time.sleep(float(cfg["poll_s"]))


def stage_model(cfg, node, mac_entry, model, apply):
    """Build the exo folder for `model` on one node from its HF cache: symlinks or clones only (exo_stage.py)."""
    hc = cfg["huge"]
    job = {"model": model, "cache": node.get("hf_cache") or hc["hf_cache"], "mode": hc["stage_mode"],
           "models_dir": node.get("models_dir") or (str(node.get("root") or "~/.local/share/exo-cluster") + "/models"),
           "dry_run": not apply}
    src = (Path(__file__).resolve().parent / "exo_stage.py").read_text().split("\nif __name__")[0]
    script = "python3 - <<'PYEOF_STAGE'\n%s\nprint(json.dumps(stage(json.loads(%r))))\nPYEOF_STAGE\n" % (src, json.dumps(job))
    rc, out, err = run_on(dict(mac_entry, local=mac_entry.get("local") or node.get("local")), script, int(cfg["step_timeout_s"]))
    try:
        return json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"ok": False, "error": (err or out or "rc=%s" % rc)[-160:]}


def stop_darkbloom(m, cfg):
    rc, out, err = run_on(m, PATH_FIX + _darkbloom(m) + " stop 2>&1", int(cfg["step_timeout_s"]))
    txt = (out or err)
    return rc == 0 or "not running" in txt.lower() or "no provider" in txt.lower(), txt[-120:]


def do_huge(cfg, model, apply):
    hc = cfg["huge"]
    model = model or (huge_models(cfg) or [None])[0]
    if not model:
        return {"ok": False, "error": "no model given and huge.models is empty"}
    ready, why, members = huge_ready(cfg)
    if not ready:
        log("huge: " + why)
        return {"ok": False, "not_ready": True, "detail": why, "nothing_changed": True}
    names = [n["name"] for n in members]
    plan = ["stage %s on %s as symlinks/clones in each node's exo models dir (no byte copy)" % (model, ", ".join(names)),
            "manager off on %s, then darkbloom stop on each" % ", ".join(names),
            "exo-cluster up --apply",
            "place %s through exo (%s/%s, min_nodes %d), wait until every runner is ready" % (model, hc["sharding"], hc["instance_meta"], len(members)),
            "save the exo API address for the queue (kind exo)"]
    if not apply:
        stage = {n["name"]: stage_model(cfg, n, macof(cfg, n["name"]), model, False) for n in members}
        log("dry run: huge would run: " + "; ".join(plan))
        return {"ok": True, "dry_run": True, "model": model, "members": names, "steps": plan, "stage_check": stage}
    with Lock() as lk:
        if not lk.held:
            return {"ok": False, "error": "another bloom-mode run is in progress"}
        prev = state_load().get("phase")
        why = autopilot_refusal([macof(cfg, n["name"]) for n in members])
        if why:
            log("preflight stop: autopilot: %s; nothing changed" % why)
            autopilot_note_refusal(why)
            return {"ok": False, "failed_step": "preflight", "detail": "autopilot: " + why, "rolled_back": False, "nothing_changed": True}
        # preflight: staging only adds links in the exo models dir, it does not touch Darkbloom
        for n in members:
            r = stage_model(cfg, n, macof(cfg, n["name"]), model, True)
            if not r.get("ok"):
                log("preflight stop: staging on %s: %s" % (n["name"], r.get("error")))
                return {"ok": False, "failed_step": "preflight", "detail": "stage %s: %s" % (n["name"], r.get("error")),
                        "rolled_back": False, "nothing_changed": True}
        s = begin("huge", model, members=names)

        def fail(step, detail):
            return rollback(cfg, s, step, detail)

        ok, step, detail = managers_off(cfg, s)
        if not ok:
            return fail(step, detail)
        state_save(s)
        for n in members:
            ok, d = stop_darkbloom(macof(cfg, n["name"]), cfg)
            if not ok:
                return fail("darkbloom stop (%s)" % n["name"], d)
        s["huge_started"] = True
        state_save(s)
        rc, d, err = exo_cluster_run(cfg, "up", "--apply", "--wait", str(hc["up_wait_s"]), timeout=int(hc["up_wait_s"]) + 120)
        if rc != 0 or not d or not d.get("api_url"):
            return fail("exo-cluster up", (json.dumps(d)[:200] if d else err) or "rc=%s" % rc)
        base = d["api_url"].rstrip("/")
        try:
            ok, detail = exo_place_and_wait(cfg, base, model, len(members))
        except Exception as e:  # noqa: BLE001 - any HTTP trouble is a failed step
            ok, detail = False, "%s: %s" % (type(e).__name__, e)
        if not ok:
            return fail("place model", detail)
        if not api_probe(base, "exo"):
            return fail("probe exo API", "no answer from %s/v1/models" % base)
        api_save({"kind": "exo", "base_url": base + "/v1", "api_key": "exo", "model": model, "models": [model], "since": now()})
        finish(s, "huge", model)
        log("huge: exo serving %s" % model, url=base + "/v1")
        return {"ok": True, "model": model, "url": base + "/v1", "members": names, "api_record": str(api_path())}


def huge_down(cfg, s, why):
    """DOWN_HOOK: exo-cluster down --apply, but only for a huge pairing (or one that got as far as starting exo)."""
    if not (s.get("kind") == "huge" or s.get("huge_started") or (api_load() or {}).get("kind") == "exo"):
        return []
    rc, d, err = exo_cluster_run(cfg, "down", "--apply", timeout=300)
    return [("exo-cluster down", rc == 0, (json.dumps(d)[:120] if d else err))]


UP_MODES["huge"] = lambda cfg, model, apply: do_huge(cfg, model, apply)
DOWN_HOOKS["huge"] = huge_down


# ------------------------------------------------------------------ status
def do_status(cfg):
    """-> {'status': solo|big|switching|broken, 'macs': {...}, 'model', 'url', 'since'}. Read-only."""
    s = state_load()
    L, F = mac(cfg, "leader"), mac(cfg, "follower")
    d = {"macs": {}, "model": s.get("model"), "since": s.get("since"), "recorded_phase": s.get("phase")}
    if lock_busy():
        d["status"] = "switching"
        d["detail"] = "a bloom-mode run holds the lock"
        return d
    if s.get("kind") == "huge" and s.get("phase") in ("huge", "broken"):
        return do_status_huge(cfg, s, d)
    problems, serving, loading, mgr_on = [], 0, 0, 0
    for m in (L, F):
        cs = cluster_status(m)
        bm = bloom_manager(m, "read", cfg, {})
        d["macs"][m["name"]] = {"cluster": cs.get("state"), "manager_on": bm.get("manager_on"), "manager_refused": bm.get("refused")}
        if cs.get("state") in ("unreachable", "unknown", "pairing_unreadable"):
            problems.append("%s: %s" % (m["name"], cs.get("state")))
        serving += cs.get("state") == "serving"
        loading += cs.get("state") == "loading"
        d["macs"][m["name"]]["paired"] = may_be_paired(cs)
        if bm.get("ok") is False:
            problems.append("%s: manager unreadable (%s)" % (m["name"], bm.get("refused")))
        elif bm.get("manager_on"):
            mgr_on += 1
    rec = api_load()
    d["url"] = rec.get("base_url") if rec else None
    if problems:
        d["status"], d["detail"] = "broken", "; ".join(problems)
    elif loading:
        d["status"] = "switching"
    elif serving == 2 and mgr_on == 0 and rec and api_probe(rec["base_url"][:-3] if rec["base_url"].endswith("/v1") else rec["base_url"], rec.get("api_key")):
        d["status"] = "big"
    elif serving == 0 and mgr_on == 2:
        d["status"] = "solo"
    else:
        d["status"] = "broken"
        d["detail"] = "mixed: %d serving as a pair, %d Managers on, api record %s" % (serving, mgr_on, "present" if rec else "absent")
    return d


def do_status_huge(cfg, s, d):
    """Status while a huge (exo) pairing is recorded: huge when exo is up, every member's Manager is off and the API
    answers; otherwise broken with the reason. Read-only."""
    problems, mgr_on = [], 0
    for name in s.get("members") or []:
        m = macof(cfg, name)
        bm = bloom_manager(m, "read", cfg, {})
        d["macs"][name] = {"cluster": "exo", "manager_on": bm.get("manager_on"), "manager_refused": bm.get("refused")}
        if bm.get("ok") is False:
            problems.append("%s: manager unreadable (%s)" % (name, bm.get("refused")))
        elif bm.get("manager_on"):
            mgr_on += 1
    rc, ex, _ = exo_cluster_run(cfg, "status", timeout=120)
    d["exo_state"] = (ex or {}).get("state")
    rec = api_load()
    d["url"] = rec.get("base_url") if rec else None
    base = rec["base_url"][:-3] if rec and rec["base_url"].endswith("/v1") else (rec or {}).get("base_url")
    if problems:
        d["status"], d["detail"] = "broken", "; ".join(problems)
    elif s.get("phase") == "huge" and not mgr_on and d["exo_state"] == "up" and rec and api_probe(base, rec.get("api_key")):
        d["status"] = "huge"
    else:
        d["status"] = "broken"
        d["detail"] = "huge recorded but exo %s, %d Managers on, api record %s" % (d["exo_state"], mgr_on, "present" if rec else "absent")
    return d
