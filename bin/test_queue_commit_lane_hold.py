"""Lane-scoped commitment hold (owner rule 2026-12-10). Pure functions only; no queue state, no network."""
import importlib.machinery
import importlib.util
import os
from pathlib import Path

os.environ["DISPATCH_VERIFY_SANDBOX"] = "1"
os.environ["OLLAMA_QUEUE_NO_NOTIFY"] = "1"
_ld = importlib.machinery.SourceFileLoader("oq_lane_hold", str(Path(__file__).parent / "ollama-queue.py"))
q = importlib.util.module_from_spec(importlib.util.spec_from_loader("oq_lane_hold", _ld))
_ld.exec_module(q)

pk = lambda j: j.get("bundle")
A_JOB = {"id": "a1", "bundle": "A", "status": "running", "lane": "laneA"}
B_JOB = {"id": "b1", "bundle": "B", "status": "pending"}


def skips(job, job_lanes, commit_lanes):
    return q.focus_skips_job(job, pk(job), "A", True, "A", set(), None, None,
                             job_lanes=job_lanes, commit_lanes=commit_lanes)


def footprint(jobs, cand):
    return q.commit_footprint_lanes(jobs, "A", pk, lambda j: j["lane"], lambda j: cand[j["id"]])


def test_footprint_is_running_lane_plus_pending_candidates():
    jobs = [A_JOB, {"id": "a2", "bundle": "A", "status": "pending"}, B_JOB]
    assert footprint(jobs, {"a2": ["laneC"]}) == {"laneA", "laneC"}


def test_footprint_unknown_holds_everything():
    assert footprint([{"id": "a2", "bundle": "A", "status": "pending"}], {}) is None


def test_committed_bundle_on_lane_a_does_not_block_a_job_only_lane_b_can_run():
    assert skips(B_JOB, ["laneB"], {"laneA"}) is False


def test_committed_bundle_on_lane_a_still_blocks_a_competing_job_on_lane_a():
    assert skips(B_JOB, ["laneA"], {"laneA"}) is True


def test_job_with_both_lanes_passes_so_the_loop_can_narrow_it_to_lane_b():
    assert skips(B_JOB, ["laneA", "laneB"], {"laneA"}) is False


def test_without_lane_facts_the_old_global_hold_applies():
    assert skips(B_JOB, ["laneB"], None) is True
    assert skips(B_JOB, None, {"laneA"}) is True


def _bo(job, label):
    return dict(job, label=label)


def _skip_bo(job, commit_bakeoff):
    return q.focus_skips_job(job, pk(job), "A", True, "A", set(), None, None,
                             job_lanes=["laneA"], commit_lanes={"laneA"}, commit_bakeoff=commit_bakeoff)


def test_bakeoff_not_held_by_bakeoff_commitment():
    assert _skip_bo(_bo(B_JOB, "bakeoff-x"), True) is False


def test_bakeoff_still_held_by_non_bakeoff_commitment():
    assert _skip_bo(_bo(B_JOB, "bakeoff-x"), False) is True


def test_non_bakeoff_still_held_by_bakeoff_commitment():
    assert _skip_bo(_bo(B_JOB, "work-x"), True) is True


# ---- B: lane sharing ----
_ST = {"unfinished": 0, "usable_gb": 100.0, "default_cap": 4}
_CFG = {"same_model_slots": 1, "reserve_gb": 3.0}


def _slot(job_bo, run_bo, cfg=_CFG, st=_ST, resident=("m",), kv=2.0):
    q.darkbloom_slot_cap_known = lambda st, m: st.get("default_cap")   # avoid the worker import
    job = {"model": "m", "bakeoff": job_bo, "no_speed_source": job_bo}
    run = [{"id": "r", "model": "m", "bakeoff": run_bo, "no_speed_source": run_bo}]
    guard = {"levels": {}, "baselines": {}, "hold": {}, "live": {}}
    return q.same_model_slot_decision(job, run, cfg, "L", st, kv, resident=set(resident), guard=guard)[0]


def test_bakeoff_pair_shares_at_default_slots():
    assert _slot(True, True) is True


def test_non_bakeoff_limit_unchanged():
    assert _slot(False, False) is False
    assert _slot(True, False) is False
    assert _slot(False, True) is False


def test_bakeoff_share_still_needs_residency_and_headroom():
    assert _slot(True, True, resident=()) is False
    assert _slot(True, True, kv=None) is False
    assert _slot(True, True, st=dict(_ST, usable_gb=None)) is False


def test_busy_candidate_bakeoff_pair():
    jobs = [{"status": "running", "lane": "http://x", "label": "bakeoff-a"}]
    lane = "L"
    q_ext = q._extra_lane_route
    q._extra_lane_route = lambda u: object()
    q._lane_name = lambda u: "L"
    try:
        assert q.same_model_busy_candidate({"label": "bakeoff-b"}, "http://x", lane, jobs, _CFG) is True
        assert q.same_model_busy_candidate({"label": "other"}, "http://x", lane, jobs, _CFG) is False
    finally:
        q._extra_lane_route = q_ext


def test_default_same_model_slots_is_two():
    assert q.SLOT_CONFIG_DEFAULT["same_model_slots"] == 2


def test_non_bakeoff_second_job_refused_when_headroom_unknown_at_default():
    cfg = {"same_model_slots": q.SLOT_CONFIG_DEFAULT["same_model_slots"], "reserve_gb": 3.0}
    assert _slot(False, False, cfg=cfg, st=dict(_ST, usable_gb=None)) is False


# ---- MAC_ROUTER rows: the hold sees the router's Macs (a free peer Mac lets the row past a commitment on Ingen) ----
def _macs(peer_fresh=True, peer_private=False):
    return [{"name": "local", "lane": "laneA", "fresh": True, "takes_private": True},
            {"name": "peer", "lane": "laneB", "fresh": peer_fresh, "takes_private": peer_private}]


def test_router_hold_lanes_are_the_fresh_macs():
    assert q.router_hold_lanes(_macs(), False) == ["laneA", "laneB"]
    assert q.router_hold_lanes(_macs(peer_fresh=False), False) == ["laneA"]
    assert q.router_hold_lanes(_macs(), True) == ["laneA"]                     # private row: peer lacks private_ok
    assert q.router_hold_lanes(_macs(peer_private=True), True) == ["laneA", "laneB"]
    assert q.router_hold_lanes(None, False) == []


def test_router_row_passes_a_commitment_on_ingen_only_with_a_free_peer():
    assert skips(B_JOB, ["laneA"] + q.router_hold_lanes(_macs(), False), {"laneA"}) is False
    assert skips(B_JOB, ["laneA"] + q.router_hold_lanes(_macs(peer_fresh=False), False), {"laneA"}) is True


def test_launch_loop_lets_the_router_narrow_and_strips_held_lanes_after_it():
    src = (Path(__file__).parent / "ollama-queue.py").read_text()
    i = src.index("router_hold_lanes(_mr_macs(job")
    j = src.index("if _commit_narrow and not (_mr_enabled() and _mr_eligible(job)):", i)
    k = src.index("_mac_router_step(job, state, _lanes_try,", j)
    src.index("_lanes_try = [u for u in _lanes_try if _lane_name(u) not in _commit_lanes]\n                    if _commit_narrow and not _lanes_try:", k)
