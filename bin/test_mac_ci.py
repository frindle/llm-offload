#!/usr/bin/env python3
"""Self-check of mac-ci.py: which jobs it takes, and that the Sandbox is only resumed after our own pause."""
import importlib.util
import pathlib
import tempfile
import time

spec = importlib.util.spec_from_file_location("mac_ci", pathlib.Path(__file__).with_name("mac-ci.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

RUN = {"id": 1, "event": "workflow_dispatch", "head_repository": {"full_name": "me/Repo"}}
JOB = {"status": "queued", "labels": ["self-hosted", "macOS", "ARM64", "ingen"], "created_at": "2", "name": "late"}
assert m.ours("me/repo", RUN, JOB)
assert m.ours("me/repo", RUN, {**JOB, "labels": ["self-hosted", "ingen"]})
assert not m.ours("me/repo", RUN, {**JOB, "status": "in_progress"})
assert not m.ours("me/repo", RUN, {**JOB, "labels": ["self-hosted", "macOS", "ARM64"]})
assert not m.ours("me/repo", RUN, {**JOB, "labels": JOB["labels"] + ["gpu"]})
assert not m.ours("me/repo", {**RUN, "head_repository": {"full_name": "other/repo"}}, JOB)
assert not m.ours("me/repo", {**RUN, "head_repository": None}, JOB)
assert not m.ours("me/repo", {**RUN, "event": "pull_request_target"}, JOB)

# the oldest job of all private repos comes first; a public repo is never looked at
PRIVATE = {"me/repo": True, "me/public": False}


def fake_gh(path, *a):
    repo = "/".join(path.split("/")[1:3])
    if path.count("/") == 2:
        return {"private": PRIVATE[repo]}
    assert PRIVATE[repo], "looked for jobs in a public repo"
    if "/jobs" in path:
        return {"jobs": [JOB, {**JOB, "created_at": "1", "name": "early"}]}
    return {"workflow_runs": [RUN] if "status=queued" in path else []}


m.gh, m.log = fake_gh, lambda msg: None
assert m.next_job(["me/public", "me/repo"]) == ("me/repo", "early")
assert m.next_job(["me/public"]) is None

with tempfile.TemporaryDirectory() as d:
    m.STATE = pathlib.Path(d)
    m.PAUSED, m.FAILED = m.STATE / "p", m.STATE / "f"
    calls, mode = [], ["accepting"]

    def fake_run(*argv, **kw):
        calls.append(argv)
        if argv[:2] == ("darkbloom", "sandbox"):
            mode[0] = "paused" if argv[2] == "pause" else "accepting"
        return ""

    m.run, m.sandbox, m.drop_vm = fake_run, lambda: (mode[0], 0), lambda: None
    verbs = lambda: [a[2] for a in calls if a[0] == "darkbloom"]
    m.sandbox_pause(); m.sandbox_resume()
    assert verbs() == ["pause", "resume"] and mode == ["accepting"]
    calls.clear(); mode[0] = "paused"                 # paused by someone else: stays paused
    m.sandbox_pause(); m.sandbox_resume()
    assert verbs() == [] and mode == ["paused"]

    # a VM that fails: Sandbox resumed, one alert, and no new try until RETRY_AFTER_S has passed
    calls.clear(); mode[0] = "accepting"
    jobs = [("me/repo", "early")]
    m.next_job, m.memory_ok, m.sys.argv = lambda repos: jobs[0], lambda: True, ["mac-ci.py"]

    def broken(*job):
        raise RuntimeError("no VM")

    m.run_job = broken
    m.main(); m.main()
    assert verbs() == ["pause", "resume"] and mode == ["accepting"]
    assert sum("notify-operator" in str(a[1]) for a in calls) == 1
    m.os.utime(m.FAILED, (0, time.time() - m.RETRY_AFTER_S - 1))
    m.main()
    assert verbs() == ["pause", "resume"] * 2
print("OK")
