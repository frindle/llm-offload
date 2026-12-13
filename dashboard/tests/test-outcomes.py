#!/usr/bin/env python3
"""_outcomes_rows (the Recent outcomes panel's server side) over the state shapes mini-issue-poller and
local-fix-escalator write, and familyKey (how unattached verdicts group), run with node.
Run: python3 tests/test-outcomes.py"""
import importlib.util, os, re, subprocess, sys, tempfile
from importlib.machinery import SourceFileLoader
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE.parent / "src" / "ollama-queue-api.py"
home = tempfile.mkdtemp(prefix="outcomes-")
real_bin = os.environ.get("OLLAMA_PIPELINE_BIN", str(Path(os.environ["HOME"]) / "bin"))
os.environ["HOME"] = home
os.symlink(real_bin, os.path.join(home, "bin"))
ld = SourceFileLoader("qapi_out", str(SRC))
m = importlib.util.module_from_spec(importlib.util.spec_from_loader("qapi_out", ld))
ld.exec_module(m)

fails = []
def check(name, got, want):
    ok = got == want
    print(("ok  " if ok else "FAIL") + f": {name}" + ("" if ok else f"  (got {got!r}, want {want!r})"))
    if not ok:
        fails.append(name)

poller = {"jobs": {
    "octo/a#1": {"status": "passed", "finished": "2026-12-10T09:00:00", "queued": "2026-12-10T08:00:00"},
    "octo/a#2": {"status": "failed", "finished": "2026-12-11T09:00:00", "fail_detail": "tried model-a, model-b"},
    "octo/a#3": {"status": "handed-off", "finished": "2026-12-09T09:00:00"},
    "octo/a#4": {"status": "queued", "queued": "2026-12-12T09:00:00"}}}
esc = {"issues": {"octo/a#2": {"step": "done", "paid_day": "2026-12-11"},
                  "octo/a#5": {"step": "skipped"}, "octo/a#6": {"step": "calling"}}}
r = m._outcomes_rows(poller, esc)
check("finished attempts only, newest first", [(x["kind"], x["subject"], x["outcome"]) for x in r],
      [("local-fix", "octo/a#2", "failed"), ("paid fix", "octo/a#2", "escalated"), ("local-fix", "octo/a#1", "fixed"),
       ("local-fix", "octo/a#3", "escalated")])
check("failure reason is the poller's detail", r[0]["reason"], "tried model-a, model-b")
esc2 = {"issues": {"octo/a#9": {"step": "failed", "paid_day": "2026-12-11", "fail_detail": "budget exhausted"}}}
check("paid fix failure shows its real reason", m._outcomes_rows({}, esc2)[0]["reason"], "budget exhausted")
now = 1_800_000_000
iso = lambda age: __import__("datetime").datetime.fromtimestamp(now - age, __import__("datetime").timezone.utc).isoformat()
rows = [{"host": "h1", "timestamp": iso(60 * i)} for i in range(150)] + [{"host": "h2", "timestamp": iso(90000)}, {"host": "h2", "timestamp": "junk"}]
check("throughput counts every row in the 24h window (no 100 cap)", m._throughput_counts(rows, now), {"h1": {"h": 61, "d": 150}})
check("capped at the limit", len(m._outcomes_rows({"jobs": {f"o/r#{i}": {"status": "failed", "finished": "2026-12-01T00:00:00"} for i in range(30)}}, {})), 10)
check("missing state files give no rows", m._outcomes_rows({}, None), [])

fn = re.search(r"function familyKey\(.*?\n\}\n", SRC.read_text(), re.S).group(0)
js = fn + "console.log(JSON.stringify(%s.map(familyKey)));" % '["bench-s1-gemma-i0a3f-r2","bench-s1-gemma-i0b4e-r1","review-x [auto-fix r2]","plain-label"]'
out = subprocess.run(["node", "-e", js], capture_output=True, text=True).stdout.strip()
check("familyKey strips the per-run tail", out, '["bench-s1-gemma","bench-s1-gemma","review-x","plain-label"]')
sys.exit(1 if fails else 0)
