#!/usr/bin/env python3
"""digest_owner_actions: the daily email's "Waiting on Meat Puppet" items -- steps only the operator can do by hand, at home
(2026-12-20: "a "waiting on" list in the digest for stuff like this that we verify before it sends").

A Claude session adds an item only after checking that the step is needed and that nobody but the operator can do it
(a macOS permission click over Screen Sharing, a sudo password). Each item carries a Loki check that turns true once
the step is done. The digest runs the checks at send time (section()), so a done item is never listed: it shows once
as "Done" and is dropped. An item whose check can't run stays listed, marked "not checked".
Lines are written by the session that adds the item, never copied from logs: no IPs, user names or tokens.

  digest_owner_actions.py add ID --what TEXT --how TEXT --done-when LOGQL [--over N]
        done once the LogQL instant query's summed value is over N (default 0)
  digest_owner_actions.py list
  digest_owner_actions.py drop ID
Ledger: <error digest dir>/owner_actions.json (0600).
"""
import json
import os
import re
import sys
import time
from pathlib import Path

DONE_SHOW_S = 26 * 3600         # a done item shows once, in the next daily mail
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")


def ledger(ddir=None):
    if ddir is None:
        sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
        import error_digest
        ddir = error_digest.digest_dir()
    return Path(ddir) / "owner_actions.json"


def load(path):
    try:
        d = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return []
    return d if isinstance(d, list) else []


def save(path, items):
    path = Path(path)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(items, indent=1))
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def is_done(loki, it):
    """True / False, or None when the check can't run."""
    try:
        d = loki.get("/loki/api/v1/query", query=it["done_when"])
        return sum(float(r["value"][1]) for r in d["data"]["result"]) > float(it.get("over", 0))
    except Exception:  # noqa: BLE001 - an unknown answer keeps the item listed
        return None


def section(loki, ddir=None, now=None):
    """The extras for the daily mail: one per open item ("Waiting on Meat Puppet: <what>", an ALERT line with how to do it),
    plus one routine "Done by Meat Puppet" list of items whose check turned true since the last mail. [] when none."""
    now = time.time() if now is None else now
    path = ledger(ddir)
    items = load(path)
    out, done, changed = [], [], False
    for it in items:
        if not it.get("done_at"):
            ok = is_done(loki, it)
            if ok:
                it["done_at"], changed = now, True
            else:
                out.append({"app": "owner-" + it["id"], "title": "Waiting on Meat Puppet: " + it["what"], "needs_you": True,
                            "lines": ["ALERT " + it["how"] + ("" if ok is False else " (not checked: Loki unreachable)")]})
        if it.get("done_at") and now - it["done_at"] < DONE_SHOW_S:
            done.append(it["what"])
    keep = [it for it in items if not it.get("done_at") or now - it["done_at"] < DONE_SHOW_S]
    if changed or len(keep) != len(items):
        save(path, keep)
    if done:
        out.append({"app": "owner-done", "title": "Done by Meat Puppet", "lines": done[:10]})
    return out


def main(argv):
    path = ledger()
    items = load(path)
    if argv[:1] == ["add"] and len(argv) >= 2:
        a, iid = {}, argv[1]
        rest = argv[2:]
        for k, v in zip(rest[::2], rest[1::2]):
            a[k] = v
        if not ID_RE.match(iid) or not all(a.get(k) for k in ("--what", "--how", "--done-when")):
            sys.exit(__doc__)
        items = [it for it in items if it["id"] != iid] + [{
            "id": iid, "what": a["--what"], "how": a["--how"], "done_when": a["--done-when"],
            "over": float(a.get("--over", 0)), "added": time.time()}]
        save(path, items)
        print("added %s (%d open)" % (iid, sum(1 for it in items if not it.get("done_at"))))
    elif argv[:1] == ["drop"] and len(argv) == 2:
        keep = [it for it in items if it["id"] != argv[1]]
        save(path, keep)
        print("dropped %d" % (len(items) - len(keep)))
    elif argv[:1] == ["list"]:
        for it in items:
            print("%-24s %s  %s" % (it["id"], "done" if it.get("done_at") else "open", it["what"]))
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
