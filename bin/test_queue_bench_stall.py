"""Bakeoff rows: stop on no step progress (BAKEOFF_STALL_S), not on a fixed wall cap (owner 12-14)."""
import importlib.machinery, importlib.util, os, tempfile
from datetime import datetime, timezone
from pathlib import Path

os.environ["DISPATCH_VERIFY_SANDBOX"] = "1"
os.environ["OLLAMA_QUEUE_NO_NOTIFY"] = "1"
_ld = importlib.machinery.SourceFileLoader("oq_stall", str(Path(__file__).parent / "ollama-queue.py"))
q = importlib.util.module_from_spec(importlib.util.spec_from_loader("oq_stall", _ld))
_ld.exec_module(q)
T0 = 1_700_000_000.0


def mk(tmp, label="bakeoff-x", ago=5000, steps=3, **kw):
    lp = Path(tmp) / "l.log"
    lp.write_text("".join(f"[mini-runner] step {i}: 1 in / 2 out\n" for i in range(steps)))
    j = {"id": "j1", "label": label, "status": "running", "pid": 7, "log_path": str(lp),
         "launched_at": datetime.fromtimestamp(T0 - ago, timezone.utc).isoformat()}
    j.update(kw)
    return j, lp


def test_progressing_job_past_20_min_not_stopped(tmp_path):
    j, lp = mk(tmp_path)
    assert q.bench_wall_cap_due(j, now=T0) is False and q.bench_stall_due(j, now=T0, env={}) is False
    with open(lp, "a") as f:
        f.write("[mini-runner] step 9: 1 in / 2 out\n")
    assert q.bench_stall_due(j, now=T0 + 500, env={}) is False      # advanced: clock restarts at T0+500
    assert q.bench_stall_due(j, now=T0 + 1000, env={}) is False     # 500s since the advance


def test_no_advance_for_stall_s_is_stopped_with_bench_stalled(tmp_path, monkeypatch):
    j, _ = mk(tmp_path)
    sent = []
    monkeypatch.setattr(q.os, "kill", lambda pid, sig: sent.append(pid))
    assert q.bench_wall_cap_tick({"jobs": [j]}, now=T0, env={}) is False   # first sight stamps the token
    assert q.bench_wall_cap_tick({"jobs": [j]}, now=T0 + 601, env={}) is True
    assert sent == [7] and q.force_stop_terminal_reason(j) == "bench_stalled"
    assert q.classify_failure("bench_stalled", "")[0] == "harness"


def test_a_cluster_model_gets_three_times_as_long(tmp_path, monkeypatch):
    j, _ = mk(tmp_path)
    monkeypatch.setattr(q, "cluster_pair_only", lambda m: True)
    assert q.bench_stall_due(j, now=T0, env={}) is False
    assert q.bench_stall_due(j, now=T0 + 1799, env={}) is False
    assert q.bench_stall_due(j, now=T0 + 1801, env={}) is True


def test_stall_off_with_zero(tmp_path):
    j, _ = mk(tmp_path)
    q.bench_stall_due(j, now=T0, env={"BAKEOFF_STALL_S": "0"})
    assert q.bench_stall_due(j, now=T0 + 99999, env={"BAKEOFF_STALL_S": "0"}) is False


def test_explicit_max_wall_s_still_honored(tmp_path):
    j, _ = mk(tmp_path, ago=100, max_wall_s=50)
    assert q.bench_wall_cap_due(j, now=T0) is True
    assert q.bench_stall_due(j, now=T0 + 99999, env={}) is False    # the explicit cap owns it


def test_non_bakeoff_unchanged(tmp_path):
    j, _ = mk(tmp_path, label="work-x")
    q.bench_stall_due(j, now=T0, env={})
    assert q.bench_stall_due(j, now=T0 + 99999, env={}) is False
    assert q.bench_wall_cap_due(j, now=T0 + 99999) is False


def test_default_wall_cap_off_for_bakeoff(tmp_path):
    j, _ = mk(tmp_path)
    assert q.bench_wall_cap_for_launch(j, {}) == 0
    assert q.bench_wall_cap_for_launch(j, {"BAKEOFF_JOB_MAX_S": "300"}) == 300   # explicit env still works


def test_mini_runner_drops_wall_for_bakeoff():
    src = Path(__file__).with_name("mini-swe-runner.py").read_text()
    assert 'os.environ.get("MINI_NO_WALL") == "1"' in src
    assert '_env["MINI_NO_WALL"] = "1"' in Path(__file__).with_name("ollama-queue.py").read_text()
