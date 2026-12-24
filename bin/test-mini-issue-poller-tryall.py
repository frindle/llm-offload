#!/usr/bin/env python3
"""mini-issue-poller, owner rule "try every available Darkbloom model before the paid rung": a failed issue goes to the next untried
served model, local-failed only when none is left, waits (up to try_all_wait_s) for a catalog model that is not served, a hard
max_local_attempts ceiling, infrastructure stops do not count, a refusal still hands over at once, has_profile on the real
model_profiles.yaml, status.json "issues". In-process with gh / notify / queue stubs and a fake clock. Run on claude-sandbox, never on the Mac."""
import contextlib, importlib.machinery, importlib.util, io, json, os, sys, tempfile, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
T = Path(tempfile.mkdtemp(prefix="pollerta-"))
os.environ["POLLER_HOME"] = str(T / "home")
(T / "home").mkdir()
os.environ["POLLER_NOTIFY"] = "true"
os.environ.pop("POLLER_DB_PROBE", None)
os.environ["POLLER_MAC_FACTS"] = "/nonexistent/facts.json"
ld = importlib.machinery.SourceFileLoader("pollerta", str(HERE / "mini-issue-poller"))
m = importlib.util.module_from_spec(importlib.util.spec_from_loader("pollerta", ld))
ld.exec_module(m)
FAILS = []


def check(name, cond, extra=""):
    print(("ok   " if cond else "FAIL ") + name + ("" if cond else f"  {extra}"))
    if not cond:
        FAILS.append(name)


# ---- the real model_profiles.yaml (no POLLER_DB_PROBE): the models Darkbloom serves have a profile, a made-up one does not
check("has_profile reads the real file (no probe mode)", m.DB_PROBE_CMD is None)
check("real profiles: qwen3.5-35b-a3b is profiled", m.has_profile("qwen3.5-35b-a3b") is True)
check("real profiles: qwen3.6-35b-a3b-vl-mtp-mxfp8 is profiled", m.has_profile("qwen3.6-35b-a3b-vl-mtp-mxfp8") is True)
check("real profiles: a made-up name is not", m.has_profile("no-such-model-xyz-99b") is False)
# the Darkbloom catalog models the lane must be able to try (2026-12-17): each has a profile, and the 8-bit Gemma resolves to its own entry
for _cat in ("EigenLabs/Qwen3.8-27B-4bit-mtp", "gpt-oss-20b", "gemma-4-26b-8bit", "gemma-4-26b-qat-4bit", "qwen4-35b-a3b"):
    check(f"real profiles: catalog model {_cat} is profiled", m.has_profile(_cat) is True)
import model_profile as _mp
_pd = _mp.load_profiles()
check("gemma-4-26b-8bit resolves to the gemma-4-26b (8-bit) entry, not the 4-bit QAT one", _mp._find_entry(_pd, "gemma-4-26b-8bit")[0] == "gemma-4-26b", str(_mp._find_entry(_pd, "gemma-4-26b-8bit")[0]))
before = sys.path.count(str(HERE))
m.has_profile("qwen3.5-35b-a3b"); m.has_profile("qwen3.5-35b-a3b")
try:
    m._load_queue_module()
except Exception:
    pass
after1 = sys.path.count(str(HERE))
for _ in range(3):
    m.has_profile("qwen3.5-35b-a3b")
    try:
        m._load_queue_module()
    except Exception:
        pass
check("sys.path does not grow per tick", sys.path.count(str(HERE)) == after1 and after1 <= 2, f"{before} {after1} {sys.path.count(str(HERE))}")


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
m.log = lambda msg: None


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
FAILED_NUMS = set()


def _with_failed_label(found):
    """The fake GitHub shows local-failed on an issue once the poller added it (labels are real state on GitHub)."""
    return {r: [dict(i, labels=list(i["labels"]) + [{"name": "local-failed"}]) if str(i["number"]) in FAILED_NUMS else i for i in iss]
            for r, iss in found.items()}


_gh0 = m.gh
m.gh = lambda *a, **k: (FAILED_NUMS.add(a[2]) if a[:2] == ("issue", "edit") and "local-failed" in a else None, _gh0(*a, **k))[1]
ISSUES = {}
m.search_issues = lambda owner, label: _with_failed_label(ISSUES.get(label, {}))
m.clear_stale_run = lambda name: None
SERVED, CATALOG, UP = [], [], set()
m.served_models = lambda: list(SERVED)
m.catalog_models = lambda cfg: list(CATALOG)
m.darkbloom_serving = lambda model: model in UP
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


def reset(cfg=None, n=1, served=("A", "B"), catalog=(), up=None):
    for f in (T / "home").iterdir():
        f.unlink()
    GH.clear(); SUBMITS.clear(); RESULT.clear(); OUTCOME.clear(); m._ENSURED.clear()
    SERVED[:] = list(served); CATALOG[:] = list(catalog); UP.clear(); UP.update(served if up is None else up)
    c = {"owner": "frindle", "label": "local-fix", "daily_cap": 5, "models": ["A"], "packager": "off", "retry_gap_s": 0,
         "owner_repos": False, "repos": {"frindle/priv": RC}}
    c.update(cfg or {})
    (T / "home" / "config.json").write_text(json.dumps(c))
    ISSUES.clear(); FAILED_NUMS.clear()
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


K = "frindle/priv#1"

# 1. fails on A, B untried and served -> B next, not local-failed
reset()
tick()
check("first attempt on the config model A", SUBMITS == ["A"], str(SUBMITS))
OUTCOME[last_job()] = "failed"
GH.clear(); tick()
check("A failed: not local-failed, no comment yet", "local-failed" not in labels_added() and comments() == [], str(GH))
st = m.load_state()
check("A failed: recorded in tries, old job retired", [e["model"] for e in st["tries"][K]["models"]] == ["A"] and st["stale_jobs"]["issue-priv-1"] == ["job1"], str(st))
tick()
check("retry uses B, not A again", SUBMITS == ["A", "B"], str(SUBMITS))
check("retry does not spend the cap or repost 'queued'", m.accepted_today(m.load_state()) == 1 and comments() == [], str(comments()))
st = m.load_state()
check("retry is tracked as queued on B", st["jobs"][K]["status"] == "queued" and st["jobs"][K]["model"] == "B" and not st["tries"][K]["pending"])
d = json.loads((T / "home" / "status.json").read_text())
check("status.json issues: tried A, running B, nothing remaining", d["issues"][K]["tried"] == ["A"] and d["issues"][K]["running"] == ["B"] and d["issues"][K]["remaining"] == [] and d["issues"][K]["state"] == "queued", str(d["issues"]))

# 2. fails on every served model -> local-failed with the tried list
OUTCOME[last_job()] = "failed"
GH.clear(); tick()
check("failed on all served: local-failed", "local-failed" in labels_added(), str(GH))
check("comment lists the models tried (names only)", comments() == ["failed\n\ntried: A (failed), B (failed)"], str(comments()))
st = m.load_state()
check("final state failed", st["jobs"][K]["status"] == "failed" and st["tries"][K]["pending"] is False or st["jobs"][K]["status"] == "failed")
n = len(SUBMITS); GH.clear(); tick()
check("a failed-final issue is not retried", len(SUBMITS) == n and not GH)

# 3. an untried catalog model that is not served: WAIT, then escalate after try_all_wait_s
reset({"try_all_wait_s": 1000}, served=("A",), catalog=("A", "C"))
tick(); OUTCOME[last_job()] = "failed"
GH.clear(); tick()
check("only A served, C in the catalog unserved: waits, no local-failed", "local-failed" not in labels_added() and m.load_state()["tries"][K]["pending"], str(GH))
Clock.now += 500; tick(); tick()
check("still waiting before try_all_wait_s", "local-failed" not in labels_added() and len(SUBMITS) == 1, str(GH))
d = json.loads((T / "home" / "status.json").read_text())
check("status.json: waiting, remaining names C", d["issues"][K]["state"] == "waiting" and d["issues"][K]["remaining"] == ["C"] and d["issues"][K]["tried"] == ["A"], str(d["issues"]))
Clock.now += 600; GH.clear(); tick()
check("after try_all_wait_s: escalates local-failed", "local-failed" in labels_added(), str(GH))
check("comment names the tried model and says the rest were not served in time", comments() == ["failed\n\ntried: A (failed); the remaining models were not served in time"], str(comments()))
# ... and while waiting, C getting served ends the wait with an attempt on C
reset({"try_all_wait_s": 1000}, served=("A",), catalog=("A", "C"))
tick(); OUTCOME[last_job()] = "failed"; tick()
Clock.now += 100; SERVED.append("C"); UP.add("C"); tick()
check("a waiting issue runs on the model once it is served", SUBMITS == ["A", "C"], str(SUBMITS))
# the wait also ends when nothing at all is served (Darkbloom down): not an exhausted list
reset({"try_all_wait_s": 1000}, served=("A",))
tick(); OUTCOME[last_job()] = "failed"; tick()
SERVED[:] = []; UP.clear(); GH.clear(); tick()
check("Darkbloom unreachable: waits, never local-failed as 'exhausted'", "local-failed" not in labels_added(), str(GH))

# 4. max_local_attempts ceiling
reset({"max_local_attempts": 2}, served=("A", "B", "C", "D"))
tick(); OUTCOME[last_job()] = "failed"; tick()
OUTCOME[last_job()] = "failed"; GH.clear(); tick()
check("ceiling 2: stops after two models though C, D are untried and served", SUBMITS == ["A", "B"] and "local-failed" in labels_added(), str((SUBMITS, GH)))
check("ceiling comment says so", comments() == ["failed\n\ntried: A (failed), B (failed); stopped at the limit of 2 attempts"], str(comments()))
reset(served=tuple("ABCDEFGHIJKLMN"))
for i in range(16):
    tick()
    OUTCOME[last_job()] = "failed"
check("default ceiling is 12", SUBMITS == list("ABCDEFGHIJKL") and "local-failed" in labels_added(), str(SUBMITS))

# 4b. the queue's model ladder is live: it walks the whole list for each job, so no ceiling here and no second walk after it
reset({"max_local_attempts": 2}, served=("A", "B", "C"))
os.environ["QUEUE_TTC_LADDER_MODE"] = "live"
for i in range(3):
    tick(); OUTCOME[last_job()] = "failed"
GH.clear(); tick()
check("ladder live: the attempt ceiling does not end the walk", SUBMITS == ["A", "B", "C"] and comments() == ["failed\n\ntried: A (failed), B (failed), C (failed)"], str((SUBMITS, GH)))
reset(served=("A", "B"))
tick(); OUTCOME[last_job()] = "failed"
m.LADDER_USED[last_job()] = "models tried: A, B; skipped: C (context too small)"
GH.clear(); tick(); tick()
check("a job whose ladder is used up escalates at once, with what was tried and skipped",
      SUBMITS == ["A"] and "local-failed" in labels_added() and comments() == ["failed\n\nmodels tried: A, B; skipped: C (context too small)"], str((SUBMITS, GH)))
m.LADDER_USED.clear()
os.environ.pop("QUEUE_TTC_LADDER_MODE")

# 5. infrastructure stop does not count against the model
reset(served=("A", "B"))
tick(); OUTCOME[last_job()] = "infra"
GH.clear(); tick(); tick()
st = m.load_state()
check("infra: nothing recorded against A, retried on A", SUBMITS == ["A", "A"] and not st["tries"][K]["models"] and st["tries"][K]["infra"] == 1, str(SUBMITS))
check("infra: no failure comment or label", comments() == [] and "local-failed" not in labels_added(), str(GH))
OUTCOME[last_job()] = "failed"; tick(); tick()
check("a real failure after an infra stop still moves to B", SUBMITS == ["A", "A", "B"], str(SUBMITS))
# a model failure after infra stops waits one retry_gap, not the infra backoff
reset({"retry_gap_s": 100}, served=("A", "B"))
tick(); OUTCOME[last_job()] = "failed"
st = m.load_state(); st.setdefault("tries", {}).setdefault(K, {"models": [], "infra": 0})["infra"] = 3; m.save_state(st)
tick()
st = m.load_state()
check("model failure after infra stops: no infra backoff multiplier", st["retry_at"][K] - m.time.time() <= 101, str(st["retry_at"]))
reset({"max_infra_retries": 2}, served=("A",))
for i in range(6):
    tick(); OUTCOME[last_job()] = "infra"
check("endless infra stops end in an escalation, not a loop", "local-failed" in labels_added() and len(SUBMITS) <= 4, str((SUBMITS, GH)))

# 6. refusal still hands over at once
reset(served=("A", "B"))
RESULT[:] = [(None, "refused")]
tick()
edit = [c for c in GH if c[:2] == ["issue", "edit"]]
check("refusal at submit: claude-fix at once, comment 'needs a person', no retry on B",
      comments() == ["needs a person"] and "claude-fix" in labels_added() and SUBMITS == ["A"] and not m.load_state().get("tries"), str((GH, SUBMITS)))
reset(served=("A", "B"))
tick(); OUTCOME[last_job()] = "failed"; tick()
OUTCOME[last_job()] = "refused"; GH.clear(); tick()
check("refusal by the runner on the retry: claude-fix at once, not local-failed", "claude-fix" in labels_added() and "local-failed" not in labels_added() and comments() == ["needs a person"], str(GH))
check("the retry's refusal does not refund a cap it never spent", m.accepted_today(m.load_state()) == 1)

# 7. exclude_models and no-profile models are not owed an attempt
reset({"exclude_models": ["B"]}, served=("A", "B", "noprofX"))
tick(); OUTCOME[last_job()] = "failed"; GH.clear(); tick()
check("excluded and unprofiled models are not candidates: local-failed after A", SUBMITS == ["A"] and "local-failed" in labels_added() and comments() == ["failed\n\ntried: A (failed)"], str((SUBMITS, GH)))

# 7b. final failure = hand-off to a Claude Code session (owner rule 12-10: no Claude API): local-failed + claude-fix in one edit,
# a comment naming each model with its failure class, and an open ESCALATIONS.md row
ESC = T / "escalations" / "ESCALATIONS.md"
ESC.unlink(missing_ok=True)
reset(served=("A", "B"))
tick(); OUTCOME[last_job()] = "guard"; tick(); tick(); OUTCOME[last_job()] = "failed"
GH.clear(); tick()
all_labels = [c[i + 1] for c in GH if c[:2] == ["issue", "edit"] for i, x in enumerate(c) if x == "--add-label"]
check("final failure: local-failed and claude-fix both added", "local-failed" in all_labels and "claude-fix" in all_labels, str(GH))
check("comment lists each model with its failure class", comments() == ["failed\n\ntried: A (guard stop), B (failed)"], str(comments()))
row = ESC.read_text() if ESC.exists() else ""
check("ESCALATIONS.md gets one open row for the issue, with the classes", row.count("\n") == 1 and row.startswith("- [ ] ") and "frindle/priv#1" in row and "A (guard stop), B (failed)" in row and "claude-fix" in row, row)
check("the claude-fix lister does not alert again for it", K in (m.load_state().get("claude_seen") or [K]))
n = len(SUBMITS); GH.clear(); tick()
check("hand-off is once: no second row or label on a later tick", len(SUBMITS) == n and not GH and ESC.read_text() == row)
# an unwritable index must not break the final write
os.environ["POLLER_ESC_INDEX"] = "/proc/nope/ESCALATIONS.md"
reset(served=("A",)); tick(); OUTCOME[last_job()] = "failed"; GH.clear(); tick()
check("an index write error never blocks local-failed", "local-failed" in [c[i + 1] for c in GH if c[:2] == ["issue", "edit"] for i, x in enumerate(c) if x == "--add-label"] and m.load_state()["jobs"][K]["status"] == "failed", str(GH))
os.environ.pop("POLLER_ESC_INDEX")

# 7c. the paid step is live in the repo (its label exists there): the row says Sonnet goes first, and is replaced by how that ended
VIEW, LIVE, PRS = {}, [0], []
_gh1 = m.gh


def _r(rc=0, out="", err=""):
    r = R(); r.returncode, r.stdout, r.stderr = rc, out, err
    return r


def gh_sonnet(*a, **k):
    r = _gh1(*a, **k)
    if a[:2] == ("issue", "view") and "labels,comments,state" in a:
        return _r(0, json.dumps(VIEW)) if VIEW else _r(1)
    if a[0] == "api" and a[1].endswith("/labels/api-queued"):
        return _r(LIVE[0], err="gh: Not Found (HTTP 404)" if LIVE[0] == 1 else "")
    return _r(0, json.dumps(PRS)) if a[:2] == ("pr", "list") else r


m.gh = gh_sonnet


def view(*labels, comments=(), state="OPEN"):
    VIEW.clear(); VIEW.update(labels=[{"name": x} for x in labels], comments=[{"body": b} for b in comments], state=state)


def exhausted(*labels, live=True):
    ESC.write_text("")
    reset(served=("A",)); LIVE[0] = 0 if live else 1
    view(*labels); tick(); OUTCOME[last_job()] = "failed"; tick()
    return ESC.read_text()


def later(s=601):
    Clock.now += s; GH.clear(); tick()
    rows = ESC.read_text().splitlines()
    return [r for r in rows if r.startswith("- [ ] ")], [r for r in rows if r.startswith("- [x] ")]


AE = "auto-escalated"
row = exhausted(AE)
check("paid step live: the row says Sonnet goes first, not a session", m.SONNET_FIRST in row and m.SESSION_NEXT not in row and row.count("\n") == 1, row)
check("not live, or an issue the escalator never takes: the row names a session at once",
      all(m.SESSION_NEXT in r and m.SONNET_FIRST not in r for r in (exhausted(AE, live=False), exhausted(), exhausted(AE, "api-skip"))))
exhausted(AE)
check("Sonnet not done yet: the row stays", later()[0][0].count(m.SONNET_FIRST) == 1 and later(10)[1] == [] and GH == [])
with ESC.open("a") as fh:
    fh.write("- [ ] `other` **x** L - 2026-01-01T00:00:00Z - y\n")
view(AE, "api-review"); PRS[:] = []
check("draft PR not readable: the row stays", len(later()[0]) == 2 and later()[1] == [])
PRS[:] = [{"number": 99, "isCrossRepository": True}, {"number": 12, "isCrossRepository": False}]
op, done = later()
check("draft PR open: one new row names it, the old row is ticked, others stay",
      len(op) == 2 and "`other`" in op[0] and "Sonnet's draft PR #12 is ready to review" in op[1] and len(done) == 1 and m.SONNET_FIRST in done[0], str((op, done)))
check("the row is settled once", later() == (op, done) and not [c for c in GH if c[0] == "pr"])
import re
esc_consts = dict(re.findall(r'^(COMMENT_[A-Z]+) = ((?:.|\n)*?")\)?$', (HERE / "local-fix-escalator").read_text(), re.M))
for const, why in (("COMMENT_FAIL", "produced no change"), ("COMMENT_TIMEOUT", "ran out of time"), ("COMMENT_BLOCKED", "held back before the push")):
    exhausted(AE); view(AE, "api-queued"); later(); view(AE, "api-failed", comments=["failed", esc_consts[const]])
    op, done = later()
    check(f"Sonnet failed ({const}): a session takes it, with the reason", len(op) == 1 and m.SESSION_NEXT in op[0] and why in op[0] and len(done) == 1, str(op))
exhausted(AE); view(AE, "api-skip"); op, done = later()
check("issue held back from Sonnet: a session takes it", len(op) == 1 and "never sent to Sonnet" in op[0], str(op))
exhausted(AE); op, done = later(m.SONNET_WAIT_S + 1)
check("no paid try in time (off, out of budget): a session takes it and Sonnet no longer may",
      len(op) == 1 and "out of budget" in op[0] and len(done) == 1 and labels_added() == ["api-skip"], str((op, GH)))
exhausted(AE); view(AE, "api-queued"); op, done = later(m.SONNET_WAIT_S + 1)
check("Sonnet's call is running when the wait ends: no api-skip, the row stays", len(op) == 1 and m.SONNET_FIRST in op[0] and not done and labels_added() == [], str((op, GH)))
view(AE, "api-review"); op, done = later()
check("and its draft PR still gets the row", len(op) == 1 and "draft PR #12" in op[0] and len(done) == 1, str(op))
exhausted(AE); view(AE, "api-queued"); op, done = later(2 * m.SONNET_WAIT_S + 1)
check("a paid try stuck for the double wait: a session takes it", len(op) == 1 and "never ended" in op[0] and labels_added() == ["api-skip"], str(op))
exhausted(AE); LIVE[0] = 1; op, done = later()
check("the step was switched off (label deleted): a session at the next look", len(op) == 1 and "not live" in op[0] and len(done) == 1 and labels_added() == [], str(op))
exhausted(AE); LIVE[0] = 2; op, done = later()
check("label lookup fails without a 404: nothing is decided", len(op) == 1 and m.SONNET_FIRST in op[0] and not done, str(op))
for live in (0, 1):
    ESC.write_text(""); reset(served=("A",)); LIVE[0] = live; VIEW.clear(); tick(); OUTCOME[last_job()] = "failed"; tick()
    first = ESC.read_text(); view(AE); op, done = later()
    check(f"GitHub unreadable when the models run out: the next look decides (live={not live})",
          m.SONNET_FIRST in first and len(op) == 1 and (m.SESSION_NEXT if live else m.SONNET_FIRST) in op[0], str((first, op)))
gh_ok = m.gh


def gh_hangs(*a, **k):
    if a[:2] == ("issue", "view"):
        raise m.subprocess.TimeoutExpired("gh", 120)
    return gh_ok(*a, **k)


m.gh = gh_hangs; row = exhausted(AE); m.gh = gh_ok
check("a hanging gh counts as unreadable, the failure is still recorded once", row.count("\n") == 1 and m.SONNET_FIRST in row and m.load_state()["jobs"][K]["status"] == "failed", row)
exhausted(AE); VIEW.clear(); op, done = later(m.SONNET_WAIT_S + 1)
check("GitHub not readable: nothing is decided", m.SONNET_FIRST in op[0] and labels_added() == [], str(op))
view(AE, state="CLOSED"); later()
check("issue closed: no more looks", "sonnet" not in m.load_state()["jobs"][K])
m.gh = _gh1

# 8. the real catalog readers
os.environ["POLLER_CATALOG_CMD"] = "printf C\\nD\\n"
os.environ.pop("POLLER_CATALOG_CMD")
real_cat = importlib.machinery.SourceFileLoader("pollerta2", str(HERE / "mini-issue-poller"))
m2 = importlib.util.module_from_spec(importlib.util.spec_from_loader("pollerta2", real_cat))
real_cat.exec_module(m2)
check("catalog_models: config key when no command", m2.catalog_models({"catalog_models": ["x", "y"]}) == ["x", "y"] and m2.catalog_models({}) == [])
(T / "cat.sh").write_text("#!/bin/sh\necho C\necho D\n"); (T / "cat.sh").chmod(0o755)
os.environ["POLLER_CATALOG_CMD"] = str(T / "cat.sh")
check("catalog_models: POLLER_CATALOG_CMD lines", m2.catalog_models({}) == ["C", "D"])
(T / "show.sh").write_text("#!/bin/sh\necho \"job $2  issue-x  FAIL mode=auto\"\n[ $2 = plain ] || echo \"ladder used up: models tried: a-1, x/b:30b; skipped: c (Exceeds this Mac's \\$limit)\"\n")
m2.MINI_AUTO = ["sh", str(T / "show.sh")]
check("outcome_of keeps the ladder's hand-off text, in the characters a comment may hold",
      (m2.outcome_of("plain"), m2.outcome_of("j7"), m2.LADDER_USED) == ("failed", "failed", {"j7": "models tried: a-1, x/b:30b; skipped: c (Exceeds this Macs limit)"})
      and m2.DETAIL_RE.fullmatch(m2.LADDER_USED["j7"]), str(m2.LADDER_USED))

# 9. a job that ends without a judged result (refused before a run, parked, needs_opus) counts for its model
(T / "noshow.sh").write_text("#!/bin/sh\n[ $2 = pausedrun ] && { echo \"job $2  issue-x  PAUSED\"; exit 0; }\nexit 1\n")
(T / "q.sh").write_text(f"#!/bin/sh\necho \"$@\" >> {T}/q.log\n[ $1 = cancel ] && exit $(cat {T}/cancel.rc)\ncat {T}/rows.json\n")
m2.MINI_AUTO, m2.QUEUE_CLI = ["sh", str(T / "noshow.sh")], ["sh", str(T / "q.sh")]


def dead(jid="q1", **row):
    (T / "rows.json").write_text(json.dumps([{"id": "other", "status": "failed"}, dict(row, id=jid)]))
    return m2.outcome_of(jid)


check("refused before a run (prompt too long): the model's failure", dead(status="failed", terminal_reason="too_big", failure_class="context") == "failed")
check("too_big on a later round, after a launch, too", dead(status="failed", terminal_reason="too_big", log_path="/l") == "failed")
check("needs_opus counts", dead(status="needs_opus", log_path="/l") == "failed")
check("parked for good counts, also when show says PAUSED",
      dead(status="paused", pause_reason="context_threshold", _auto_resume_gaveup_logged=True, log_path="/l") == "failed"
      and dead("pausedrun", status="paused", pause_reason="needs_info", log_path="/l") == "failed" and m2.PARKED == {"q1", "pausedrun"}, str(m2.PARKED))
check("the lane's resume budget is spent: infra, not the model", dead(status="paused", pause_reason="chat_request_failed", _lane_fail_surfaced="t", log_path="/l") == "infra")
check("never launched for an infra reason: infra", dead(status="failed", failure_class="infra") == "infra")
check("a launch that failed on the host: infra, not the model", [dead(status="failed", error=f"launch failed: {e}") for e in (
    "[Errno 28] No space left on device", "[Errno 24] Too many open files", "[Errno 2] No such file or directory: '/w'")] == ["infra"] * 3)
WAIT = [dict(status="failed", terminal_reason="force_stopped"), dict(status="pending"), dict(status="running", log_path="/l"), dict(status="held"), dict(status="failed", log_path="/l"),
        dict(status="paused", pause_reason="chat_request_failed", log_path="/l"), dict(status="paused", pause_reason="context_threshold"),
        dict(status="paused", pause_reason="needs_info", user_hold=True), dict(status="paused", _auto_resume_gaveup_logged=True, force_stop=1)]
check("Mac asleep, Darkbloom down, still running, a person's hold: wait", [dead(**w) for w in WAIT] == [None] * len(WAIT), str([dead(**w) for w in WAIT]))
(T / "rows.json").write_text("not json")
check("queue unreadable: wait", m2.outcome_of("q1") is None)

m.QUEUE_CLI = m2.QUEUE_CLI
reset(served=("A",)); tick(); m.PARKED.add(last_job()); OUTCOME[last_job()] = "failed"
(T / "cancel.rc").write_text("1"); GH.clear(); (T / "q.log").write_text("")
with contextlib.redirect_stdout(io.StringIO()):
    m.main(["--dry-run"])
check("dry run never cancels", (T / "q.log").read_text() == "")
tick()
check("a parked job that cannot be cancelled: no next step yet", labels_added() == [] and m.load_state()["jobs"][K]["status"] == "queued", str(GH))
(T / "cancel.rc").write_text("0"); tick()
check("a parked job is cancelled, then its issue escalates", f"cancel {last_job()}" in (T / "q.log").read_text() and "local-failed" in labels_added(), str(GH))
m.PARKED.clear()
check("status detail text is validated", not m2.DETAIL_RE.fullmatch("tried: a\nrm -rf") and m2.DETAIL_RE.fullmatch("tried: A, B; the remaining models were not served in time"))

print(f"\n{len(FAILS)} failed" if FAILS else "\nALL PASS")
sys.exit(1 if FAILS else 0)
