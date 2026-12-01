#!/usr/bin/env python3
"""Per-row queue actions in the dashboard (hold / resume / pause / stop / resolve-and-clear).
Runs the page's own rowActionKeys() under node, checks the handlers hit the right routes in the
page source, and checks the server route + the hold-on-running error text.
Run: python3 test-dashboard-row-actions.py [--src PATH]"""
import importlib.util, json, os, re, subprocess, sys, tempfile
from importlib.machinery import SourceFileLoader
from pathlib import Path

HERE = Path(__file__).resolve().parent
FAILS = []
SRC = Path(sys.argv[sys.argv.index("--src") + 1]) if "--src" in sys.argv else HERE / "ollama-queue-api.py"


def check(name, got, want):
    ok = got == want
    print(("ok  " if ok else "FAIL") + f": {name}" + ("" if ok else f"  (got {got!r}, want {want!r})"))
    if not ok:
        FAILS.append(name)


home = tempfile.mkdtemp(prefix="dash-rowact-")
os.environ["HOME"] = home
os.symlink(str(HERE), os.path.join(home, "bin"))
sys.path.insert(0, str(HERE))
ld = SourceFileLoader("qapi_rowact", str(SRC))
m = importlib.util.module_from_spec(importlib.util.spec_from_loader("qapi_rowact", ld))
ld.exec_module(m)
html = m.FRONTEND_HTML
api_src = SRC.read_text()


def grab(name):
    mm = re.search(r"^(?:async )?function " + name + r"\(.*?\n}\n", html, re.S | re.M)
    return mm.group(0) if mm else None


fn = grab("rowActionKeys")
check("rowActionKeys present", bool(fn), True)
rs = re.search(r"^const ROW_RESOLVABLE = .*$", html, re.M)
check("ROW_RESOLVABLE present", bool(rs), True)
cases = {"pending": ["hold"], "held": ["resume"], "paused": ["resume"], "running": ["pause", "stop"],
         "failed": ["resolve"], "blocked": ["resolve"], "gate_nonpass": ["resolve"], "needs_opus": ["resolve"],
         "done": [], "planned": []}
js = rs.group(0) + "\n" + fn + "\nconst c=%s;const o={};for(const s in c)o[s]=rowActionKeys({status:s});" % json.dumps(cases) + \
     "o.gpu=rowActionKeys({status:'running',job_kind:'gpu_exclusive'});console.log(JSON.stringify(o));"
r = subprocess.run(["node", "-e", js], capture_output=True, text=True)
check("node ran", r.returncode, 0)
o = json.loads(r.stdout) if r.returncode == 0 else {}
for st, want in cases.items():
    check(f"buttons for {st}", o.get(st), want)
check("running GPU-exclusive job: Stop only, no Pause", o.get("gpu"), ["stop"])

for name, needle in [
    ("Hold -> POST /hold with a confirm", "/hold', {method: 'POST'});\n      if (!r.ok) alert('Could not hold"),
    ("Hold asks first", "confirm(`Hold \"${j.label}\"?"),
    ("Resume -> POST /resume, shows server error", "/resume', {method: 'POST'});\n      if (!r.ok) alert('Could not resume"),
    ("Stop -> POST /stop, shows server error", "/stop', {method: 'POST'});\n      if (!r.ok) alert('Could not stop"),
    ("Stop confirm says not resumable and work not kept", "NOT resumable -- its unsaved work is not kept"),
    ("Resolve -> POST /resolve", "'/resolve', {method: 'POST'});"),
    ("Resolve then clears via /api/runs/<id>/clear", "'/api/runs/' + id + '/clear'"),
    ("Resolve honours the sign-off override prompt", "askClear(j.label, !!j.awaiting_signoff)"),
    ("Resolve shows the server error", "alert('Could not resolve"),
    ("menu has data-hold / data-stop / data-resolve", "data-hold title"),
]:
    check(name, needle in html, True)
check("stop button markup", "data-stop title" in html and "data-resolve title" in html, True)

# server side
check("POST /stop route wired", 'r"^/api/jobs/([^/]+)/stop$"' in api_src and "return self._stop(m.group(1))" in api_src, True)
check("_stop calls stop_job only (not the plan-cancel)", bool(re.search(r"def _stop\(self, job_id\):.*?q\.stop_job\(job_id\)", api_src, re.S))
      and "_mark_plan_cancelled_by_id" not in re.search(r"def _stop\(self, job_id\):.*?\n    def _resume", api_src, re.S).group(0), True)

# hold-on-running error text (ollama-queue.py)
qsrc = (HERE / "ollama-queue.py").read_text()
check("hold-on-running text no longer names a nonexistent `pause` subcommand", "use `pause`/`stop`" in qsrc, False)

# runtime: hold_job on a running job raises the new text (state faked through _Locked)
ql = SourceFileLoader("q_rowact", str(HERE / "ollama-queue.py"))
qm = importlib.util.module_from_spec(importlib.util.spec_from_loader("q_rowact", ql))
ql.exec_module(qm)


class _FakeLock:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def load(self):
        return {"jobs": [{"id": "abc123", "status": "running", "label": "x"}]}

    def save(self, state):
        raise AssertionError("hold on a running job must not write state")


qm._Locked = _FakeLock
try:
    qm.hold_job("abc123")
    msg = ""
except qm.QueueActionError as e:
    msg = str(e)
check("hold_job on a running job: message names dashboard Pause/Stop and CLI stop", 
      "dashboard's Pause or Stop" in msg and "CLI `stop <id>`" in msg, True)
check("hold_job message no longer says `pause` subcommand", "`pause`" in msg, False)

print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED: {FAILS}")
sys.exit(1 if FAILS else 0)
