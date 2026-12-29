"""Tests for ci-triage with a fake gh / shell / alert (no network, no real repos)."""
import importlib.machinery
import importlib.util
import json
import subprocess
import os
from datetime import datetime, timedelta, timezone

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
        self.notes = []
        self.abs_mini = False
        self.after = []     # runs of the pushed sha
        self.sh_out = {}    # argv[0:2] joined -> (rc, out)
        self.jobs = []      # the jobs API's jobs for any run
        self.spawns = []    # (argv, env, log) of detached processes
        self.posts = []     # claim status POSTs
        self.post_err = None
        self.post_errs = []     # raised by the next POSTs, one each
        self.api = {}       # "repos/o/a/pulls/7" etc -> dict | Exception (autoclose lookups)

    def gh(self, argv):
        self.calls.append(list(argv))
        if argv[:3] == ["api", "-X", "POST"]:       # a commit status (the claim)
            self.posts.append(argv)
            if self.post_errs:
                raise self.post_errs.pop(0)
            if self.post_err:
                raise self.post_err
            return ""
        if argv[0] == "api" and argv[1] in self.api:
            v = self.api[argv[1]]
            if isinstance(v, Exception):
                raise v
            return json.dumps(v)
        if argv[0] == "api" and "/jobs" in argv[1]:
            return json.dumps({"jobs": self.jobs})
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

    def spawn(self, argv, env, log):
        self.spawns.append((list(argv), env, log))

    def alert(self, key, msg):
        self.alerts.append((key, msg))

    def note(self, key, msg):
        self.notes.append((key, msg))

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
    return ct.Triage(c, gh=f.gh, sh=f.sh, alert=f.alert, now=NOW, out=(out or (lambda s: None)), spawn=f.spawn,
                     pair_only=lambda m: False)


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


def test_held_pair_only_job_is_not_timed_out_until_a_day_past_the_normal_limit(tmp_path):
    f = Fake()
    setup(f, f.run(1), PYLOG)
    c = cfg(tmp_path, local_models=["m1", "glm"], local_attempts=2)
    tri(f, c).run()
    f.sh_out["mini-auto show"] = (0, "job j1 lbl FAIL x\nassert 1 == 2 in test_y\n")
    tri(f, c).run()                                                       # try 2 is the pair-only model, submitted
    assert [s[s.index("--model") + 1] for s in news(f)] == ["m1", "glm"]
    f.sh_out["mini-auto show"] = (0, "")                                  # still held: no result line
    late = lambda m: ct.Triage(c, gh=f.gh, sh=f.sh, alert=f.alert, now=NOW + timedelta(minutes=m), out=lambda s: None, spawn=f.spawn,
                               pair_only=lambda x: x == "glm")
    late(c["local_timeout_min"] + 60).run()
    assert not f.alerts and state(c)["o/a#1:1"]["action"] == "fixing (local)"
    late(c["local_timeout_min"] + ct.PAIR_WAIT_MIN + 1).run()
    assert len(f.alerts) == 1 and "did not finish" in f.alerts[0][1]       # the final failure escalates as before


def test_pair_only_fix_lane_try_gets_a_long_lane_wait_and_timeout(tmp_path):
    f = Fake()
    setup(f, f.run(1), UNITLOG)
    f.jobs = [{"steps": [{"name": "Unit tests", "conclusion": "failure"}]}]
    c = lane_cfg(tmp_path)
    c["local_models"] = ["glm"]
    mk = lambda m: ct.Triage(c, gh=f.gh, sh=f.sh, alert=f.alert, now=NOW + timedelta(minutes=m), out=lambda s: None, spawn=f.spawn,
                             pair_only=lambda x: x == "glm")
    mk(0).run()
    assert "--model glm --cleanup --wait-s %d;" % (ct.PAIR_WAIT_MIN * 60) in f.spawns[0][0][2]
    mk(c["fix_lane"].get("timeout_min", 240) + 60).run()
    assert not f.alerts and state(c)["o/a#1:1"]["action"] == "fixing (E)"
    mk(240 + ct.PAIR_WAIT_MIN + 1).run()
    assert len(f.alerts) == 1 and "did not finish" in f.alerts[0][1]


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
    # PR 594 run 50260040642: a tsc failure whose npm ci output warns ERESOLVE; it must reach the fix lane, not escalate as a conflict
    warn = ("TypeScript\tUNKNOWN STEP\t2026Z npm warn ERESOLVE overriding peer dependency\n"
            "TypeScript\tUNKNOWN STEP\t2026Z npm warn Conflicting peer dependency: eslint@9.39.5\n")
    assert ct.failure_kind(warn + "TypeScript\tUNKNOWN STEP\t2026Z lib/a.test.ts(26,37): error TS2820: x\n") == "tsc"
    assert ct.failure_kind(warn) == "unknown"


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


def test_dependency_conflict_escalates_without_local_attempt(tmp_path):
    log = ("static-checks\tInstall\t2026Z npm error code ERESOLVE\n"
           "static-checks\tInstall\t2026Z npm error Could not resolve dependency: peerOptional typescript@\">=4.8.4 <6.1.0\" "
           "from eslint-config-next@16.5.1\n")
    assert ct.failure_kind(log) == "dependency"
    f = Fake()
    setup(f, f.run(1), log)
    c = cfg(tmp_path)
    tri(f, c).run()
    assert len(f.alerts) == 1 and "dependency conflict" in f.alerts[0][1] and not f.sh_calls


UNITLOG = "TypeScript\tUNKNOWN STEP\t2026Z test at lib/a.test.ts:10:1\nTypeScript\tUNKNOWN STEP\t2026Z ##[error]Process completed with exit code 1.\n"


def lane_cfg(tmp_path, **kw):
    fl = {"runs": str(tmp_path / "runs"), "clones": str(tmp_path / "clones"), "ssh_config": "/st/fix-lane/ssh_config",
          "repos": {"o/a": {"install": "npm ci", "steps": {
              "Unit tests": {"cmd": "node t.mjs {files}", "files": r"\btest at (\S+\.test\.ts):\d+"},
              "eslint": {"cmd": "npx eslint {files}", "files": r"/_?work/[^/\s]+/[^/\s]+/(\S+?\.tsx?)[:\s]", "editable": True},
              "Type check": {"cmd": "npx tsc --noEmit"}}}}}
    return cfg(tmp_path, checkouts={}, fix_lane=fl, local_models=["m1", "m2", "m3"], local_attempts=3, **kw)


def lane_result(c, run_name, result, patch="--- a/lib/a.ts\n+++ b/lib/a.ts\n", final=None, **kw):
    d = os.path.join(c["fix_lane"]["runs"], "runs", run_name)
    os.makedirs(d)
    json.dump(dict({"run": run_name, "result": result, "lane_min": 3.0, "final": final}, **kw), open(os.path.join(d, "result.json"), "w"))
    open(os.path.join(d, "patch.keep.diff"), "w").write(patch)
    return d


def try_done(c, n, cid="ci-a-1"):
    open(os.path.join(c["fix_lane"]["runs"], "ci-cases", "%s.try%d.rc" % (cid, n)), "w").write("0\n")


def test_fix_lane_maps_failed_step_to_a_frozen_check_and_spawns_detached(tmp_path, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "tok-secret")
    f = Fake()
    setup(f, f.run(1), UNITLOG)
    f.jobs = [{"steps": [{"name": "Install", "conclusion": "success"}, {"name": "Unit tests", "conclusion": "failure"}]}]
    c = lane_cfg(tmp_path)
    tri(f, c).run()
    assert state(c)["o/a#1:1"]["action"] == "fixing (E)" and not f.alerts
    case = json.load(open(str(tmp_path / "runs" / "ci-cases" / "ci-a-1.json")))[0]
    assert case["check_cmd"] == "node t.mjs lib/a.test.ts" and case["failing_sha"] == SHA and case["editable"] == []
    assert case["regress_cmd"] is None
    assert open(case["log"]).read() == UNITLOG
    clone = [s for s in f.sh_calls if s[:2] == ["git", "clone"]][0]
    assert clone[-2:] == ["https://github.com/o/a.git", str(tmp_path / "clones" / "a")] and "tok-secret" not in " ".join(clone)
    fetch = [s for s in f.sh_calls if s[3:4] == ["fetch"]][0]
    assert fetch[-1] == "main" and len(fetch) == 8      # the failing branch and the default branch (the brief's PR diff base)
    (argv, env, log), = f.spawns
    assert argv[:2] == ["sh", "-c"] and " prep ci-a-1 && " in argv[2] and "run ci-a-1 E --model m1 --cleanup; echo $? >" in argv[2]
    assert "GH_TOKEN" not in env and env["FIX_TRIAL_SSH"] == "ssh -F /st/fix-lane/ssh_config -o BatchMode=yes claude-sandbox"
    assert env["FIX_TRIAL_CLONES"] == str(tmp_path / "clones") and log.endswith("ci-a-1.out")


def test_fix_lane_case_carries_the_recipe_regress_command(tmp_path):
    f = Fake()
    setup(f, f.run(1), UNITLOG)
    f.jobs = [{"steps": [{"name": "Unit tests", "conclusion": "failure"}]}]
    c = lane_cfg(tmp_path)
    c["fix_lane"]["repos"]["o/a"]["regress"] = "node t.mjs"
    tri(f, c).run()
    assert json.load(open(str(tmp_path / "runs" / "ci-cases" / "ci-a-1.json")))[0]["regress_cmd"] == "node t.mjs"


def test_fix_lane_lint_files_are_editable_and_unmapped_step_escalates(tmp_path):
    f = Fake()
    setup(f, f.run(1), "x\t  /opt/actions-runner/_work/a/a/components/B.tsx:198 react-hooks/x Error\n")
    f.jobs = [{"steps": [{"name": "eslint", "conclusion": "failure"}]}]
    c = lane_cfg(tmp_path)
    tri(f, c).run()
    case = json.load(open(str(tmp_path / "runs" / "ci-cases" / "ci-a-1.json")))[0]
    assert case["check_cmd"] == "npx eslint components/B.tsx" and case["editable"] == ["components/B.tsx"]
    f = Fake()
    setup(f, f.run(2), UNITLOG)
    f.jobs = [{"steps": [{"name": "Unit tests", "conclusion": "failure"}]}, {"steps": [{"name": "Books DB tests", "conclusion": "failure"}]}]
    c = lane_cfg(tmp_path, state_path=str(tmp_path / "s2.json"))
    tri(f, c).run()
    assert len(f.alerts) == 1 and "no fix-lane check" in f.alerts[0][1] and not f.spawns


def test_fix_lane_pass1_lands_the_kept_patch_and_drops_the_case(tmp_path, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "tok-secret")
    f = Fake()
    setup(f, f.run(1), UNITLOG)
    f.jobs = [{"steps": [{"name": "Unit tests", "conclusion": "failure"}]}]
    c = lane_cfg(tmp_path)
    tri(f, c).run()
    tri(f, c).run()                        # not finished yet: nothing happens
    assert state(c)["o/a#1:1"]["action"] == "fixing (E)" and len(f.spawns) == 1
    d = lane_result(c, "ci-a-1-E-m1-1", "pass1")
    try_done(c, 1)
    tri(f, c).run()                        # one pass alone never lands: a second model must agree
    assert not any("apply" in s for s in f.sh_calls) and len(f.spawns) == 2 and "E --model m2 --cleanup" in f.spawns[1][0][2]
    lane_result(c, "ci-a-1-E-m2-2", "pass1")
    try_done(c, 2)
    tri(f, c).run()
    assert ["git", "-C", [s for s in f.sh_calls if "apply" in s][0][2], "apply", "--whitespace=nowarn", d + "/patch.keep.diff"] in f.sh_calls
    pushes = [s for s in f.sh_calls if "push" in s]
    assert pushes and pushes[0][-1] == "HEAD:feat" and "--force" not in pushes[0]
    assert state(c)["o/a#1:1"]["action"] == "fixed (local), pushed" and not f.alerts
    assert f.spawns[-1][0][-2:] == ["drop", "ci-a-1"]
    rows = [json.loads(l) for l in open(c["attempts_path"])]
    assert [r["verdict"] for r in rows] == ["PASS-unconfirmed", "PASS"] and rows[-1]["model"] == "m2" and rows[-1]["result"] == "pass1"
    assert rows[-1]["agreed_with"] == {"try": 1, "model": "m1"}


def test_fix_lane_agreeing_passes_land_the_one_adding_fewer_files(tmp_path):
    f = Fake()
    setup(f, f.run(1), UNITLOG)
    f.jobs = [{"steps": [{"name": "Unit tests", "conclusion": "failure"}]}]
    sh = f.sh                              # the clone has lib/a.ts but not the new test file
    f.sh = lambda argv, cwd=None, env=None: (128, "") if argv[-1].endswith(":test_abort.js") else sh(argv, cwd, env)
    c = lane_cfg(tmp_path)
    tri(f, c).run()
    fix = "diff --git a/lib/a.ts b/lib/a.ts\n--- a/lib/a.ts\n+++ b/lib/a.ts\n@@ -1 +1 @@\n-job_id: j1\n+x\n"
    lane_result(c, "ci-a-1-E-m1-1", "pass1", patch=fix + "diff --git a/test_abort.js b/test_abort.js\nnew file mode 100644\n"
                "--- /dev/null\n+++ b/test_abort.js\n@@ -0,0 +1 @@\n+x\n")
    try_done(c, 1)
    tri(f, c).run()
    d = lane_result(c, "ci-a-1-E-m2-2", "pass1", patch=fix)
    try_done(c, 2)
    tri(f, c).run()                        # same function, the first also left a test file: the second's patch lands
    assert [s for s in f.sh_calls if "apply" in s][0][-1] == d + "/patch.keep.diff"
    assert state(c)["o/a#1:1"]["action"] == "fixed (local), pushed"


def test_fix_lane_passes_that_change_different_functions_never_land(tmp_path):
    f = Fake()
    setup(f, f.run(1), UNITLOG)
    f.jobs = [{"steps": [{"name": "Unit tests", "conclusion": "failure"}]}]
    c = lane_cfg(tmp_path)
    tri(f, c).run()
    lane_result(c, "ci-a-1-E-m1-1", "pass1", patch="--- a/lib/a.ts\n+++ b/lib/a.ts\n@@ -1 +1 @@\n-job_id: j1\n+x\n")
    try_done(c, 1)
    tri(f, c).run()
    lane_result(c, "ci-a-1-E-m2-2", "pass1", patch="--- a/lib/b.ts\n+++ b/lib/b.ts\n@@ -1 +1 @@\n-job_id: j1\n+y\n")
    try_done(c, 2)
    tri(f, c).run()                        # they disagree: a third model breaks the tie
    assert len(f.spawns) == 3 and "E --model m3 --cleanup" in f.spawns[2][0][2] and not f.alerts
    lane_result(c, "ci-a-1-E-m3-3", "fail")
    try_done(c, 3)
    tri(f, c).run()
    assert not any("apply" in s for s in f.sh_calls) and len(f.alerts) == 1
    assert "2 passing tries never agreed on what to change (m1: lib/a.ts:<top>; m2: lib/b.ts:<top>)" in f.alerts[0][1]


def test_fix_lane_diagnosis_with_a_diff_never_lands(tmp_path):
    f = Fake()
    setup(f, f.run(1), UNITLOG)
    f.jobs = [{"steps": [{"name": "Unit tests", "conclusion": "failure"}]}]
    c = lane_cfg(tmp_path)
    c["fix_lane"]["agree"] = 1             # even where one pass would land
    tri(f, c).run()
    lane_result(c, "ci-a-1-E-m1-1", "pass1", final=["DIAGNOSIS: the test expects the old total; the code is right"])
    try_done(c, 1)
    tri(f, c).run()
    assert not any("apply" in s for s in f.sh_calls) and len(f.alerts) == 1 and len(f.spawns) == 2   # the drop only


def test_fix_lane_fail_retries_next_model_then_escalates(tmp_path):
    f = Fake()
    setup(f, f.run(1), UNITLOG)
    f.jobs = [{"steps": [{"name": "Unit tests", "conclusion": "failure"}]}]
    c = lane_cfg(tmp_path)
    tri(f, c).run()
    lane_result(c, "ci-a-1-E-m1-1", "pass1-suspect")      # a gaming pattern: never landed
    try_done(c, 1)
    tri(f, c).run()
    assert len(f.spawns) == 2 and " prep " not in f.spawns[1][0][2] and "E --model m2 --cleanup" in f.spawns[1][0][2]
    assert not any("apply" in s for s in f.sh_calls) and not f.alerts
    lane_result(c, "ci-a-1-E-m2-2", "pass1-regress",      # passes its check, breaks another test: never landed either
                final=["DONE: the reward now counts only the base amount"])
    try_done(c, 2)
    tri(f, c).run()
    assert len(f.alerts) == 1 and "failed 2 fix-lane tries (models m1, m2), last result pass1-regress" in f.alerts[0][1]
    assert "; last model said: DONE: the reward now counts only the base amount" in f.alerts[0][1]
    assert state(c)["o/a#1:1"]["action"] == "escalated" and f.spawns[-1][0][-2:] == ["drop", "ci-a-1"]


def test_fix_lane_diagnosis_escalates_without_trying_the_next_model(tmp_path):
    f = Fake()
    setup(f, f.run(1), UNITLOG)
    f.jobs = [{"steps": [{"name": "Unit tests", "conclusion": "failure"}]}]
    c = lane_cfg(tmp_path)
    tri(f, c).run()
    lane_result(c, "ci-a-1-E-m1-1", "fail", final=["DIAGNOSIS: the test's exact_micro is stale; the code is right"])
    try_done(c, 1)
    tri(f, c).run()
    assert len(f.spawns) == 2 and f.spawns[-1][0][-2:] == ["drop", "ci-a-1"]     # no m2 try, only the drop
    assert len(f.alerts) == 1 and "failed 1 fix-lane tries (models m1)" in f.alerts[0][1]
    assert "; last model said: DIAGNOSIS: the test's exact_micro is stale" in f.alerts[0][1]


def test_fix_lane_try_killed_by_a_restart_runs_again_once_then_escalates(tmp_path):
    f, procs = Fake(), []
    def spawn(argv, env, log):             # a live detached try, as in production, until restart() kills it
        f.spawns.append((list(argv), env, log)); procs.append(subprocess.Popen(["sleep", "60"])); return procs[-1].pid
    def restart():                         # a container restart: every detached try dies before it writes its rc
        for p in procs:
            p.kill(); p.wait()
    f.spawn = spawn
    setup(f, f.run(1), UNITLOG)
    f.jobs = [{"steps": [{"name": "Unit tests", "conclusion": "failure"}]}]
    c = lane_cfg(tmp_path)
    tri(f, c).run()
    assert len(f.spawns) == 1                # alive: it waits
    restart()
    tri(f, c).run()                        # no rc and the process is gone: the same model again, with prep, at once
    assert len(f.spawns) == 2 and " prep ci-a-1 && " in f.spawns[1][0][2] and "E --model m1 " in f.spawns[1][0][2] and not f.alerts
    assert state(c)["o/a#1:1"]["models"] == ["m1"] and state(c)["o/a#1:1"]["tries"] == 1
    restart()
    tri(f, c).run()
    assert len(f.alerts) == 1 and "killed twice" in f.alerts[0][1] and f.spawns[-1][0][-2:] == ["drop", "ci-a-1"]
    restart()                              # the drop's stand-in process


def test_fix_lane_prep_failure_escalates_without_retry(tmp_path):
    f = Fake()
    setup(f, f.run(1), UNITLOG)
    f.jobs = [{"steps": [{"name": "Unit tests", "conclusion": "failure"}]}]
    c = lane_cfg(tmp_path)
    tri(f, c).run()
    try_done(c, 1)                         # ended with no result.json: prep failed (check passes at baseline, install broke)
    tri(f, c).run()
    assert len(f.alerts) == 1 and "prep or run failed" in f.alerts[0][1] and len(f.spawns) == 2


def test_fix_lane_skips_a_ts_misspelling_in_a_frozen_test(tmp_path):
    """resell-tracker PR #594: the test passed 'amazon'; with the test read-only the only "fix" widens a production type."""
    typo = ("TypeScript\tUNKNOWN STEP\t2026Z lib/a.test.ts(26,37): error TS2820: Type '\"amazon\"' is not assignable to type "
            "'EmailPlatform'. Did you mean '\"Amazon\"'?\n")
    f = Fake()
    setup(f, f.run(1), typo)
    f.jobs = [{"steps": [{"name": "Type check", "conclusion": "failure"}]}]
    c = lane_cfg(tmp_path)
    tri(f, c).run()
    assert len(f.alerts) == 1 and "misspelling in a frozen file (lib/a.test.ts: " in f.alerts[0][1] and not f.spawns
    f = Fake()
    setup(f, f.run(2), typo.replace("a.test.ts", "a.ts"))
    f.jobs = [{"steps": [{"name": "Type check", "conclusion": "failure"}]}]
    c = lane_cfg(tmp_path, state_path=str(tmp_path / "s2.json"))
    tri(f, c).run()
    assert not f.alerts and len(f.spawns) == 1          # the same error in a source file is the lane's to fix


def test_ci_failing_on_a_pushed_fix_is_escalated_not_refixed(tmp_path):
    f = Fake()
    setup(f, f.run(9), UNITLOG)
    f.jobs = [{"steps": [{"name": "Unit tests", "conclusion": "failure"}]}]
    c = lane_cfg(tmp_path)
    json.dump({"runs": {"o/a#1:1": {"action": "fixed (local), pushed", "pushed_sha": SHA, "ci_after": "failure"}}, "fix": {}},
              open(c["state_path"], "w"))
    tri(f, c).run()
    assert len(f.alerts) == 1 and "fix ci-triage pushed" in f.alerts[0][1] and not f.spawns


SHIPPED = json.load(open(os.path.join(HERE, "queue-image", "ci-triage.json")))
M1, M2 = SHIPPED["local_models"]
GLM = SHIPPED["fix_lane"]["night_model"]


def night_cfg(tmp_path, model=GLM, **kw):
    """The shipped model rotation, attempts and night model (agree is the code's default 2), so these tests move with that file."""
    c = lane_cfg(tmp_path, **kw)
    c["local_models"], c["local_attempts"] = list(SHIPPED["local_models"]), SHIPPED["local_attempts"]
    c["fix_lane"]["night_model"] = model
    return c


def night_tri(f, c):
    return ct.Triage(c, gh=f.gh, sh=f.sh, alert=f.alert, now=NOW, out=lambda s: None, spawn=f.spawn, pair_only=lambda m: m == GLM, note=f.note)


def night_start(tmp_path, model=GLM, first="fail", first_final=None):
    """Case started and try 1 (the first model) finished with `first`. After a plain FAIL the second model's try fails too, so
    the night try follows (a DIAGNOSIS or a missing night model ends it after try 1; after a pass1 the test drives try 2)."""
    f = Fake()
    setup(f, f.run(1), UNITLOG)
    f.jobs = [{"steps": [{"name": "Unit tests", "conclusion": "failure"}]}]
    c = night_cfg(tmp_path, model)
    night_tri(f, c).run()
    lane_result(c, "ci-a-1-E-m1-1", first, patch=FIX_A if first == "pass1" else "", final=first_final)
    try_done(c, 1)
    night_tri(f, c).run()
    if first == "fail" and model and not first_final:
        lane_result(c, "ci-a-1-E-m2-2", "fail")
        try_done(c, 2)
        night_tri(f, c).run()
    return f, c


FIX_A = "diff --git a/lib/a.ts b/lib/a.ts\n--- a/lib/a.ts\n+++ b/lib/a.ts\n@@ -1 +1 @@\n-job_id: j1\n+x\n"
FIX_B = FIX_A.replace("a.ts", "b.ts")


def test_night_try_follows_the_failed_normal_tries_with_the_night_model(tmp_path):
    f, c = night_start(tmp_path)
    run = f.spawns[-1][0][2]
    assert "E --model %s --cleanup --wait-s %d --harness-s 1800; echo" % (GLM, ct.PAIR_WAIT_MIN * 60) in run
    assert " prep " not in run and "--think" not in run and not f.alerts
    r = state(c)["o/a#1:1"]
    assert r["night"] is True and r["models"] == [M1, M2, GLM] and r["action"] == "fixing (E)"
    lane_result(c, "ci-a-1-E-glm-3", "fail")           # a night FAIL escalates exactly as before: no second night try
    try_done(c, 3)
    night_tri(f, c).run()
    assert len(f.alerts) == 1 and "failed 3 fix-lane tries (models %s, %s, %s), last result fail" % (M1, M2, GLM) in f.alerts[0][1] and len(f.spawns) == 4


def test_first_try_failing_runs_the_second_model_before_the_night_rung(tmp_path):
    """Shipped config (agree 2, 2 attempts, 2 models, night model): after try 1 fails, try 2 is the other model, not the night try."""
    f = Fake()
    setup(f, f.run(1), UNITLOG)
    f.jobs = [{"steps": [{"name": "Unit tests", "conclusion": "failure"}]}]
    c = night_cfg(tmp_path)
    night_tri(f, c).run()
    lane_result(c, "ci-a-1-E-m1-1", "fail")
    try_done(c, 1)
    night_tri(f, c).run()
    r = state(c)["o/a#1:1"]
    assert "--model " + M2 + " " in f.spawns[-1][0][2] and r["models"] == [M1, M2] and not r.get("night") and not f.alerts and not f.notes


def test_pass_then_fail_goes_to_the_night_rung_not_back_to_the_first_model(tmp_path):
    f, c = night_start(tmp_path, first="pass1")
    lane_result(c, "ci-a-1-E-m2-2", "fail")
    try_done(c, 2)
    night_tri(f, c).run()
    assert state(c)["o/a#1:1"]["models"] == [M1, M2, GLM] and "--model " + GLM + " " in f.spawns[-1][0][2] and not f.alerts


def test_a_model_never_agrees_with_itself(tmp_path):
    f = Fake()
    setup(f, f.run(1), UNITLOG)
    f.jobs = [{"steps": [{"name": "Unit tests", "conclusion": "failure"}]}]
    c = night_cfg(tmp_path, model="")     # a third attempt rotates back to the first model
    c["local_attempts"] = 3
    night_tri(f, c).run()
    for n, res, m in ((1, "pass1", "m1"), (2, "fail", "m2"), (3, "pass1", "m1")):
        lane_result(c, "ci-a-1-E-%s-%d" % (m, n), res, patch=FIX_A if res == "pass1" else "")
        try_done(c, n)
        night_tri(f, c).run()
    assert state(c)["o/a#1:1"]["models"] == [M1, M2, M1] and not any("apply" in s for s in f.sh_calls)
    assert len(f.alerts) == 1 and "never agreed" in f.alerts[0][1]


def test_night_start_writes_one_quiet_notice_and_no_alert(tmp_path):
    f, c = night_start(tmp_path)
    night_tri(f, c).run()                               # a second pass: rec["night"] guards re-entry
    assert not f.alerts and len(f.notes) == 1
    assert f.notes[0][0].startswith("ci-night-") and "o/a PR #7 run 1 sha " + SHA in f.notes[0][1]


def test_real_note_row_is_closed_and_read_by_escalator(tmp_path, monkeypatch):
    idx = tmp_path / "ESCALATIONS.md"
    monkeypatch.setitem(ct.DEFAULTS, "index_path", str(idx))
    ct.real_note("ci-night-a-1", "o/a PR #7 run 1 sha " + SHA)
    line = idx.read_text()
    assert line.startswith("- [x] `ci-night-a-1` **CI NIGHT** Q - ")   # closed: janitor/watchers never treat it as open
    l = importlib.machinery.SourceFileLoader("lfe_night", os.path.join(HERE, "local-fix-escalator"))
    lfe = importlib.util.module_from_spec(importlib.util.spec_from_loader("lfe_night", l))
    l.exec_module(lfe)
    assert lfe.NIGHT_ROW.match(line.rstrip("\n")).groups()[1:] == ("o/a", "7", "1", SHA)


def test_night_spawn_failure_writes_no_note(tmp_path):
    f = Fake()
    setup(f, f.run(1), UNITLOG)
    f.jobs = [{"steps": [{"name": "Unit tests", "conclusion": "failure"}]}]
    c = night_cfg(tmp_path)
    night_tri(f, c).run()
    lane_result(c, "ci-a-1-E-m1-1", "fail")
    try_done(c, 1)
    night_tri(f, c).run()                      # the second model's try
    lane_result(c, "ci-a-1-E-m2-2", "fail")
    try_done(c, 2)
    f.spawn = lambda argv, env, log: (_ for _ in ()).throw(OSError("no spawn"))
    try:
        night_tri(f, c).run()
    except OSError:
        pass
    assert not f.notes


def test_night_try_not_after_a_diagnosis_or_without_a_night_model(tmp_path):
    f, c = night_start(tmp_path, first="fail", first_final=["DIAGNOSIS: the test is stale"])
    assert len(f.alerts) == 1 and len(f.spawns) == 2 and "night" not in state(c)["o/a#1:1"]    # the drop only
    (tmp_path / "x").mkdir()
    f, c = night_start(tmp_path / "x", model="")
    assert len(f.alerts) == 1 and len(f.spawns) == 2 and "--harness-s" not in "".join(s[0][2] for s in f.spawns if s[0][0] == "sh")
    assert "glm" not in f.alerts[0][1] and "ready candidate" not in f.alerts[0][1]


def test_night_pass_alone_escalates_naming_its_patch_as_the_candidate(tmp_path):
    f, c = night_start(tmp_path, first="pass1")
    lane_result(c, "ci-a-1-E-m2-2", "fail")
    try_done(c, 2)
    night_tri(f, c).run()
    d = lane_result(c, "ci-a-1-E-glm-3", "pass1", patch=FIX_B)
    try_done(c, 3)
    night_tri(f, c).run()
    assert not any("apply" in s for s in f.sh_calls) and len(f.alerts) == 1
    assert GLM + ": lib/b.ts" in f.alerts[0][1] and "night model's pass is a ready candidate" in f.alerts[0][1]
    assert "patch " + d + "/patch.keep.diff" in f.alerts[0][1]


def test_night_pass_agreeing_with_an_earlier_pass_lands(tmp_path):
    f, c = night_start(tmp_path, first="pass1")
    lane_result(c, "ci-a-1-E-m2-2", "fail")
    try_done(c, 2)
    night_tri(f, c).run()
    d = lane_result(c, "ci-a-1-E-glm-3", "pass1", patch=FIX_A)
    try_done(c, 3)
    night_tri(f, c).run()
    assert [s for s in f.sh_calls if "apply" in s][0][-1] in (d + "/patch.keep.diff", os.path.join(c["fix_lane"]["runs"], "runs", "ci-a-1-E-m1-1", "patch.keep.diff"))
    assert state(c)["o/a#1:1"]["action"] == "fixed (local), pushed"


def test_night_try_relaunched_after_a_restart_keeps_the_night_model(tmp_path):
    f, procs = Fake(), []
    def spawn(argv, env, log):
        f.spawns.append((list(argv), env, log)); procs.append(subprocess.Popen(["sleep", "60"])); return procs[-1].pid
    f.spawn = spawn
    setup(f, f.run(1), UNITLOG)
    f.jobs = [{"steps": [{"name": "Unit tests", "conclusion": "failure"}]}]
    c = night_cfg(tmp_path)
    night_tri(f, c).run()
    lane_result(c, "ci-a-1-E-m1-1", "fail")
    try_done(c, 1)
    night_tri(f, c).run()
    lane_result(c, "ci-a-1-E-m2-2", "fail")
    try_done(c, 2)
    night_tri(f, c).run()
    assert "--model " + GLM + " " in f.spawns[-1][0][2]
    for p in procs:
        p.kill(); p.wait()
    night_tri(f, c).run()                # no rc, process gone: relaunched once, still the night model, no prep
    run = f.spawns[-1][0][2]
    assert len(f.spawns) == 4 and "--model " + GLM + " " in run and "--harness-s 1800" in run and " prep " not in run and not f.alerts
    assert state(c)["o/a#1:1"]["models"] == [M1, M2, GLM] and state(c)["o/a#1:1"]["tries"] == 3
    for p in procs:
        p.kill(); p.wait()


def test_earlier_relaunch_does_not_use_up_the_night_tries_relaunch(tmp_path):
    f, procs = Fake(), []
    def spawn(argv, env, log):
        f.spawns.append((list(argv), env, log)); procs.append(subprocess.Popen(["sleep", "60"])); return procs[-1].pid
    f.spawn = spawn
    setup(f, f.run(1), UNITLOG)
    f.jobs = [{"steps": [{"name": "Unit tests", "conclusion": "failure"}]}]
    c = night_cfg(tmp_path)
    night_tri(f, c).run()
    lane_result(c, "ci-a-1-E-m1-1", "fail")
    try_done(c, 1)
    night_tri(f, c).run()
    lane_result(c, "ci-a-1-E-m2-2", "fail")
    try_done(c, 2)
    night_tri(f, c).run()                # night try (try 3) spawned
    st = json.load(open(c["state_path"])); st["runs"]["o/a#1:1"]["relaunched"] = 2     # try 2 was relaunched earlier
    json.dump(st, open(c["state_path"], "w"))
    for p in procs:
        p.kill(); p.wait()
    night_tri(f, c).run()
    assert len(f.spawns) == 4 and "--model " + GLM + " " in f.spawns[-1][0][2] and not f.alerts
    for p in procs:
        p.kill(); p.wait()


def test_stale_head_kills_only_our_own_try(tmp_path):
    if not os.path.isdir("/proc"):
        return                           # the pid check reads /proc (the queue container is Linux)
    procs = []
    def run_case(cmd, sub):
        n0 = len(procs)
        f = Fake()
        f.spawn = lambda argv, env, log: (f.spawns.append((argv, env, log)), procs.append(subprocess.Popen(cmd, start_new_session=True)), procs[-1].pid)[2]
        setup(f, f.run(1), UNITLOG)
        f.jobs = [{"steps": [{"name": "Unit tests", "conclusion": "failure"}]}]
        (tmp_path / sub).mkdir()
        c = lane_cfg(tmp_path / sub)
        tri(f, c).run()
        f.prs["o/a"] = {"feat": "b" * 40}            # the PR head moves while the try runs
        tri(f, c).run()
        assert state(c)["o/a#1:1"]["action"].startswith("stale")
        return procs[n0]                   # the try; the drop spawned at the end is another process
    ours = run_case(["sh", "-c", "sleep 60; true # fix-trial run --cases /x/ci-a-1.json"], "a")
    assert ours.wait(timeout=10) == -15                 # SIGTERM to its group
    other = run_case(["sleep", "60"], "b")               # a reused pid: not our try, left alone
    assert other.poll() is None
    for p in procs:
        p.kill(); p.wait()


def test_shipped_fix_lane_recipes_pick_the_files_real_logs_name():
    import re
    lanes = json.load(open(os.path.join(HERE, "queue-image", "ci-triage.json")))["fix_lane"]["repos"]
    st = lanes["frindle/resell-tracker"]["steps"]
    log = ("  /opt/actions-runner/_work/resell-tracker/resell-tracker/components/G.tsx:198 react-hooks/x Error\n"
           "    at /opt/actions-runner/_work/resell-tracker/resell-tracker/node_modules/eslint/lib/cli.js:5:1\n")
    assert re.findall(st["eslint"]["files"], log) == ["components/G.tsx"] and st["eslint"]["editable"]
    assert re.findall(st["Unit tests"]["files"], "test at lib/a.test.ts:106:1\n") == ["lib/a.test.ts"]
    assert all(r.get("regress") for r in lanes.values())       # every recipe runs its wider suite before a fix lands
    for v in lanes["frindle/bloom-ledger"]["steps"].values():
        assert re.findall(v["files"], "FAILED ingest/test_x.py::test_y - AssertionError\n") == ["ingest/test_x.py"]


def test_land_never_commits_a_scratch_copy(tmp_path):
    """The lane's real PR #596 commit: a one-line fix to lib/amazonVisitPlan.ts plus a 373-line .ts.tmp copy beside it.
    land (real git, a local origin) pushes the fix and leaves the copy out; a tracked file is still landed."""
    def git(*a, cwd=None):
        subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True)
    origin, co, ed = tmp_path / "origin.git", tmp_path / "co", tmp_path / "ed"
    git("init", "-q", "--bare", "-b", "main", str(origin))
    git("clone", "-q", str(origin), str(co))
    for k, v in (("user.email", "t@example.com"), ("user.name", "t"), ("commit.gpgsign", "false")):
        git("config", k, v, cwd=co)
    (co / "lib").mkdir()
    (co / "lib" / "amazonVisitPlan.ts").write_text("export const backoff = (n: number) => n * 1000\n")
    git("add", "-A", cwd=co)
    git("commit", "-q", "-m", "base", cwd=co)
    git("push", "-q", "origin", "HEAD:feat", cwd=co)
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=co, capture_output=True, text=True).stdout.strip()
    git("clone", "-q", "-b", "feat", str(origin), str(ed))
    (ed / "lib" / "amazonVisitPlan.ts").write_text("export const backoff = (n: number) => n * AUTO_SLOW_RETRY_MS\n")
    (ed / "lib" / "amazonVisitPlan.ts.tmp").write_text("export const backoff = (n: number) => n * 1000\n" * 373)
    git("add", "-A", cwd=ed)
    patch = tmp_path / "patch.keep.diff"
    patch.write_text(subprocess.run(["git", "diff", "--cached"], cwd=ed, capture_output=True, text=True).stdout)
    scan = tmp_path / "scan.py"
    scan.write_text("import sys; sys.exit(0)\n")
    t = ct.Triage(cfg(tmp_path, scan_path=str(scan)), gh=Fake().gh, alert=lambda *a: None, now=NOW, out=lambda s: None)
    rec = {"co": str(co), "sha": sha, "branch": "feat"}
    ok, why = t.land("o/a", rec, patch=str(patch))
    assert ok, why
    landed = subprocess.run(["git", "ls-tree", "-r", "--name-only", "feat"], cwd=origin, capture_output=True, text=True).stdout.split()
    assert landed == ["lib/amazonVisitPlan.ts"] and rec["files_changed"] == 1


IDX_CI = "- [ ] `ci-triage-a-%s` **CI TRIAGE** Q - 2026-01-01T02:00:00Z - needs the owner: o/a PR #7 run %s (static): why. Log: x\n"
IDX_FIX = "- [ ] `local-fix` **o/a#9** L - 2026-01-01T02:00:00Z - local-failed, labelled claude-fix: x\n"


def idx_tri(tmp_path, f, rows, **kw):
    idx = tmp_path / "ESCALATIONS.md"
    idx.write_text("".join(rows))
    c = cfg(tmp_path, index_path=str(idx), **kw)
    lines = []
    t = tri(f, c, lines.append)
    t.autoclose()
    return idx, lines


def test_autoclose_pr_merged(tmp_path):
    f = Fake()
    f.api["repos/o/a/pulls/7"] = {"state": "closed", "merged": True, "head": {"sha": SHA}}
    idx, _ = idx_tri(tmp_path, f, [IDX_CI % (5, 5)])
    assert idx.read_text().startswith("- [x] `ci-triage-a-5`")
    log = json.loads((tmp_path / "ESCALATIONS-AUTOCLOSE.jsonl").read_text())
    assert log["rule"] == "ci-triage-pr-closed" and set(log) >= {"at", "file", "row", "rule", "evidence"}


def test_autoclose_head_moved_and_same(tmp_path):
    f = Fake()
    f.api["repos/o/a/pulls/7"] = {"state": "open", "head": {"sha": "b" * 40}}
    f.api["repos/o/a/actions/runs/5"] = {"head_sha": SHA}
    f.api["repos/o/a/actions/runs/6"] = {"head_sha": "b" * 40}
    idx, _ = idx_tri(tmp_path, f, [IDX_CI % (5, 5), IDX_CI % (6, 6)])
    l = idx.read_text().splitlines()
    assert l[0].startswith("- [x] ") and l[1].startswith("- [ ] ")


def test_autoclose_lookup_error_stays_open(tmp_path):
    f = Fake()
    f.api["repos/o/a/pulls/7"] = ct.Unreadable("boom")
    f.api["repos/o/a/issues/9"] = ct.Unreadable("boom")
    idx, _ = idx_tri(tmp_path, f, [IDX_CI % (5, 5), IDX_FIX])
    assert idx.read_text().count("- [ ] ") == 2


def test_autoclose_dry_run_changes_nothing(tmp_path):
    f = Fake()
    f.api["repos/o/a/pulls/7"] = {"state": "closed", "head": {"sha": SHA}}
    idx, lines = idx_tri(tmp_path, f, [IDX_CI % (5, 5)], dry_run=True)
    assert idx.read_text() == IDX_CI % (5, 5) and any("WOULD close" in l for l in lines)
    assert not (tmp_path / "ESCALATIONS-AUTOCLOSE.jsonl").exists()


def test_autoclose_local_fix_issue_closed(tmp_path):
    f = Fake()
    f.api["repos/o/a/issues/9"] = {"state": "closed"}
    idx, _ = idx_tri(tmp_path, f, [IDX_FIX])
    assert idx.read_text().startswith("- [x] `local-fix`")


def test_autoclose_other_repo_untouched(tmp_path):
    f = Fake()
    f.api["repos/o/a/pulls/7"] = {"state": "closed", "head": {"sha": SHA}}
    idx, _ = idx_tri(tmp_path, f, [IDX_CI % (5, 5)], repos=["o/other"])
    assert idx.read_text().startswith("- [ ] ")


def test_autoclose_concurrent_append_preserved(tmp_path):
    f = Fake()
    idx = tmp_path / "ESCALATIONS.md"
    f.api["repos/o/a/pulls/7"] = {"state": "closed", "head": {"sha": SHA}}
    orig = f.gh

    def gh(argv):
        out = orig(argv)
        with open(idx, "a") as fh:       # another writer appends between the read and the flip
            fh.write("- [ ] `other` **X** Q - 2026-01-01T03:00:00Z - new\n")
        return out
    f.gh = gh
    idx.write_text(IDX_CI % (5, 5))
    t = tri(f, cfg(tmp_path, index_path=str(idx)))
    t.autoclose()
    l = idx.read_text().splitlines()
    assert l[0].startswith("- [x] ") and l[1].startswith("- [ ] `other`")


TSLOG = "TypeScript\tType check\t2026Z lib/books/b.db.test.ts(9,11): error TS7022: 'r' implicitly has type 'any'.\n"


def test_ts_error_in_a_test_file_makes_exactly_that_file_editable_with_a_guard(tmp_path):
    f = Fake()
    setup(f, f.run(1), TSLOG + "TypeScript\tType check\t2026Z lib/c.test.ts(1,1): error TS2554: Expected 1 arguments, but got 2.\n")
    f.jobs = [{"steps": [{"name": "Type check", "conclusion": "failure"}]}]
    tri(f, lane_cfg(tmp_path)).run()
    case = json.load(open(str(tmp_path / "runs" / "ci-cases" / "ci-a-1.json")))[0]
    assert case["editable"] == ["lib/books/b.db.test.ts", "lib/c.test.ts"] == case["weak_guard"]


def test_ts_error_in_a_config_file_never_opens_it(tmp_path):
    f = Fake()
    cfgs = "".join("TypeScript\tType check\t2026Z %s(1,1): error TS2322: bad.\n" % n for n in ("tsconfig.json", "vitest.config.ts", "package.json", "web/tsconfig.app.json"))
    setup(f, f.run(1), TSLOG + cfgs)
    f.jobs = [{"steps": [{"name": "Type check", "conclusion": "failure"}]}]
    tri(f, lane_cfg(tmp_path)).run()
    case = json.load(open(str(tmp_path / "runs" / "ci-cases" / "ci-a-1.json")))[0]
    assert case["editable"] == ["lib/books/b.db.test.ts"] == case["weak_guard"]


def test_ts_error_in_source_or_misspelled_test_opens_nothing(tmp_path):
    f = Fake()
    setup(f, f.run(1), "TypeScript\tType check\t2026Z lib/a.ts(1,1): error TS2322: bad.\n")
    f.jobs = [{"steps": [{"name": "Type check", "conclusion": "failure"}]}]
    tri(f, lane_cfg(tmp_path)).run()
    case = json.load(open(str(tmp_path / "runs" / "ci-cases" / "ci-a-1.json")))[0]
    assert case["editable"] == [] and case["weak_guard"] == []
    f = Fake()                           # a misspelling in a frozen test still short-circuits to escalation
    setup(f, f.run(2), "TypeScript\tType check\t2026Z lib/t.test.ts(1,1): error TS2820: Type is not assignable. Did you mean 'X'?\n")
    f.jobs = [{"steps": [{"name": "Type check", "conclusion": "failure"}]}]
    tri(f, lane_cfg(tmp_path, state_path=str(tmp_path / "s2.json"))).run()
    assert not f.spawns and len(f.alerts) == 1


def test_shipped_config_keeps_two_attempts_and_covers_books_db():
    sh = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "queue-image", "ci-triage.json")))
    assert sh["local_attempts"] == 2 and len(sh["local_models"]) == 2 and sh["fix_lane"]["night_model"]   # the rotation tests above run on these
    assert sh["fix_lane"]["repos"]["frindle/resell-tracker"]["steps"]["Books DB tests"] == {"cmd": "npm run test:books-db"}


# ---- the model ladder is live: every model of its list before Claude (owner rule 12-23) ----
ORDER = ["big", "m2", "m1", "small"]


def walk_start(tmp_path, order=ORDER, night=None, prior=None, **kw):
    f = Fake()
    setup(f, f.run(1), UNITLOG)
    f.jobs = [{"steps": [{"name": "Unit tests", "conclusion": "failure"}]}]
    c = lane_cfg(tmp_path, **kw)
    c["local_attempts"] = 1                       # must not end a walk
    c["fix_lane"]["night_model"] = night
    if prior:
        json.dump({"runs": {"o/a#0:1": dict({"action": "fixed (local), pushed", "pushed_sha": SHA, "ci_after": "failure"}, **prior)}, "fix": {}},
                  open(c["state_path"], "w"))
    tick = lambda m=0: ct.Triage(c, gh=f.gh, sh=f.sh, alert=f.alert, now=NOW + timedelta(minutes=m), out=lambda s: None, spawn=f.spawn,
                                 pair_only=lambda x: x == "big", note=f.note, ladder=lambda: list(order)).run()
    def step(result, model=None, **res):
        """Try N ended with `result`, on the model the queue picked; one more tick. -> the last command started"""
        n = state(c)["o/a#1:1"]["tries"]
        lane_result(c, "ci-a-1-E-next-%d" % n, result, **dict({"model": model} if model else {}, **res))
        try_done(c, n)
        tick()
        return f.spawns[-1][0]
    tick()
    return f, c, tick, step


def test_ladder_walks_every_model_then_says_what_was_tried_and_skipped(tmp_path):
    f, c, tick, step = walk_start(tmp_path)
    first = f.spawns[0][0][2]
    assert "--model m2 " in first and "--tried '' --wait-s %d" % (ct.PAIR_WAIT_MIN * 60) in first      # never a pair-only placeholder
    assert "--tried m1 " in step("fail", "m1")[2]                 # the queue took m1 first (it was loaded): that one is used, not m2
    assert "--tried m1,big " in step("pass1-suspect", "big")[2] and not f.alerts
    step("no-lane", used_up=True, why="models tried: m1, big; skipped: m2 (context too small), small (not allowed)")
    why = f.alerts[0][1]
    assert len(f.alerts) == 1 and "failed 2 fix-lane tries (models m1, big), last result pass1-suspect" in why
    assert "model ladder used up: models tried: m1, big; skipped: m2 (context too small)" in why
    assert state(c)["o/a#1:1"]["used"] == ["m1", "big"] and f.spawns[-1][0][-2:] == ["drop", "ci-a-1"]


def test_ladder_stops_when_the_list_is_used_and_at_a_diagnosis(tmp_path):
    f, c, tick, step = walk_start(tmp_path, order=["m1", "m2"])
    step("fail", "m1")
    assert not f.alerts and step("fail", "m2")[-2:] == ["drop", "ci-a-1"]
    assert "failed 2 fix-lane tries (models m1, m2)" in f.alerts[0][1]
    (tmp_path / "d").mkdir()
    f, c, tick, step = walk_start(tmp_path / "d")
    assert step("fail", "m1", final=["DIAGNOSIS: the test is stale"])[-2:] == ["drop", "ci-a-1"] and len(f.alerts) == 1


def test_ladder_two_models_that_agree_land(tmp_path):
    f, c, tick, step = walk_start(tmp_path)
    step("pass1", "m1", patch=FIX_A)
    assert not any("push" in s for s in f.sh_calls) and not f.alerts
    step("pass1", "small", patch=FIX_A)
    assert state(c)["o/a#1:1"]["action"] == "fixed (local), pushed" and any("push" in s for s in f.sh_calls) and not f.alerts


def test_ladder_a_lane_fault_uses_no_model_and_two_in_a_row_end_as_a_fault(tmp_path):
    f, c, tick, step = walk_start(tmp_path)
    assert "--tried '' " in step("no-lane")[2] and state(c)["o/a#1:1"]["models"] == ["m2"]             # again, nothing used
    assert "--tried m1 " in step("fail", "m1")[2]                                                     # a real try clears the count
    assert "--tried m1 " in step("plumbing", why="the queue does not say which model the lane serves")[2] and not f.alerts
    step("no-lane")
    assert len(f.alerts) == 1 and "not a model's failure; models tried: m1 " in f.alerts[0][1]
    assert [r["verdict"] for r in rows(c) if r["type"] == "attempt"] == ["harness-error", "FAIL", "harness-error", "harness-error"]


def test_ladder_try_may_wait_for_its_model(tmp_path):
    f, c, tick, step = walk_start(tmp_path)
    tmo = c["fix_lane"].get("timeout_min", 240)
    tick(tmo + 60)
    assert not f.alerts
    tick(tmo + ct.PAIR_WAIT_MIN + 1)
    assert "did not finish" in f.alerts[0][1]


def test_ladder_goes_on_after_ci_fails_on_our_pushed_fix(tmp_path):
    f, c, tick, step = walk_start(tmp_path, prior={"used": ["m1", "m2"]})
    assert "--tried m1,m2 " in f.spawns[0][0][2] and not f.alerts
    (tmp_path / "d").mkdir()
    f, c, tick, step = walk_start(tmp_path / "d", prior={"models": list(ORDER)})       # a row from before the ladder names them too
    assert not f.spawns and "fix ci-triage pushed: no second local attempt (models tried: big, m2, m1, small)" in f.alerts[0][1]


def test_ladder_keeps_the_night_rung_but_not_for_a_model_already_used(tmp_path):
    f, c, tick, step = walk_start(tmp_path, order=["m1"], night="big")
    assert "--model big " in step("fail", "m1")[2] and "--tried" not in f.spawns[-1][0][2] and state(c)["o/a#1:1"]["night"] is True
    assert step("fail")[-2:] == ["drop", "ci-a-1"] and "(models m1, big)" in f.alerts[0][1]
    (tmp_path / "d").mkdir()
    f, c, tick, step = walk_start(tmp_path / "d", order=["big"], night="big")
    assert step("fail", "big")[-2:] == ["drop", "ci-a-1"] and len(f.alerts) == 1


def test_ladder_mini_auto_job_with_a_used_up_list_is_not_submitted_again(tmp_path):
    f = Fake()
    setup(f, f.run(1), PYLOG)
    c = cfg(tmp_path, local_models=["m1", "m2"], local_attempts=3)
    tick = lambda m=0: ct.Triage(c, gh=f.gh, sh=f.sh, alert=f.alert, now=NOW + timedelta(minutes=m), out=lambda s: None, spawn=f.spawn,
                                 pair_only=lambda x: False, ladder=lambda: list(ORDER)).run()
    tick()
    f.sh_out["mini-auto show"] = (1, "")                              # the job climbs in the queue: no verdict yet
    tick(c["local_timeout_min"] * len(ORDER))
    assert not f.alerts and len(news(f)) == 1
    f.sh_out["mini-auto show"] = (0, "job j1 lbl FAIL x\nladder used up: models tried: m1, big; skipped: small (not allowed)\n")
    tick()
    assert len(news(f)) == 1 and "ladder used up: models tried: m1, big; skipped: small (not allowed)" in f.alerts[0][1]


def test_ladder_list_is_read_only_while_the_mode_is_live(monkeypatch):
    import model_profile
    monkeypatch.setenv("QUEUE_TTC_LADDER_MODE", "shadow")
    assert ct.real_ladder() == []
    monkeypatch.setenv("QUEUE_TTC_LADDER_MODE", "live")
    assert ct.real_ladder() == list(model_profile.escalation_models("author", kind="code_fix")) != []
    monkeypatch.setattr(model_profile, "escalation_models", lambda role: 1 / 0)
    assert ct.real_ladder() == []


def test_default_local_attempts_matches_the_shipped_json():
    import json
    shipped = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "queue-image", "ci-triage.json")))
    assert ct.DEFAULTS["local_attempts"] == 2 == shipped["local_attempts"]


def claim_cfg(tmp_path, **kw):
    return lane_cfg(tmp_path, claim=True, **kw)


def claim_start(tmp_path, f=None, **kw):
    f = f or Fake()
    setup(f, f.run(1), UNITLOG)
    f.jobs = [{"steps": [{"name": "Unit tests", "conclusion": "failure"}]}]
    c = claim_cfg(tmp_path, **kw)
    tri(f, c).run()
    return f, c


def test_claim_pending_posted_when_a_lane_try_starts(tmp_path):
    f, c = claim_start(tmp_path)
    (p,) = f.posts
    assert p[3] == "repos/o/a/statuses/" + SHA and "state=pending" in p and "context=local-fix" in p
    assert "description=local model is fixing this (try 1); wait (ci-triage owner)" in p and len(f.spawns) == 1


def test_claim_handoff_posted_as_success_on_escalation_without_a_local_try(tmp_path):
    f = Fake()
    setup(f, f.run(1), UNITLOG)
    f.jobs = [{"steps": [{"name": "Books DB tests", "conclusion": "failure"}]}]
    tri(f, claim_cfg(tmp_path)).run()
    (p,) = f.posts
    assert "state=success" in p and any(x.startswith("description=handed to Claude: no fix-lane check") for x in p) and not f.spawns


def test_claim_success_posted_when_a_fix_lands(tmp_path):
    f, c = claim_start(tmp_path)
    f.posts.clear()
    lane_result(c, "ci-a-1-E-m1-1", "pass1")
    try_done(c, 1)
    tri(f, c).run()
    lane_result(c, "ci-a-1-E-m2-2", "pass1")
    try_done(c, 2)
    tri(f, c).run()
    p = f.posts[-1]      # the second try's pending claim comes first
    assert "state=pending" in f.posts[0] and "state=success" in p and "description=local fix pushed as " + "c" * 7 in p and p[3].endswith("/" + SHA)


def test_claim_off_or_dry_run_posts_nothing(tmp_path):
    f = Fake()
    setup(f, f.run(1), UNITLOG)
    f.jobs = [{"steps": [{"name": "Unit tests", "conclusion": "failure"}]}]
    tri(f, lane_cfg(tmp_path)).run()
    assert not f.posts and len(f.spawns) == 1
    f = Fake()
    setup(f, f.run(1), UNITLOG)
    f.jobs = [{"steps": [{"name": "Books DB tests", "conclusion": "failure"}]}]
    tri(f, claim_cfg(tmp_path, dry_run=True)).run()
    assert not f.posts


def test_claim_unreadable_does_not_stop_the_fix(tmp_path):
    f = Fake()
    f.post_err = ct.Unreadable("boom")
    f, c = claim_start(tmp_path, f)
    assert len(f.posts) == 2 and len(f.spawns) == 1 and state(c)["o/a#1:1"]["action"] == "fixing (E)"


class OwnerGh(object):
    def __init__(self, statuses=None, runs=None, repo="o/a", branch="feat"):
        self.statuses, self.runs, self.calls, self.repo, self.branch = statuses or [], runs or [], [], repo, branch

    def __call__(self, argv):
        self.calls.append(list(argv))
        self.cwd = os.getcwd()
        if argv[:2] == ["pr", "view"]:
            return json.dumps({"headRefOid": SHA, "number": 7, "url": "https://example.com/%s/pull/7" % self.repo})
        if argv[:2] == ["run", "view"]:
            return json.dumps({"headSha": SHA, "headBranch": self.branch, "url": "https://example.com/%s/actions/runs/1" % self.repo})
        if "/statuses" in argv[1]:
            return json.dumps(self.statuses)
        return json.dumps({"workflow_runs": self.runs})


def owner_run(args, g, tmp_path=None, lane=True, **kw):
    import io
    err, here = io.StringIO(), os.getcwd()
    c = {"fix_lane": {"repos": {"o/a": {}}}} if lane else {}
    try:
        return ct.owner(args, gh=g, now=NOW, cfg=c, err=err, **kw), err.getvalue()
    finally:
        os.chdir(here)      # the hook path changes directory


def status(state, mins, desc="d"):
    t = (NOW - timedelta(minutes=mins)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"context": "local-fix", "state": state, "description": desc, "created_at": t}


def test_owner_pending_blocks_unless_older_than_300_min():
    rc, err = owner_run([], OwnerGh([status("pending", 5, "fixing"), status("failure", 90)]))
    assert rc == 2 and err.startswith("lane: fixing (since ")
    assert owner_run([], OwnerGh([status("pending", 301)]))[0] == 0


def test_owner_finished_status_is_free_and_uses_repo_pr_args():
    g = OwnerGh([status("success", 5, "handed to Claude: x")])
    assert owner_run(["o/a", "7"], g)[0] == 0 and g.calls[0] == ["pr", "view", "7", "-R", "o/a", "--json", "headRefOid,url,number"]


def test_owner_no_status_fresh_failed_run_waits_old_run_or_no_lane_is_free():
    fresh = [{"status": "completed", "conclusion": "failure", "updated_at": (NOW - timedelta(minutes=4)).strftime("%Y-%m-%dT%H:%M:%SZ")}]
    rc, err = owner_run([], OwnerGh(runs=fresh))
    assert rc == 2 and err.startswith("wait: CI failed 4 min ago")
    old = [dict(fresh[0], updated_at=(NOW - timedelta(minutes=40)).strftime("%Y-%m-%dT%H:%M:%SZ"))]
    assert owner_run([], OwnerGh(runs=old))[0] == 0
    assert owner_run([], OwnerGh(runs=fresh), lane=False)[0] == 0


def test_owner_gh_error_fails_open():
    def bad(argv):
        raise ct.Unreadable("no pr")
    assert owner_run([], bad)[0] == 0


def test_owner_hook_ignores_non_push_and_takeover_without_gh_calls():
    import io
    for cmd in ("git status", "LOCAL_FIX_TAKEOVER=1 git push origin feat"):
        g = OwnerGh([status("pending", 5)])
        assert owner_run(["--hook"], g, stdin=io.StringIO(json.dumps({"tool_input": {"command": cmd}, "cwd": "/"})))[0] == 0
        assert not g.calls


def test_owner_hook_push_checks_and_adds_the_hint():
    import io
    g = OwnerGh([status("pending", 5)])
    rc, err = owner_run(["--hook"], g, stdin=io.StringIO(json.dumps({"tool_input": {"command": "git push"}, "cwd": "/"})))
    assert rc == 2 and "Do not read the log, diagnose or push." in err and "owner o/a 7 --wait" in err and "Urgent only: prefix the command with LOCAL_FIX_TAKEOVER=1." in err


def hook_in(cmd):
    import io
    return io.StringIO(json.dumps({"tool_input": {"command": cmd}, "cwd": "/"}))


def test_owner_hook_push_finds_the_repo_dir_even_with_a_space_in_the_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    d = tmp_path / "a b"
    d.mkdir()
    for cmd in ('cd "%s" && git push' % d, "git -C '%s' push origin HEAD" % d):
        os.chdir(str(tmp_path))
        g = OwnerGh([status("pending", 5)])
        assert owner_run(["--hook"], g, stdin=hook_in(cmd))[0] == 2
        assert os.path.realpath(g.cwd) == os.path.realpath(str(d))
    g = OwnerGh([status("pending", 5)])
    assert owner_run(["--hook"], g, stdin=hook_in('cd "$W" && git push'))[0] == 0 and not g.calls


def test_owner_hook_failed_log_read_of_a_pr_run_is_blocked_while_pending():
    g = OwnerGh([status("pending", 5)])
    rc, err = owner_run(["--hook"], g, stdin=hook_in("gh run view 123456789 --log-failed -R o/a"))
    assert rc == 2 and g.calls[0] == ["run", "view", "123456789", "-R", "o/a", "--json", "headSha,headBranch,url"]
    assert "owner o/a feat --wait" in err
    g = OwnerGh([status("pending", 5)], branch="main")      # a run on the default branch is not the lane's
    assert owner_run(["--hook"], g, stdin=hook_in("gh run view 123456789 --log-failed -R o/a"))[0] == 0 and len(g.calls) == 1


def test_owner_hook_run_view_without_log_makes_no_gh_calls():
    g = OwnerGh([status("pending", 5)])
    assert owner_run(["--hook"], g, stdin=hook_in("gh run view 123456789 -R o/a"))[0] == 0 and not g.calls


def test_owner_wait_polls_until_the_lane_lets_go(capsys):
    g = OwnerGh([status("pending", 5)])
    naps = []

    def nap(n):
        naps.append(n)
        g.statuses = [status("success", 0, "local fix pushed as ccccccc")]
    rc, err = owner_run(["o/a", "7", "--wait"], g, sleep=nap)
    assert rc == 0 and naps == [60] and err == "" and capsys.readouterr().out == "free: local fix pushed as ccccccc\n"
    assert owner_run(["o/a", "7", "--wait"], OwnerGh(), sleep=nap)[0] == 0
    assert capsys.readouterr().out == "free: no local-fix claim on aaaaaaa\n"


def test_owner_without_user_config_uses_the_shipped_lane_list(monkeypatch, capsys):
    monkeypatch.setenv("CI_TRIAGE_CONFIG", "/nonexistent/ci-triage.json")
    lane_repo = next(iter(SHIPPED["fix_lane"]["repos"]))
    fresh = [{"status": "completed", "conclusion": "failure", "updated_at": (NOW - timedelta(minutes=4)).strftime("%Y-%m-%dT%H:%M:%SZ")}]
    import io
    err = io.StringIO()
    assert ct.owner([], gh=OwnerGh(runs=fresh, repo=lane_repo), now=NOW, err=err) == 2 and err.getvalue().startswith("wait: CI failed")


def test_claim_closes_the_status_when_the_head_moves(tmp_path):
    f, c = claim_start(tmp_path)
    f.posts.clear()
    f.prs["o/a"] = {"feat": "b" * 40}
    tri(f, c).run()
    (p,) = f.posts
    assert "state=success" in p and "description=head moved; local try stopped" in p and p[3].endswith("/" + SHA)
    f = Fake()                                  # the mini-auto path
    setup(f, f.run(1), PYLOG)
    c = cfg(tmp_path, claim=True, state_path=str(tmp_path / "s2.json"))
    tri(f, c).run()
    assert "state=pending" in f.posts[-1] and state(c)["o/a#1:1"]["action"] == "fixing (local)"
    f.posts.clear()
    f.prs["o/a"] = {"feat": "b" * 40}
    tri(f, c).run()
    (p,) = f.posts
    assert "state=success" in p and "description=head moved; local try stopped" in p


def test_claim_second_try_posts_a_second_pending(tmp_path):
    f, c = claim_start(tmp_path)
    f.posts.clear()
    lane_result(c, "ci-a-1-E-m1-1", "pass1")
    try_done(c, 1)
    tri(f, c).run()
    (p,) = f.posts
    assert "state=pending" in p and "description=local model is fixing this (try 2); wait (ci-triage owner)" in p


def test_claim_night_try_posts_success_not_pending(tmp_path):
    f = Fake()
    setup(f, f.run(1), UNITLOG)
    f.jobs = [{"steps": [{"name": "Unit tests", "conclusion": "failure"}]}]
    c = night_cfg(tmp_path, claim=True)
    night_tri(f, c).run()
    for n, m in ((1, "m1"), (2, "m2")):
        lane_result(c, "ci-a-1-E-%s-%d" % (m, n), "fail")
        try_done(c, n)
        night_tri(f, c).run()
    assert state(c)["o/a#1:1"]["night"] is True
    assert "state=success" in f.posts[-1] and "description=night try queued; free to fix or push first" in f.posts[-1]


def test_claim_not_posted_when_the_spawn_raises(tmp_path):
    f = Fake()
    f.spawn = lambda *a: (_ for _ in ()).throw(RuntimeError("no spawn"))
    setup(f, f.run(1), UNITLOG)
    f.jobs = [{"steps": [{"name": "Unit tests", "conclusion": "failure"}]}]
    try:
        tri(f, claim_cfg(tmp_path)).run()
    except RuntimeError:
        pass
    assert not f.posts


def test_claim_retries_once_then_reports_and_goes_on(tmp_path):
    f, lines = Fake(), []
    f.post_errs = [ct.Unreadable("x")]
    t = tri(f, claim_cfg(tmp_path), lines.append)
    t.claim("o/a", {"sha": SHA}, "pending", "d")
    assert len(f.posts) == 2 and not lines
    f.post_errs = [ct.Unreadable("x"), ct.Unreadable("y")]
    t.claim("o/a", {"sha": SHA}, "pending", "d")
    assert len(f.posts) == 4 and lines == ["o/a: claim status not posted (gh failed twice)"]


def test_push_dir_finds_real_pushes_only():
    for cmd in ('git commit -m "retry push"', "git stash push", "git log --grep push", "git push --dry-run", "echo hi"):
        assert ct.push_dir(cmd) is None, cmd
    for cmd, where in (("git push", ""), ('cd "/a b" && git push origin HEAD', "/a b"), ("git -C '/a b' push", "/a b"),
                       ("git -c a=b push", ""), ("git add . && git commit -m x && git push; echo -n ok", "")):
        assert ct.push_dir(cmd) == where, cmd


def test_owner_hook_commit_message_with_push_and_bad_quote_make_no_gh_calls():
    g = OwnerGh([status("pending", 5)])
    assert owner_run(["--hook"], g, stdin=hook_in('git commit -m "retry push"'))[0] == 0
    assert owner_run(["--hook"], g, stdin=hook_in('git push "origin'))[0] == 0 and not g.calls


def test_owner_hook_failed_log_read_of_a_push_event_run_is_checked():
    rc, err = owner_run(["--hook"], OwnerGh([status("pending", 5)]), stdin=hook_in("gh run view 123456789 --log-failed -R o/a"))
    assert rc == 2


def test_owner_wait_survives_a_gh_error_then_ends_loudly_after_31():
    class Flaky(OwnerGh):
        def __init__(self, bad, **kw):
            OwnerGh.__init__(self, **kw)
            self.bad = bad

        def __call__(self, argv):
            if "/statuses" in argv[1] and self.bad > 0:
                self.bad -= 1
                raise ct.Unreadable("net")
            return OwnerGh.__call__(self, argv)
    rc, err = owner_run(["o/a", "7", "--wait"], Flaky(1, statuses=[status("success", 0, "done")]), sleep=lambda s: None)
    assert rc == 0 and err == ""
    rc, err = owner_run(["o/a", "7", "--wait"], Flaky(99), sleep=lambda s: None)
    assert rc == 0 and "GitHub could not be read" in err
