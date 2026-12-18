"""ollama-queue: default wall cap for `bakeoff-` jobs (env BAKEOFF_JOB_MAX_S, default 1200, 0 = off).
Fake HOME, fake pids, os.kill patched and an injected clock: no real queue state, no real signals.

    python3 -m pytest -q test_queue_bench_wall_cap.py
"""
import importlib.util
import os
import signal
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load_queue():
    home = Path(tempfile.mkdtemp(prefix="wallcap-home-"))
    (home / ".darkbloom").mkdir()
    (home / "bin").mkdir()
    (home / ".darkbloom" / "local.json").write_text('{"api_key": "k", "base_url": "http://127.0.0.1:1"}')
    old = os.environ.get("HOME")
    os.environ["HOME"] = str(home)
    os.environ["OLLAMA_QUEUE_NO_NOTIFY"] = "1"
    try:
        sp = importlib.util.spec_from_file_location("q_wallcap", HERE / "ollama-queue.py")
        m = importlib.util.module_from_spec(sp)
        sys.modules["q_wallcap"] = m
        sp.loader.exec_module(m)
        return m
    finally:
        if old is not None:
            os.environ["HOME"] = old


q = _load_queue()
T0 = 1_700_000_000.0
EXPLICIT_CAP = {"BAKEOFF_JOB_MAX_S": "1200"}   # the default cap is off since 12-14 (stall stop instead); these tests pin the explicit cap


def job(label="bakeoff-prr-bench-x", launched_ago=1300, **kw):
    j = {"id": "j1", "label": label, "status": "running", "pid": 424242,
         "launched_at": datetime.fromtimestamp(T0 - launched_ago, timezone.utc).isoformat()}
    j.update(kw)
    if "bench_wall_cap_s" not in kw:
        j["bench_wall_cap_s"] = q.bench_wall_cap_for_launch(j, kw.pop("_env", EXPLICIT_CAP))
    return j


def launch(j, env=None):
    """What the launch site does: store the cap computed from the Popen env."""
    j["bench_wall_cap_s"] = q.bench_wall_cap_for_launch(j, EXPLICIT_CAP if env is None else env)
    return j


def due(j, env=None):
    return q.bench_wall_cap_due(j, now=T0, env=env or {})


def tick(monkeypatch, j, env=None):
    sent = []
    monkeypatch.setattr(q.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    changed = q.bench_wall_cap_tick({"jobs": [j]}, now=T0, env=env or {})
    return changed, sent


def test_default_cap_is_1200():
    assert q.bakeoff_job_max_s({}) == 0   # off by default since owner 12-14
    assert due(job(launched_ago=1300))
    assert not due(job(launched_ago=1100))


def test_env_value_and_off():
    assert q.bakeoff_job_max_s({"BAKEOFF_JOB_MAX_S": "300"}) == 300
    assert due(launch(job(launched_ago=400), {"BAKEOFF_JOB_MAX_S": "300"}))
    assert q.bakeoff_job_max_s({"BAKEOFF_JOB_MAX_S": "junk"}) == 0
    assert not due(launch(job(launched_ago=99999), {"BAKEOFF_JOB_MAX_S": "0"}))


def test_bakeoff_job_past_cap_is_stopped_with_bench_wall_cap(monkeypatch):
    j = job()
    changed, sent = tick(monkeypatch, j)
    assert changed and sent == [(424242, signal.SIGTERM)]
    assert (j["force_stop"], j["wall_cap"], j["preempt_kind"]) == (True, True, "stop")
    assert q._preempt_should_escalate(dict(j, preempt_sigterm_at="2000-01-01T00:00:00+00:00"))  # the SIGKILL escalation applies
    assert q.force_stop_terminal_reason(j) == "bench_wall_cap"
    assert q.classify_failure("bench_wall_cap", "")[0] == "context"   # same class as wall_budget
    assert q.force_stop_terminal_reason({"force_stop": True}) == "force_stopped"   # an operator stop is unchanged
    # a second tick does not signal again
    changed2, sent2 = tick(monkeypatch, j)
    assert not changed2 and sent2 == []


def test_non_bakeoff_job_untouched(monkeypatch):
    j = job(label="review-something", launched_ago=99999)
    changed, sent = tick(monkeypatch, j)
    assert not changed and sent == [] and "force_stop" not in j


def test_bakeoff_job_with_own_timeout_untouched(monkeypatch):
    for extra in ({"gpu_job": {"timeout_s": 7200}},):
        j = job(launched_ago=99999, **extra)
        changed, sent = tick(monkeypatch, j)
        assert not changed and sent == [] and "force_stop" not in j


def test_env_zero_disables(monkeypatch):
    j = launch(job(launched_ago=99999), {"BAKEOFF_JOB_MAX_S": "0"})
    changed, sent = tick(monkeypatch, j)
    assert not changed and sent == [] and "force_stop" not in j


def test_pending_job_is_judged_at_tick_time_not_enqueue():
    j = job(status="pending", pid=None)
    assert not due(j)                       # not running yet: nothing to stop
    j.update(status="running", pid=1)       # launched later: the cap is stored at launch
    assert due(launch(j))


def test_only_running_not_already_stopping():
    assert not due(job(status="pending"))
    assert not due(job(pid=None))
    assert not due(job(force_stop=True))
    assert not due(job(wall_cap=True))
    assert not due(job(launched_at=None))


def test_never_resumed_by_continuation():
    j = job(terminal_reason="bench_wall_cap", failure_class="nonconvergence_progressing",
            continuation_allowance={"rounds": 2, "extra_iterations": 4,
                                    "signatures": [["check_a"]]})
    # every other gate would let this continue, so only the bench_wall_cap rule can skip it
    assert q.continuation_decide(j, True, max_rounds=3) == ("skip", "operator stop")


def _runner_row(tmp_path, task_text):
    tf = tmp_path / "task.txt"
    tf.write_text(task_text)
    return job(launched_ago=99999, runner=str(HERE / "bakeoff-runner.py"), task_file=str(tf),
               bench_wall_cap_s=None)


def test_bakeoff_runner_own_max_s_is_its_own_timeout(monkeypatch, tmp_path):
    j = launch(_runner_row(tmp_path, "DRIVER=x\nMAX_S=14400\n"))
    assert not due(j)
    changed, sent = tick(monkeypatch, j)
    assert not changed and sent == [] and "force_stop" not in j
    # env cap counts too
    j2 = launch(_runner_row(tmp_path, "DRIVER=x\n"), {"BAKEOFF_RUNNER_MAX_S": "3600"})
    assert not due(j2)


def test_bakeoff_runner_without_own_cap_keeps_queue_cap(tmp_path):
    assert due(launch(_runner_row(tmp_path, "DRIVER=x\n")))
    assert due(launch(_runner_row(tmp_path, "DRIVER=x\nMAX_S=0\n")))
    assert due(launch(_runner_row(tmp_path, "DRIVER=x\n"), {"BAKEOFF_RUNNER_MAX_S": "0", **EXPLICIT_CAP}))


def test_max_s_env_unparseable_values_never_raise():
    for raw in ("inf", "-inf", "nan", "-5", "abc", "1e999"):
        v = q.bakeoff_job_max_s({"BAKEOFF_JOB_MAX_S": raw})
        assert v == 0, raw


def test_tick_call_is_guarded():
    src = (HERE / "ollama-queue.py").read_text()
    i = src.index("if bench_wall_cap_tick(state, ")
    assert "try:" in src[i - 80:i]
    assert "except Exception" in src[i:i + 200]


def _stopped(**kw):
    return job(force_stop=True, wall_cap=True, preempt_kind="stop", preempt_escalated=False,
               preempt_sigterm_at="2000-01-01T00:00:00+00:00", **kw)


def test_recovery_settles_force_stopped_job_failed_not_requeued():
    j = _stopped()
    assert q._settle_recovered_force_stop(j) is True
    assert (j["status"], j["terminal_reason"]) == ("failed", "bench_wall_cap")
    for k in ("force_stop", "wall_cap", "preempt_sigterm_at", "preempt_kind", "preempt_escalated"):
        assert not j.get(k), k
    op = job(force_stop=True)
    assert q._settle_recovered_force_stop(op) and op["terminal_reason"] == "force_stopped"
    plain = job()
    assert q._settle_recovered_force_stop(plain) is False and plain["status"] == "running"


def test_both_recovery_paths_use_it_before_requeue():
    src = (HERE / "ollama-queue.py").read_text()
    start = src.index("recovered_done = []")
    adopt = src.index("# Reap adopted orphans")
    for seg in (src[start:src.index("lock.save(state)", start)], src[adopt:adopt + 6000]):
        a = seg.index("_settle_recovered_force_stop(")
        assert a < seg.index('= "pending"')


def test_non_finite_cap_means_off():
    for raw in ("inf", "1e999", "-inf", "nan", "-5"):
        assert q.bakeoff_job_max_s({"BAKEOFF_JOB_MAX_S": raw}) == 0, raw
    assert not due(launch(job(launched_ago=99999), {"BAKEOFF_JOB_MAX_S": "1e999"}))


def test_rows_without_stored_cap_have_no_cap():
    j = job(launched_ago=99999)
    j.pop("bench_wall_cap_s")
    assert not due(j)


def test_repeated_checks_do_not_grow_sys_path_and_task_edit_after_launch_is_ignored(tmp_path):
    j = launch(_runner_row(tmp_path, "DRIVER=x\n"))
    assert j["bench_wall_cap_s"] == 1200
    before = list(sys.path)
    for _ in range(25):
        assert due(j)
    assert sys.path == before
    Path(j["task_file"]).write_text("DRIVER=x\nMAX_S=14400\n")      # edited after launch
    assert due(j) and j["bench_wall_cap_s"] == 1200
    # and the runner itself does not re-insert its dir on repeated loads
    q._bakeoff_runner_max_s("DRIVER=x\n", {}, j["runner"])
    mid = list(sys.path)
    q._bakeoff_runner_max_s("DRIVER=x\n", {}, j["runner"])
    assert sys.path == mid


def test_tick_persists_stamp_before_sigterm(monkeypatch):
    order = []
    j = job()
    monkeypatch.setattr(q.os, "kill", lambda pid, sig: order.append(("kill", dict(j))))
    q.bench_wall_cap_tick({"jobs": [j]}, now=T0, persist=lambda: order.append(("save", dict(j))))
    assert [o[0] for o in order] == ["save", "kill"]
    assert order[0][1]["force_stop"] is True


def _fake_hooks(monkeypatch):
    calls = []
    monkeypatch.setattr(q, "_declare_terminal_next_step", lambda state, j, now=None: calls.append("declare"))
    monkeypatch.setattr(q, "_persist_job_completion", lambda j: calls.append("persist"))
    return calls


def test_force_stopped_job_through_helper_fails_with_reason_and_runs_hooks(monkeypatch):
    calls = _fake_hooks(monkeypatch)
    gated = []
    for stamps, reason in ((dict(wall_cap=True), "bench_wall_cap"), ({}, "force_stopped")):
        calls.clear()
        gated.clear()
        j = _stopped() if stamps else job(force_stop=True, preempt_kind="stop")
        q._finish_force_stopped({"jobs": [j]}, j, gated)
        assert (j["status"], j["terminal_reason"]) == ("failed", reason)
        assert gated == [j] and calls == ["declare", "persist"]
        assert not j["force_stop"] and not j["preempt_kind"]


def test_recovery_runs_the_same_terminal_hooks_after_restart(monkeypatch):
    calls = _fake_hooks(monkeypatch)
    j = _stopped()
    gated = []
    assert q._settle_recovered_force_stop(j, {"jobs": [j]}, gated) is True
    assert (j["status"], j["terminal_reason"], j["pid"]) == ("failed", "bench_wall_cap", None)
    assert gated == [j] and calls == ["declare", "persist"]


def test_cmd_run_reap_calls_the_helper_and_skips_duplicate_hooks():
    src = (HERE / "ollama-queue.py").read_text()
    reap = src[src.index('if job.get("force_stop"):\n                    # Bug #1 (2026-09-18)'):]
    assert "_finish_force_stopped(state, job, gated_jobs)" in reap[:1500]


def test_cmd_run_reap_never_reroutes_or_resumes_a_force_stopped_job():
    # A stopped job whose log ended "prompt-too-long" must stay failed: size_reap would set it back to
    # pending after the gate, done.json and the ledger row were already written as failed.
    src = (HERE / "ollama-queue.py").read_text()
    reap = src[src.index('if job.get("force_stop"):\n                    # Bug #1 (2026-09-18)'):]
    seg = reap[:reap.index("# Advisory auto-gate on any terminal")]
    sz = seg[seg.index("_sz_msg = "):seg.index("if _sz_msg:")]
    assert "size_reap(" in sz and "not _force_settled" in sz
    cont = seg[seg.index("_cont_msg = "):seg.index("if _cont_msg:")]
    assert "_apply_progress_continuation(" in cont and "_force_settled" in cont


def test_recovery_after_wall_cap_tick_settles_bench_wall_cap(monkeypatch):
    j = job()
    tick(monkeypatch, j)                     # cap stops it: force_stop + wall_cap stamped
    assert q._settle_recovered_force_stop(j) is True
    assert (j["status"], j["terminal_reason"], j["pid"]) == ("failed", "bench_wall_cap", None)
    assert not j["force_stop"] and not j["wall_cap"]
