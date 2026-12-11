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
