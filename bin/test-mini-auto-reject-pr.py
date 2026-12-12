#!/usr/bin/env python3
"""close_draft_pr: a reject closes the poller's draft PR for that issue, only in the matching repo, and never raises.
  python3 test-mini-auto-reject-pr.py"""
import json, subprocess, sys
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

ld = SourceFileLoader("mini_auto_t", str(Path(__file__).resolve().parent / "mini-auto"))
M = module_from_spec(spec_from_loader("mini_auto_t", ld)); ld.exec_module(M)


def fake(found, close_rc=0, calls=None):
    def run(cmd, **kw):
        calls.append(cmd)
        out = json.dumps(found) if cmd[1] == "search" else ""
        return subprocess.CompletedProcess(cmd, close_rc if cmd[1] == "pr" else 0, out, "")
    return run

rows = [{"isDraft": True, "number": 9, "repository": {"name": "app", "nameWithOwner": "o/app"}},
        {"isDraft": True, "number": 70, "repository": {"name": "app-ext", "nameWithOwner": "o/app-ext"}}]
c = []
assert M.close_draft_pr("issue-app-ext-60", fake(rows, calls=c)) == "o/app-ext#70"
assert c[-1][:5] == ["gh", "pr", "close", "70", "-R"] and c[-1][5] == "o/app-ext", c[-1]
c = []
assert M.close_draft_pr("issue-app-60", fake([dict(rows[0], isDraft=False)], calls=c)) == "" and len(c) == 1   # not a draft: left alone
assert M.close_draft_pr("rt-fix-1", fake(rows, calls=[])) == ""                                                  # not a poller job
assert M.close_draft_pr("issue-app-60", fake(rows, close_rc=1, calls=[])) == ""                                  # close failed
def boom(cmd, **kw): raise subprocess.TimeoutExpired(cmd, 60)
assert M.close_draft_pr("issue-app-60", boom) == ""
print("ALL PASS")
