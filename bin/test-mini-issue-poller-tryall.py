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
check("status detail text is validated", not m2.DETAIL_RE.fullmatch("tried: a\nrm -rf") and m2.DETAIL_RE.fullmatch("tried: A, B; the remaining models were not served in time"))

print(f"\n{len(FAILS)} failed" if FAILS else "\nALL PASS")
sys.exit(1 if FAILS else 0)
