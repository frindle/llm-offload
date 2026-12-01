#!/usr/bin/env python3
"""Regression test: a committed bundle whose live rows can only run on lanes held by a job of ANOTHER bundle
that sits in an infra / provider-outage wait releases the other lanes (2026-11-30: newznab-tv-search-params-q36-t1,
one row pinned to studio-db, waited ~2 h behind ics-geo-escaped-comma-q36-t1 stuck in '[provider-outage] ... waiting
120s'; the idle Unraid lane held 143 plex-llm-backtest rows). Un-park: lane frees / occupant leaves the wait /
a row can launch. Bundle-to-completion holds in every other case.
Run: python3 test-bundle-lane-infra-park.py      prints ALL PASS
"""
import importlib.util
import os
import sys
import time
from importlib.machinery import SourceFileLoader
from pathlib import Path

QUEUE = Path(os.environ.get("QUEUE_SRC") or Path(__file__).resolve().parent / "ollama-queue.py")
FAILS = []


def check(name, got, want):
    ok = got == want
    print(("ok  " if ok else "FAIL") + f": {name}" + ("" if ok else f"  (got {got!r}, want {want!r})"))
    if not ok:
        FAILS.append(name)


def main():
    sys.argv = ["x"]
    loader = SourceFileLoader("q_lip", str(QUEUE))
    spec = importlib.util.spec_from_loader("q_lip", loader)
    q = importlib.util.module_from_spec(spec)
    loader.exec_module(q)
    pk = lambda j: j.get("bundle")
    now = time.time()
    OUT = "[provider-outage] unavailable (InternalServerError); waiting 120s"
    logs = {"occ": OUT}
    occ_wait = lambda j: q.running_infra_wait(j, now, tail=logs.get(j["id"], "[worker] step 3"), mtime=now - 30)

    C = "newznab"
    row = {"id": "81c8", "bundle": C, "label": "c", "status": "pending", "host_pref": "studio-db"}
    occ = {"id": "occ", "bundle": "ics", "label": "ics-geo", "status": "running", "lane": "studio-db"}
    plex = [{"id": "p%d" % i, "bundle": "plex", "label": "p", "status": "pending", "host_pref": "unraid"} for i in range(3)]
    jobs = [row, occ] + plex

    def S(jobs_, key=C):
        li = lambda r: q.lane_infra_occupied(r, jobs_, key, pk, occupant_wait=occ_wait)
        return q.bundle_commit_status(key, jobs_, pk, now=now, lane_infra=li)

    st = S(jobs)
    check("pinned row behind an infra-waiting occupant -> waiting, not moving", (st[0], st[2]), ("waiting", False))
    check("reason names lane and occupant", "studio-db / occ (ics-geo)" in st[1], True)
    check("without lane_infra the old answer stands", q.bundle_commit_status(C, jobs, pk, now=now)[0::2], ("working", True))

    # commitment: C parks cpu_wait, plex commits in the same tick (the other bundle's row is admitted)
    parked = {}
    commit = {"key": C, "since": now - 600, "empty_since": None, "idle_since": None}
    c2, ev = q.bundle_commit_step(commit, parked, None, ["plex"], lambda k: S(jobs, k) if k == C else ("working", "x", True),
                                  now, skip_grace=lambda k: True)
    check("other bundle commits, C parked cpu_wait",
          ((c2 or {}).get("key"), (parked.get(C) or {}).get("kind")), ("plex", "cpu_wait"))

    # un-park cases
    logs["occ"] = "[worker] step 4 done"
    check("occupant left the infra wait -> working", S(jobs)[0::2], ("working", True))
    check("stale log (older than the fresh window) is not a wait",
          q.running_infra_wait(occ, now, tail=OUT, mtime=now - q.RUNNING_INFRA_FRESH_S - 5), None)
    logs["occ"] = OUT
    check("lane freed -> working", S([row] + plex)[0::2], ("working", True))
    check("occupant belongs to the bundle itself -> working (it is running)",
          S([row, dict(occ, bundle=C)])[0::2], ("working", True))
    check("one row can launch (unraid pref, free lane) -> working",
          S(jobs + [{"id": "u", "bundle": C, "label": "u", "status": "pending", "host_pref": "unraid"}])[0::2],
          ("working", True))
    check("an auto row has two lanes; unraid free -> working",
          S([dict(row, host_pref="auto"), occ])[0::2], ("working", True))
    check("a running row of the bundle -> working", S(jobs + [{"id": "r", "bundle": C, "status": "running", "lane": "unraid"}])[0::2],
          ("working", True))
    check("live driver -> working", q.bundle_commit_status(C, jobs, pk, now=now, chain={"driver_live": True},
          lane_infra=lambda r: "x")[0::2], ("working", True))
    boom = lambda r: (_ for _ in ()).throw(RuntimeError("x"))
    check("a raising lane_infra counts as live work", q.bundle_commit_status(C, jobs, pk, now=now, lane_infra=boom)[0::2],
          ("working", True))
    check("running_infra_wait: a non-outage last line is None", occ_wait(dict(occ, id="zz")), None)

    print("ALL PASS" if not FAILS else f"FAILED: {FAILS}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
