#!/usr/bin/env python3
"""mini-issue-poller: an issue that an open PR already closes is not queued (open_pr_closes reads gh's list)."""
import importlib.machinery, importlib.util, os, tempfile
from pathlib import Path
HERE = Path(__file__).resolve().parent
t = Path(tempfile.mkdtemp(prefix="polleropenpr-"))
os.environ["POLLER_HOME"] = str(t / "home"); (t / "home").mkdir()
os.environ["T_DIR"] = str(t)
gh = t / "gh"
gh.write_text('''#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
n = a[2] if a[:2] == ["issue", "view"] else ""
if n == "7":
    print(json.dumps({"closedByPullRequestsReferences": [{"number": 484}]}))
elif n == "8":
    print(json.dumps({"closedByPullRequestsReferences": []}))
elif n == "9":
    print("not json")
''')
gh.chmod(0o755)
os.environ["POLLER_GH"] = str(gh)
ld = importlib.machinery.SourceFileLoader("poller", str(HERE / "mini-issue-poller"))
spec = importlib.util.spec_from_loader("poller", ld); P = importlib.util.module_from_spec(spec); ld.exec_module(P)
assert P.open_pr_closes("o/r", 7) == [484]
assert P.open_pr_closes("o/r", 8) == []
assert P.open_pr_closes("o/r", 9) == []
print("ok")
