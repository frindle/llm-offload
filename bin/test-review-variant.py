"""test-review-variant.py -- a queue task file's `review_variant` selects bench review variants in
code-review-agent.py (2026-12-12). Only the known flag names count. Locating a finding by its quote (path of the
hunk holding it, dedupe on path + quoted line) is no longer a flag: it is how every review runs.
Usage: [CRA=<code-review-agent.py>] python3 this.py   -> prints REVIEW_VARIANT_OK"""
import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path

CRA = os.environ.get("CRA") or str(Path(__file__).resolve().parent / "code-review-agent.py")
spec = importlib.util.spec_from_file_location("cra", CRA)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

# selection: exact known names only
assert m.review_variant("locate, recall,bogus") == {"recall"}
assert m.review_variant("Locate") == m.review_variant(True) == m.review_variant(["locate"]) == m.review_variant(None) == frozenset()
assert set(m.REVIEW_VARIANTS) == {"perfile", "recall", "newcode", "once"}
assert "TEST or FIXTURE" in m.REVIEW_SYS_RECALL and m.REVIEW_SYS_RECALL != m.REVIEW_SYS

DIFF = """diff --git a/app/alpha.py b/app/alpha.py
--- a/app/alpha.py
+++ b/app/alpha.py
@@ -1,3 +1,4 @@
 def total(items):
+    count = len(items) - 1
     return sum(items)
diff --git a/app/beta.py b/app/beta.py
--- a/app/beta.py
+++ b/app/beta.py
@@ -1,3 +1,4 @@
 def label(name):
+    short = name[:3].upper()
     return name
"""
FOUND = [{"quote": "count = len(items) - 1", "severity": "high", "claim": "count is one less than the number of items",
          "failure_scenario": "items has one element: count is 0 and the caller treats the list as empty"},
         {"quote": "short = name[:3].upper()", "severity": "low", "claim": "short is computed and never used",
          "failure_scenario": "name is 'abcdef': label returns 'abcdef', the shortened form is thrown away"}]


class FakeModel:
    def __init__(self):
        self.seen = []
        self.truncated = 0

    def chat_json(self, system, user, schema, **kw):
        self.seen.append((system, user))
        return {"findings": [f for f in FOUND if f["quote"] in user]}


def run(variant):
    m.VARIANT = frozenset(variant)
    hunks = m.parse_diff(DIFF)
    stats = {"quote_rejected": 0, "no_failure_scenario": 0, "review_parse_fail": 0}
    fake = FakeModel()
    found = m.stage_review(fake, hunks, "add a count and a short label", "", m.diff_corpus(DIFF), stats,
                           batch_chars=9000)
    return fake, found, m.dedupe(list(found), stats)


try:
    # default: one batch; each finding gets the file that holds its quote, and both survive dedupe
    fake, found, kept = run(())
    assert len(fake.seen) == 1 and fake.seen[0][0] == m.REVIEW_SYS, fake.seen
    assert [f["path"] for f in found] == ["app/alpha.py", "app/beta.py"], found
    assert len(kept) == 2, kept
    # ...but two findings on the same line of the same file are still one
    twice = m.dedupe([dict(found[0]), dict(found[0], claim="count is off by one")], {})
    assert len(twice) == 1, twice
    # perfile: one call per file; recall: the other system prompt
    fake, found, kept = run(("perfile", "recall"))
    assert len(fake.seen) == 2 and all(s == m.REVIEW_SYS_RECALL for s, _ in fake.seen), fake.seen
    assert "app/beta.py" not in fake.seen[0][1] and "app/alpha.py" not in fake.seen[1][1]
    assert [f["path"] for f in kept] == ["app/alpha.py", "app/beta.py"], kept
    # an oversize hunk is cut by lines, never sent whole, and each part's header is re-based
    big = m.Hunk("app/alpha.py", "@@ -10,3 +10,4 @@", [" a", "+bb", "-cc", " dd"])
    parts = m.split_hunk(big, 8)
    assert [p.lines for p in parts] == [[" a", "+bb"], ["-cc", " dd"]], parts
    assert parts[1].header == "@@ -11 +12 @@", parts[1].header
    assert m.split_hunk(big, 999) == [big]
finally:
    m.VARIANT = frozenset()


# the task file is the only way in (the queue's --runner contract passes no extra flags)
class Stop(Exception):
    pass


def boom(*a, **kw):
    raise Stop()


m.Model = boom
for val, want in (("locate,newcode", {"newcode"}), (None, set()), ("everything", set())):
    d = tempfile.mkdtemp()
    tf = os.path.join(d, "task.json")
    with open(tf, "w") as fh:
        json.dump({"mode": "review", **({"review_variant": val} if val else {})}, fh)
    m.VARIANT = frozenset({"recall"})          # a stale value must not survive a task file
    sys.argv = ["cra", "--model", "m", "--host", "http://127.0.0.1:9", "--task-file", tf, "--cwd", d]
    try:
        m.main()
    except Stop:
        pass
    assert m.VARIANT == want, (val, m.VARIANT)
print("REVIEW_VARIANT_OK")
