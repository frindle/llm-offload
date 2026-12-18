#!/usr/bin/env python3
"""digest_local_fix: the daily email's "Local fixes" section -- local-fix outcomes still waiting on someone (2026-12-14).

The issue poller (mini-issue-poller) ends each local-fix issue with a label; this lists the ones still open at send time,
so the operator sees them in the one daily message and can tell Claude:
  local-review  -> a draft PR passed checks and waits for review
  local-failed  -> the local models failed 3 times; Claude takes it
  claude-fix    -> handed to Claude (a must-not-offload refusal, or filed for Claude)
  local-queued  -> only when untouched for STUCK_H hours and no outcome label yet (the poller is not getting to it)
Lines carry only repo#number, a fixed phrase and an age, like the poller's own alerts: never titles or bodies.
gh runs with the poller's token file in the queue container (ISSUE_POLLER_GH_TOKEN_FILE), gh's own login on the Mac.
"""
import datetime as dt
import json
import os
import subprocess
from pathlib import Path

STUCK_H = 24
LABELS = [
    ("local-review", "fix ready, draft PR waiting for review"),
    ("local-failed", "local models failed 3 times, needs Claude"),
    ("claude-fix", "handed to Claude, not started"),
    ("local-queued", "queued for a local fix but not started"),
]
DONE = {"local-review", "local-failed", "claude-fix"}


def _gh(*args):
    env = {**os.environ, "GH_PROMPT_DISABLED": "1"}
    f = os.environ.get("ISSUE_POLLER_GH_TOKEN_FILE") or "~/.config/mini-issue-poller/gh-token"
    try:
        tok = Path(f).expanduser().read_text().strip()
    except OSError:
        tok = ""
    if tok and not env.get("GH_TOKEN"):
        env["GH_TOKEN"] = tok
    p = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=60, env=env)
    if p.returncode:
        raise RuntimeError("gh %s failed rc=%d" % (args[0], p.returncode))
    return p.stdout


def _age(iso, now):
    h = (now - dt.datetime.fromisoformat(iso.replace("Z", "+00:00"))).total_seconds() / 3600
    return h, ("%d h" % h if h < 48 else "%d days" % (h // 24))


def _owner():
    """The poller's configured owner (mini-issue-poller load_config), with its default."""
    home = Path(os.environ.get("POLLER_HOME") or Path.home() / ".ollama-dispatch" / "issue-poller")
    try:
        return str(json.loads((home / "config.json").read_text()).get("owner") or "frindle")
    except (OSError, ValueError, AttributeError):
        return "frindle"


def section(gh=_gh, now=None, owner=None):
    """-> {"app", "title", "lines", "needs_you"} for the digest's extra sections, or None when nothing waits.
    Raises when GitHub can't be read; the caller sends the digest without it."""
    now = now or dt.datetime.now(dt.timezone.utc)
    owner = owner or _owner()
    lines, seen = [], set()
    for label, phrase in LABELS:
        found = json.loads(gh("search", "issues", "--owner", owner, "--label", label, "--state", "open",
                              "--limit", "50", "--json", "number,repository,labels,updatedAt") or "[]")
        for i in sorted(found, key=lambda i: i["updatedAt"]):
            ref = "%s#%d" % (i["repository"]["name"], i["number"])
            names = {x["name"] for x in i.get("labels") or []}
            if ref in seen or (label == "local-queued" and names & DONE):
                continue
            h, age = _age(i["updatedAt"], now)
            if label == "local-queued" and h < STUCK_H:
                continue
            seen.add(ref)
            lines.append("ALERT %s: %s (%s)" % (ref, phrase, age))
    if not lines:
        return None
    refs = [x.split(":")[0][len("ALERT "):] for x in lines]
    paste = "ALERT Paste to Claude: handle %s local-fix issues %s" % (owner, ", ".join(refs))
    if len(paste) > 190:    # the mail cuts lines at 200
        paste = "ALERT Paste to Claude: handle the %d open %s local-fix issues in today's digest" % (len(refs), owner)
    lines.append(paste)
    return {"app": "fixes", "title": "Local fixes", "lines": lines, "needs_you": True}


if __name__ == "__main__":
    print(json.dumps(section(), indent=1))
