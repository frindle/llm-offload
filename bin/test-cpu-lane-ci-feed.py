#!/usr/bin/env python3
"""test-cpu-lane-ci-feed.py -- the CI feed fields of /api/cpu-lane (summary()): branch / workflow / job round-trip and
scrub, migration of a ci_runs table that lacks them, ci_active (queued/running, 2 h cut-off, order, 200 cap) and
ci_vms. A Store with a fake clock on a throwaway dir; fake repos only. Exit 0 = all pass."""
import os, sqlite3, sys, tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
os.environ["OLLAMA_QUEUE_NO_NOTIFY"] = "1"
RES = []


def check(name, got, want):
    ok = got == want
    RES.append(ok)
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else "\n     got=%r\n    want=%r" % (got, want)))


OLD_SCHEMA = """CREATE TABLE ci_runs(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, repo TEXT NOT NULL, run_id INTEGER, job_id INTEGER NOT NULL, state TEXT NOT NULL,
  started REAL, ended REAL, vm_seconds REAL, reason TEXT, runner_id TEXT, updated REAL NOT NULL, UNIQUE(repo, job_id));"""


def main():
    import cpu_lane
    tmp = Path(tempfile.mkdtemp(prefix="cpulane-feed-"))
    # 1. an old database (no label columns) migrates and keeps its rows
    old = tmp / "old"
    old.mkdir()
    db = sqlite3.connect(str(old / "jobs.sqlite"))
    db.executescript(OLD_SCHEMA)
    db.execute("INSERT INTO ci_runs(repo,run_id,job_id,state,updated) VALUES('example-org/example-repo',1,7,'queued',1000.0)")
    db.commit()
    db.close()
    now = [1000.0 + 60]
    st = cpu_lane.Store(old, clock=lambda: now[0])
    r = st.ci_rows()[0]
    check("migrate: old row reads empty labels", (r["job_id"], r["branch"], r["workflow"], r["job"]), (7, "", "", ""))
    cpu_lane.Store(old, clock=lambda: now[0])
    check("migrate: a second open is harmless", len(st.ci_rows()), 1)
    check("migrate: summary carries the new keys", sorted(k for k in st.summary() if k.startswith("ci")),
          ["ci", "ci_active", "ci_hosted", "ci_recent", "ci_vms"])

    # 2. fresh store: round-trip, scrub, trim
    now = [100000.0]
    st = cpu_lane.Store(tmp / "new", clock=lambda: now[0])
    base = dict(repo="example-org/example-repo", run_id=5, state="queued")
    ok, err = st.ci_report("r1", dict(base, job_id=1, branch="feature/x", workflow="CI", job="test (3.12)"))
    check("report: accepted", (ok, err), (True, ""))
    row = st.summary()["ci"][0]
    check("round-trip in ci", (row["branch"], row["workflow"], row["job"]), ("feature/x", "CI", "test (3.12)"))
    tok = "ghp_" + "A1b2C3d4E5f6G7h8I9j0"
    st.ci_report("r1", dict(base, job_id=2, branch="fix-" + tok, workflow="Build and test " * 10, job=12345))
    r2 = [r for r in st.summary()["ci"] if r["job_id"] == 2][0]
    check("scrub: token-shaped branch is cut", (tok in r2["branch"], "[cut]" in r2["branch"]), (False, True))
    check("trim: workflow 100 chars, non-string job is empty", (len(r2["workflow"]), r2["job"]), (100, ""))
    st.ci_report("r1", dict(base, job_id=3))
    check("missing -> empty", [(r["branch"], r["workflow"], r["job"]) for r in st.summary()["ci"] if r["job_id"] == 3],
          [("", "", "")])
    st.ci_report("r1", dict(base, job_id=1, state="running", started=99990.0))
    r1 = [r for r in st.summary()["ci"] if r["job_id"] == 1][0]
    check("update without labels keeps them", (r1["state"], r1["branch"], r1["job"]), ("running", "feature/x", "test (3.12)"))
    st.ci_report("r1", dict(base, job_id=1, state="running", branch="other"))
    check("update with a label replaces it", [r["branch"] for r in st.summary()["ci"] if r["job_id"] == 1], ["other"])

    # 3. ci_active and ci_vms
    now = [200000.0]
    st = cpu_lane.Store(tmp / "act", clock=lambda: now[0])
    st.set_runner_config(ci_max_vms=3)

    def put(job_id, state, age, started_age=None, **kw):
        t = now[0]
        now[0] = 200000.0 - age
        st.ci_report("r1", dict(base, job_id=job_id, state=state, started=None if started_age is None else 200000.0 - started_age, **kw))
        now[0] = t
    put(10, "queued", 600)
    put(11, "running", 300, started_age=3000)
    put(12, "queued", 100)
    put(13, "done", 50)
    put(14, "failed", 40)
    put(15, "booting", 30)
    put(16, "queued", 1900)                    # silent past CI_QUEUED_LIVE_S (3 runner heartbeats): a ghost
    put(17, "running", 7201, started_age=9000)  # running: the cut-off is timeout + 10 min (10 800 + 600 s), so still live
    put(18, "queued", 1799)                    # just inside
    put(19, "running", 11401)                  # past the running cut-off: stale
    put(20, "booting", 11401)                  # ditto, booting
    put(21, "queued", 90000)                   # older than 24 h: dropped from the stale count
    put(22, "running", 90000)
    s = st.summary()
    ids = [r["job_id"] for r in s["ci_active"]]
    check("ci_active: queued within 30 min, running/booting within timeout+10min, oldest first_seen first", ids, [17, 18, 10, 11, 12, 15])
    check("ci_active: same fields as ci", sorted(s["ci_active"][0]), sorted(s["ci"][0]))
    check("ci_vms numbers (booting counts as running; stale only within 24 h)", s["ci_vms"],
          {"max": 3, "running": 3, "queued": 3, "oldest_queued_s": 1799.0, "stale": 3})
    st.set_runner_config(ci_job_timeout_min=30)
    check("running cut-off follows ci_job_timeout_min but never below 2 h",
          [r["job_id"] for r in st.summary()["ci_active"] if r["state"] != "queued"], [11, 15])
    st.set_runner_config(ci_job_timeout_min=300)
    check("a longer timeout keeps a longer-running row live", 19 in [r["job_id"] for r in st.summary()["ci_active"]], True)
    st.set_runner_config(ci_job_timeout_min=180)
    check("ci: still the newest rows by update", [r["job_id"] for r in s["ci"]][:3], [15, 14, 13])
    st.set_runner_config(ci_max_vms=5)
    check("ci_vms.max follows the live config", st.summary()["ci_vms"]["max"], 5)
    st2 = cpu_lane.Store(tmp / "empty", clock=lambda: now[0])
    e = st2.summary()
    check("empty: no rows, oldest_queued_s null", (e["ci_active"], e["ci_vms"]),
          ([], {"max": 1, "running": 0, "queued": 0, "oldest_queued_s": None, "stale": 0}))

    # 4. the 200 cap (the store keeps CI_KEEP rows; ci_active shows the oldest 200)
    st3 = cpu_lane.Store(tmp / "cap", clock=lambda: now[0])
    for i in range(250):
        t = now[0]
        now[0] = 200000.0 - 1000 + i  # within CI_QUEUED_LIVE_S: a silent queued row older than that is a ghost
        st3.ci_report("r1", dict(base, job_id=1000 + i, state="queued"))
        now[0] = t
    s3 = st3.summary()
    check("cap: 200 rows, oldest first", (len(s3["ci_active"]), s3["ci_active"][0]["job_id"], s3["ci_active"][-1]["job_id"]),
          (200, 1000, 1199))
    check("cap: ci feed stays at CI_FEED", len(s3["ci"]), cpu_lane.CI_FEED)
    check("cap: ci_vms counts the shown rows", (s3["ci_vms"]["queued"], s3["ci_vms"]["stale"]), (200, 0))
    # 4b. ci_recent: finished rows survive 200 newer queued rows; capped at 20, newest first, labels masked
    st4 = cpu_lane.Store(tmp / "recent", clock=lambda: now[0])
    for i in range(25):
        now[0] = 300000.0 + i
        st4.ci_report("r1", dict(base, job_id=2000 + i, state=["done", "failed", "timeout", "refused", "running"][i % 5],
                                 branch="b-198.51.100.7" if i == 0 else "b"))
    for i in range(200):
        now[0] = 301000.0 + i
        st4.ci_report("r1", dict(base, job_id=3000 + i, state="queued"))
    s4 = st4.summary()
    check("ci_recent: finished rows despite 200 newer queued", all(r["state"] in ("done", "failed", "timeout", "refused") for r in s4["ci_recent"]) and len(s4["ci_recent"]), 20)
    check("ci_recent: newest first, no active", [r["job_id"] for r in s4["ci_recent"]][:3], [2023, 2022, 2021])
    check("ci: has no finished rows in the backlog", [r for r in s4["ci"] if r["state"] == "done"], [])
    check("ci_recent: public label masking", "198.51.100.7" in "".join(r["branch"] for r in st4.ci_recent(public=True)), False)
    # 4c. active order: first_seen, not update time; null first_seen falls back to updated
    st6 = cpu_lane.Store(tmp / "order", clock=lambda: now[0])
    now[0] = 400000.0
    st6.ci_report("r1", dict(base, job_id=1, state="queued"))
    now[0] = 400100.0
    st6.ci_report("r1", dict(base, job_id=2, state="queued"))
    now[0] = 400900.0
    st6.ci_report("r1", dict(base, job_id=1, state="queued"))     # re-post: updated newest, first_seen oldest
    check("ci_active: oldest waiting first despite re-post", [r["job_id"] for r in st6.ci_active()[0]], [1, 2])
    c6 = sqlite3.connect(str(tmp / "order" / "jobs.sqlite"))
    c6.execute("UPDATE ci_runs SET first_seen=NULL WHERE job_id=2")
    c6.execute("UPDATE ci_runs SET updated=399200.0 WHERE job_id=2")
    c6.commit()
    c6.close()
    check("ci_active: null first_seen falls back to updated", [r["job_id"] for r in st6.ci_active()[0]], [2, 1])
    # 5. first_seen: set on insert only; "oldest queued" counts from it
    now = [500000.0]
    st5 = cpu_lane.Store(tmp / "seen", clock=lambda: now[0])
    st5.ci_report("r1", dict(base, job_id=1, state="queued"))
    now[0] += 5000
    st5.ci_report("r2", dict(base, job_id=1, state="queued"))
    r = st5.ci_rows()[0]
    check("first_seen survives a re-report", (r["first_seen"], r["updated"]), (500000.0, 505000.0))
    check("oldest_queued_s counts from first_seen", st5.ci_active()[1]["oldest_queued_s"], 5000.0)
    now[0] += 1000                              # re-posted within a heartbeat window: live though first_seen is 6000 s ago
    st5.ci_report("r2", dict(base, job_id=1, state="queued"))
    check("a long wait re-posted stays active, not stale", (len(st5.ci_active()[0]), st5.ci_active()[1]["stale"]), (1, 0))
    st5.ci_report("r2", dict(base, job_id=1, state="running"))
    check("first_seen kept across states", st5.ci_rows()[0]["first_seen"], 500000.0)
    # 5b. a queued row the runner stopped re-posting (GitHub cancelled or finished it) drops out after CI_QUEUED_LIVE_S;
    # a running row keeps the longer job-timeout window
    st7 = cpu_lane.Store(tmp / "ghost", clock=lambda: now[0])
    now[0] = 700000.0
    st7.ci_report("r1", dict(base, job_id=1, state="queued"))
    st7.ci_report("r1", dict(base, job_id=2, state="running"))
    now[0] += cpu_lane.CI_QUEUED_LIVE_S - 60
    check("ghost: a queued row inside the heartbeat window is live", sorted(r["job_id"] for r in st7.ci_active()[0]), [1, 2])
    now[0] += 120
    act, vms = st7.ci_active()
    check("ghost: a silent queued row is stale, not queued", ([r["job_id"] for r in act], vms["queued"], vms["stale"]), ([2], 0, 1))
    check("ghost: the running row stays active", vms["running"], 1)
    st7.ci_report("r1", dict(base, job_id=1, state="queued"))
    check("ghost: a re-post brings it back", st7.ci_active()[1]["queued"], 1)
    check("migrate: an old row's first_seen falls back to updated", cpu_lane.Store(old, clock=lambda: now[0]).ci_rows()[0]["first_seen"], 1000.0)
    cols = [x[1] for x in sqlite3.connect(str(old / "jobs.sqlite")).execute("PRAGMA table_info(ci_runs)")]
    check("migrate: first_seen added once", cols.count("first_seen"), 1)

    # 6. public labels are scrubbed like the reason; the private path is untouched
    now = [600000.0]
    st6 = cpu_lane.Store(tmp / "pub", clock=lambda: now[0])
    lab = "fix-192.0.2.7-2001:db8::1"
    st6.ci_report("r1", dict(base, job_id=1, state="queued", branch=lab, workflow="w 192.0.2.8", job="j 2001:db8::5"))
    pub, prv = st6.summary()["ci"][0], st6.ci_rows()[0]
    check("private rows keep the label", (prv["branch"], prv["workflow"], prv["job"]), (lab, "w 192.0.2.8", "j 2001:db8::5"))
    check("public rows mask addresses in branch/workflow/job",
          ["192.0.2" in x or "db8" in x for x in (pub["branch"], pub["workflow"], pub["job"])], [False, False, False])
    check("public ci_active masks too", "192.0.2" in st6.summary()["ci_active"][0]["branch"], False)
    check("public label keeps the non-address part", pub["branch"].startswith("fix-"), True)

    # 7. repo names: '.' and '..' are not an owner or a name
    for rp in ("../x", "./x", "x/..", "x/.", "../.."):
        ok, _ = st6.ci_report("r1", dict(base, repo=rp, job_id=9))
        check("repo %r rejected" % rp, ok, False)
    check("repo with dots inside is fine", st6.ci_report("r1", dict(base, repo="a.b/c..d", job_id=9))[0], True)

    # 8. sha and hosted: stored, validated, hosted rows only in ci_hosted
    now = [700000.0]
    st8 = cpu_lane.Store(tmp / "hosted", clock=lambda: now[0])
    sha = "0123456789ab"
    check("sha/hosted accepted", st8.ci_report("r1", dict(base, job_id=1, sha=sha))[0], True)
    check("sha upper-case is stored lower", st8.ci_report("r1", dict(base, job_id=2, sha="ABCDEF1"))[0], True)
    for bad_sha in ("xyz", "g" * 12, "a" * 41, 5, "1; drop"):
        check("sha %r rejected" % (bad_sha,), st8.ci_report("r1", dict(base, job_id=3, sha=bad_sha))[0], False)
    check("hosted must be a bool", st8.ci_report("r1", dict(base, job_id=3, hosted=1))[0], False)
    check("hosted row accepted", st8.ci_report("r1", dict(base, job_id=10, sha=sha, hosted=True, state="running", started=699990.0))[0], True)
    st8.ci_report("r1", dict(base, job_id=11, hosted=True))
    sm = st8.summary()
    check("ci_active keeps only our rows, with sha", [(r["job_id"], r["sha"], r["hosted"]) for r in sm["ci_active"]],
          [(1, sha, False), (2, "abcdef1", False)])
    check("ci_hosted holds the hosted rows", sorted((r["job_id"], r["state"], r["hosted"]) for r in sm["ci_hosted"]),
          [(10, "running", True), (11, "queued", True)])
    check("ci_vms counts ours only", (sm["ci_vms"]["queued"], sm["ci_vms"]["running"]), (2, 0))
    st8.ci_report("r1", dict(base, job_id=10, state="done", hosted=True, ended=699999.0))
    sm = st8.summary()
    check("a finished hosted row leaves ci_hosted and the feed", ([r["job_id"] for r in sm["ci_hosted"]],
          10 in [r["job_id"] for r in sm["ci"]], 10 in [r["job_id"] for r in sm["ci_recent"]]), ([11], False, False))
    st8.ci_report("r1", dict(base, job_id=1, state="running"))
    check("an update without sha keeps it", [r["sha"] for r in st8.ci_rows() if r["job_id"] == 1], [sha])

    bad = RES.count(False)
    print("CPU_LANE_CI_FEED_TEST_OK" if not bad else "%d FAILED" % bad)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
