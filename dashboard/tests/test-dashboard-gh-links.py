#!/usr/bin/env python3
"""Bundle cards named after GitHub work (issue-<repo>-<n>, ci-triage-<repo>-<run>) link to it; other names get no link,
and a name with characters outside a repo slug never reaches the href. Runs the page's own function under node."""
import importlib.util, json, os, re, subprocess, sys, tempfile
from importlib.machinery import SourceFileLoader
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src" / "ollama-queue-api.py"
home = tempfile.mkdtemp(prefix="dash-gh-")
real_bin = os.environ.get("OLLAMA_PIPELINE_BIN", str(Path(os.environ["HOME"]) / "bin"))
os.environ["HOME"] = home
os.symlink(real_bin, os.path.join(home, "bin"))
ld = SourceFileLoader("qapi_gh", str(SRC))
m = importlib.util.module_from_spec(importlib.util.spec_from_loader("qapi_gh", ld))
ld.exec_module(m)
html = m.FRONTEND_HTML
fn = re.search(r"^function bundleGhLinks\(.*?\n}\n", html, re.S | re.M).group(0)
owner = re.search(r"^const GH_OWNER = .*$", html, re.M).group(0)
cases = ["issue-resell-tracker-560", "ci-triage-resell-tracker-extension-49223975000", "bg-eraser", "issue-x\"><b>-5", ""]
js = owner + "\n" + fn + "\nconsole.log(JSON.stringify(%s.map(bundleGhLinks)));" % json.dumps(cases)
r = subprocess.run(["node", "-e", js], capture_output=True, text=True)
out = json.loads(r.stdout or "null") if not r.stderr else None
assert out, r.stderr[-400:]
assert 'href="https://github.com/frindle/resell-tracker/issues/560"' in out[0] and ">issue #560<" in out[0], out[0]
assert "pulls?q=is%3Apr+head%3Aissue-560" in out[0], out[0]
assert 'href="https://github.com/frindle/resell-tracker-extension/actions/runs/49223975000"' in out[1], out[1]
assert out[2] == "" and out[3] == "" and out[4] == "", out[2:]
print("ALL PASSED")
