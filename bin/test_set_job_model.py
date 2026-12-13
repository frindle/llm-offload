"""`ollama-queue.py set-model <id> <model>` switches a pending/held job's model and refuses a running or finished one."""
import importlib.util
import json
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
_sp = importlib.util.spec_from_file_location("oq_set_model", HERE / "ollama-queue.py")
Q = importlib.util.module_from_spec(_sp)
_sp.loader.exec_module(Q)


@pytest.fixture
def put(tmp_path, monkeypatch):
    monkeypatch.setattr(Q, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(Q, "LOCK_PATH", tmp_path / "state.lock")

    def _put(*jobs):
        (tmp_path / "state.json").write_text(json.dumps({"jobs": list(jobs)}))
    _put.models = lambda: {j["id"]: j["model"] for j in json.loads((tmp_path / "state.json").read_text())["jobs"]}
    return _put


def test_pending_and_held_jobs_switch_model(put):
    put({"id": "a1", "label": "x-fix", "status": "pending", "model": "old-m"},
        {"id": "b2", "label": "y-fix", "status": Q.HOLD_STATUS, "model": "old-m"},
        {"id": "c3", "label": "z-fix", "status": "pending", "model": "old-m"})
    assert Q.set_job_model("a1", "new-m") == {"job": "a1", "from": "old-m", "to": "new-m"}
    Q.set_job_model("b2", "new-m")
    assert put.models() == {"a1": "new-m", "b2": "new-m", "c3": "old-m"}


def test_switch_clears_the_old_models_wait_record(put, tmp_path):
    put({"id": "a1", "label": "x-fix", "status": "pending", "model": "old-m", "mac_router": {"since": 1.0},
         "mac_router_last": {"mac": "m"}, "mac_router_pin_logged": True})
    Q.set_job_model("a1", "new-m")
    j = json.loads((tmp_path / "state.json").read_text())["jobs"][0]
    assert not {"mac_router", "mac_router_last", "mac_router_pin_logged"} & set(j)


def test_switch_clears_the_old_models_size_wait_marks(put, tmp_path):
    put({"id": "a1", "label": "x-fix", "status": "pending", "model": "old-m", "avoid_lanes": ["l1"],
         "size_rerouted": {"from": "l1"}})
    Q.set_job_model("a1", "new-m")
    j = json.loads((tmp_path / "state.json").read_text())["jobs"][0]
    assert not {"avoid_lanes", "size_rerouted"} & set(j)


@pytest.mark.parametrize("status", ["running", "done", "failed"])
def test_running_or_finished_job_is_refused_and_unchanged(put, status):
    put({"id": "a1", "label": "x-fix", "status": status, "model": "old-m"})
    with pytest.raises(Q.QueueActionError):
        Q.set_job_model("a1", "new-m")
    assert put.models() == {"a1": "old-m"}


def test_unknown_job_and_empty_model_are_refused(put):
    put({"id": "a1", "label": "x-fix", "status": "pending", "model": "old-m"})
    with pytest.raises(Q.QueueActionError):
        Q.set_job_model("zz", "new-m")
    with pytest.raises(Q.QueueActionError):
        Q.set_job_model("a1", " ")
    assert put.models() == {"a1": "old-m"}
