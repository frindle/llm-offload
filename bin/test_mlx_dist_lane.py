"""mlx-dist backend: lease backend selection, route with no token, fix-trial --endpoint skips the lane job. Fake data only."""
import argparse
import importlib.machinery
import importlib.util
import json
import os
import subprocess
import types
from pathlib import Path

import pytest

import bloom_pair as bp
import cluster_lease as cl

CFG = {"backend": "mlx-dist", "lease": {}, "huge": {"models": []},
       "mlx_dist": {"enabled": True, "models": {"devstral-2-123b": "Devstral-DIR"}}}


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("BPAIR_HOME", str(tmp_path))
    cl._CACHE.update(ids=set(), at=0.0)
    return tmp_path


def test_backend_default_is_bloom_mode():
    argv = cl.go_argv({"huge": {"models": []}}, "pair", "m1", exe_dir="/x")
    assert argv[1:] == ["/x/bloom-mode", "big", "--apply", "--model", "m1"]
    assert cl.go_argv({}, "solo", exe_dir="/x")[1:] == ["/x/bloom-mode", "solo", "--apply"]


def test_mlx_backend_up_and_down():
    up = cl.go_argv(CFG, "pair", "devstral-2-123b", exe_dir="/x")
    assert up[1:] == ["/x/mlx-dist", "up", "--model", "Devstral-DIR", "--json"]
    assert cl.go_argv(CFG, "solo", exe_dir="/x")[1:] == ["/x/mlx-dist", "down"]


def test_mlx_model_disabled_is_not_pair_only():
    off = {**CFG, "mlx_dist": {**CFG["mlx_dist"], "enabled": False}}
    assert cl.refresh_ids(off, 1.0, loader=lambda c, g: ["x"]) == set()
    cl._CACHE.update(ids=set(), at=0.0)
    assert cl.refresh_ids(CFG, 1.0, loader=lambda c, g: ["x"]) == {"devstral-2-123b"}


def test_hook_pair_uses_mlx_and_skips_autopilot(monkeypatch):
    seen = []
    monkeypatch.setattr(bp, "load_config", lambda: CFG)
    jobs = [{"status": "pending", "model": "devstral-2-123b", "enqueued_at": "2020-01-01T00:00:00+00:00"}] * 2
    d = cl.hook(jobs, now=1e9, mode="on", cfg={**CFG, "lease": dict(bp.DEFAULTS["lease"])}, spawn=seen.append,
                ids={"devstral-2-123b"}, ap=lambda: "enrolled")
    assert d["action"] == "pair" and seen[0][1:4] == [str(Path(cl._HERE) / "mlx-dist"), "up", "--model"]


def test_route_with_no_token(monkeypatch):
    monkeypatch.setattr(bp, "load_config", lambda: CFG)
    cl._CACHE.update(ids={"devstral-2-123b"}, at=1.0)
    rec = {"backend": "mlx-dist", "base_url": "http://127.0.0.1:8800/v1", "model": "default_model"}
    bp.api_save({**rec, "serves": "Devstral-DIR"})     # serves the declared dir: routed, called by the server's alias
    assert cl.route("devstral-2-123b", "on") == {"base": "http://127.0.0.1:8800", "api_key": "", "model": "default_model"}
    bp.api_save({**rec, "serves": "Other-DIR"})        # serves something else: no false match
    assert cl.route("devstral-2-123b", "on") is None


def test_route_off_when_no_api_record(monkeypatch):
    monkeypatch.setattr(bp, "load_config", lambda: CFG)
    cl._CACHE.update(ids={"devstral-2-123b"}, at=1.0)
    assert cl.route("devstral-2-123b", "on") is None and cl.route("devstral-2-123b", "off") is None


def _ft():
    here = os.path.dirname(os.path.abspath(__file__))
    l = importlib.machinery.SourceFileLoader("fix_trial_t", os.path.join(here, "fix-trial"))
    m = importlib.util.module_from_spec(importlib.util.spec_from_loader("fix_trial_t", l))
    l.exec_module(m)
    return m


def test_fix_trial_endpoint_skips_lane(tmp_path, monkeypatch):
    ft = _ft()
    calls = []
    monkeypatch.setattr(ft, "RUNS", tmp_path)
    monkeypatch.setattr(ft, "cases", lambda p: {"c1": {"id": "c1", "check_cmd": "true", "editable": ()}})
    monkeypatch.setattr(ft, "lane_up", lambda *a, **k: pytest.fail("lane_up must be skipped"))
    monkeypatch.setattr(ft, "lane_release", lambda *a, **k: pytest.fail("lane_release must be skipped"))
    monkeypatch.setattr(ft, "sync_harness", lambda: None)
    monkeypatch.setattr(ft, "endpoint_open", lambda u: (u, None))

    def sb(script, env=None, timeout=0):
        calls.append(env or {})
        return 0, "harness_rc=0 post_rc=0"
    monkeypatch.setattr(ft, "sb", sb)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: types.SimpleNamespace(returncode=0, stdout="", stderr=""))
    ns = argparse.Namespace(case="c1", setup="E", cases=None, model="devstral-2-123b", served_model="default_model", endpoint="http://h:1/v1",
                            turns=5, think=None, diagnose=False, harness_s=10, max_s=1, wait_s=1, cleanup=False)
    ft.cmd_run(ns)
    harness = [e for e in calls if "LANE_URL" in e][0]
    assert harness["LANE_URL"] == "http://h:1/v1" and harness["MODEL"] == "default_model"   # the server is called by its own id
    res = json.loads(next((tmp_path / "runs").glob("*/result.json")).read_text())
    assert res["model"] == "devstral-2-123b" and res["job"] == "endpoint"   # the board records --model


@pytest.mark.parametrize("still_running, verbs", [(False, ["cancel"]), (True, ["cancel"] * 12 + ["stop", "resolve", "clear-card"])])
def test_lane_release_stops_a_job_that_outlives_release(monkeypatch, still_running, verbs):
    ft, seen = _ft(), []
    monkeypatch.setattr(ft, "sb", lambda *a, **k: (0, ""))
    monkeypatch.setattr(ft.time, "sleep", lambda s: None)

    def run(argv, **k):
        seen.append(argv[2])
        busy = still_running and argv[2] == "cancel"
        return types.SimpleNamespace(returncode=busy, stdout="", stderr="a running job must be killed by pid" if busy else "")
    monkeypatch.setattr(subprocess, "run", run)
    ft.lane_release("http://h:1/v1", "t", "job1")
    assert seen == verbs

EXO = {"backend": "exo-window", "lease": {}, "huge": {"models": []},
       "exo_window": {"enabled": True, "models": {"big-model": "org/Big-Model-MLX-4bit"}}}


def test_exo_window_backend_up_down_and_ids():
    assert cl.go_argv(EXO, "pair", "big-model", exe_dir="/x")[1:] == ["/x/exo-window", "up", "--model", "org/Big-Model-MLX-4bit", "--json"]
    assert cl.go_argv(EXO, "solo", exe_dir="/x")[1:] == ["/x/exo-window", "down"]
    assert cl.refresh_ids(EXO, 1.0, loader=lambda c, g: ["x"]) == {"big-model"}
    cl._CACHE.update(ids=set(), at=0.0)
    assert cl.refresh_ids({**EXO, "exo_window": {**EXO["exo_window"], "enabled": False}}, 1.0, loader=lambda c, g: ["x"]) == set()


def test_exo_window_route_and_phase(monkeypatch):
    monkeypatch.setattr(bp, "load_config", lambda: EXO)
    cl._CACHE.update(ids={"big-model"}, at=1.0)
    rec = {"backend": "exo-window", "base_url": "http://127.0.0.1:52415/v1", "model": "org/Big-Model-MLX-4bit"}
    assert cl.mlx_phase(EXO, "solo") == "solo"
    bp.api_save({**rec, "serves": "org/Big-Model-MLX-4bit"})
    assert cl.mlx_phase(EXO, "solo") == "big"
    assert cl.route("big-model", "on") == {"base": "http://127.0.0.1:52415", "api_key": "", "model": "org/Big-Model-MLX-4bit"}
    assert cl.mlx_phase(CFG, "solo") == "solo"     # an exo record does not open an mlx-dist window
    bp.api_save({**rec, "serves": "org/Other"})
    assert cl.route("big-model", "on") is None
