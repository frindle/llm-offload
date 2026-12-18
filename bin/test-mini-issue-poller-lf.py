#!/usr/bin/env python3
"""mini-issue-poller, local-fix pipeline rules: transient retry (3 attempts, no cap spend), must-not-offload hand-off to claude-fix,
draft PR before "awaiting review", notifications (deduped), WAIT episodes, claude-fix lister, label ensure, status.json shape,
--status, remote pass-through. In-process with gh / notify / mini-auto stubs. Run on claude-sandbox, never on the Mac."""
import importlib.machinery, importlib.util, io, json, os, stat, subprocess, sys, tempfile, time, contextlib, fcntl
from pathlib import Path

HERE = Path(__file__).resolve().parent
T = Path(tempfile.mkdtemp(prefix="pollerlf-"))
os.environ["POLLER_HOME"] = str(T / "home")
(T / "home").mkdir()
NOTE = T / "notify.calls"
stub = T / "notify"
stub.write_text('#!/usr/bin/env python3\nimport json, sys\nopen(%r, "a").write(json.dumps(sys.argv[1:]) + "\\n")\n' % str(NOTE))
stub.chmod(0o755)
os.environ["POLLER_NOTIFY"] = str(stub)
os.environ["POLLER_MAC_FACTS"] = "/nonexistent/facts.json"
ld = importlib.machinery.SourceFileLoader("pollerlf", str(HERE / "mini-issue-poller"))
m = importlib.util.module_from_spec(importlib.util.spec_from_loader("pollerlf", ld))
ld.exec_module(m)
FAILS = []


def check(name, cond, extra=""):
    print(("ok   " if cond else "FAIL ") + name + ("" if cond else f"  {extra}"))
    if not cond:
        FAILS.append(name)


class R:
    returncode, stdout, stderr = 0, "", ""


GH = []
FAILED_NUMS = set()


def fake_gh(*a, check=True):
    GH.append(list(a))
    if a[:2] == ("issue", "edit") and "local-failed" in a:
        FAILED_NUMS.add(a[2])
    return R()


class FakeIntake:
    @staticmethod
    def meta_for(*a, **k):
        return None

    @staticmethod
    def tick(**k):
        return {"mode": "dry", "off": False, "considered": 1, "filed": 0, "would_file": 1, "notified": 0, "skipped": {}, "errors": 0,
                "budget": {"local": {"used": 0, "cap": 2}, "claude": {"used": 0, "cap": 2}}}


m.gh = fake_gh
m._intake = lambda: FakeIntake
def _pick(cfg, st=None, tried=()):
    left = [x for x in ("m1",) if x not in tried]
    return (left[0] if left else None), {"served": ["m1"], "picked_from": "config" if left else None, "no_profile": [], "untried_served": left, "reason": None}


m.pick_model = _pick
m.log = lambda msg: None
def _with_failed_label(found):
    """The fake GitHub shows local-failed on an issue once the poller added it (labels are real state on GitHub)."""
    return {r: [dict(i, labels=list(i["labels"]) + [{"name": "local-failed"}]) if str(i["number"]) in FAILED_NUMS else i for i in iss]
            for r, iss in found.items()}


ISSUES = {}
m.search_issues = lambda owner, label: _with_failed_label(ISSUES.get(label, {}))
RC = {"checkout": str(T / "co"), "base": "origin/main"}
m.owner_repos = lambda cfg: {"frindle/priv": RC}
SUBMIT = []
m.submit_issue = lambda repo, rc, issue, model, **k: SUBMIT.pop(0) if SUBMIT else ("job1", True)
OUTCOME = {}
m.outcome_of = lambda jid: OUTCOME.get(jid)


def issue(n, labels=("local-fix",)):
    return {"number": n, "title": "SECRET TITLE", "body": "SECRET BODY", "author": {"login": "frindle"}, "labels": [{"name": x} for x in labels]}


def reset(cfg=None, issues=()):
    for f in (T / "home").iterdir():
        f.unlink()
    NOTE.unlink(missing_ok=True)
    GH.clear(); SUBMIT.clear(); OUTCOME.clear(); m._ENSURED.clear()
    c = {"owner": "frindle", "label": "local-fix", "daily_cap": 5, "models": ["m1"], "packager": "off", "retry_gap_s": 0,
         "owner_repos": False, "repos": {"frindle/priv": RC}}
    c.update(cfg or {})
    (T / "home" / "config.json").write_text(json.dumps(c))
    ISSUES.clear(); FAILED_NUMS.clear()
    ISSUES["local-fix"] = {"frindle/priv": [issue(n) for n in issues]} if issues else {}
    ISSUES["claude-fix"] = {}


def notes():
    return [json.loads(x) for x in NOTE.read_text().splitlines()] if NOTE.exists() else []


def writes():
    return [c for c in GH if c[:2] in (["issue", "edit"], ["issue", "comment"])]


def comments():
    return [c[c.index("--body") + 1] for c in GH if c[:2] == ["issue", "comment"]]


def run_main(*args):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        m.main(list(args))
    return out.getvalue()


# 1. transient failures: retried, never spend the cap, final after 3 with failed + local-failed + one notification
reset(issues=[5])
SUBMIT[:] = [(None, False)] * 3
run_main(); run_main()
st = m.load_state()
check("transient x2: no GitHub write, nothing tracked, cap not spent", not writes() and not st["jobs"] and m.accepted_today(st) == 0 and st["attempts"]["frindle/priv#5"] == 2, str(GH))
check("transient x2: no notification yet", not notes())
run_main()
st = m.load_state()
check("3rd failure: failed comment and local-failed label", comments() == ["failed"] and any("local-failed" in c for c in GH if c[:2] == ["issue", "edit"]), str(GH))
check("3rd failure: tracked as failed, cap still not spent", st["jobs"]["frindle/priv#5"]["status"] == "failed" and m.accepted_today(st) == 0)
check("3rd failure: one notification with repo#n only", len(notes()) == 1 and "frindle/priv#5" in notes()[0][-1] and "SECRET" not in json.dumps(notes()), str(notes()))
SUBMIT[:] = [(None, False)]
GH.clear(); run_main()
check("after the final failure the issue is not retried", not writes() and len(SUBMIT) == 1)

# 1b. retry spacing and recovery
reset({"retry_gap_s": 300}, issues=[6])
SUBMIT[:] = [(None, False)]
run_main(); run_main()
check("retry gap: the second tick does not retry yet", len(SUBMIT) == 0 and m.load_state()["attempts"]["frindle/priv#6"] == 1)
reset(issues=[7])
SUBMIT[:] = [(None, False), ("job7", True)]
run_main(); run_main()
st = m.load_state()
check("recovery on attempt 2: queued, cap spent once, attempts cleared", st["jobs"]["frindle/priv#7"]["status"] == "queued" and m.accepted_today(st) == 1
      and "frindle/priv#7" not in st.get("attempts", {}) and comments() == ["queued"], str(GH))

# 2. must-not-offload refusal at submit: hand-off, no cap, one notification
reset(issues=[8])
SUBMIT[:] = [(None, "refused")]
run_main()
edit = [c for c in GH if c[:2] == ["issue", "edit"]]
check("refusal: local-fix removed, claude-fix added", len(edit) == 1 and "--remove-label" in edit[0] and edit[0][edit[0].index("--remove-label") + 1] == "local-fix"
      and edit[0][edit[0].index("--add-label") + 1] == "claude-fix", str(edit))
check("refusal: one fixed comment, no refusal detail", comments() == ["needs a person"] and "must" not in json.dumps(GH).replace("must-not", "x") .lower().replace("x-offload", ""))
st = m.load_state()
check("refusal: cap not spent, tracked as handed-off", m.accepted_today(st) == 0 and st["jobs"]["frindle/priv#8"]["status"] == "handed-off")
check("refusal: notified once", len(notes()) == 1 and "frindle/priv#8" in notes()[0][-1], str(notes()))
GH.clear(); run_main()
check("refusal: nothing repeated on the next tick", not writes() and len(notes()) == 1)
check("refusal is classified: C3, AUTO_FORBID, phase=refused; a clone error is not",
      m.is_refusal("mini-submit: FAIL C3 must-not-offload: repo 'resell'") and m.is_refusal("FAIL bad-spec mode=auto phase=refused must-not-offload: x")
      and not m.is_refusal("mini-submit: FAIL C0 self-test") and not m.is_refusal("fatal: unable to access"))

# 2b. a job the runner refuses after it was queued: hand-off and the cap comes back
reset(issues=[9])
run_main()
check("queued job spent the cap", m.accepted_today(m.load_state()) == 1)
OUTCOME["job1"] = "refused"
GH.clear(); run_main()
st = m.load_state()
check("runner refusal: handed to claude-fix, cap refunded, notified", st["jobs"]["frindle/priv#9"]["status"] == "handed-off" and m.accepted_today(st) == 0
      and comments() == ["needs a person"] and len(notes()) == 1)

# 3. draft PR before "awaiting review"
reset(issues=[10])
run_main()
OUTCOME["job1"] = "passed"
order = []
tries = []
def pr(repo, n, rec, checkout=None):
    tries.append(1)
    order.append("pr")
    if len(tries) < 3:
        raise RuntimeError("boom")
    return "https://github.com/frindle/priv/pull/12"
m.open_draft_pr = pr
real_status = m.set_status
m.set_status = lambda repo, n, word, label, extra=None, detail=None, also_label=None: (order.append(word), real_status(repo, n, word, label, extra, detail, also_label))
GH.clear()
run_main(); run_main()
check("PR failing: no 'awaiting review', no local-review", not any("local-review" in json.dumps(c) for c in GH) and "passed checks, awaiting review" not in comments(), str(GH))
run_main()
check("PR opened on the 3rd try: PR first, then the passed comment with its link", order[-2:] == ["pr", "passed checks, awaiting review"]
      and comments()[-1] == "passed checks, awaiting review\n\nhttps://github.com/frindle/priv/pull/12", str(comments()))
check("PR opened: local-review set, state passed", any(c[:2] == ["issue", "edit"] and "local-review" in c for c in GH) and m.load_state()["jobs"]["frindle/priv#10"]["status"] == "passed")
check("PR opened: one notification with repo#n and the link", len(notes()) == 1 and "frindle/priv#10" in notes()[0][-1] and "pull/12" in notes()[0][-1], str(notes()))
n0 = len(GH); run_main()
check("passed job is not reported again", len(GH) == n0 and len(tries) == 3)
# never opened: 3 failures -> local-failed + notify
reset(issues=[11])
run_main()
OUTCOME["job1"] = "passed"
m.open_draft_pr = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no"))
GH.clear()
for _ in range(3):
    run_main()
check("PR never opens: local-failed, 'failed', one notification, no passed comment", comments() == ["failed"]
      and any("local-failed" in c for c in GH if c[:2] == ["issue", "edit"]) and len(notes()) == 1 and "passed checks, awaiting review" not in comments(), str((GH, notes())))
# comment fails after the PR opened: the PR is not opened twice
reset(issues=[13])
run_main()
OUTCOME["job1"] = "passed"
opens = []
m.open_draft_pr = lambda *a, **k: opens.append(1) or "https://github.com/frindle/priv/pull/3"
m.set_status = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("gh down"))
run_main()
m.set_status = lambda repo, n, word, label, extra=None, detail=None, also_label=None: real_status(repo, n, word, label, extra, detail, also_label)
run_main()
check("PR exists, comment retried without a second PR", len(opens) == 1 and m.load_state()["jobs"]["frindle/priv#13"]["status"] == "passed")
reset(issues=[14])
run_main()
OUTCOME["job1"] = "failed"
GH.clear(); run_main()
check("failed job (its only model tried): 'failed' + tried names, local-failed, notified", comments() == ["failed\n\ntried: m1 (failed)"] and len(notes()) == 1, str(comments()))

# 4. WAIT episodes
reset(issues=[15])
m.pick_model = lambda cfg, st=None, tried=(): (None, {"served": [], "picked_from": None, "no_profile": [], "untried_served": [], "reason": "no served model"})
run_main()
st = m.load_state()
check("WAIT starts an episode, no notification", st["wait_since"] and not notes())
st["wait_since"] = time.time() - 3 * 3600
m.save_state(st)
run_main(); run_main()
check("WAIT over 2 h: notified once", len(notes()) == 1, str(notes()))
m.pick_model = _pick
run_main()
check("WAIT cleared: notified once more and the episode closed", len(notes()) == 2 and m.load_state()["wait_since"] is None, str(notes()))
run_main()
check("no further wait notifications", len(notes()) == 2)

# 5. claude-fix lister: first run records, new ones notify once, no issue text
reset()
ISSUES["claude-fix"] = {"frindle/priv": [issue(20, ("claude-fix",))]}
run_main()
check("claude-fix: first run only records existing issues", not notes())
ISSUES["claude-fix"] = {"frindle/priv": [issue(20, ("claude-fix",)), issue(21, ("claude-fix",))]}
run_main(); run_main()
check("claude-fix: a new issue is notified once, without its text", len(notes()) == 1 and "frindle/priv#21" in notes()[0][-1] and "SECRET" not in json.dumps(notes()), str(notes()))
check("claude-fix: never worked by the poller", not [c for c in GH if c[:2] in (["issue", "edit"], ["issue", "comment"])])

# 6. labels ensured once per repo and label
reset(issues=[30, 31])
run_main()
mk = [c for c in GH if c[:2] == ["label", "create"]]
check("local-queued ensured once for the repo before first use", [c[2] for c in mk] == ["local-queued"], str(mk))
first_edit = next(i for i, c in enumerate(GH) if c[:2] == ["issue", "edit"])
check("label created before the first edit", GH.index(mk[0]) < first_edit)

# 7. status.json shape on ok / wait / error / locked
def status():
    p = T / "home" / "status.json"
    return json.loads(p.read_text()), stat.S_IMODE(p.stat().st_mode)
KEYS = {"ts", "result", "wait_since", "lane_pause", "model", "accepted_today", "daily_cap", "jobs_by_status", "last_error", "intake", "served", "picked_from", "served_no_profile", "issues"}
reset(issues=[40])
run_main()
d, mode = status()
check("status ok: keys, mode 0600, model, counts, intake passthrough", set(d) == KEYS and mode == 0o600 and d["result"] == "ok" and d["model"] == "m1"
      and d["accepted_today"] == 1 and d["daily_cap"] == 5 and d["jobs_by_status"] == {"queued": 1} and d["intake"]["mode"] == "dry"
      and d["last_error"] is None and isinstance(d["ts"], float), str(d))
m.pick_model = lambda cfg, st=None, tried=(): (None, {"served": [], "picked_from": None, "no_profile": [], "untried_served": [], "reason": "no served model"})
run_main()
d, _ = status()
check("status wait: result wait, wait_since set, model null", d["result"] == "wait" and d["model"] is None and isinstance(d["wait_since"], float) and set(d) == KEYS, str(d))
m.pick_model = _pick
reset(issues=[41])
SUBMIT[:] = [(None, False)]
run_main()
d, _ = status()
check("status error (transient failure): result error, last_error short", d["result"] == "error" and d["last_error"] and len(d["last_error"]) <= 200, str(d))
real_tick = m.tick
m.tick = lambda dry=False: (_ for _ in ()).throw(RuntimeError("x" * 500))
run_main()
d, _ = status()
check("status error (tick raised): last_error capped", d["result"] == "error" and 0 < len(d["last_error"]) <= 200 and set(d) == KEYS)
m.tick = real_tick
lk = open(T / "home" / "lock", "w")
fcntl.flock(lk, fcntl.LOCK_EX)
out = run_main()
d, _ = status()
check("status locked: result locked, same keys", d["result"] == "locked" and set(d) == KEYS and "lock" in out, str(d))
lk.close()
out = run_main("--status")
j = json.loads(out)
check("--status prints state and status.json", "jobs" in j and j["status"]["result"] == "locked" and "accepted_today" in j)
reset(issues=[42])
run_main("--dry-run")
check("dry run writes no status.json and no state", not (T / "home" / "status.json").exists())

# 9. hand-off write that gh rejects is retried, notified only after it worked; failed write likewise; kill switch pauses
reset(issues=[60])
SUBMIT[:] = [(None, "refused")]
real_gh = m.gh
bad = {"n": 0}
def flaky(*a, check=True):
    if a[:2] == ("issue", "edit") and bad["n"] < 1:
        bad["n"] += 1
        raise RuntimeError("gh down")
    return fake_gh(*a, check=check)
m.gh = flaky
run_main()
st = m.load_state()
check("hand-off gh failure: pending, no notification, not lost", st["jobs"]["frindle/priv#60"]["status"] == "handoff-pending" and not notes(), str(st["jobs"]))
run_main()
st = m.load_state()
check("hand-off retried: handed-off, one comment, one notification, cap still 0", st["jobs"]["frindle/priv#60"]["status"] == "handed-off"
      and comments() == ["needs a person"] and len(notes()) == 1 and m.accepted_today(st) == 0, str((GH, notes())))
m.gh = fake_gh
# the claude-fix lister does not notify the same issue a second time
ISSUES["claude-fix"] = {"frindle/priv": [issue(60, ("claude-fix",))]}
m.save_state({**m.load_state(), "claude_seen": []})
run_main()
check("hand-off and the lister share one notification", len(notes()) == 1, str(notes()))
reset(issues=[61])
run_main()
OUTCOME["job1"] = "failed"
m.gh = lambda *a, check=True: (_ for _ in ()).throw(RuntimeError("gh down")) if a[:2] in (("issue", "edit"), ("issue", "comment")) else fake_gh(*a, check=check)
run_main()
st = m.load_state()
check("final failure with gh down: failed-pending, no notification", st["jobs"]["frindle/priv#61"]["status"] == "failed-pending" and not notes())
m.gh = fake_gh
GH.clear(); run_main()
st = m.load_state()
check("failed write retried: failed, comment, one notification", st["jobs"]["frindle/priv#61"]["status"] == "failed" and comments() == ["failed\n\ntried: m1 (failed)"] and len(notes()) == 1)
reset(issues=[62])
SUBMIT[:] = [(None, "paused")]
run_main()
st = m.load_state()
check("kill switch: nothing counted, nothing handed on, issue untracked, one deduped notice", not st["jobs"] and not st.get("attempts") and not writes()
      and len(notes()) == 1 and m.accepted_today(st) == 0, str((st, notes())))
SUBMIT[:] = [(None, "paused")]
run_main()
check("kill switch: the notice is not repeated", len(notes()) == 1)
# --forget clears the notified keys of that issue only
reset(issues=[63])
st = m.load_state(); st["notified"] = {"fail-frindle/priv#63": 1, "fail-frindle/priv#6": 1}; st["jobs"]["frindle/priv#63"] = {"status": "failed"}; m.save_state(st)
m.QUEUE_CLI = [sys.executable, "-c", "import sys; print('[]' if 'results' in sys.argv else '')"]   # an empty, readable queue
run_main("--forget", "frindle/priv#63")
check("--forget clears that issue's notified keys", list(m.load_state()["notified"]) == ["fail-frindle/priv#6"], str(m.load_state()["notified"]))

# 8. remote pass-through for a repo entry
auto = T / "auto"
auto.write_text('#!/usr/bin/env python3\nimport json, sys\nopen(%r, "a").write(json.dumps(sys.argv[1:]) + "\\n")\nprint("job_id: abc123")\n' % str(T / "auto.calls"))
auto.chmod(0o755)
import importlib
ld2 = importlib.machinery.SourceFileLoader("pollerlf2", str(HERE / "mini-issue-poller"))
m2 = importlib.util.module_from_spec(importlib.util.spec_from_loader("pollerlf2", ld2)); ld2.exec_module(m2)
m2.MINI_AUTO = [str(auto)]; m2.QUEUE_CLI = ["true"]; m2.log = lambda msg: None
m2._intake = lambda: FakeIntake
reset()
(T / "co" / ".git").mkdir(parents=True, exist_ok=True)
(T / "home" / "config.json").write_text(json.dumps({"owner": "frindle", "packager": "off", "auto_clone": False}))
rc = {"checkout": str(T / "co"), "base": "origin/main", "remote": True, "remote_python": "3.12", "deps_lock": "/x/lock.txt"}
jid, ok = m2.submit_issue("frindle/priv", rc, issue(50), "m1")
a = json.loads((T / "auto.calls").read_text().splitlines()[0])
check("remote repo entry: --remote, --remote-python, --deps-lock passed", ok is True and "--remote" in a and a[a.index("--remote-python") + 1] == "3.12"
      and a[a.index("--deps-lock") + 1] == "/x/lock.txt", str(a))
(T / "auto.calls").unlink()
m2.submit_issue("frindle/priv", {"checkout": str(T / "co")}, issue(51), "m1")
a = json.loads((T / "auto.calls").read_text().splitlines()[0])
check("plain repo entry: no remote flags", "--remote" not in a)

print("\n%d failed" % len(FAILS) if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
