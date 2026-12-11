"""API reads take no state flock; darkbloom status and ps are probed before the lock. Fake data, tmp dirs, no network."""
import importlib.machinery
import importlib.util
import json
import os
import threading
from pathlib import Path

import pytest

os.environ["DISPATCH_VERIFY_SANDBOX"] = "1"
os.environ["OLLAMA_QUEUE_NO_NOTIFY"] = "1"
_ld = importlib.machinery.SourceFileLoader("oq_lockless", str(Path(__file__).parent / "ollama-queue.py"))
q = importlib.util.module_from_spec(importlib.util.spec_from_loader("oq_lockless", _ld))
_ld.exec_module(q)


@pytest.fixture()
def state_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(q, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(q, "LOCK_PATH", tmp_path / "state.lock")
    (tmp_path / "state.json").write_text(json.dumps({"jobs": [{"id": "j1"}]}))
    return tmp_path


def _in_thread(fn, timeout=3.0):
    out = {}
    t = threading.Thread(target=lambda: out.update(v=fn()), daemon=True)
    t.start()
    t.join(timeout)
    return out, t.is_alive()


def test_read_only_does_not_block_while_another_holder_has_the_lock(state_dir):
    with q._Locked():
        out, hung = _in_thread(q._Locked.read_only)
    assert not hung and out["v"]["jobs"][0]["id"] == "j1"


def test_a_locking_reader_would_block(state_dir):
    # control: the old read path really is blocked by a holder (flock is per open file description, so a thread blocks)
    def old():
        with q._Locked() as lk:
            return lk.load()
    with q._Locked():
        out, hung = _in_thread(old, timeout=0.5)
        assert hung


def test_read_only_retries_a_file_that_does_not_parse_once(state_dir):
    p = q.STATE_PATH
    p.write_text('{"jobs": [')
    threading.Timer(0.1, lambda: p.write_text(json.dumps({"jobs": []}))).start()
    assert q._Locked.read_only() == {"jobs": []}
    assert p.exists()            # never quarantined


def test_read_only_missing_file_is_empty(state_dir):
    q.STATE_PATH.unlink()
    assert q._Locked.read_only() == {"jobs": []}


def test_cold_gate_under_the_lock_uses_the_primed_value_and_runs_no_subprocess(monkeypatch):
    class Boom:
        def cold_infeasible(self, m):
            raise AssertionError("darkbloom status must not run under the lock")
    cache = {"m": ("needs 30 GB, have 25", 0.0)}      # primed (stale by TTL, still the answer under the lock)
    monkeypatch.setattr(q, "_STATE_LOCK_DEPTH", 1)
    monkeypatch.setattr(q, "_darkbloom_coldgate_mod", lambda: Boom())
    assert q.darkbloom_cold_gate("m", now=10_000.0, cache=cache) == "needs 30 GB, have 25"
    assert q.darkbloom_cold_gate("other", now=10_000.0, cache=cache) is None


def test_cold_gate_outside_the_lock_still_computes(monkeypatch):
    class Ctl:
        def cold_infeasible(self, m):
            return {"reason": "short"}
    assert q.darkbloom_cold_gate("m", now=1.0, cache={}, ctl=Ctl()) == "short"


def test_lease_check_under_the_lock_reads_the_primed_ps_table_and_never_runs_ps(monkeypatch):
    def no_ps(*a, **k):
        raise AssertionError("ps must not run under the lock")
    monkeypatch.setattr(q, "_proc_table", no_ps)
    monkeypatch.setattr(q, "_STATE_LOCK_DEPTH", 1)
    now = 5_000.0
    q._PROC_TABLE_CACHE[:] = [now, {7: (1, "S"), 8: (7, "S")}]
    job = {"id": "j", "pid": 7, "runner": "bakeoff-runner.py", "log_path": "/nonexistent"}
    state = {"jobs": [job]}
    dead, _ = q._enforce_runner_leases(state, {7: ("lane", None, None)}, now, killer=lambda *a: None)
    assert dead == [] and "driver_dead" not in job             # pid 7 has a live child 8 in the primed table


def test_prime_proc_table_takes_ps_outside_the_lock_only(monkeypatch):
    calls = []
    monkeypatch.setattr(q, "_proc_table", lambda: calls.append(1) or {1: (0, "S")})
    q.prime_proc_table(now=1.0)
    assert calls == [1] and q._PROC_TABLE_CACHE[1] == {1: (0, "S")}
    monkeypatch.setattr(q, "_STATE_LOCK_DEPTH", 1)
    q.prime_proc_table(now=2.0)
    assert calls == [1]
