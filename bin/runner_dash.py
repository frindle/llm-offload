"""Read-only view of a job runner's state for the queue dashboard (GET /api/runner).

Only RUNNER_DIR/state and RUNNER_DIR/snap are mounted, at /runner (read-only; never the runner's keys). state/<job>.done =
"<rc> <sha>", state/<job>.running = "<pid> <sha> <lane> <start epoch> ... <phase>", state/<job>.blocked,
state/head = the verified head, state/lanes.held = lanes live while the resource gate holds the rest;
snap/<head>/jobs/*.sh (lane from a "# lane: <name>" header in the first 10 lines, none = main).
Returns names, lanes, rc and times only: never job output.
"""
import os
import re
import time

RECENT = 15
LANE_RE = re.compile(r"^#\s*lane:\s*([a-z0-9-]{1,24})\s*$")


def _read(p):
    try:
        with open(p, errors="replace") as f:
            return f.read(4096)
    except OSError:
        return ""


def _lane(path):
    try:
        with open(path, errors="replace") as f:
            for _ in range(10):
                m = LANE_RE.match(f.readline().strip())
                if m:
                    return m.group(1)
    except OSError:
        pass
    return "main"


def _num(job):
    m = re.match(r"\d+", job)
    return int(m.group()) if m else -1


def runner_status(d=None, now=None):
    d = d or "/runner"   # not $RUNNER_DIR: compose passes .env into the container, and there it is the host path
    now = now or time.time()
    st = os.path.join(d, "state")
    if not os.path.isdir(st):
        return {"enabled": False}
    done, running = set(), []
    for n in os.listdir(st):
        job, _, ext = n.rpartition(".")
        if not job:  # state/running, state/head: the runner's own files
            continue
        if ext == "done":
            done.add(job)
        elif ext == "running":
            f = _read(os.path.join(st, n)).split()
            try:
                start = float(f[3])
            except (IndexError, ValueError):
                start = None
            running.append({"job": job, "lane": f[2] if len(f) > 2 else "main",
                            "running_s": int(now - start) if start else None,
                            "phase": f[7] if len(f) > 7 else ""})
    run_names = {r["job"] for r in running}
    jd = os.path.join(d, "snap", _read(os.path.join(st, "head")).strip() or "none", "jobs")
    pending = []
    try:
        for fn in sorted(os.listdir(jd)):
            job = fn[:-3] if fn.endswith(".sh") else ""
            if job and job not in done and job not in run_names:
                pending.append({"job": job, "lane": _lane(os.path.join(jd, fn)),
                                "blocked": os.path.exists(os.path.join(st, job + ".blocked"))})
    except OSError:
        pass
    recent = []
    for job in sorted(done, key=lambda j: (_num(j), j), reverse=True)[:RECENT]:  # highest numbers = newest; reads 15 files, not thousands
        p = os.path.join(st, job + ".done")
        try:
            recent.append({"job": job, "rc": int(_read(p).split()[0]), "ago_s": int(now - os.path.getmtime(p))})
        except (IndexError, ValueError, OSError):
            pass
    return {"enabled": True, "held": _read(os.path.join(st, "lanes.held")).strip()[:8],
            "lanes_running": len({r["lane"] for r in running}),
            "running": sorted(running, key=lambda r: r["job"]), "pending": pending, "recent": recent}
