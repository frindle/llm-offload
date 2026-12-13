#!/usr/bin/env python3
"""mini-issue-poller against the REAL mini-auto (and a fake mini-submit via MINI_AUTO_SUBMIT): a transient submit failure is retried
under the same job name (the stale run dir is moved aside), a C3-ok line in a failing output is not a refusal, the
MINI_AUTO=off kill switch is a pause not a refusal, a real C3 refusal is one. Needs git. Run on claude-sandbox, never on the Mac."""
import fcntl, importlib.machinery, importlib.util, json, os, subprocess, sys, tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
T = Path(tempfile.mkdtemp(prefix="pollerreal-"))
os.environ.update({"POLLER_HOME": str(T / "home"), "MINI_RUNS": str(T / "runs"), "MINI_WT_ROOT": str(T / "wt"),
                   "OFFLOAD_QUEUE_LOGS": str(T / "qlogs"), "OFFLOAD_HOME": str(T / "ohome"), "HOME": str(T / "h")})
(T / "home").mkdir(); (T / "h").mkdir()
co = T / "co"
co.mkdir()
def git(*a):
    subprocess.run(["git", "-C", str(co), "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True, capture_output=True)
git("init", "-q", "-b", "main")
(co / "a.py").write_text("x = 1\n")
git("add", "a.py"); git("commit", "-q", "-m", "init")
MODE = T / "mode"
sub = T / "submit"
sub.write_text(f'''#!/usr/bin/env python3
import sys
mode = open({str(MODE)!r}).read().strip()
open({str(T / "calls")!r}, "a").write(mode + "\\n")
ok = "mini-submit: C3 ok auto: no must-not-offload area; the model writes the test"
if mode == "blip":
    print(ok); print("mini-submit: remote submit failed: <urlopen error timed out>"); sys.exit(1)
if mode == "off":
    print("mini-submit: FAIL C3 auto mode is OFF (MINI_AUTO=off)"); sys.exit(1)
if mode == "refuse":
    print("mini-submit: FAIL C3 must-not-offload: repo 'x' (auth)"); sys.exit(1)
if mode == "enqfail":
    print(ok); print("job_id: j-enqfail"); print("mini-submit: something after the enqueue broke"); sys.exit(1)
print(ok); print("job_id: j-" + mode); sys.exit(0)
''')
sub.chmod(0o755)
os.environ["MINI_AUTO_SUBMIT"] = str(sub)
ld = importlib.machinery.SourceFileLoader("pollerreal", str(HERE / "mini-issue-poller"))
m = importlib.util.module_from_spec(importlib.util.spec_from_loader("pollerreal", ld)); ld.exec_module(m)
m.log = (lambda msg: print("  log:", msg[:200])) if os.environ.get("POLLER_TEST_VERBOSE") else (lambda msg: None)
m.MINI_AUTO = [sys.executable, str(HERE / "mini-auto")]    # the shebang python may be too old on the host
m.QUEUE_CLI = ["true"]
FAILS = []
def check(name, cond, extra=""):
    print(("ok   " if cond else "FAIL ") + name + ("" if cond else f"  {extra}"))
    if not cond:
        FAILS.append(name)
(T / "home" / "config.json").write_text(json.dumps({"owner": "frindle", "packager": "off", "auto_clone": False}))
rc = {"checkout": str(co), "base": "main"}
iss = {"number": 5, "title": "t", "body": "b", "author": {"login": "frindle"}, "labels": []}

MODE.write_text("blip")
r1 = m.submit_issue("frindle/priv", rc, iss, "m1")
check("attempt 1: a remote-submit blip after the C3-ok line is transient, not a refusal", r1 == (None, False), str(r1))
MODE.write_text("ok")
r2 = m.submit_issue("frindle/priv", rc, iss, "m1")
check("attempt 2 with the same name: the stale run dir is moved aside and the job is enqueued", r2 == ("j-ok", True), str(r2))
check("the first attempt's run dir was kept aside", (T / "runs" / "issue-priv-5.attempt-1").is_dir() and (T / "runs" / "issue-priv-5").is_dir())

MODE.write_text("off")
iss["number"] = 6
r3 = m.submit_issue("frindle/priv", rc, iss, "m1")
check("kill switch MINI_AUTO=off is a pause, not a refusal", r3 == (None, "paused"), str(r3))
MODE.write_text("refuse")
iss["number"] = 7
r4 = m.submit_issue("frindle/priv", rc, iss, "m1")
check("a real C3 must-not-offload line is a refusal", r4 == (None, "refused"), str(r4))

ok_line = "mini-submit: C3 ok auto: no must-not-offload area; the model writes the test"
check("is_refusal: C3-ok line + remote failure is transient", not m.is_refusal(ok_line + "\nmini-submit: remote submit failed: <urlopen error timed out>"))
check("is_refusal: C3-ok line + traceback is transient", not m.is_refusal(ok_line + "\nTraceback (most recent call last):\n  File x\nOSError"))
check("is_refusal: kill switch is not a refusal, but is paused", not m.is_refusal("mini-submit: FAIL C3 auto mode is OFF (MINI_AUTO=off)")
      and m.is_paused("mini-submit: FAIL C3 auto mode is OFF (MINI_AUTO=off)"))
check("is_refusal: runner refusal result", m.is_refusal("FAIL bad-spec mode=auto phase=refused must-not-offload: repo 'x'"))

def _outcome(line):
    _run = m.subprocess.run
    m.subprocess.run = lambda *a, **k: subprocess.CompletedProcess(a, 0, "job j1 done " + line + "\n", "")
    try:
        return m.outcome_of("j1")
    finally:
        m.subprocess.run = _run
check("outcome_of: spec-only class=SPEC finalizes", _outcome("FAIL bad-spec mode=auto baseline_from must be ...") == "spec")
check("outcome_of: untagged derive intake line finalizes", _outcome("FAIL mode=auto phase=derive intake=not-local: x") == "spec")
check("outcome_of: 'names no File:' stays failed (model-caused)", _outcome("FAIL mode=auto phase=derive the diagnosis names no File:") == "failed")
check("outcome_of: untagged local INFRA signature is infra", _outcome("FAIL APIConnectionError: boom") == "infra")
check("outcome_of: model-caused gate hit with class=SPEC stays failed (every model gets a try)",
      _outcome("FAIL mode=two-phase test_green=FAIL literals=FAIL class=SPEC") == "failed")

# ---- MINI_AUTO=off: the pause costs nothing (reviewer round 2, must-fix 1) -----------------------------------------------
(T / "home" / "config.json").write_text(json.dumps({"owner": "frindle", "packager": "on", "auto_clone": False}))
paid, newcalls = [], []
m.package_issue = lambda *a, **k: paid.append(1) or {"desc": "d", "file": None, "fn": None}
m.MINI_AUTO = [sys.executable, str(HERE / "mini-auto")]
_orig_run = m.subprocess.run
class _Sub:                                            # a shim over subprocess: counts mini-auto calls, can time out after a real run
    TimeoutExpired = subprocess.TimeoutExpired
    timeout_after_new = False
    def run(self, cmd, *a, **k):
        if "new" in cmd and str(HERE / "mini-auto") in cmd:
            newcalls.append(1)
            r = _orig_run(cmd, *a, **k)
            if self.timeout_after_new:
                raise subprocess.TimeoutExpired(cmd, 900)
            return r
        return _orig_run(cmd, *a, **k)
    def __getattr__(self, n):
        return getattr(subprocess, n)
shim = _Sub(); m.subprocess = shim
os.environ["MINI_AUTO"] = "off"
before = sorted(x.name for x in (T / "runs").iterdir())
iss["number"] = 8
res = [m.submit_issue("frindle/priv", rc, iss, "m1") for _ in range(3)]
after = sorted(x.name for x in (T / "runs").iterdir())
check("MINI_AUTO=off over three ticks: paused each time", res == [(None, "paused")] * 3, str(res))
check("MINI_AUTO=off: no packager/judge call, no mini-auto call", not paid and not newcalls, f"paid={len(paid)} new={len(newcalls)}")
check("MINI_AUTO=off: no new runs/<name> and no .attempt-* dir", before == after, f"{before} -> {after}")
del os.environ["MINI_AUTO"]

# ---- orphan job: enqueued but never recorded (reviewer round 2, must-fix 2) -------------------------------------------------
(T / "home" / "config.json").write_text(json.dumps({"owner": "frindle", "packager": "off", "auto_clone": False}))
q = T / "fakeq"; qs = T / "qstatus"; qr = T / "qresults"
qs.write_text(""); qr.write_text("[]")
q.write_text(f'''#!/usr/bin/env python3
import sys
a = sys.argv[1:]
if a[:1] == ["status"]:
    if open({str(T / "qdown")!r}).read().strip() in ("1", "status"): sys.exit(1)
    sys.stdout.write(open({str(qs)!r}).read())
elif a[:1] == ["results"]:
    if open({str(T / "qdown")!r}).read().strip() in ("1", "results"): sys.exit(1)
    sys.stdout.write(open({str(qr)!r}).read())
''')
q.chmod(0o755)
(T / "qdown").write_text("0")
m.QUEUE_CLI = [sys.executable, str(q)]
def ncalls():
    return len((T / "calls").read_text().split()) if (T / "calls").exists() else 0

# (b) the job_id line was printed but rc != 0: the job exists
MODE.write_text("enqfail"); iss["number"] = 9
r = m.submit_issue("frindle/priv", rc, iss, "m1")
check("job_id printed, rc != 0: counted as enqueued, not transient", r == ("j-enqfail", True), str(r))

# (a) the submit times out after the enqueue: the queue is asked, the job is adopted
MODE.write_text("ok"); iss["number"] = 10
qs.write_text("[running ] j-timeout-job  issue-priv-10                  m1   host=auto pid=1  exit=None\n")
shim.timeout_after_new = True
r = m.submit_issue("frindle/priv", rc, iss, "m1")
shim.timeout_after_new = False
check("timeout after the enqueue: the queued job is adopted", r == ("j-timeout-job", True), str(r))

# (c) killed between the enqueue and save_state: the next tick finds the run dir and the job, no second enqueue
MODE.write_text("ok"); iss["number"] = 11; qs.write_text("")
r1 = m.submit_issue("frindle/priv", rc, iss, "m1")                       # enqueued (job j-ok), the poller "dies" before recording it
qs.write_text("[pending ] j-orphan  issue-priv-11                  m1   host=auto pid=None  exit=None\n")
c1 = ncalls()
r2 = m.submit_issue("frindle/priv", rc, iss, "m1")
check("restart after the enqueue: the next tick adopts the job", r2 == ("j-orphan", True), str(r2))
check("restart after the enqueue: no second mini-submit call, run dir not moved aside", ncalls() == c1 and not (T / "runs" / "issue-priv-11.attempt-1").exists())

# found only among the finished records
MODE.write_text("ok"); iss["number"] = 12; qs.write_text("")
m.submit_issue("frindle/priv", rc, iss, "m1")
qr.write_text(json.dumps([{"id": "j-other", "label": "issue-priv-120"}, {"id": "j-done", "label": "issue-priv-12"}]))   # the near-miss label first
c1 = ncalls()
r = m.submit_issue("frindle/priv", rc, iss, "m1")
check("a finished job under the exact label is adopted", r == ("j-done", True) and ncalls() == c1, str(r))
qr.write_text("[]")

# the queue cannot be read: never guess, never submit again
MODE.write_text("ok"); iss["number"] = 13
m.submit_issue("frindle/priv", rc, iss, "m1")
(T / "qdown").write_text("1"); c1 = ncalls()
r = m.submit_issue("frindle/priv", rc, iss, "m1")
check("queue unreadable with a leftover run dir: transient, no second submit", r == (None, False) and ncalls() == c1, str(r))
(T / "qdown").write_text("0")
# nothing enqueued and the queue answers: the old dir is moved aside and the submit goes ahead (existing behavior)
c1 = ncalls()
r = m.submit_issue("frindle/priv", rc, iss, "m1")
check("leftover run dir, queue has no such job: resubmitted", r == ("j-ok", True) and ncalls() == c1 + 1, str(r))

# only one of the two reads works: a missing id means nothing (reviewer round 3, must-fix 1)
for down, nm in (("status", 15), ("results", 16)):
    MODE.write_text("ok"); iss["number"] = nm; qs.write_text(""); qr.write_text("[]")
    m.submit_issue("frindle/priv", rc, iss, "m1")                       # enqueued, never recorded: a live orphan
    (T / "qdown").write_text(down); c1 = ncalls()
    r = m.submit_issue("frindle/priv", rc, iss, "m1")
    check(f"{down} read fails, the other is empty: transient, no second submit, no .attempt dir",
          r == (None, False) and ncalls() == c1 and not (T / "runs" / f"issue-priv-{nm}.attempt-1").exists(), str(r))
    (T / "qdown").write_text("0")

# --forget retires the old lifecycle's jobs: the reused label never adopts them (reviewer round 3, must-fix 2)
MODE.write_text("ok"); iss["number"] = 14; qs.write_text("")
m.submit_issue("frindle/priv", rc, iss, "m1")
qr.write_text(json.dumps([{"id": "j-old14", "label": "issue-priv-14"}]))
st = m.load_state(); st["jobs"]["frindle/priv#14"] = {"job": "j-old14", "status": "failed"}; m.save_state(st)
(T / "qdown").write_text("1")
check("--forget with the queue unreadable: refused, state kept", m.main(["--forget", "frindle/priv#14"]) == 1
      and "frindle/priv#14" in m.load_state()["jobs"])
(T / "qdown").write_text("0")
check("--forget: ok", m.main(["--forget", "frindle/priv#14"]) == 0)
check("--forget records the old job as stale", m.stale_jobs("issue-priv-14") == {"j-old14"}, str(m.stale_jobs("issue-priv-14")))
MODE.write_text("blip")
r = m.submit_issue("frindle/priv", rc, iss, "m1")
check("after --forget: a blip leaves a run dir, transient", r == (None, False), str(r))
MODE.write_text("ok"); c1 = ncalls()
r = m.submit_issue("frindle/priv", rc, iss, "m1")
check("after --forget + blip: the retry resubmits, the old job is not adopted", r == ("j-ok", True) and ncalls() == c1 + 1, str(r))
iss["number"] = 17
m.submit_issue("frindle/priv", rc, iss, "m1")
qr.write_text(json.dumps([{"id": "j-old17", "label": "issue-priv-17"}]))
st = m.load_state(); st["jobs"]["frindle/priv#17"] = {"job": "j-old17"}; m.save_state(st)
m.main(["--forget", "frindle/priv#17"])
shim.timeout_after_new = True
r = m.submit_issue("frindle/priv", rc, iss, "m1")
shim.timeout_after_new = False
check("after --forget: a timeout never adopts the old job", r == (None, False), str(r))
qr.write_text("[]")

# the remote queue client prints "id status model label": its live rows count too (reviewer round 4)
check("status row, local format", m.status_row_job("[running ] j-a  issue-priv-20  m1  host=auto", "issue-priv-20") == "j-a")
check("status row, remote format", m.status_row_job("j-b          pending   m1                       issue-priv-20", "issue-priv-20") == "j-b")
check("status row, remote format with a blank model", m.status_row_job("j-c          running                            issue-priv-20", "issue-priv-20") == "j-c")
check("status row, another label", m.status_row_job("j-d          pending   m1                       issue-priv-200", "issue-priv-20") is None)
MODE.write_text("ok"); iss["number"] = 21; qs.write_text(""); qr.write_text("[]")
m.submit_issue("frindle/priv", rc, iss, "m1")                           # enqueued, never recorded: a live orphan
qs.write_text("j-orphan21    pending   m1                       issue-priv-21\n"); c1 = ncalls()
r = m.submit_issue("frindle/priv", rc, iss, "m1")
check("remote status: the live orphan is adopted, not submitted again", r == ("j-orphan21", True) and ncalls() == c1, str(r))
iss["number"] = 22; qs.write_text("j-live22      running   m1                       issue-priv-22\n")
m.main(["--forget", "frindle/priv#22"])
check("remote status: --forget retires the live job", "j-live22" in m.stale_jobs("issue-priv-22"), str(m.stale_jobs("issue-priv-22")))
qs.write_text("")
held = open(T / "home" / "lock", "w"); fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
check("--forget while a tick holds the lock: exit 1", m.main(["--forget", "frindle/priv#22"]) == 1)
fcntl.flock(held, fcntl.LOCK_UN); held.close()
m.subprocess = subprocess
print("\n%d failed" % len(FAILS) if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
