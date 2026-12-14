"""Tests for ci-triage with a fake gh / shell / alert (no network, no real repos)."""
import importlib.machinery
import importlib.util
import json
import os
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
_l = importlib.machinery.SourceFileLoader("ct", os.path.join(HERE, "ci-triage"))
_s = importlib.util.spec_from_loader("ct", _l)
ct = importlib.util.module_from_spec(_s)
_l.exec_module(ct)

NOW = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
SHA = "a" * 40
PYLOG = "job\tstep\t2026Z FAILED tests/test_x.py::test_y - AssertionError\n"


class Fake(object):
    def __init__(self):
        self.runs = {}      # repo -> list of run dicts
        self.prs = {}       # repo -> {branch: sha}
        self.logs = {}      # run id -> log
        self.calls = []
        self.sh_calls = []
        self.alerts = []
        self.abs_mini = False
        self.after = []     # runs of the pushed sha
        self.sh_out = {}    # argv[0:2] joined -> (rc, out)

    def gh(self, argv):
        self.calls.append(list(argv))
        if argv[0] == "api" and "head_sha=" in argv[1]:
            return json.dumps({"workflow_runs": self.after})
        if argv[0] == "api":
            repo = "/".join(argv[1].split("/")[1:3])
            if "/pulls" in argv[1]:
                return json.dumps([{"number": 7, "head": {"ref": b, "sha": s, "repo": {"full_name": repo}}}
                                   for b, s in self.prs.get(repo, {}).items()])
            c = argv[1].split("status=")[1].split("&")[0]
            return json.dumps({"workflow_runs": [r for r in self.runs.get(repo, []) if r["conclusion"] == c]})
        if argv[:2] == ["run", "view"]:
            return self.logs.get(int(argv[2]), "")
        return ""

    def sh(self, argv, cwd=None, env=None):
        if argv[0] == ct.MINI_AUTO:     # the code must call mini-auto by its path (no ~/bin on the container PATH)
            argv = ["mini-auto"] + list(argv[1:])
            self.abs_mini = True
        self.sh_calls.append(list(argv))
        if "--numstat" in argv:
            return (0, "3\t1\tsrc/a.py\n")
        if "rev-parse" in argv:
            return (0, "c" * 40 + "\n")
        if "diff" in argv and "--quiet" in argv:
            return (1, "")              # the landed fix has staged changes
        return self.sh_out.get(" ".join(argv[:2]), (0, "job_id: j1\n"))

    def alert(self, key, msg):
        self.alerts.append((key, msg))

    def run(self, rid, concl="failure", branch="feat", sha=SHA):
        return {"id": rid, "conclusion": concl, "head_branch": branch, "head_sha": sha, "name": "ci",
                "updated_at": "2026-01-01T11:00:00Z"}


def cfg(tmp_path, **kw):
    c = dict(ct.DEFAULTS, repos=["o/a"], state_path=str(tmp_path / "s.json"), dry_run=False,
             attempts_path=str(tmp_path / "att.jsonl"),
             checkouts={"o/a": "/co"})
    c.update(kw)
    return c


def tri(f, c, out=None):
    return ct.Triage(c, gh=f.gh, sh=f.sh, alert=f.alert, now=NOW, out=(out or (lambda s: None)))


def setup(f, run, log=""):
    f.runs["o/a"] = [run]
    f.prs["o/a"] = {"feat": SHA}
    f.logs[run["id"]] = log


def state(c):
    if not os.path.exists(c["state_path"]):
        return {}                       # a tick with nothing to record writes no file
    return json.load(open(c["state_path"]))["runs"]


def test_default_config_is_shadow():
    assert ct.DEFAULTS["dry_run"] is True


def test_shadow_changes_nothing(tmp_path):
    f = Fake()
    setup(f, f.run(1, "timed_out"))
    lines = []
    c = cfg(tmp_path, dry_run=True)
    tri(f, c, lines.append).run()
    assert any("WOULD rerun" in l for l in lines)
    assert not any(a[:2] == ["run", "rerun"] for a in f.calls)
    assert not os.path.exists(c["state_path"]) and not f.sh_calls and not f.alerts


def test_stale_head_moved(tmp_path):
    f = Fake()
    setup(f, f.run(1, sha="b" * 40))
    c = cfg(tmp_path)
    tri(f, c).run()
    assert state(c)["o/a#1:1"]["class"] == "stale" and not f.alerts
    assert not any(a[:2] == ["run", "rerun"] for a in f.calls)


def test_stale_pr_closed(tmp_path):
    f = Fake()
    setup(f, f.run(1))
    f.prs["o/a"] = {}
    c = cfg(tmp_path)
    tri(f, c).run()
    assert state(c)["o/a#1:1"]["why"] == "no open PR"


def test_main_branch_never_acted_on(tmp_path):
    f = Fake()
    setup(f, f.run(1, branch="main"))
    f.prs["o/a"]["main"] = SHA
    c = cfg(tmp_path)
    tri(f, c).run()
    assert state(c) == {} and not f.alerts


def test_transient_by_conclusion_and_log_rerun_once(tmp_path):
    f = Fake()
    f.runs["o/a"] = [f.run(1, "cancelled"), f.run(2, "failure")]
    f.prs["o/a"] = {"feat": SHA}
    f.logs[2] = "npm ERR! ECONNRESET reading registry\n"
    c = cfg(tmp_path)
    tri(f, c).run()
    tri(f, c).run()     # second tick: no second rerun
    reruns = [a for a in f.calls if a[:2] == ["run", "rerun"]]
    assert sorted(a[2] for a in reruns) == ["1", "2"]
    assert state(c)["o/a#1:1"]["action"] == "rerun"


def test_transient_registry_5xx_and_disk(tmp_path):
    for log in ("pull ghcr.io/x failed: 503 Service Unavailable", "write: No space left on device"):
        assert ct.TRANSIENT.search(log)
    assert not ct.TRANSIENT.search("AssertionError: expected 503 got 200")


def test_transient_codeql_bundle_skew():
    # backtest 2026-12: 4 CodeQL runs failed on a codeql-action version skew; a rerun gets a consistent bundle
    assert ct.TRANSIENT.search("##[error]Loaded a configuration file for version '4.39.5', but running version '4.39.6'. All steps")
    assert not ct.TRANSIENT.search("##[error]Process completed with exit code 127.\ngh: command not found")


def test_legit_local_submit_then_pass_pushes(tmp_path):
    f = Fake()
    setup(f, f.run(1), PYLOG)
    c = cfg(tmp_path, scan_path="/opt/queue/ci/scan-private-info.py")
    tri(f, c).run()
    assert f.abs_mini
    new = [s for s in f.sh_calls if s[:2] == ["mini-auto", "new"]][0]
    assert "--review-test" in new and "tests/test_x.py" in new and "test_y" in new and "--submit" in new
    assert state(c)["o/a#1:1"]["action"] == "fixing (local)"
    f.sh_out["mini-auto show"] = (0, "job j1 lbl PASS mode=auto\n")
    f.sh_out["git -C"] = (0, "")
    tri(f, c).run()
    assert any("/opt/queue/ci/scan-private-info.py" in s for s in f.sh_calls)
    pushes = [s for s in f.sh_calls if "push" in s]
    assert pushes and pushes[0][-1] == "HEAD:feat" and "--force" not in pushes[0] and "-f" not in pushes[0]
    assert state(c)["o/a#1:1"]["action"] == "fixed (local), pushed" and not f.alerts


def news(f):
    return [s for s in f.sh_calls if s[:2] == ["mini-auto", "new"]]


def test_local_fail_retries_with_model_cycle_then_escalates(tmp_path):
    f = Fake()
    setup(f, f.run(1), PYLOG)
    c = cfg(tmp_path, local_models=["m1", "m2"], local_attempts=3)
    tri(f, c).run()
    f.sh_out["mini-auto show"] = (0, "job j1 lbl FAIL x\nassert 1 == 2 in test_y\n")
    for _ in range(4):
        tri(f, c).run()
    n = news(f)
    assert [s[s.index("--model") + 1] for s in n] == ["m1", "m2", "m1"]
    assert "previous attempt failed" not in n[0][-1] and "assert 1 == 2 in test_y" in n[1][-1]
    assert len(f.alerts) == 1 and state(c)["o/a#1:1"]["action"] == "escalated"
    assert "for Claude" in f.alerts[0][1] and "failed 3 tries (models m1, m2, m1)" in f.alerts[0][1]
    assert "the owner" not in f.alerts[0][1] and state(c)["o/a#1:1"]["tries"] == 3


def test_no_retry_when_head_moved(tmp_path):
    f = Fake()
    setup(f, f.run(1), PYLOG)
    c = cfg(tmp_path)
    tri(f, c).run()
    f.prs["o/a"] = {"feat": "b" * 40}
    f.sh_out["mini-auto show"] = (0, "job j1 lbl FAIL x\n")
    tri(f, c).run()
    assert len(news(f)) == 1 and not f.alerts and state(c)["o/a#1:1"]["action"].startswith("stale")


def test_non_pytest_failure_uses_description_mode(tmp_path):
    f = Fake()
    setup(f, f.run(1), "src/a.ts(3,1): error TS2322: Type 'x' is not assignable\n")
    c = cfg(tmp_path)
    tri(f, c).run()
    n = news(f)
    assert len(n) == 1 and "--review-test" not in n[0] and "--submit" in n[0] and "TS2322" in n[0][-1]
    assert not f.alerts and state(c)["o/a#1:1"]["action"] == "fixing (local)"


def test_unexpressible_or_no_checkout_escalates_at_once(tmp_path):
    f = Fake()
    setup(f, f.run(1), "")
    c = cfg(tmp_path)
    tri(f, c).run()
    assert len(f.alerts) == 1 and not f.sh_calls and "for Claude" in f.alerts[0][1]
    f = Fake()
    setup(f, f.run(1), PYLOG)
    c = cfg(tmp_path, checkouts={}, state_path=str(tmp_path / "s2.json"))
    tri(f, c).run()
    assert len(f.alerts) == 1 and "no checkout" in f.alerts[0][1] and not f.sh_calls


def test_second_legit_run_same_sha_is_covered(tmp_path):
    f = Fake()
    f.runs["o/a"] = [f.run(1), f.run(2)]
    f.prs["o/a"] = {"feat": SHA}
    f.logs[1] = f.logs[2] = "error TS2322\n"
    c = cfg(tmp_path)
    tri(f, c).run()
    assert len(news(f)) == 1 and state(c)["o/a#2:1"]["action"].startswith("covered")


def test_excluded_repos_untouched(tmp_path):
    f = Fake()
    c = cfg(tmp_path, repos=["o/homelab-database", "o/homelab-dr"])
    tri(f, c).run()
    assert f.calls == []


def test_unreadable_repo_skipped(tmp_path):
    f = Fake()
    def boom(argv):
        raise ct.Unreadable("x")
    c = cfg(tmp_path)
    ct.Triage(c, gh=boom, sh=f.sh, alert=f.alert, now=NOW, out=lambda s: None).run()
    assert not f.alerts


def test_failed_rerun_is_triaged_as_legit_not_rerun_again(tmp_path):
    f = Fake()
    r = f.run(5, "timed_out")
    setup(f, r, "ECONNRESET\n")
    c = cfg(tmp_path)
    tri(f, c).run()                       # attempt 1: transient, rerun
    r.update(run_attempt=2, conclusion="failure")
    f.logs[5] = PYLOG + "ECONNRESET\n"    # attempt 2 fails again, even with an infra-looking line
    tri(f, c).run()
    reruns = [a for a in f.calls if a[:2] == ["run", "rerun"]]
    assert len(reruns) == 1
    s = state(c)
    assert s["o/a#5:1"]["class"] == "transient" and s["o/a#5:2"]["class"] == "legit"


def test_container_token_file_and_state_dir(tmp_path):
    tok = tmp_path / "gh-token"
    tok.write_text("t0k\n")
    env = {"ISSUE_POLLER_GH_TOKEN_FILE": str(tok)}
    ct.use_poller_gh_token(env)
    assert env["GH_TOKEN"] == "t0k"
    env = {"GH_TOKEN": "mine", "ISSUE_POLLER_GH_TOKEN_FILE": str(tok)}
    ct.use_poller_gh_token(env)
    assert env["GH_TOKEN"] == "mine"                      # an explicit token wins
    env = {"ISSUE_POLLER_GH_TOKEN_FILE": str(tmp_path / "none")}
    ct.use_poller_gh_token(env)
    assert "GH_TOKEN" not in env                          # no file: gh's own login
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"state_path": "$QSD_TEST/ci-triage/state.json"}))
    os.environ["QSD_TEST"] = str(tmp_path)
    try:
        assert ct.load_config(str(p))["state_path"] == str(tmp_path) + "/ci-triage/state.json"
    finally:
        del os.environ["QSD_TEST"]


def rows(c):
    return [json.loads(l) for l in open(c["attempts_path"])]


def test_attempt_rows_ci_after_and_outcome(tmp_path):
    f = Fake()
    setup(f, f.run(1), PYLOG)
    c = cfg(tmp_path, local_models=["m1", "m2"])
    tri(f, c).run()
    f.sh_out["mini-auto show"] = (0, "job j1 lbl FAIL x\niterations: 4\n")
    tri(f, c).run()
    f.sh_out["mini-auto show"] = (0, "job j1 lbl PASS mode=auto\n")
    f.sh_out["git -C"] = (0, "")
    tri(f, c).run()
    a = [r for r in rows(c) if r["type"] == "attempt"]
    assert [(r["attempt"], r["model"], r["verdict"]) for r in a] == [(1, "m1", "FAIL"), (2, "m2", "PASS")]
    assert a[0]["iterations"] == 4 and a[0]["failure_kind"] == "pytest" and "wall_s" in a[0]
    assert a[1].get("files_changed") == 1, a[1]
    assert a[1]["diff_lines"] == 4 and a[1]["pushed_sha"] == "c" * 40
    tri(f, c).run()                                   # CI of the pushed sha still running: no row
    assert not [r for r in rows(c) if r["type"] == "ci_after"]
    f.after = [{"status": "completed", "conclusion": "failure"}]
    tri(f, c).run()
    tri(f, c).run()                                   # written once
    assert [r["ci_after"] for r in rows(c) if r["type"] == "ci_after"] == ["failure"]


def test_outcome_and_escalation_rows(tmp_path, monkeypatch):
    f = Fake()
    setup(f, f.run(1), "")
    c = cfg(tmp_path)
    tri(f, c).run()
    assert "ci-triage outcome 1 --by claude --result" in f.alerts[0][1]
    assert [r["type"] for r in rows(c)] == ["escalation"]
    monkeypatch.setenv("OFFLOAD_HOME", str(tmp_path))
    assert ct.outcome(["1", "--result", "requeued"]) == 0
    r = [json.loads(l) for l in open(tmp_path / "ci-triage-attempts.jsonl")]
    assert r[-1]["type"] == "outcome" and r[-1]["result"] == "requeued" and r[-1]["by"] == "claude"
    assert ct.failure_kind("error TS2322") == "tsc" and ct.failure_kind("x") == "unknown"


def test_description_mode_pass_is_reviewed_not_pushed(tmp_path):
    f = Fake()
    setup(f, f.run(1), "src/a.ts(3,1): error TS2322: Type 'x' is not assignable\n")
    c = cfg(tmp_path)
    tri(f, c).run()
    f.sh_out["mini-auto show"] = (0, "job j1 lbl PASS needs-review mode=auto\n")
    f.sh_out["git -C"] = (0, "")
    tri(f, c).run()
    assert not [s for s in f.sh_calls if "push" in s]
    assert len(f.alerts) == 1 and "mini-auto review" in f.alerts[0][1] and state(c)["o/a#1:1"]["action"] == "escalated"


def test_frozen_test_needs_review_pass_is_not_pushed(tmp_path):
    f = Fake()
    setup(f, f.run(1), PYLOG)
    c = cfg(tmp_path)
    tri(f, c).run()
    f.sh_out["mini-auto show"] = (0, "job j1 lbl PASS needs-review soft=fallback\n")
    f.sh_out["git -C"] = (0, "")
    tri(f, c).run()
    assert not [s for s in f.sh_calls if "push" in s] and len(f.alerts) == 1
