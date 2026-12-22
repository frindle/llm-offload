"""runner_dash.runner_status against a fake runner state dir. Run on claude-sandbox: python3 test-runner-dash.py"""
import os, sys, tempfile, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import runner_dash

d = tempfile.mkdtemp()
os.makedirs(d + "/state"); os.makedirs(d + "/snap/abc/jobs")
now = time.time()
def w(p, t): open(d + "/" + p, "w").write(t)
w("state/head", "abc\n"); w("state/running", "123 %d\n" % now)  # runner's own files: not jobs
w("state/0001-a.done", "0 abc\n"); w("state/0002-b.done", "1 abc\n"); w("state/old-style.done", "0 abc\n")
w("state/0003-c.running", "99 abc ops %d 99 boot 1 go\n" % (now - 30))
for j, hdr in (("0001-a", ""), ("0002-b", ""), ("0003-c", "# lane: ops\n"), ("0004-d", "#!/bin/bash\n# lane: ops\n"),
               ("0005-e", "#!/bin/bash\n"), ("0006-f", ""), ("old-style", "")):
    w("snap/abc/jobs/%s.sh" % j, hdr)
w("state/0006-f.blocked", "x")
r = runner_dash.runner_status(d, now)
assert r["enabled"] and r["held"] == "" and r["lanes_running"] == 1, r
assert [x["job"] for x in r["running"]] == ["0003-c"] and r["running"][0]["lane"] == "ops" and r["running"][0]["running_s"] == 30, r
assert [(p["job"], p["lane"], p["blocked"]) for p in r["pending"]] == [
    ("0004-d", "ops", False), ("0005-e", "main", False), ("0006-f", "main", True)], r["pending"]
assert [(x["job"], x["rc"]) for x in r["recent"]] == [("0002-b", 1), ("0001-a", 0), ("old-style", 0)], r["recent"]
w("state/lanes.held", "2\n")
assert runner_dash.runner_status(d, now)["held"] == "2"
os.remove(d + "/state/head")  # no verified head yet: nothing pending, no crash
assert runner_dash.runner_status(d, now)["pending"] == []
assert runner_dash.runner_status(d + "/nope") == {"enabled": False}
os.environ["RUNNER_DIR"] = d   # a host path in the container env must not move where it looks
assert runner_dash.runner_status() == {"enabled": False}
print("ok")
