"""Tests for ci-failover-watch with a fake gh runner (no network, no real repos)."""
import importlib.machinery
import importlib.util
import json
import os
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
_loader = importlib.machinery.SourceFileLoader("cifo", os.path.join(HERE, "ci-failover-watch"))
_spec = importlib.util.spec_from_loader("cifo", _loader)
cifo = importlib.util.module_from_spec(_spec)
_loader.exec_module(cifo)

NOW = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
SH = ["self-hosted", "linux", "x64", "unraid"]
REPOS = ["o/a", "o/b"]


def ts(minutes_ago):
    return (NOW - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeGh(object):
    def __init__(self):
        self.runs = {r: [] for r in REPOS}   # repo -> list of run dicts
        self.jobs = {}                        # run id -> list of jobs
        self.calls = []
        self.fail_reads = False
        self.fail_state_read = False
        self.fail_writes = set()              # substrings of failing mutating calls
        self.next_id = 1
        self.varstore = {}
        self.canary = []                      # canary runs on the control repo
        self.clock = [NOW]
        self.dispatches = 0
        self.canary_base = 9000
        self.fail_canary_cancel = False

    def add_run(self, repo, status, jobs, minutes_ago=0, event="push", head=None):
        rid = self.next_id
        self.next_id += 1
        created = jobs[0]["created_at"] if jobs else ts(minutes_ago)
        self.runs[repo].append({"id": rid, "status": status, "event": event,
                                "created_at": created, "updated_at": ts(minutes_ago),
                                "head_repository": {"full_name": head or repo}})
        self.jobs[rid] = jobs
        return rid

    def __call__(self, argv):
        self.calls.append(list(argv))
        if argv[0] == "api":
            if self.fail_reads:
                raise cifo.Unreadable("boom")
            u = urlparse(argv[1])
            q = parse_qs(u.query)
            parts = u.path.split("/")
            if parts[-2] == "variables":
                # live gh api: a missing variable is rc 1, JSON body on stdout, "HTTP 404" on stderr
                if self.fail_state_read:
                    return cifo.gh_result(1, "", "gh: Internal Server Error (HTTP 500)")
                if parts[-1] not in self.varstore:
                    return cifo.gh_result(1, '{"message":"Not Found","status":"404"}',
                                          "gh: Not Found (HTTP 404)")
                return cifo.gh_result(0, json.dumps({"name": parts[-1], "value": self.varstore[parts[-1]],
                                                     "created_at": ts(99)}), "")
            if parts[-1] == "runs" and parts[-3] == "workflows":
                return json.dumps({"workflow_runs": [{k: v for k, v in r.items() if k != "jobs"}
                                                     for r in self.canary]})
            if parts[-2] == "runs" and parts[-1].isdigit():
                r = [c for c in self.canary if c["id"] == int(parts[-1])][0]
                return json.dumps({k: v for k, v in r.items() if k != "jobs"})
            if parts[-1] == "jobs" and int(parts[-2]) in [c["id"] for c in self.canary]:
                return json.dumps({"jobs": [c for c in self.canary if c["id"] == int(parts[-2])][0]["jobs"]})
            if parts[-1] == "runs":
                repo = "/".join(parts[1:3])
                st = q.get("status", [None])[0]
                rs = [r for r in reversed(self.runs[repo]) if st in (None, r["status"])]   # newest first
                per, page = int(q["per_page"][0]), int(q["page"][0])
                return json.dumps({"total_count": len(rs), "workflow_runs": rs[(page - 1) * per:page * per]})
            if parts[-1] == "jobs":
                return json.dumps({"jobs": self.jobs[int(parts[-2])]})
            raise AssertionError(argv)
        text = " ".join(argv)
        if argv[:2] == ["variable", "get"]:
            # live gh 2.106: rc 1 and "variable X was not found" (no "HTTP 404")
            if self.fail_state_read:
                return cifo.gh_result(1, "", "gh: Internal Server Error (HTTP 500)")
            if argv[2] not in self.varstore:
                return cifo.gh_result(1, "", "variable %s was not found\n" % argv[2])
            return cifo.gh_result(0, self.varstore[argv[2]] + "\n", "")
        if argv[:2] == ["variable", "set"] and argv[2] == "CI_FAILOVER_STATE":
            if "statewrite" in self.fail_writes:
                raise cifo.Unreadable("x")
            self.varstore[argv[2]] = argv[4]
            return ""
        if argv[:2] == ["workflow", "run"]:
            if "dispatch" in self.fail_writes:
                raise cifo.Unreadable("x")
            self.dispatches += 1
            self.canary.append({"id": self.canary_base + self.dispatches, "status": "queued",
                                "created_at": self.clock[0].strftime("%Y-%m-%dT%H:%M:%SZ"),
                                "jobs": [sh_job("queued", created=0)]})
            return ""
        if argv[:2] == ["run", "cancel"] and int(argv[2]) in [c["id"] for c in self.canary]:
            if self.fail_canary_cancel:
                raise cifo.Unreadable("x")
            [c for c in self.canary if c["id"] == int(argv[2])][0]["status"] = "completed"
            return ""
        if any(f in text for f in self.fail_writes):
            raise cifo.Unreadable("write failed")
        if argv[:2] in (["run", "cancel"], ["run", "rerun"]):
            rid, repo = int(argv[2]), argv[argv.index("-R") + 1]
            for r in self.runs.get(repo, []):
                if r["id"] == rid and argv[1] == "cancel":
                    r["status"] = "completed"
                elif r["id"] == rid:    # the re-run lands on hosted runners
                    r["status"] = "queued"
                    self.jobs[rid] = [{"status": "queued", "labels": ["ubuntu-latest"], "runner_name": "",
                                       "created_at": ts(0), "started_at": ts(0), "completed_at": None}]
        return ""

    def writes(self):
        return [c for c in self.calls if c[0] != "api"]


def sh_job(status="queued", created=30, runner=None, started=None, completed=None, labels=SH):
    if status == "queued":      # live API: a queued job has started_at == created_at and runner_name ""
        runner, started = "", created
    return {"status": status, "labels": labels, "runner_name": runner,
            "created_at": ts(created), "started_at": ts(started) if started is not None else None,
            "completed_at": ts(completed) if completed is not None else None}


def hosted_job(created=60):
    return {"status": "completed", "labels": ["ubuntu-latest"], "runner_name": "GitHub Actions 7",
            "created_at": ts(created), "started_at": ts(created), "completed_at": ts(created - 1)}


@pytest.fixture
def env(tmp_path):
    class E:
        pass
    e = E()
    e.gh = FakeGh()
    e.out = []
    e.notes = []
    e.probe_val = [True]
    e.cfg = dict(cifo.DEFAULTS)
    e.cfg.update({"repos": list(REPOS), "dry_run": False, "state_path": str(tmp_path / "s.json"),
                  "notify_cmd": ["notify"], "runner_health_url": "http://probe.invalid/h"})
    e.t = [NOW]
    e.anon = False
    e.gh.clock = e.t

    def run():
        return cifo.run_once(e.cfg, gh=e.gh, probe=lambda u: e.probe_val[0],
                             notify=lambda a, m: e.notes.append(m), now=e.t[0], out=e.out.append,
                             anon=e.anon)
    e.run = run
    e.state = lambda: cifo.load_state(e.cfg, e.gh)
    return e


def stuck_scenario(e, runner_recent=None):
    rid = e.gh.add_run("o/a", "queued", [sh_job(created=30)])
    if runner_recent is not None:
        e.gh.add_run("o/b", "completed", [sh_job("completed", created=40, runner="vm-1",
                                                  started=runner_recent + 2, completed=runner_recent)],
                     minutes_ago=runner_recent)
    return rid


def mutations(e):
    return [c for c in e.gh.writes() if c[:2] != ["variable", "get"]]


def sets(e, value):
    return [c for c in e.gh.writes() if c[:3] == ["variable", "set", "CI_HOSTED"] and value in c]


def test_dead_flips_and_reruns(env):
    rid = stuck_scenario(env)
    assert env.run() == 0
    assert len(sets(env, "true")) == 2
    assert ["run", "cancel", str(rid), "-R", "o/a"] in env.gh.writes()
    assert ["run", "rerun", str(rid), "-R", "o/a"] in env.gh.writes()
    cancel_i = env.gh.calls.index(["run", "cancel", str(rid), "-R", "o/a"])
    assert cancel_i < env.gh.calls.index(["run", "rerun", str(rid), "-R", "o/a"])
    assert env.state()["failed_over"] is True
    assert len(env.notes) == 1


def test_backlog_with_recent_vm_is_not_dead(env):
    stuck_scenario(env, runner_recent=3)
    env.run()
    assert env.gh.writes() == []
    assert not env.state().get("failed_over")


def test_in_progress_selfhosted_job_means_alive(env):
    stuck_scenario(env)
    env.gh.add_run("o/b", "in_progress", [sh_job("in_progress", runner="vm-2", started=90)], minutes_ago=90)
    env.run()
    assert env.gh.writes() == []


def test_old_runner_activity_is_idle(env):
    stuck_scenario(env, runner_recent=60)
    env.run()
    assert len(sets(env, "true")) == 2


def test_queued_but_not_yet_old_is_not_dead(env):
    env.gh.add_run("o/a", "queued", [sh_job(created=5)])
    env.run()
    assert env.gh.writes() == []


def test_hosted_only_jobs_ignored(env):
    env.gh.add_run("o/a", "queued", [sh_job(created=30, labels=["ubuntu-latest"])])
    env.gh.add_run("o/a", "completed", [hosted_job(1)], minutes_ago=1)
    env.run()
    assert env.gh.writes() == []


def test_hosted_runner_name_is_not_runner_activity(env):
    stuck_scenario(env)
    # a "self-hosted"-labelled job recorded against a GitHub Actions runner is not liveness
    j = sh_job("completed", created=10, runner="GitHub Actions 3", started=2, completed=1)
    env.gh.add_run("o/b", "completed", [j], minutes_ago=1)
    env.run()
    assert len(sets(env, "true")) == 2


def test_fork_pr_ignored(env):
    env.gh.add_run("o/a", "queued", [sh_job(created=90)], event="pull_request", head="stranger/a")
    env.run()
    assert env.gh.writes() == []


def test_fork_pr_activity_not_liveness(env):
    stuck_scenario(env)
    env.gh.add_run("o/b", "in_progress", [sh_job("in_progress", runner="vm-9", started=1)],
                   event="pull_request", head="stranger/b")
    env.run()
    assert len(sets(env, "true")) == 2


def test_already_failed_over_no_repeat(env):
    stuck_scenario(env)
    env.run()
    n = len(env.gh.writes())
    env.cfg["runner_health_url"] = "http://probe.invalid/h"
    env.probe_val[0] = False
    env.t[0] = NOW + timedelta(minutes=5)
    env.run()
    env.t[0] = NOW + timedelta(minutes=10)
    env.run()
    assert len(env.gh.writes()) == n
    assert len(env.notes) == 1


def test_recovery_after_probe_healthy_recover_min(env):
    stuck_scenario(env)
    env.run()
    env.t[0] = NOW + timedelta(minutes=5)
    env.run()                                   # healthy starts
    assert sets(env, "false") == []
    env.t[0] = NOW + timedelta(minutes=10)
    env.run()                                   # 5m healthy: not yet
    assert sets(env, "false") == []
    env.t[0] = NOW + timedelta(minutes=15)
    env.run()                                   # 10m healthy
    assert len(sets(env, "false")) == 2
    assert not env.state().get("failed_over")
    assert len(env.notes) == 2


def test_probe_flapping_resets_timer(env):
    stuck_scenario(env)
    env.run()
    for i, healthy in enumerate([True, True, False, True, True], start=1):
        env.probe_val[0] = healthy
        env.t[0] = NOW + timedelta(minutes=5 * i)
        env.run()
    assert sets(env, "false") == []
    assert env.state()["failed_over"] is True


def test_no_probe_never_flips_back_one_alert(env):
    env.cfg["runner_health_url"] = None
    stuck_scenario(env)
    env.run()
    for i in range(1, 6):
        env.t[0] = NOW + timedelta(minutes=30 * i)
        env.run()
    assert sets(env, "false") == []
    assert env.state()["failed_over"] is True
    assert len(env.notes) == 2     # failover + one no-probe alert, never per run


def test_dry_run_changes_nothing(env):
    env.cfg["dry_run"] = True
    stuck_scenario(env)
    env.run()
    assert env.gh.writes() == []
    assert env.notes == []
    assert not os.path.exists(env.cfg["state_path"])
    assert any("dry-run: would set CI_HOSTED=true" in l for l in env.out)
    assert any("would cancel" in l for l in env.out)


def test_dry_run_recovery_changes_nothing(env):
    env.cfg["dry_run"] = True
    cifo.save_state(env.cfg, {"failed_over": True, "hosted_set": REPOS,
                                            "healthy_since": ts(30)}, env.gh)
    env.run()
    assert env.gh.writes() == []
    assert any("would set CI_HOSTED=false" in l for l in env.out)
    assert env.state()["failed_over"] is True


def test_gh_read_failure_fails_safe(env):
    stuck_scenario(env)
    env.gh.fail_reads = True
    assert env.run() == 1
    assert env.gh.writes() == []
    assert not os.path.exists(env.cfg["state_path"])


def test_job_budget_exhausted_fails_safe(env):
    # old runs whose jobs do not match: no stale job found before the budget ends = unreadable
    for _ in range(5):
        env.gh.add_run("o/a", "queued", [sh_job(created=30, labels=["ubuntu-latest"])])
    env.cfg["max_job_calls"] = 2
    assert env.run() == 1
    assert env.gh.writes() == []


def test_activity_budget_exhausted_is_not_dead(env):
    # a stale job exists, but the activity check runs out of budget: never "no activity"
    stuck_scenario(env)
    for _ in range(5):
        env.gh.add_run("o/b", "in_progress", [hosted_job(3)], minutes_ago=3)
    env.cfg["max_job_calls"] = 2
    assert env.run() == 1
    assert env.gh.writes() == []


def test_garbage_payload_fails_safe(env):
    env.gh = lambda argv: "not json"
    assert env.run() == 1


def test_write_failure_is_retried_next_run(env):
    rid = stuck_scenario(env)
    env.gh.fail_writes = {"rerun"}
    env.run()
    assert env.state()["pending"] == [{"repo": "o/a", "run": rid, "stage": "rerun"}]
    env.gh.fail_writes = set()
    env.t[0] = NOW + timedelta(minutes=5)
    env.probe_val[0] = False
    env.run()
    assert env.state()["pending"] == []
    assert env.gh.writes().count(["run", "cancel", str(rid), "-R", "o/a"]) == 1


def test_partial_variable_failure_retried(env):
    stuck_scenario(env)
    env.gh.fail_writes = {"-R o/b"}
    env.run()
    assert env.state()["hosted_set"] == ["o/a"]
    env.gh.fail_writes = set()
    env.probe_val[0] = False
    env.t[0] = NOW + timedelta(minutes=5)
    env.run()
    assert env.state()["hosted_set"] == ["o/a", "o/b"]


def test_pagination(env):
    for _ in range(105):
        env.gh.add_run("o/a", "queued", [sh_job(created=2)])
    env.gh.add_run("o/b", "completed", [sh_job("completed", runner="vm", started=3, completed=2)], minutes_ago=2)
    d = cifo.Reader(env.gh, env.cfg).runs("o/a", "status=queued", 3)
    assert len(d) == 105
    pages = [c[1] for c in env.gh.calls if "status=queued" in c[1]]
    assert len(pages) == 2 and "page=2" in pages[1]
    # page cap respected
    env.gh.calls[:] = []
    assert len(cifo.Reader(env.gh, env.cfg).runs("o/a", "status=queued", 1)) == 100


def test_worst_case_call_bound(env):
    for repo in REPOS:
        for _ in range(250):
            env.gh.add_run(repo, "queued", [sh_job(created=30)])
    env.cfg["max_job_calls"] = 40
    env.run()
    assert len([c for c in env.gh.calls if c[0] == "api"]) <= 40 + len(REPOS) * 5


def test_output_has_no_tokens(env):
    stuck_scenario(env)
    env.run()
    blob = "\n".join(env.out) + json.dumps(env.state())
    assert "ghp_" not in blob and "token" not in blob.lower()


def test_load_config_defaults_and_env(tmp_path, monkeypatch):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"repos": ["x/y"]}))
    monkeypatch.setenv("CI_FAILOVER_CONFIG", str(p))
    c = cifo.load_config()
    assert (c["queued_min"], c["idle_min"], c["recover_min"], c["dry_run"]) == (20, 15, 10, True)
    assert c["runner_health_url"] is None


# ---- round 2: canary recovery, variable state, public logs, env config ----

def canary_env(env):
    env.cfg.update({"recovery": "canary", "control_repo": "o/ctl", "runner_health_url": None})
    stuck_scenario(env)
    env.run()                                   # fail over at NOW
    assert env.state()["failed_over"] is True


def step(env, minutes):
    env.t[0] = NOW + timedelta(minutes=minutes)
    env.run()


def in_flight(env):
    return [c for c in env.gh.canary if c["status"] != "completed"]


def test_canary_started_recovers(env):
    canary_env(env)
    step(env, 5)
    assert ["workflow", "run", "canary.yml", "-R", "o/ctl"] in env.gh.writes()
    assert sets(env, "false") == []
    c = env.gh.canary[0]
    c["status"] = "in_progress"
    c["jobs"] = [sh_job("in_progress", runner="vm-3", started=0)]
    step(env, 10)
    assert len(sets(env, "false")) == 2
    assert not env.state().get("failed_over")
    assert len(env.notes) == 2


def test_canary_hosted_runner_is_not_healthy(env):
    canary_env(env)
    step(env, 5)
    c = env.gh.canary[0]
    c["status"] = "in_progress"
    c["jobs"] = [sh_job("in_progress", runner="GitHub Actions 9", started=0)]
    step(env, 10)
    assert sets(env, "false") == []


def test_canary_stuck_cancelled_redispatched_one_in_flight(env):
    canary_env(env)
    for m in (5, 10, 15, 20, 25, 30, 35, 40, 45, 50):
        step(env, m)
        assert len(in_flight(env)) <= 1
    assert env.gh.dispatches >= 2
    assert any(c[:2] == ["run", "cancel"] and c[2].startswith("9") for c in env.gh.writes())
    assert sets(env, "false") == []
    # never dispatched while one was still in flight
    assert env.gh.dispatches == len([c for c in env.gh.canary])


def test_canary_not_cancelled_before_timeout(env):
    canary_env(env)
    step(env, 5)
    step(env, 15)
    step(env, 20)                               # 15m old, not older than the timeout
    assert not any(c[:2] == ["run", "cancel"] and c[2].startswith("9") for c in env.gh.writes())


def test_canary_dispatch_respects_interval(env):
    canary_env(env)
    step(env, 5)
    env.gh.canary[0]["status"] = "completed"    # finished without a runner start
    step(env, 8)                                # notices it finished
    step(env, 9)                                # only 4m since dispatch
    assert env.gh.dispatches == 1
    step(env, 16)
    assert env.gh.dispatches == 2


def test_canary_dispatch_failure_no_flip(env):
    canary_env(env)
    env.gh.fail_writes = {"dispatch"}
    for m in (5, 10, 15):
        step(env, m)
    assert sets(env, "false") == []
    assert not env.state().get("canary")
    assert env.state()["failed_over"] is True


def test_canary_unreadable_no_flip(env):
    canary_env(env)
    step(env, 5)
    env.gh.fail_reads = True
    step(env, 10)
    assert sets(env, "false") == []


def test_canary_dry_run_dispatches_nothing(env):
    canary_env(env)
    env.cfg["dry_run"] = True
    step(env, 5)
    assert env.gh.dispatches == 0
    assert any("would dispatch canary" in l for l in env.out)


def var_env(env):
    env.cfg.update({"state_backend": "variable", "control_repo": "o/ctl"})
    env.gh.varstore["CI_FAILOVER_STATE"] = "{}"


def test_variable_state_roundtrip(env):
    var_env(env)
    stuck_scenario(env)
    env.run()
    saved = json.loads(env.gh.varstore["CI_FAILOVER_STATE"])
    assert saved["failed_over"] is True
    n = len(sets(env, "true"))
    env.probe_val[0] = False
    step(env, 5)
    assert len(sets(env, "true")) == n


def test_variable_state_unreadable_fails_safe(env):
    var_env(env)
    env.gh.fail_state_read = True       # not a 404: gh itself failed
    stuck_scenario(env)
    assert env.run() == 1
    assert mutations(env) == []
    assert sets(env, "true") == []


def test_variable_state_garbage_fails_safe(env):
    var_env(env)
    env.gh.varstore["CI_FAILOVER_STATE"] = "{nope"
    stuck_scenario(env)
    assert env.run() == 1
    assert sets(env, "true") == []


def test_variable_state_dry_run_writes_nothing(env):
    var_env(env)
    env.cfg["dry_run"] = True
    stuck_scenario(env)
    env.run()
    assert env.gh.varstore["CI_FAILOVER_STATE"] == "{}"
    assert not [c for c in env.gh.calls if c[:3] == ["variable", "set", "CI_FAILOVER_STATE"]]


def test_actions_mode_hides_repo_names(env):
    var_env(env)
    env.anon = True
    env.cfg["repos"] = ["priv/secret-one", "priv/secret-two"]
    env.gh.runs = {"priv/secret-one": [], "priv/secret-two": []}
    env.gh.add_run("priv/secret-one", "queued", [sh_job(created=30)])
    env.cfg["control_repo"] = "priv/secret-ctl"
    env.run()
    env.cfg["dry_run"] = True
    env.cfg["dry_run"] = True
    env.gh.varstore["CI_FAILOVER_STATE"] = "{}"
    env.gh.add_run("priv/secret-two", "queued", [sh_job(created=30)])
    env.run()
    blob = "\n".join(env.out) + "\n".join(env.notes)
    assert "priv" not in blob and "secret" not in blob
    assert "repo00" in blob and "repo01" in blob
    assert "http" not in blob


def test_actions_mode_hides_names_in_canary(env):
    var_env(env)
    canary_env(env)
    env.anon = True
    env.cfg["dry_run"] = True
    env.out[:] = []
    step(env, 5)
    step(env, 30)
    assert not any("o/" in l for l in env.out)
    assert any("repo02" in l for l in env.out)


def test_env_config_json_and_dry_run(tmp_path, monkeypatch):
    monkeypatch.setenv("CI_FAILOVER_CONFIG_JSON", json.dumps({"repos": ["x/y"], "dry_run": False}))
    monkeypatch.delenv("CI_FAILOVER_DRY_RUN", raising=False)
    assert cifo.load_config()["dry_run"] is True
    monkeypatch.setenv("CI_FAILOVER_DRY_RUN", "no")
    assert cifo.load_config()["dry_run"] is True
    monkeypatch.setenv("CI_FAILOVER_DRY_RUN", "")
    assert cifo.load_config()["dry_run"] is True
    monkeypatch.setenv("CI_FAILOVER_DRY_RUN", "false")
    c = cifo.load_config()
    assert c["dry_run"] is False and c["repos"] == ["x/y"] and c["state_backend"] == "file"


def test_workflow_files_shape():
    d = os.path.join(HERE, "ci-failover-workflows")
    w = open(os.path.join(d, "watch.yml")).read()
    c = open(os.path.join(d, "canary.yml")).read()
    assert "runs-on: ubuntu-latest" in w and "CI_HOSTED" not in w and "self-hosted" not in w
    assert "cancel-in-progress: false" in w and "*/5 * * * *" in w
    assert "runs-on: [self-hosted, unraid]" in c and "CI_HOSTED" not in c
    assert "checkout" not in c and "permissions: {}" in c


def test_r5_watch_yml_secrets_only_on_the_run_step():
    w = open(os.path.join(HERE, "ci-failover-workflows", "watch.yml")).read()
    head, _, tail = w.partition("- name: Run watchdog")
    assert tail, "no Run watchdog step"
    for k in ("GH_TOKEN", "CI_FAILOVER_CONFIG_JSON", "CI_FAILOVER_DRY_RUN", "secrets."):
        assert k not in head, k
        assert k in tail, k
    assert "env:" not in head.split("steps:")[0]          # no job-level env
    assert "actions/checkout@11d5960a326750d5838078e36cf38b85af677262 # v4" in head
    assert "persist-credentials: false" in head and "sparse-checkout: bin" in head
    assert '[ -z "$GH_TOKEN" ] || [ -z "$CI_FAILOVER_CONFIG_JSON" ]' in tail


def test_canary_partial_flip_back_retries_without_alert(env):
    canary_env(env)
    step(env, 5)
    c = env.gh.canary[0]
    c["status"] = "in_progress"
    c["jobs"] = [sh_job("in_progress", runner="vm-3", started=0)]
    env.gh.fail_writes = {"false -R o/b"}
    step(env, 10)
    st = env.state()
    assert not st.get("failed_over") and st["stuck_hosted"] == ["o/b"]   # only the unreached repo is retried
    assert len(env.notes) == 1


# ---- fix round 1: reviewer scenarios and new behaviour ----
WIN = ["self-hosted", "Windows", "X64", "other-win"]     # made-up labels of a second runner


def real_queued(created=30, labels=SH):
    # what the live API returns for a queued job: started_at == created_at, runner_name ""
    j = sh_job("queued", created=created, labels=labels)
    j["started_at"] = j["created_at"]
    j["runner_name"] = ""
    return j


def api_calls(env):
    return [c for c in env.gh.calls if c[0] == "api"]


def test_other_selfhosted_runner_queue_is_not_dead(env):
    env.gh.add_run("o/a", "queued", [real_queued(30, labels=WIN)])
    env.run()
    assert sets(env, "true") == []


def test_other_selfhosted_runner_activity_is_not_liveness(env):
    stuck_scenario(env)
    env.gh.add_run("o/b", "completed", [sh_job("completed", created=5, runner="win-1", started=4,
                                               completed=2, labels=WIN)], minutes_ago=2)
    env.run()
    assert len(sets(env, "true")) == 2


def test_runner_labels_configurable_and_case_insensitive(env):
    env.cfg["runner_labels"] = ["self-hosted", "Other-Win"]
    env.gh.add_run("o/a", "queued", [real_queued(30, labels=WIN)])
    env.run()
    assert len(sets(env, "true")) == 2
    env.cfg["runner_labels"] = ["self-hosted", "nope"]
    assert not cifo.wants_runner(real_queued(30), env.cfg)


def test_large_dead_backlog_still_fails_over(env):
    for i in range(80):
        for repo in REPOS:
            env.gh.add_run(repo, "queued", [real_queued(30 + i)])
    rc = env.run()
    assert rc == 0 and len(sets(env, "true")) == 2


def test_oldest_queued_runs_are_read_first(env):
    # newest-first API: only the OLDEST page holds the stale job; 1 page allowed
    env.cfg["max_queued_pages"] = 1
    env.gh.add_run("o/a", "queued", [real_queued(40)])
    for _ in range(120):
        env.gh.add_run("o/a", "queued", [real_queued(1)])
    # the old run is the oldest: it sits on the LAST page (page 2), page 1 holds young runs
    env.run()
    assert len(sets(env, "true")) == 2
    assert any("page=2" in c[1] for c in api_calls(env))


def test_young_queued_runs_cost_no_job_reads(env):
    for _ in range(50):
        env.gh.add_run("o/a", "queued", [real_queued(2)])
    env.run()
    assert [c for c in api_calls(env) if "/jobs" in c[1]] == []
    assert env.gh.writes() == []


def test_state_save_failure_blocks_the_flip_then_recovers(env):
    var_env(env)
    rid = stuck_scenario(env)
    env.gh.fail_writes = {"statewrite"}
    assert env.run() == 1
    assert sets(env, "true") == [] and env.notes == []      # no flip when the save failed
    env.gh.fail_writes = set()
    step(env, 5)
    assert len(sets(env, "true")) == 2
    st = json.loads(env.gh.varstore["CI_FAILOVER_STATE"])
    assert st["failed_over"] and st["targets"] == REPOS
    assert ["run", "rerun", str(rid), "-R", "o/a"] in env.gh.writes()


def test_failover_is_saved_before_the_first_flip(env):
    var_env(env)
    stuck_scenario(env)
    env.run()
    first_flip = next(i for i, c in enumerate(env.gh.calls) if c[:3] == ["variable", "set", "CI_HOSTED"])
    saves = [i for i, c in enumerate(env.gh.calls) if c[:3] == ["variable", "set", "CI_FAILOVER_STATE"]]
    assert saves and saves[0] < first_flip
    early = json.loads(env.gh.calls[saves[0]][4])
    assert early["failed_over"] is True and early["targets"] == REPOS


def test_final_save_failure_still_remembers_failover(env):
    var_env(env)
    stuck_scenario(env)
    saves = []
    real_call = env.gh.__class__.__call__

    def flaky(argv):
        if argv[:3] == ["variable", "set", "CI_FAILOVER_STATE"]:
            saves.append(1)
            if len(saves) > 1:      # the first save lands; the later one fails
                raise cifo.Unreadable("x")
        return real_call(env.gh, argv)
    env.gh_call = flaky
    rc = cifo.run_once(env.cfg, gh=flaky, probe=lambda u: False, notify=lambda a, m: None, now=NOW,
                       out=env.out.append, anon=False)
    assert rc == 1
    assert json.loads(env.gh.varstore["CI_FAILOVER_STATE"])["failed_over"] is True


def test_actions_mode_refuses_file_backend(env):
    env.anon = True
    stuck_scenario(env)
    assert env.run() == 2
    assert env.gh.calls == []
    assert any(l.startswith("::error::") for l in env.out)


def test_missing_state_variable_is_created_and_used(env):
    var_env(env)
    del env.gh.varstore["CI_FAILOVER_STATE"]
    stuck_scenario(env)
    env.run()
    assert len(sets(env, "true")) == 2
    creates = [i for i, c in enumerate(env.gh.calls) if c[:5] == ["variable", "set", "CI_FAILOVER_STATE", "--body", "{}"]]
    first_flip = next(i for i, c in enumerate(env.gh.calls) if c[:3] == ["variable", "set", "CI_HOSTED"])
    assert creates and creates[0] < first_flip


def test_missing_state_variable_dry_run_creates_nothing(env):
    var_env(env)
    env.cfg["dry_run"] = True
    del env.gh.varstore["CI_FAILOVER_STATE"]
    stuck_scenario(env)
    env.run()
    assert mutations(env) == []


def test_unparsable_state_prints_error_without_content(env):
    var_env(env)
    env.gh.varstore["CI_FAILOVER_STATE"] = "{secret-ish"
    stuck_scenario(env)
    assert env.run() == 1
    assert sets(env, "true") == []
    assert any(l.startswith("::error::") for l in env.out)
    assert not any("secret" in l for l in env.out)
    env.gh.varstore["CI_FAILOVER_STATE"] = "[1]"
    assert env.run() == 1


def test_real_gh_detects_404_without_printing_stderr(monkeypatch):
    class P:
        def __init__(self, code, err):
            self.returncode, self.stderr, self.stdout = code, err, ""

    def fake_run(argv, **kw):
        return P(1, "gh: HTTP 404: Not Found (https://example.invalid/secret-path)")
    monkeypatch.setattr(cifo.subprocess, "run", fake_run)
    with pytest.raises(cifo.NotFound) as e:
        cifo.real_gh(["variable", "get", "X"])
    assert "secret" not in str(e.value) and "example" not in str(e.value)
    monkeypatch.setattr(cifo.subprocess, "run", lambda argv, **kw: P(1, "HTTP 500 secret"))
    with pytest.raises(cifo.Unreadable) as e:
        cifo.real_gh(["variable", "get", "X"])
    assert not isinstance(e.value, cifo.NotFound) and "secret" not in str(e.value)


def test_canary_completed_fast_with_runner_recovers(env):
    canary_env(env)
    step(env, 5)
    c = env.gh.canary[0]
    c["status"] = "completed"
    c["jobs"] = [sh_job("completed", runner="unraid-ci-1", started=1, completed=1)]
    step(env, 10)
    assert len(sets(env, "false")) == 2


def test_real_queued_canary_is_not_recovery(env):
    canary_env(env)
    step(env, 5)
    env.gh.canary[0]["jobs"] = [real_queued(0)]
    step(env, 10)
    assert sets(env, "false") == []


def test_real_queued_jobs_are_not_liveness(env):
    stuck_scenario(env)
    env.gh.add_run("o/b", "queued", [real_queued(3)])
    env.gh.add_run("o/b", "in_progress", [real_queued(3)], minutes_ago=3)
    env.run()
    assert len(sets(env, "true")) == 2


def test_cancelled_while_queued_job_is_not_liveness(env):
    stuck_scenario(env)
    j = sh_job("completed", created=10, started=9, completed=2)
    j["runner_name"] = ""           # cancelled before any runner took it
    env.gh.add_run("o/b", "completed", [j], minutes_ago=2)
    env.run()
    assert len(sets(env, "true")) == 2


def test_failed_cancel_of_stale_canary_keeps_one_in_flight(env):
    canary_env(env)
    step(env, 5)
    real_call = env.gh.__class__.__call__

    def gh(argv):
        if argv[:2] == ["run", "cancel"] and argv[2] == "9001":
            env.gh.calls.append(list(argv))
            raise cifo.Unreadable("x")
        return real_call(env.gh, argv)
    for m in (25, 30, 35):
        env.t[0] = NOW + timedelta(minutes=m)
        cifo.run_once(env.cfg, gh=gh, probe=lambda u: False, notify=lambda a, m: None, now=env.t[0],
                      out=env.out.append, anon=False)
    assert len(in_flight(env)) <= 1 and env.gh.dispatches == 1
    assert env.state()["canary"]["run"] == 9001


def test_failed_cancel_canary_dropped_once_seen_completed(env):
    canary_env(env)
    step(env, 5)
    step(env, 8)                                     # run id learned
    real_call = env.gh.__class__.__call__

    def gh(argv):
        if argv[:2] == ["run", "cancel"]:
            raise cifo.Unreadable("x")
        return real_call(env.gh, argv)
    env.t[0] = NOW + timedelta(minutes=25)
    cifo.run_once(env.cfg, gh=gh, probe=lambda u: False, notify=lambda a, m: None, now=env.t[0],
                  out=env.out.append, anon=False)
    assert env.state()["canary"]
    env.gh.canary[0]["status"] = "completed"
    step(env, 30)
    assert not env.state().get("canary")


def test_rescan_cancels_and_reruns_runs_queued_before_the_flip(env):
    stuck_scenario(env)
    env.run()
    late = env.gh.add_run("o/b", "queued", [real_queued(3)])    # queued just before the flip, unseen
    env.probe_val[0] = False
    step(env, 5)
    w = env.gh.writes()
    assert ["run", "cancel", str(late), "-R", "o/b"] in w and ["run", "rerun", str(late), "-R", "o/b"] in w
    assert w.index(["run", "cancel", str(late), "-R", "o/b"]) < w.index(["run", "rerun", str(late), "-R", "o/b"])
    n = len(env.gh.writes())
    step(env, 10)
    assert len(env.gh.writes()) == n                            # now hosted: no repeat


def test_rescan_retries_failed_flip_first_and_skips_that_repo(env):
    stuck_scenario(env)
    env.gh.fail_writes = {"-R o/b"}
    env.run()
    late = env.gh.add_run("o/b", "queued", [real_queued(3)])
    env.probe_val[0] = False
    step(env, 5)                                                # o/b flip still failing
    assert ["run", "cancel", str(late), "-R", "o/b"] not in env.gh.writes()
    env.gh.fail_writes = set()
    step(env, 10)                                               # flip lands, then the re-run
    w = env.gh.writes()
    flip = w.index(["variable", "set", "CI_HOSTED", "--body", "true", "-R", "o/b"])
    assert flip < w.index(["run", "cancel", str(late), "-R", "o/b"])


def test_rescan_ignores_runs_created_after_the_flip_and_forks(env):
    stuck_scenario(env)
    env.run()
    env.probe_val[0] = False
    env.gh.add_run("o/b", "queued", [sh_job(created=-3)])       # created after the flip (does not honour the var)
    env.gh.add_run("o/b", "queued", [real_queued(3)], event="pull_request", head="stranger/b")
    step(env, 5)
    assert [c for c in env.gh.writes() if c[:2] == ["run", "cancel"]] == [["run", "cancel", "1", "-R", "o/a"]]


def test_rescan_is_bounded_per_run(env):
    stuck_scenario(env)
    env.run()
    env.probe_val[0] = False
    env.cfg["max_rescan"] = 4
    for _ in range(10):
        env.gh.add_run("o/b", "queued", [real_queued(3)])
    step(env, 5)
    assert len([c for c in env.gh.writes() if c[:2] == ["run", "cancel"]]) == 1 + 4
    step(env, 10)
    assert len([c for c in env.gh.writes() if c[:2] == ["run", "cancel"]]) == 1 + 8


def test_rescan_dry_run_prints_only(env):
    stuck_scenario(env)
    env.run()
    env.cfg["dry_run"] = True
    env.probe_val[0] = False
    env.gh.add_run("o/b", "queued", [real_queued(3)])
    n = len(env.gh.writes())
    step(env, 5)
    assert len(env.gh.writes()) == n
    assert any("would cancel" in l for l in env.out)


def test_rescan_output_has_no_repo_names_in_actions_mode(env):
    var_env(env)
    stuck_scenario(env)
    env.run()
    env.anon = True
    env.gh.add_run("o/b", "queued", [real_queued(3)])
    env.probe_val[0] = False
    env.out[:] = []
    step(env, 5)
    assert env.out and not any("o/" in l for l in env.out)


def test_cost_when_nothing_queued(env):
    repos = ["o/r%02d" % i for i in range(11)]
    env.cfg["repos"] = repos
    env.gh.runs = {r: [] for r in repos}
    for r in repos:
        env.gh.add_run(r, "completed", [hosted_job(3)], minutes_ago=3)
        env.gh.add_run(r, "in_progress", [hosted_job(3)], minutes_ago=3)
    env.run()
    api = api_calls(env)
    print("calls with nothing queued:", len(api))
    assert len(api) == len(repos) and all("status=" not in c[1] for c in api)


def test_cost_dead_backlog(env):
    repos = ["o/r%02d" % i for i in range(11)]
    env.cfg["repos"] = repos
    env.gh.runs = {r: [] for r in repos}
    for r in repos:
        for i in range(30):
            env.gh.add_run(r, "queued", [real_queued(30 + i)])
        env.gh.add_run(r, "completed", [hosted_job(3)], minutes_ago=3)
    env.run()
    api = api_calls(env)
    print("calls with a dead-runner backlog (11 repos, 330 queued runs):", len(api),
          "plus", len(env.gh.writes()), "writes")
    assert len(sets(env, "true")) == 11
    assert len(api) <= 11 * 3 + 20


def test_label_match_is_case_insensitive(env):
    env.gh.add_run("o/a", "queued", [real_queued(30, labels=["Self-Hosted", "UNRAID"])])
    env.run()
    assert len(sets(env, "true")) == 2


def test_budget_goes_to_the_oldest_runs(env):
    env.cfg["max_job_calls"] = 1
    env.gh.add_run("o/a", "queued", [real_queued(60)])
    env.gh.add_run("o/a", "queued", [sh_job(created=40, labels=["ubuntu-latest"])])
    env.gh.add_run("o/a", "queued", [sh_job(created=35, labels=["ubuntu-latest"])])
    assert env.run() == 0
    assert len(sets(env, "true")) == 2


def test_activity_check_has_its_own_budget(env):
    env.cfg["max_job_calls"] = 3
    for m in (70, 60):
        env.gh.add_run("o/a", "queued", [sh_job(created=m, labels=["ubuntu-latest"])])
    env.gh.add_run("o/a", "queued", [real_queued(50)])
    env.gh.add_run("o/b", "in_progress", [hosted_job(3)], minutes_ago=3)
    assert env.run() == 0
    assert len(sets(env, "true")) == 2


def test_queued_status_is_never_liveness_even_with_a_runner_name(env):
    stuck_scenario(env)
    j = real_queued(3)
    j["runner_name"] = "vm-5"
    env.gh.add_run("o/b", "in_progress", [j], minutes_ago=3)
    env.run()
    assert len(sets(env, "true")) == 2


# ---- recheck-2 scenario tests (appended to a copy of the suite) ----


def test_rc2_real_gh_missing_variable_text_is_empty_state(env, monkeypatch):
    # gh 2.106.1 live: `gh variable get` says "was not found" (no "HTTP 404"); `gh api` says "(HTTP 404)"
    seen = []

    class P(object):
        def __init__(self, err):
            self.returncode, self.stdout, self.stderr = 1, "", err

    def fake_run(argv, **kw):
        seen.append(list(argv))
        if argv[1] == "api":
            return P("gh: Not Found (HTTP 404)")
        return P("variable CI_FAILOVER_STATE was not found\n")
    monkeypatch.setattr(cifo.subprocess, "run", fake_run)
    cfg = dict(env.cfg, state_backend="variable", control_repo="o/ctl", dry_run=True)
    assert cifo.load_state(cfg, cifo.real_gh) == {}
    assert seen and seen[0][1] == "api" and seen[0][2].endswith("/actions/variables/CI_FAILOVER_STATE")


def test_rc2_fake_gh_matches_live_variable_get(env):
    # the fake reproduces the live text: a code path relying on "HTTP 404" from `variable get` fails
    with pytest.raises(cifo.Unreadable) as e:
        env.gh(["variable", "get", "NOPE", "-R", "o/ctl"])
    assert not isinstance(e.value, cifo.NotFound)
    with pytest.raises(cifo.NotFound):
        env.gh(["api", "repos/o/ctl/actions/variables/NOPE"])


def test_rc2_variable_value_is_parsed_from_api(env):
    var_env(env)
    env.gh.varstore["CI_FAILOVER_STATE"] = '{"failed_over":true}'
    assert env.state() == {"failed_over": True}


def test_rc2_stuck_job_inside_in_progress_run_fails_over(env):
    # pipeline: lint done on the runner 50m ago, the dependent job queued 50m; nothing else queued
    env.gh.add_run("o/a", "in_progress",
                   [sh_job("completed", created=60, runner="vm-1", started=58, completed=50), real_queued(50)],
                   minutes_ago=50)
    env.run()
    assert len(sets(env, "true")) == 2, env.out


def test_rc2_rescan_does_not_loop_on_a_run_that_requeues_self_hosted(env):
    stuck_scenario(env)
    env.run()
    env.probe_val[0] = False
    late = env.gh.add_run("o/b", "queued", [real_queued(3)])
    step(env, 5)
    for r in env.gh.runs["o/b"]:            # workflow hard-codes the runner: the re-run queues there again
        if r["id"] == late:
            r["status"] = "queued"
    env.gh.jobs[late] = [real_queued(3)]
    step(env, 10)
    n = len([c for c in env.gh.writes() if c[:3] == ["run", "cancel", str(late)]])
    assert n == 1, "cancelled+re-run %d times" % n


def test_rc2_run_created_before_a_late_flip_is_rescanned(env):
    stuck_scenario(env)
    env.gh.fail_writes = {"-R o/b"}
    env.run()                                   # o/b flip fails at T+0
    env.probe_val[0] = False
    late = env.gh.add_run("o/b", "queued", [real_queued(-2)])   # T+2: o/b still self-hosted
    env.gh.fail_writes = set()
    step(env, 5)                                # o/b flip lands now
    step(env, 10)
    assert ["run", "cancel", str(late), "-R", "o/b"] in env.gh.writes()


def test_rc2_incomplete_flip_back_exits_nonzero(env):
    stuck_scenario(env)
    env.run()
    env.gh.runs["o/a"] = []
    env.gh.fail_writes = {"-R o/b"}
    step(env, 5)
    rc = cifo.run_once(env.cfg, gh=env.gh, probe=lambda u: True, notify=lambda a, m: env.notes.append(m),
                       now=NOW + timedelta(minutes=20), out=env.out.append, anon=False)
    assert env.state().get("stuck_hosted") == ["o/b"]        # split: o/a false, o/b true
    assert rc != 0, "split repos with a green exit"


def test_rc2_idle_costs_one_call_per_repo_even_with_leftover_hosted_runs(env):
    repos = ["o/r%02d" % i for i in range(11)]
    env.cfg["repos"] = repos
    env.gh.runs = {r: [] for r in repos}
    for r in repos:
        env.gh.add_run(r, "completed", [hosted_job(3)], minutes_ago=3)
    env.run()
    assert len(api_calls(env)) == len(repos)


def test_rc2_long_running_job_in_old_run_is_not_dead(env):
    # 40-minute single job holding the runner: the run is old, nothing is queued
    env.gh.add_run("o/a", "in_progress", [sh_job("in_progress", created=45, runner="vm-1", started=44)],
                   minutes_ago=44)
    env.run()
    assert env.gh.writes() == []


def test_rc2_busy_backlog_with_in_progress_pipeline_is_not_dead(env):
    # needs-chain run waiting on a busy runner, another job finished 2 minutes ago
    env.gh.add_run("o/a", "in_progress",
                   [sh_job("completed", created=60, runner="vm-1", started=58, completed=50), real_queued(40)],
                   minutes_ago=40)
    env.gh.add_run("o/b", "completed", [sh_job("completed", created=10, runner="vm-2", started=8, completed=2)],
                   minutes_ago=2)
    env.run()
    assert env.gh.writes() == []


def test_rc2_mostly_queued_first_page_pages_the_oldest_queued(env):
    # 130 queued runs, the oldest one (stuck) is beyond the newest 100
    old = env.gh.add_run("o/a", "queued", [real_queued(90)])
    for _ in range(129):
        env.gh.add_run("o/a", "queued", [sh_job(created=3, labels=["ubuntu-latest"])])
    env.run()
    assert ["run", "cancel", str(old), "-R", "o/a"] in env.gh.writes()


def test_rc2_rerun_pairs_are_capped_and_cleared_on_flip_back(env):
    stuck_scenario(env)
    env.run()
    env.probe_val[0] = False
    env.gh.add_run("o/b", "queued", [real_queued(3)])
    step(env, 5)
    assert env.state()["reran"] == [["o/a", 1], ["o/b", 2]]   # the run stuck at failover counts too
    env.state()
    st = env.state()
    st["reran"] = [["o/x", i] for i in range(cifo.RERAN_CAP + 30)]
    cifo.save_state(env.cfg, st, env.gh)
    env.gh.add_run("o/b", "queued", [real_queued(3)])
    step(env, 10)
    r = env.state()["reran"]
    assert len(r) == cifo.RERAN_CAP and r[-1] == ["o/b", 3] and ["o/x", 0] not in r
    env.probe_val[0] = True
    step(env, 20)
    step(env, 40)
    assert not env.state().get("failed_over") and "reran" not in env.state()


def test_rc2_partial_flip_exits_nonzero_then_retries(env):
    stuck_scenario(env)
    env.gh.fail_writes = {"-R o/b"}
    assert env.run() == 1
    assert env.state()["hosted_set"] == ["o/a"]
    env.probe_val[0] = False
    env.t[0] = NOW + timedelta(minutes=5)
    assert env.run() == 1                       # still failing: still loud
    env.gh.fail_writes = set()
    env.t[0] = NOW + timedelta(minutes=10)
    assert env.run() == 0
    assert env.state()["hosted_set"] == ["o/a", "o/b"]
    assert env.state()["hosted_at"]["o/b"] == (NOW + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---- recheck-3 scenario tests ----


def _hardcode(env, rid, repo):
    for r in env.gh.runs[repo]:
        if r["id"] == rid:
            r["status"] = "queued"
    env.gh.jobs[rid] = [real_queued(3)]


def test_rc3_initial_stuck_run_rerun_once_per_failover(env):
    # the run found stuck at failover belongs to a workflow that hard-codes the runner
    rid = stuck_scenario(env)
    env.run()
    _hardcode(env, rid, "o/a")
    env.probe_val[0] = False
    step(env, 5)
    _hardcode(env, rid, "o/a")
    step(env, 10)
    n = len([c for c in env.gh.writes() if c[:3] == ["run", "cancel", str(rid)]])
    assert n == 1, "re-run %d times in one failover" % n


def test_rc3_permanent_write_failure_on_one_repo_does_not_block_recovery(env):
    stuck_scenario(env)
    env.gh.fail_writes = {"-R o/b"}            # token lost Variables write on o/b for good
    assert env.run() == 1
    env.probe_val[0] = True
    for m in (5, 10, 20, 30):
        step(env, m)
    # o/a flipped back to false; never flapped back to true
    a = [c[4] for c in sets(env, "true") + sets(env, "false") if c[-1] == "o/a"]
    assert a.count("true") == 1, a
    st = env.state()
    assert not st.get("failed_over"), "state stuck failed_over: %s" % sorted(st)


def test_rc3_permanent_failure_then_second_death_fails_over_again(env):
    stuck_scenario(env)
    env.gh.fail_writes = {"-R o/b"}
    env.run()
    for m in (5, 10, 20, 30):
        step(env, m)
    # runner dies again later: o/a must be flipped to true again
    env.gh.runs["o/a"] = []
    env.gh.add_run("o/a", "queued", [sh_job(created=30)])
    env.t[0] = NOW + timedelta(minutes=300)
    base = len([c for c in sets(env, "true") if c[-1] == "o/a"])
    env.gh.runs["o/a"][-1]["created_at"] = (NOW + timedelta(minutes=260)).strftime("%Y-%m-%dT%H:%M:%SZ")
    env.gh.jobs[env.gh.runs["o/a"][-1]["id"]][0]["created_at"] = env.gh.runs["o/a"][-1]["created_at"]
    env.probe_val[0] = False
    env.run()
    after = len([c for c in sets(env, "true") if c[-1] == "o/a"])
    assert after == base + 1, "second outage never failed over"


def test_rc3_old_state_without_new_keys_loads(env):
    var_env(env)
    old = {"failed_over": True, "since": ts(10), "targets": ["o/a", "o/b"], "hosted_set": ["o/a", "o/b"],
           "pending": [], "healthy_since": None, "noprobe_alerted": False}
    env.gh.varstore["CI_FAILOVER_STATE"] = json.dumps(old)
    rid = env.gh.add_run("o/a", "queued", [real_queued(20)])
    env.probe_val[0] = False
    assert env.run() == 0
    st = env.state()
    assert st["reran"] == [["o/a", rid]] and st["hosted_at"] == {}


def test_rc3_needs_chain_young_dependent_job_in_old_run_not_dead(env):
    # run 50m old, lint finished 5m ago on the runner, test job queued 5m: runner alive
    env.gh.add_run("o/a", "in_progress",
                   [sh_job("completed", created=50, runner="vm-1", started=48, completed=5), real_queued(5)],
                   minutes_ago=50)
    env.run()
    assert env.gh.writes() == []


def test_rc3_needs_chain_stuck_but_runner_busy_elsewhere_not_dead(env):
    env.gh.add_run("o/a", "in_progress",
                   [sh_job("completed", created=60, runner="vm-1", started=58, completed=50), real_queued(50)],
                   minutes_ago=60)
    env.gh.add_run("o/b", "in_progress", [sh_job("in_progress", created=45, runner="vm-2", started=44)],
                   minutes_ago=45)
    env.run()
    assert env.gh.writes() == []


def test_rc3_job_without_created_at_is_never_stale(env):
    j = real_queued(50)
    j["created_at"] = None
    env.gh.add_run("o/a", "in_progress", [j], minutes_ago=50)
    env.run()
    assert env.gh.writes() == []


def test_rc3_phase_a_budget_cut_is_not_dead(env):
    env.cfg["max_job_calls"] = 3
    for i in range(5):     # old in_progress hosted runs eat the budget before the stale job
        env.gh.add_run("o/a", "in_progress", [dict(hosted_job(90), status="in_progress", completed_at=None)],
                       minutes_ago=90 + i)
    env.gh.add_run("o/b", "queued", [real_queued(40)])
    rc = env.run()
    assert env.gh.writes() == [] and rc == 1


def test_rc3_many_recent_completed_runs_hide_old_stuck(env):
    # 100+ newer runs, mostly completed hosted ones: is the oldest stuck run still seen?
    old = env.gh.add_run("o/a", "queued", [real_queued(90)])
    for _ in range(110):
        env.gh.add_run("o/a", "completed", [hosted_job(5)], minutes_ago=5)
    env.run()
    assert len(sets(env, "true")) == 2, "missed failover"


def test_rc3_partial_flip_back_in_canary_mode_exits_nonzero(env):
    canary_env(env)
    step(env, 5)
    c = env.gh.canary[0]
    c["status"] = "in_progress"
    c["jobs"] = [sh_job("in_progress", runner="vm-3", started=0)]
    env.gh.fail_writes = {"false -R o/b"}
    env.t[0] = NOW + timedelta(minutes=10)
    assert env.run() == 1


def test_rc3_actions_mode_logs_hide_names_in_partial_paths(env):
    env.anon = True
    var_env(env)
    stuck_scenario(env)
    env.gh.fail_writes = {"-R o/b"}
    env.run()
    env.gh.add_run("o/a", "queued", [real_queued(3)])
    step(env, 5)
    env.gh.fail_reads = True
    step(env, 10)
    env.gh.fail_reads = False
    step(env, 20)
    blob = "\n".join(env.out) + "\n".join(env.notes)
    assert "o/a" not in blob and "o/b" not in blob and "o/ctl" not in blob, blob


def test_rc3_rescan_duplicate_page_rows_rerun_once(env):
    # pages shift between reads (a run finished): the same run shows twice in one rescan
    stuck_scenario(env)
    env.run()
    env.probe_val[0] = False
    late = env.gh.add_run("o/b", "queued", [real_queued(3)])
    orig = cifo.Reader.open_runs

    def dup(self, repo, *a):
        out = orig(self, repo, *a)
        return out + [r for r in out if r["id"] == late]
    cifo.Reader.open_runs = dup
    try:
        step(env, 5)
    finally:
        cifo.Reader.open_runs = orig
    n = len([c for c in env.gh.writes() if c[:3] == ["run", "cancel", str(late)]])
    assert n == 1, n


# ---- fix round 3 ----
# Choice for a repo whose flip-back keeps failing: the failover is over (failed_over cleared) as soon
# as every repo that CAN be reached is back; the unreached ones move to "stuck_hosted", are retried
# every run (exit 1) and never block assess, so a new outage on the other repos is still detected.


def pages(env, suffix):
    return [c for c in api_calls(env) if c[1].split("?")[0].endswith("/runs") and c[1].endswith(suffix)]


def test_r3_flipped_repo_that_never_flips_back_does_not_pin_the_failover(env):
    stuck_scenario(env)
    env.run()                                           # both repos flipped to hosted
    env.gh.fail_writes = {"false -R o/b"}               # o/b can never be set back (archived)
    env.probe_val[0] = True
    rcs = [env.run() for _ in range(1)]
    for m in (5, 10, 20, 30, 40):
        env.t[0] = NOW + timedelta(minutes=m)
        rcs.append(env.run())
    st = env.state()
    assert not st.get("failed_over") and st["stuck_hosted"] == ["o/b"]
    assert "hosted_set" not in st and "hosted_at" not in st
    assert rcs[-1] == 1                                 # still loud while o/b is stuck
    a = [c[4] for c in sets(env, "true") + sets(env, "false") if c[-1] == "o/a"]
    assert a == ["true", "false"], a                    # o/a back once, never flapped


def test_r3_stuck_flip_back_is_retried_and_clears(env):
    stuck_scenario(env)
    env.run()
    env.gh.fail_writes = {"false -R o/b"}
    for m in (20, 30):
        env.t[0] = NOW + timedelta(minutes=m)
        env.run()
    assert env.state()["stuck_hosted"] == ["o/b"]
    env.gh.fail_writes = set()
    env.t[0] = NOW + timedelta(minutes=40)
    assert env.run() == 0
    assert "stuck_hosted" not in env.state()


def test_r3_second_outage_after_partial_flip_back_is_detected(env):
    stuck_scenario(env)
    env.run()
    env.gh.fail_writes = {"false -R o/b"}
    for m in (20, 30):
        env.t[0] = NOW + timedelta(minutes=m)
        env.run()
    assert env.state()["stuck_hosted"] == ["o/b"]
    # runner dies again: a new stuck run on o/a (o/b is still on hosted, its flip-back still fails)
    env.t[0] = NOW + timedelta(minutes=300)
    env.gh.runs["o/a"] = []
    rid = env.gh.add_run("o/a", "queued", [real_queued(30)])
    env.gh.runs["o/a"][-1]["created_at"] = env.gh.jobs[rid][0]["created_at"] = ts(0 - 0)
    for j in env.gh.jobs[rid]:
        j["created_at"] = j["started_at"] = (env.t[0] - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    env.gh.runs["o/a"][-1]["created_at"] = env.gh.jobs[rid][0]["created_at"]
    env.probe_val[0] = False
    before = len(sets(env, "true"))
    assert env.run() == 1                               # o/b was still stuck at the start of this run
    st = env.state()
    assert st.get("failed_over") is True and "o/a" in st["hosted_set"]
    assert len(sets(env, "true")) > before
    assert "stuck_hosted" not in st                     # the new failover tracks every repo again


def test_r3_hosted_at_and_all_failover_keys_cleared_after_full_flip_back(env):
    stuck_scenario(env)
    env.run()
    assert env.state()["hosted_at"]
    env.t[0] = NOW + timedelta(minutes=20)
    env.run()
    env.t[0] = NOW + timedelta(minutes=40)
    assert env.run() == 0
    st = env.state()
    for k in ("failed_over", "hosted_set", "hosted_at", "reran", "targets", "since", "stuck_hosted"):
        assert k not in st, k


def test_r3_failover_seeds_reran_with_the_stuck_runs(env):
    rid = stuck_scenario(env)
    env.run()
    assert env.state()["reran"] == [["o/a", rid]]


def test_r3_idle_full_page_of_old_completed_runs_costs_one_call_per_repo(env):
    for _ in range(150):
        env.gh.add_run("o/a", "completed", [hosted_job(180)], minutes_ago=180)
    env.gh.add_run("o/b", "completed", [hosted_job(180)], minutes_ago=180)
    env.run()
    assert len(api_calls(env)) == 2
    assert env.gh.writes() == []


def test_r3_busy_repo_full_page_with_an_old_open_run_reads_the_next_page(env):
    for _ in range(60):
        env.gh.add_run("o/a", "completed", [hosted_job(50)], minutes_ago=50)
    env.gh.add_run("o/a", "in_progress", [dict(hosted_job(45), status="in_progress", completed_at=None)],
                   minutes_ago=45)
    for _ in range(60):
        env.gh.add_run("o/a", "completed", [hosted_job(5)], minutes_ago=5)
    env.gh.add_run("o/b", "completed", [hosted_job(180)], minutes_ago=180)
    env.run()
    assert len(pages(env, "&page=1")) == 2 and len(pages(env, "&page=2")) == 1   # o/a pages once more, o/b not
    assert len(pages(env, "&page=3")) == 0                                       # the second page was short


def test_r3_full_page_of_newer_completed_runs_hides_an_older_stuck_one(env):
    env.gh.add_run("o/a", "queued", [real_queued(90)])
    for _ in range(110):
        env.gh.add_run("o/a", "completed", [hosted_job(5)], minutes_ago=5)
    env.run()
    assert len(sets(env, "true")) == 2
    assert env.state()["reran"] == [["o/a", 1]]


def test_r3_open_in_progress_runs_behind_a_full_page_are_seen(env):
    # a needs-chain run (in_progress, one job queued) older than 100 newer completed runs
    env.gh.add_run("o/a", "in_progress", [sh_job("completed", created=60, runner="vm-1", started=58,
                                                  completed=45), real_queued(40)], minutes_ago=60)
    for _ in range(105):
        env.gh.add_run("o/a", "completed", [hosted_job(5)], minutes_ago=5)
    env.run()
    assert len(sets(env, "true")) == 2


def test_r3_rescan_todo_is_deduped_by_repo_and_run(env):
    stuck_scenario(env)
    env.run()
    env.probe_val[0] = False
    late = env.gh.add_run("o/b", "queued", [real_queued(3)])
    orig = cifo.Reader.open_runs

    def twice(self, repo, *a):
        out = orig(self, repo, *a)
        return out + list(out)
    cifo.Reader.open_runs = twice
    try:
        step(env, 5)
    finally:
        cifo.Reader.open_runs = orig
    assert len([c for c in env.gh.writes() if c[:3] == ["run", "rerun", str(late)]]) == 1


def test_r3_never_flipped_repo_is_not_flipped_back_or_retried(env):
    stuck_scenario(env)
    env.gh.fail_writes = {"-R o/b"}                     # o/b never flips to hosted (permanent write failure)
    assert env.run() == 1
    env.gh.runs["o/a"] = []                             # the stuck run is gone
    env.t[0] = NOW + timedelta(minutes=20)
    env.gh.fail_writes = {"-R o/b"}
    env.run()
    env.t[0] = NOW + timedelta(minutes=40)
    assert env.run() == 1 and not env.state().get("failed_over")    # o/b is still retried for the flip to hosted
    env.t[0] = NOW + timedelta(minutes=41)
    assert env.run() == 0                               # only o/a was flipped, only o/a is flipped back
    st = env.state()
    assert not st.get("failed_over") and "stuck_hosted" not in st
    assert not [c for c in sets(env, "false") if c[-1] == "o/b"]


# ---- round 4 scenarios (independent re-check, folded in) ----

def at(e, m):
    e.t[0] = NOW + timedelta(minutes=m)
    return e.run()


def fresh_stuck(e, repo, m_now, age=30):
    """a self-hosted run on repo queued `age` minutes before NOW+m_now"""
    rid = e.gh.add_run(repo, "queued", [sh_job(created=0)])
    stamp = (NOW + timedelta(minutes=m_now - age)).strftime("%Y-%m-%dT%H:%M:%SZ")
    e.gh.runs[repo][-1]["created_at"] = stamp
    for j in e.gh.jobs[rid]:
        j["created_at"] = j["started_at"] = stamp
    return rid


def _ok_set(e, repo):
    """value of CI_HOSTED on repo as GitHub holds it (last write that did not fail)"""
    v = None
    for c in e.gh.ok_sets:
        if c[-1] == repo:
            v = c[4]
    return v


def _track(e):
    e.gh.ok_sets = []
    orig = e.gh.__class__.__call__

    def call(argv):
        r = orig(e.gh, argv)
        if argv[:3] == ["variable", "set", "CI_HOSTED"]:
            e.gh.ok_sets.append(list(argv))
        return r
    e.gh_call = call
    e.run_orig = e.run

    def run():
        return cifo.run_once(e.cfg, gh=call, probe=lambda u: e.probe_val[0],
                             notify=lambda a, m: e.notes.append(m), now=e.t[0], out=e.out.append, anon=e.anon)
    e.run = run
    e.state = lambda: cifo.load_state(e.cfg, call)


def test_q1_stuck_repo_never_left_hosted_silently_after_second_failover(env):
    _track(env)
    stuck_scenario(env)
    assert env.run() == 0                       # both flipped
    env.gh.fail_writes = {"-R o/b"}             # o/b: Variables write lost for good
    env.gh.runs["o/a"] = []
    at(env, 20); assert at(env, 30) == 1        # flip-back partial: o/b stuck_hosted
    assert env.state()["stuck_hosted"] == ["o/b"]
    assert _ok_set(env, "o/b") == "true"
    fresh_stuck(env, "o/a", 300)                # second outage
    env.probe_val[0] = False
    assert at(env, 300) == 1
    env.gh.runs["o/a"] = []
    env.probe_val[0] = True
    rcs = [at(env, m) for m in (310, 320, 330, 340)]
    st = env.state()
    assert _ok_set(env, "o/b") == "true"        # o/b still on hosted at GitHub
    assert rcs[-1] != 0 or "o/b" in (st.get("stuck_hosted") or []), (rcs, st)


def test_q1_stuck_repo_rejoins_hosted_set_when_writes_work(env):
    _track(env)
    stuck_scenario(env)
    env.run()
    env.gh.fail_writes = {"false -R o/b"}
    env.gh.runs["o/a"] = []
    at(env, 20); at(env, 30)
    fresh_stuck(env, "o/a", 300)
    env.probe_val[0] = False
    at(env, 300)
    st = env.state()
    assert st["failed_over"] and "o/b" in st["hosted_set"]
    env.gh.fail_writes = set()
    env.gh.runs["o/a"] = []
    env.probe_val[0] = True
    rcs = [at(env, m) for m in (310, 320, 330)]
    assert rcs[-1] == 0 and _ok_set(env, "o/b") == "false"


def test_q1_stuck_state_is_bounded(env):
    stuck_scenario(env)
    env.run()
    env.gh.fail_writes = {"false -R o/b", "false -R o/a"}
    env.gh.runs["o/a"] = []
    for m in range(20, 200, 10):
        at(env, m)
    st = env.state()
    assert sorted(st) == ["stuck_hosted"] and sorted(st["stuck_hosted"]) == ["o/a", "o/b"], st


def test_q1_retry_success_then_assess_unreadable_alerts_once(env):
    stuck_scenario(env)
    env.run()
    env.gh.fail_writes = {"false -R o/b"}
    env.gh.runs["o/a"] = []
    at(env, 20); at(env, 30)
    n0 = len(env.notes)
    env.gh.fail_writes = set()
    env.gh.fail_reads = True                    # assess unreadable on the runs where the retry lands
    for m in (40, 45, 50):
        at(env, m)
    assert len(env.notes) - n0 == 1, env.notes[n0:]


def _hidden_stuck(env, repo="o/a"):
    old = env.gh.add_run(repo, "queued", [real_queued(90)])
    for _ in range(110):                        # a burst of hosted-only runs, all done, 30m ago
        env.gh.add_run(repo, "completed", [hosted_job(30)], minutes_ago=30)
    return old


def test_q3_known_limit_hidden_stuck_run_delays_failover(env):
    _hidden_stuck(env)
    env.run()
    assert sets(env, "true") == []              # the documented limit: nothing visible
    # any new self-hosted run that ages past queued_min while on page 1 reveals the outage
    fresh_stuck(env, "o/a", 0, age=25)
    env.run()
    assert len(sets(env, "true")) == 2


def test_q3_rescan_misses_hidden_stuck_run(env):
    stuck_scenario(env)                         # o/a stuck: failover
    env.run()
    env.gh.runs["o/a"] = []
    hid = _hidden_stuck(env, "o/b")             # o/b: run made before the flip, hidden behind page 1
    env.probe_val[0] = False
    at(env, 5)
    assert [c for c in env.gh.writes() if c[:3] == ["run", "rerun", str(hid)]], "rescan missed it"


def test_q3_long_hosted_job_pages_but_bounded(env):
    for _ in range(150):
        env.gh.add_run("o/a", "completed", [hosted_job(300)], minutes_ago=300)
    env.gh.add_run("o/a", "in_progress", [dict(hosted_job(45), status="in_progress", completed_at=None)],
                   minutes_ago=45)
    env.run()
    runs = [c for c in env.gh.calls if c[0] == "api" and "/actions/runs?" in c[1]]
    assert len(runs) <= 1 + env.cfg["max_queued_pages"] + 1, runs


def test_c_old_r2_state_partial_flip_back_loads(env):
    var_env(env)
    old = {"failed_over": True, "since": ts(60), "targets": ["o/a", "o/b"], "hosted_set": ["o/a", "o/b"],
           "hosted_at": {"o/a": ts(60), "o/b": ts(50)}, "reran": [["o/a", 7]], "pending": [],
           "healthy_since": ts(30), "noprobe_alerted": False}
    env.gh.varstore["CI_FAILOVER_STATE"] = json.dumps(old)
    env.probe_val[0] = True
    assert env.run() == 0
    assert env.state() == {}


def test_c_stuck_hosted_state_in_actions_mode_hides_names(env):
    env.anon = True
    var_env(env)
    env.gh.varstore["CI_FAILOVER_STATE"] = json.dumps({"stuck_hosted": ["o/b", "x/unlisted"]})
    env.gh.fail_writes = {"false -R"}
    env.run()
    blob = "\n".join(env.out) + "\n".join(env.notes)
    assert "o/b" not in blob and "x/unlisted" not in blob, blob


def _apiruns(env, pred=None):
    return [c for c in env.gh.calls if c[0] == "api" and "/actions/runs?" in c[1] and (pred is None or pred(c[1]))]


def test_r4_second_outage_keeps_stuck_repo_exit_1_until_it_lands(env):
    _track(env)
    stuck_scenario(env)
    assert env.run() == 0
    env.gh.fail_writes = {"-R o/b"}             # o/b: Variables write fails for good
    env.gh.runs["o/a"] = []
    at(env, 20)
    assert at(env, 30) == 1                     # flip-back partial: o/b stuck_hosted
    fresh_stuck(env, "o/a", 300)                # second outage: set_var(o/b, true) fails too
    env.probe_val[0] = False
    assert at(env, 300) == 1
    st = env.state()
    assert st["failed_over"] and "o/b" in st["hosted_set"] and "o/b" in st["hosted_at"], st
    env.gh.runs["o/a"] = []
    env.probe_val[0] = True
    rcs = [at(env, m) for m in (310, 320, 330, 340)]
    assert rcs[-3:] == [1, 1, 1], rcs           # until o/b lands
    assert "o/b" in (env.state().get("stuck_hosted") or [])
    env.gh.fail_writes = set()
    assert at(env, 350) == 0
    assert _ok_set(env, "o/b") == "false" and env.state() == {}


def test_r4_prev_stuck_repos_saved_before_the_flips(env):
    var_env(env)
    stuck_scenario(env)
    env.gh.varstore["CI_FAILOVER_STATE"] = json.dumps({"stuck_hosted": ["o/b"]})
    env.gh.fail_writes = {"false -R o/b"}       # the retry cannot reach it either

    class Crash(BaseException):
        pass
    orig = env.gh.__class__.__call__

    def crashing(argv):
        if argv[:3] == ["variable", "set", "CI_HOSTED"] and "true" in argv:
            raise Crash()                       # crash between the two saves
        return orig(env.gh, argv)
    with pytest.raises(Crash):
        cifo.run_once(env.cfg, gh=crashing, probe=lambda u: True, notify=lambda a, m: None, now=NOW,
                      out=env.out.append, anon=False)
    saved = json.loads(env.gh.varstore["CI_FAILOVER_STATE"])
    assert saved["failed_over"] and saved["hosted_set"] == ["o/b"] and "o/b" in saved["hosted_at"], saved
    assert "stuck_hosted" not in saved


def test_r4_assess_unreadable_after_retry_saves_state_not_in_dry_run(env):
    stuck_scenario(env)
    env.run()
    env.gh.fail_writes = {"false -R o/b"}
    env.gh.runs["o/a"] = []
    at(env, 20); at(env, 30)
    env.gh.fail_writes = set()
    env.gh.fail_reads = True
    assert at(env, 40) == 1
    assert env.state() == {}                    # the success was persisted
    # dry-run: retry_stuck does nothing at all (kept: it never writes), and nothing is saved
    env.cfg["dry_run"] = True
    n = len(env.gh.writes())
    at(env, 50)
    assert len(env.gh.writes()) == n


def _wide_env(env, n=20):
    repos = ["o/r%02d" % i for i in range(n)]
    env.cfg["repos"] = repos
    env.gh.runs = {r: [] for r in repos}
    return repos


def test_r4_assess_calls_idle_20_repos_is_20(env):
    _wide_env(env)
    env.run()
    assert len(_apiruns(env)) == 20 and len([c for c in env.gh.calls if c[0] == "api"]) == 20


def test_r4_assess_busy_full_page_all_young_open_runs_no_extra_page(env):
    for _ in range(97):
        env.gh.add_run("o/a", "completed", [hosted_job(5)], minutes_ago=5)
    for _ in range(3):
        env.gh.add_run("o/a", "in_progress", [dict(hosted_job(2), status="in_progress", completed_at=None)],
                       minutes_ago=2)
    env.gh.runs["o/a"][0]["created_at"] = ts(300)       # page 1 reaches back past queued_min
    env.run()
    assert len(_apiruns(env, lambda u: "o/a" in u)) == 1


def test_r4_open_runs_reads_up_to_max_pages_not_just_one_extra(env):
    # 250 young completed runs, the old stuck queued run on page 3
    for _ in range(250):
        env.gh.add_run("o/a", "completed", [hosted_job(3)], minutes_ago=3)
    old = env.gh.add_run("o/a", "queued", [sh_job(created=90)])
    env.gh.runs["o/a"].insert(0, env.gh.runs["o/a"].pop())      # oldest first in the fake = last page
    rd = cifo.Reader(env.gh, env.cfg)
    got = rd.open_runs("o/a", NOW)
    assert old in [r["id"] for r in got]
    assert len(_apiruns(env)) == 3


def test_r4_open_runs_extra_pages_dedupe_and_payload_check(env):
    for i in range(100):
        env.gh.add_run("o/a", "completed", [hosted_job(3)], minutes_ago=3)
    live = env.gh.add_run("o/a", "in_progress", [dict(hosted_job(40), status="in_progress", completed_at=None)],
                          minutes_ago=40)
    env.gh.runs["o/a"][-1]["created_at"] = ts(40)
    orig = env.gh.__class__.__call__
    mode = {"m": "dup"}

    def wrapped(argv):
        out = orig(env.gh, argv)
        if argv[0] == "api" and "page=2" in argv[1] and "status=" not in argv[1]:
            d = json.loads(out)
            if mode["m"] == "bad":
                d["workflow_runs"] = None
            else:
                d["workflow_runs"] = [r for r in json.loads(orig(env.gh, ["api", argv[1].replace("page=2", "page=1")]))
                                      ["workflow_runs"] if r["status"] == "in_progress"] + d["workflow_runs"]
            return json.dumps(d)
        return out
    rd = cifo.Reader(wrapped, env.cfg)
    got = [r["id"] for r in rd.open_runs("o/a", NOW)]
    assert got.count(live) == 1
    mode["m"] = "bad"
    with pytest.raises(cifo.Unreadable):
        cifo.Reader(wrapped, env.cfg).open_runs("o/a", NOW)


def test_r4_rescan_reads_deep_assess_does_not(env):
    # page 1 full, open run young, nothing old: assess stays at 1 call, rescan pages on
    for _ in range(99):
        env.gh.add_run("o/a", "completed", [hosted_job(25)], minutes_ago=25)
    env.gh.add_run("o/a", "in_progress", [dict(hosted_job(2), status="in_progress", completed_at=None)],
                   minutes_ago=2)
    env.run()
    assert len(_apiruns(env)) == 2              # idle o/b + o/a one page
    env.gh.calls[:] = []
    cifo.Reader(env.gh, env.cfg).open_runs("o/a", NOW, deep=True)
    assert len(_apiruns(env)) == 2              # deep: page 2 is read although nothing is old


def test_r4_failover_seed_reran_capped(env):
    ctx = cifo.Ctx(env.cfg, env.gh, lambda u: True, lambda a, m: None, NOW, env.out.append)
    n = cifo.RERAN_CAP + 7
    res = {"reason": "x", "stuck": [("o/a", i) for i in range(n)]}
    state = {}
    cifo.fail_over(ctx, state, res)
    assert len(state["reran"]) == cifo.RERAN_CAP


def test_r4_rescan_deep_also_pages_past_a_mostly_queued_page(env):
    old = env.gh.add_run("o/a", "in_progress", [dict(hosted_job(90), status="in_progress", completed_at=None)],
                         minutes_ago=90)
    env.gh.runs["o/a"][-1]["created_at"] = ts(90)
    for _ in range(70):
        env.gh.add_run("o/a", "queued", [sh_job(created=3)])
    for _ in range(30):
        env.gh.add_run("o/a", "completed", [hosted_job(3)], minutes_ago=3)
    got = [r["id"] for r in cifo.Reader(env.gh, env.cfg).open_runs("o/a", NOW, True)]
    assert old in got
    assert old not in [r["id"] for r in cifo.Reader(env.gh, env.cfg).open_runs("o/a", NOW)]


def test_r4_retry_stuck_does_nothing_in_dry_run(env):
    cifo.save_state(env.cfg, {"stuck_hosted": ["o/b"]}, env.gh)
    env.cfg["dry_run"] = True
    assert env.run() == 0
    assert sets(env, "false") == [] and env.state() == {"stuck_hosted": ["o/b"]}
    assert not [l for l in env.out if "would set" in l or "ALERT" in l], env.out


# ---- fix round 5: canary alert, no ids in output ----
def run_rc(env, minutes):
    env.t[0] = NOW + timedelta(minutes=minutes)
    return env.run()


def finish_canary(env):
    env.gh.canary[-1]["status"] = "completed"     # ended without a runner start


def test_r5_three_stale_canaries_exit_1_and_start_resets(env):
    canary_env(env)
    assert run_rc(env, 5) == 0                    # dispatch
    finish_canary(env)
    assert run_rc(env, 8) == 0                    # miss 1
    assert env.state()["canary_misses"] == 1
    assert run_rc(env, 16) == 0                   # dispatch
    finish_canary(env)
    assert run_rc(env, 17) == 0                   # miss 2
    assert env.state()["canary_misses"] == 2      # survives save/load
    assert run_rc(env, 28) == 0                   # dispatch
    finish_canary(env)
    env.out[:] = []
    assert run_rc(env, 29) == 1                   # miss 3: the failed run is the alert
    assert [l for l in env.out if "canary has not started" in l] == ["canary has not started for 3 tries"]
    assert env.state()["canary_misses"] == 3
    assert run_rc(env, 30) == 0                   # no new miss: normal rc, no repeat mail
    assert run_rc(env, 40) == 0
    c = env.gh.canary[-1]
    c["status"] = "in_progress"
    c["jobs"] = [sh_job("in_progress", runner="vm-3", started=0)]
    assert run_rc(env, 41) == 0                   # started: flip back, count reset
    assert "canary_misses" not in env.state() and not env.state().get("failed_over")


def test_r5_start_in_between_resets_count(env):
    canary_env(env)
    run_rc(env, 5)
    finish_canary(env)
    run_rc(env, 8)
    assert env.state()["canary_misses"] == 1
    run_rc(env, 16)
    c = env.gh.canary[-1]
    c["status"] = "in_progress"
    c["jobs"] = [sh_job("in_progress", runner="vm-3", started=0)]
    run_rc(env, 17)
    assert "canary_misses" not in env.state()


def test_r5_timed_out_canaries_count_too(env):
    canary_env(env)
    run_rc(env, 5)                                # dispatch, never starts
    assert run_rc(env, 25) == 0                   # timeout: cancelled, miss 1
    assert env.state()["canary_misses"] == 1 and not env.state().get("canary")
    run_rc(env, 40)                               # dispatch
    assert run_rc(env, 60) == 0                   # miss 2
    run_rc(env, 75)
    assert run_rc(env, 95) == 1                   # miss 3
    assert env.state()["canary_misses"] == 3


def test_r5_failed_cancel_is_not_counted_twice(env):
    canary_env(env)
    run_rc(env, 5)
    env.gh.fail_canary_cancel = True
    for m in (25, 30, 35):
        assert run_rc(env, m) == 0
    assert env.state().get("canary_misses", 0) == 0     # still in state: cancel never landed


def test_r5_dry_run_count_advances_in_memory_only(env):
    canary_env(env)
    run_rc(env, 5)
    finish_canary(env)
    st = env.state()
    st["canary_misses"] = 2
    cifo.save_state(env.cfg, st, env.gh)
    before = json.dumps(env.state(), sort_keys=True)
    env.cfg["dry_run"] = True
    env.out[:] = []
    assert run_rc(env, 8) == 1                    # 2 + this one = 3
    assert any("not started for 3 tries" in l for l in env.out)
    assert json.dumps(env.state(), sort_keys=True) == before


@pytest.mark.parametrize("anon", [False, True])
def test_r5_no_run_or_job_ids_in_any_output(env, anon, capsys):
    env.gh.next_id = 700000001
    env.gh.canary_base = 800000000
    env.cfg.update({"recovery": "canary", "control_repo": "o/ctl", "runner_health_url": None})
    env.anon = anon
    if anon:
        var_env(env)        # Actions mode keeps state in the variable
    # dry run, fail over
    env.gh.add_run("o/a", "queued", [dict(sh_job(created=30), id=910000001)])
    env.cfg["dry_run"] = True
    env.run()
    # live fail over: stuck run is cancelled and re-run
    env.cfg["dry_run"] = False
    env.run()
    assert env.state()["failed_over"] is True
    # rescan: a run still queued for the runner, created before the flip
    env.gh.add_run("o/b", "queued", [dict(sh_job(created=30), id=910000002)])
    run_rc(env, 5)
    # canary dispatch, stale cancel, redispatch, start, flip back
    run_rc(env, 12)
    run_rc(env, 40)
    run_rc(env, 52)
    c = env.gh.canary[-1]
    c["status"] = "in_progress"
    c["jobs"] = [dict(sh_job("in_progress", runner="vm-3", started=0), id=910000003)]
    run_rc(env, 53)
    assert not env.state().get("failed_over")
    # unreadable path and a failing write
    env.gh.fail_reads = True
    run_rc(env, 60)
    env.gh.fail_reads = False
    env.gh.fail_writes = {"false -R"}
    ids = [str(r["id"]) for rs in env.gh.runs.values() for r in rs]
    ids += [str(c["id"]) for c in env.gh.canary] + ["910000001", "910000002", "910000003"]
    assert len(ids) >= 5 and all(len(i) >= 9 for i in ids)
    cap = capsys.readouterr()
    blob = "\n".join(env.out) + "\n".join(env.notes) + cap.out + cap.err
    assert any("cancel" in l for l in env.out)    # the scenario really cancelled something
    assert any("canary" in l for l in env.out)
    for i in ids:
        assert i not in blob, i
    assert "/runs/" not in blob and "http" not in blob


def test_r5_main_prints_no_exception_text(monkeypatch, capsys):
    monkeypatch.setattr(cifo, "load_config", lambda: dict(cifo.DEFAULTS))

    def boom(cfg):
        raise ValueError("run 912345678 on o/secret")
    monkeypatch.setattr(cifo, "run_once", boom)
    assert cifo.main() == 1
    cap = capsys.readouterr()
    assert "912345678" not in cap.out + cap.err and "secret" not in cap.out + cap.err
    assert "ValueError" in cap.out


def test_r5_dry_run_stale_canary_counts_in_memory_only(env):
    canary_env(env)
    run_rc(env, 5)                                # a live canary is in flight, never starts
    st = env.state()
    st["canary_misses"] = 2
    cifo.save_state(env.cfg, st, env.gh)
    before = json.dumps(env.state(), sort_keys=True)
    env.cfg["dry_run"] = True
    assert run_rc(env, 25) == 1                   # timed out: 2 + 1
    assert json.dumps(env.state(), sort_keys=True) == before


def test_r5b_alert_schedule_3_then_15(env):
    canary_env(env)
    st = env.state()
    st["canary_misses"] = 2
    cifo.save_state(env.cfg, st, env.gh)
    rcs = {}
    m = 5
    for n in range(3, 17):                        # record misses 3..16
        run_rc(env, m)                            # dispatch
        m += 16
        finish_canary(env)
        env.out[:] = []
        rcs[n] = run_rc(env, m)
        assert env.state()["canary_misses"] == n
        assert any("not started" in l for l in env.out) == (rcs[n] == 1)
        # a run with no new miss never alerts
        m += 1
        assert run_rc(env, m) == 0
        m += 1
    assert [n for n, r in rcs.items() if r == 1] == [3, 15]


def test_r5b_dry_run_persisted_count_does_not_alert(env):
    canary_env(env)
    st = env.state()
    st["canary_misses"] = 3
    cifo.save_state(env.cfg, st, env.gh)
    env.cfg["dry_run"] = True
    env.out[:] = []
    assert run_rc(env, 5) == 0
    assert not any("not started" in l for l in env.out)
    assert env.state()["canary_misses"] == 3      # round trip unchanged
