#!/usr/bin/env python3
"""mini-issue-poller model choice and lane brake (owner rules 2026-12-11): a model LOADED now on any Mac beats a better-ranked
unloaded one (config "models" is ranked, best first); none loaded -> submit the best-ranked placeable model and let the
router load it (WAIT only when nothing can be placed or the per-Mac view is missing); 3 guard stops in a row pause the lane
(one notification, nothing queued, --resume clears); a normal finish resets the count. In-process, gh / notify / queue stubs.
Run on claude-sandbox, never on the Mac."""
import contextlib, importlib.machinery, importlib.util, io, json, os, sys, tempfile, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
T = Path(tempfile.mkdtemp(prefix="pollerlm-"))
os.environ["POLLER_HOME"] = str(T / "home")
(T / "home").mkdir()
os.environ.pop("POLLER_DB_PROBE", None)
NOTES = T / "notes.txt"
(T / "notify.sh").write_text(f"#!/bin/sh\necho \"$@\" >> {NOTES}\n"); (T / "notify.sh").chmod(0o755)
os.environ["POLLER_NOTIFY"] = str(T / "notify.sh")
FACTS = T / "facts.json"
os.environ["POLLER_MAC_FACTS"] = str(FACTS)
ld = importlib.machinery.SourceFileLoader("pollerlm", str(HERE / "mini-issue-poller"))
m = importlib.util.module_from_spec(importlib.util.spec_from_loader("pollerlm", ld))
ld.exec_module(m)
FAILS = []


def check(name, cond, extra=""):
    print(("ok   " if cond else "FAIL ") + name + ("" if cond else f"  {extra}"))
    if not cond:
        FAILS.append(name)


def facts(loaded=None, budget=100):
    """loaded: {mac: [models]} or None (no per-Mac view published at all)."""
    if loaded is None:
        FACTS.unlink(missing_ok=True)
        return
    FACTS.write_text(json.dumps({"version": 1, "written_at": Clock.now, "macs": {
        k: {"fresh": True, "loaded": v, "budget_gb": budget} for k, v in loaded.items()}}))


class Clock:
    now = 1_800_000_000.0

    def time(self):
        return Clock.now

    def __getattr__(self, k):
        return getattr(time, k)


m.time = Clock()


class R:
    returncode, stdout, stderr = 0, "", ""


GH = []
m.gh = lambda *a, check=True: (GH.append(list(a)), R())[1]
m.log = (lambda msg: print("LOG", msg)) if os.environ.get("T_DEBUG") else (lambda msg: None)


class FakeIntake:
    @staticmethod
    def meta_for(*a, **k):
        return None

    @staticmethod
    def tick(**k):
        return {"mode": "dry"}


m._intake = lambda: FakeIntake
RC = {"checkout": str(T / "co"), "base": "origin/main"}
m.owner_repos = lambda cfg: {"frindle/priv": RC}
ISSUES = {}
m.search_issues = lambda owner, label: ISSUES.get(label, {})
m.clear_stale_run = lambda name: None
SERVED, CATALOG, UP = [], [], set()
m.served_models = lambda: list(SERVED)
m.catalog_models = lambda cfg: list(CATALOG)
m.darkbloom_serving = lambda model: False      # only the daemon's per-Mac loaded view counts here
m.has_profile = lambda model: not model.startswith("noprof")
SUBMITS, RESULT, OUTCOME = [], [], {}


def fake_submit(repo, rc, issue, model, **k):
    SUBMITS.append(model)
    if RESULT:
        return RESULT.pop(0)
    jid = f"job{len(SUBMITS)}"
    return jid, True


m.submit_issue = fake_submit
m.outcome_of = lambda jid: OUTCOME.get(jid)


def issue(n, labels=("local-fix",)):
    return {"number": n, "title": "SECRET", "body": "SECRET", "author": {"login": "frindle"}, "labels": [{"name": x} for x in labels]}


def reset(cfg=None, n=1, served=(), catalog=(), up=None, loaded=None, budget=100):
    for f in (T / "home").iterdir():
        f.unlink()
    GH.clear(); SUBMITS.clear(); RESULT.clear(); OUTCOME.clear(); m._ENSURED.clear()
    SERVED[:] = list(served); CATALOG[:] = list(catalog); UP.clear(); UP.update(served if up is None else up)
    c = {"owner": "frindle", "label": "local-fix", "daily_cap": 40, "models": ["A"], "packager": "off", "retry_gap_s": 0,
         "owner_repos": False, "repos": {"frindle/priv": RC}}
    c.update(cfg or {})
    (T / "home" / "config.json").write_text(json.dumps(c))
    facts(loaded, budget)
    NOTES.write_text("")
    ISSUES.clear()
    ISSUES["local-fix"] = {"frindle/priv": [issue(n)]}
    ISSUES["claude-fix"] = {}


def tick():
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        m.main([])


def comments():
    return [c[c.index("--body") + 1] for c in GH if c[:2] == ["issue", "comment"]]


def labels_added():
    return [c[c.index("--add-label") + 1] for c in GH if c[:2] == ["issue", "edit"] and "--add-label" in c]


def last_job():
    return f"job{len(SUBMITS)}"




def run_issues(n_issues, outcomes):
    """Queue n_issues (all on model A), then finish them with `outcomes` in order and tick once."""
    ISSUES["local-fix"] = {"frindle/priv": [issue(i) for i in range(1, n_issues + 1)]}
    tick()
    for i, o in enumerate(outcomes, 1):
        OUTCOME[f"job{i}"] = o
    tick()


def notes():
    return [l for l in NOTES.read_text().splitlines() if l]


K = "frindle/priv#1"
# 1. a loaded model beats a higher-ranked unloaded one
reset({"models": ["A", "B"]}, loaded={"sorna": ["B"], "ingen": []})
tick()
check("loaded B beats higher-ranked unloaded A", SUBMITS == ["B"], str(SUBMITS))

# 2. a higher-ranked loaded model beats a lower-ranked loaded one
reset({"models": ["A", "B"]}, loaded={"sorna": ["B"], "nublar": ["A"]})
tick()
check("ranked A beats ranked B when both are loaded (on different Macs)", SUBMITS == ["A"], str(SUBMITS))
reset({"models": ["A", "B"]}, loaded={"sorna": ["Z", "B"]})
m.has_profile = lambda model: not model.startswith("noprof") and model != "Z"
tick()
check("a loaded model without a profile is never picked", SUBMITS == ["B"], str(SUBMITS))
m.has_profile = lambda model: not model.startswith("noprof")

# 3. none loaded: the best placeable model is submitted instead of WAIT
reset({"models": ["A", "B"]}, loaded={"ingen": [], "sorna": []})
tick()
check("none loaded: submits the best-ranked model (load requested)", SUBMITS == ["A"], str(SUBMITS))
reset({"models": ["qwen3.5-35b-a3b", "B"]}, loaded={"ingen": [], "sorna": []}, budget=20)
tick()
check("none loaded: a model too big for every Mac is skipped for the next placeable one", SUBMITS == ["B"], str(SUBMITS))
reset({"models": ["A", "B"]}, loaded=None)
tick()
check("no per-Mac view published: nothing is queued blind (WAIT)", SUBMITS == [], str(SUBMITS))

# 4. three guard stops in a row pause the lane
reset({"models": ["A", "B", "C", "D"]}, loaded={"ingen": ["A", "B", "C", "D"]})
run_issues(3, ["guard"] * 3)
st = m.load_state()
check("3 guard stops: lane_pause set", bool(st.get("lane_pause")), str(st.get("lane_pause")))
check("3 guard stops: exactly one notification", len(notes()) == 1, str(notes()))
check("paused in the same tick: the three retries were not queued", len(SUBMITS) == 3, str(SUBMITS))
n = len(SUBMITS)
ISSUES["local-fix"]["frindle/priv"].append(issue(9))
tick(); tick()
check("paused: nothing new queued (retries and new issue)", len(SUBMITS) == n, str(SUBMITS))
check("paused: still exactly one notification", len(notes()) == 1, str(notes()))
check("paused: status.json says so", json.loads((T / "home" / "status.json").read_text())["lane_pause"] is not None
      and json.loads((T / "home" / "status.json").read_text())["result"] == "paused")
m.main(["--resume"])
tick()
check("--resume clears the pause and the lane queues again", len(SUBMITS) > n and not m.load_state().get("lane_pause"), str(SUBMITS))

# 5. a normal finish resets the count
reset({"models": ["A", "B", "C", "D"]}, loaded={"ingen": ["A", "B", "C", "D"]})
run_issues(5, ["guard", "guard", "failed", "guard", "guard"])
st = m.load_state()
check("guard, guard, normal, guard, guard: not paused", not st.get("lane_pause") and st.get("guard_streak") == 2, str((st.get("lane_pause"), st.get("guard_streak"))))
check("no notification", notes() == [], str(notes()))

# 6. a final-failed issue is picked again once its local-failed label is gone
reset({"models": ["A"]}, loaded={"ingen": ["A"]})
st = m.load_state(); st["jobs"][K] = {"status": "failed", "job": "old", "model": "A"}; st["tries"] = {K: {"models": [], "infra": 0}}; m.save_state(st)
ISSUES["local-fix"] = {"frindle/priv": [issue(1, ("local-fix", "local-failed"))]}
tick()
check("failed + local-failed still present: skipped", SUBMITS == [], str(SUBMITS))
ISSUES["local-fix"] = {"frindle/priv": [issue(1)]}
tick()
check("failed + local-failed removed: picked again, old tries dropped", SUBMITS == ["A"] and K not in (m.load_state().get("tries") or {}), str(SUBMITS))

# 7. class_models: an intake-filed issue runs on its class's model, and waits (never falls back) when that model is not loaded
FakeIntake.meta_for = staticmethod(lambda *a, **k: {"error_class": "parse"})
reset({"models": ["A", "B"], "class_models": {"parse": ["B"]}}, loaded={"ingen": ["A", "B"]})
tick()
check("class model loaded: submitted on it", SUBMITS == ["B"], str(SUBMITS))
reset({"models": ["A", "B"], "class_models": {"parse": "B"}}, loaded={"ingen": ["A"]})
tick()
check("class model not loaded but placeable: submitted on it (router loads it), not on loaded A", SUBMITS == ["B"], str(SUBMITS))
reset({"models": ["A", "B"], "class_models": {"parse": "B"}}, loaded=None)
tick()
check("class model neither loaded nor placeable: waits, no fallback", SUBMITS == [], str(SUBMITS))
FakeIntake.meta_for = staticmethod(lambda *a, **k: None)

print(f"\n{len(FAILS)} failed" if FAILS else "\nALL PASS")
sys.exit(1 if FAILS else 0)
