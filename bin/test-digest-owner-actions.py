#!/usr/bin/env python3
"""digest_owner_actions.section with a fake Loki: open items reach the mail, done ones show once, then go."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import digest_owner_actions as P  # noqa: E402


class FakeLoki:
    def __init__(self, values):
        self.values = values        # query -> summed value, or an Exception to raise

    def get(self, path, query):
        v = self.values[query]
        if isinstance(v, Exception):
            raise v
        return {"data": {"result": [{"value": [0, str(v)]}]}}


def item(iid, q):
    return {"id": iid, "what": "Allow " + iid, "how": "Screen Sharing, click Allow", "done_when": q, "over": 0}


class SectionTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.path = P.ledger(self.d)

    def test_empty_ledger_is_nothing(self):
        self.assertEqual(P.section(FakeLoki({}), self.d, now=1000), [])

    def test_open_item_is_an_alert(self):
        P.save(self.path, [item("a", "qa")])
        out = P.section(FakeLoki({"qa": 0}), self.d, now=1000)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["title"], "Waiting on Meat Puppet: Allow a")
        self.assertEqual(out[0]["lines"], ["ALERT Screen Sharing, click Allow"])
        self.assertTrue(out[0]["needs_you"])

    def test_unreachable_check_keeps_item_marked(self):
        P.save(self.path, [item("a", "qa")])
        out = P.section(FakeLoki({"qa": RuntimeError("down")}), self.d, now=1000)
        self.assertIn("not checked", out[0]["lines"][0])

    def test_done_shows_once_then_drops(self):
        P.save(self.path, [item("a", "qa"), item("b", "qb")])
        out = P.section(FakeLoki({"qa": 5, "qb": 0}), self.d, now=1000)
        self.assertEqual([e["app"] for e in out], ["owner-b", "owner-done"])
        self.assertEqual(out[-1]["lines"], ["Allow a"])
        self.assertNotIn("needs_you", out[-1])
        later = P.section(FakeLoki({"qb": 0}), self.d, now=1000 + P.DONE_SHOW_S + 1)   # qa is not asked again
        self.assertEqual([e["app"] for e in later], ["owner-b"])
        self.assertEqual([it["id"] for it in P.load(self.path)], ["b"])
        self.assertEqual(oct(os.stat(self.path).st_mode & 0o777), "0o600")


if __name__ == "__main__":
    unittest.main()
