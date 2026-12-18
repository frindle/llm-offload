#!/usr/bin/env python3
"""digest_local_fix.section with a fake gh: which open local-fix issues reach the daily email."""
import datetime as dt
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import digest_local_fix as D  # noqa: E402

NOW = dt.datetime(2026, 12, 14, 12, 0, tzinfo=dt.timezone.utc)


def issue(repo, n, labels, updated):
    return {"number": n, "repository": {"name": repo}, "labels": [{"name": x} for x in labels], "updatedAt": updated}


def fake(by_label):
    def gh(*args):
        label = args[args.index("--label") + 1]
        return json.dumps(by_label.get(label, []))
    return gh


class SectionTest(unittest.TestCase):
    def test_nothing_waiting_is_none(self):
        self.assertIsNone(D.section(fake({}), NOW, "someone"))

    def test_outcomes_listed_without_titles(self):
        s = D.section(fake({
            "local-review": [issue("ext", 52, ["local-review", "local-queued"], "2026-12-12T01:41:00Z")],
            "claude-fix": [issue("app", 456, ["claude-fix"], "2026-12-11T20:44:00Z")],
            # also review-labelled: listed once, under review only
            "local-queued": [issue("ext", 52, ["local-review", "local-queued"], "2026-12-12T01:41:00Z"),
                             issue("ext", 58, ["local-queued"], "2026-12-12T02:30:00Z"),     # 57 h: stuck
                             issue("ext", 74, ["local-queued"], "2026-12-14T05:13:00Z")],    # 7 h: fresh, left out
        }), NOW, "someone")
        self.assertTrue(s["needs_you"])
        self.assertEqual(s["lines"], [
            "ALERT ext#52: fix ready, draft PR waiting for review (2 days)",
            "ALERT app#456: handed to Claude, not started (2 days)",
            "ALERT ext#58: queued for a local fix but not started (2 days)",
            "ALERT Paste to Claude: handle someone local-fix issues ext#52, app#456, ext#58",
        ])

    def test_long_paste_line_falls_back_to_count(self):
        many = [issue("a-long-repository-name", n, ["local-failed"], "2026-12-13T00:00:00Z") for n in range(1, 12)]
        s = D.section(fake({"local-failed": many}), NOW, "someone")
        self.assertEqual(s["lines"][-1], "ALERT Paste to Claude: handle the 11 open someone local-fix issues in today's digest")
        self.assertTrue(all(len(x) <= 200 for x in s["lines"]))

    def test_gh_failure_raises(self):
        def gh(*a):
            raise RuntimeError("gh search failed rc=1")
        with self.assertRaises(RuntimeError):
            D.section(gh, NOW, "someone")


if __name__ == "__main__":
    unittest.main()
