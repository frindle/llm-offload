#!/usr/bin/env python3
"""gate-on-complete.review_rows reads run.json (verdict + anchor), so a claim holding a pipe cannot drop a row and a
removed-line anchor keeps its side; review_extras folds in a repo's .local-review.json; review-post.state_for maps verdicts."""
import importlib.util, json, os, sys, tempfile
from pathlib import Path

os.environ["GATE_TEST_MODE"] = "1"
here = Path(__file__).resolve().parent
sp = importlib.util.spec_from_file_location("g", here / "gate-on-complete.py")
g = importlib.util.module_from_spec(sp); sp.loader.exec_module(g)
sp = importlib.util.spec_from_file_location("p", here / "review-post.py")
p = importlib.util.module_from_spec(sp); sp.loader.exec_module(p)
bad = []
def ok(n, c):
    print(f"  {'ok  ' if c else 'FAIL'} {n}"); c or bad.append(n)

with tempfile.TemporaryDirectory() as d:
    d = Path(d)
    run = {"verdict": "FAIL", "findings": [
        {"path": "a.py", "anchor": "a.py:12 (removed)", "severity": "high", "verdict": "REAL_DEFECT", "claim": "guard | removed\nnow"},
        {"path": "b.py", "anchor": "b.py:7", "severity": "medium", "verdict": "UNSURE", "claim": "maybe"},
        {"path": "c.py", "anchor": "c.py", "severity": "low", "verdict": "NOT_A_DEFECT", "claim": "no"}]}
    (d / "run.json").write_text(json.dumps(run))
    v, rows = g.review_rows(d / "report.md", "## VERDICT: PASS\n")
    ok("verdict from run.json", v == "FAIL")
    ok("two rows, NOT_A_DEFECT left out", [r["file"] for r in rows] == ["a.py", "b.py"])
    ok("removed anchor keeps side and old line", rows[0]["removed"] and rows[0]["line"] == 12)
    ok("pipe and newline survive", rows[0]["what"] == "guard | removed now")
    ok("UNSURE is uncertain", rows[1]["uncertain"] and rows[1]["line"] == 7)
    (d / "run.json").write_text("{}")
    v, rows = g.review_rows(d / "report.md", "## VERDICT: PASS WITH CAVEATS\n| 1 | HIGH | `x.py:3` | claim |\n")
    ok("fallback parses report.md", v == "PASS WITH CAVEATS" and rows[0]["file"] == "x.py" and rows[0]["line"] == 3)
    (d / ".local-review.json").write_text(json.dumps({"ignore": ["docs/*"], "rules": "no fixtures", "enabled": False}))
    x = g.review_extras(str(d))
    ok("repo config: ignore + rules, enabled not copied", x.get("ignore") == ["docs/*"] and x.get("_rules") == "no fixtures" and "enabled" not in x)
    ok("gate path: base \"\" ignores the worktree file", "ignore" not in g.review_extras(str(d), ""))
ok("missing repo: no crash", isinstance(g.review_extras("/nonexistent-x"), dict))

hi = {"severity": "high", "verdict": "UNSURE"}
ok("PASS -> success", p.state_for({"verdict": "PASS", "findings": []}) == "success")
ok("caveats with a high finding -> pending", p.state_for({"verdict": "PASS WITH CAVEATS", "findings": [hi]}) == "pending")
ok("UNPROVEN -> pending", p.state_for({"verdict": "UNPROVEN", "findings": []}) == "pending")
ok("FAIL -> failure", p.state_for({"verdict": "FAIL", "findings": []}) == "failure")

# remote queue: review_remote ships task.json's diff as a tree (repo/base dropped), and unpacks work/ into OUT
import tarfile
sp = importlib.util.spec_from_file_location("rr", here / "review_remote.py")
rr = importlib.util.module_from_spec(sp); sp.loader.exec_module(rr)
with tempfile.TemporaryDirectory() as td:
    out = Path(td); (out / "change.diff").write_text("+x\n")
    (out / "task.json").write_text(json.dumps({"mode": "review", "diff": str(out / "change.diff"), "repo": "/Users/x/r", "base": "HEAD"}))
    seen = {}
    def fake_upload(base, headers, pkg):
        with tarfile.open(pkg) as tf:
            seen["names"] = tf.getnames(); seen["spec"] = json.load(tf.extractfile("spec.json")); seen["man"] = json.load(tf.extractfile("manifest.json"))
        return {"id": "abc123"}
    def fake_fetch(base, headers, jid, dest):
        (Path(dest) / "work").mkdir(); (Path(dest) / "work" / "run.json").write_text('{"verdict": "PASS"}')
    rr.QR.upload, rr.QR.fetch_result = fake_upload, fake_fetch
    jid = rr.submit(str(out), "m", "auto", "review-t")
    ok("submit returns the job id", jid == "abc123")
    ok("runner and diff ref shipped", seen["man"]["runner"] == "code-review-agent.py" and any(r["path"] == ["diff"] for r in seen["man"]["refs"]))
    ok("repo/base not sent", "repo" not in seen["spec"] and "base" not in seen["spec"])
    rr.fetch(str(out), jid)
    ok("run.json lands in OUT", (out / "run.json").read_text() == '{"verdict": "PASS"}')
print("FAILED:", bad) if bad else print("all ok")
sys.exit(1 if bad else 0)
