"""Pure tests for queue_size.py (made-up lanes and numbers, no network, no queue state)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import queue_size as qs

RELAY = "this request is about 16500 tokens; the relay takes at most 16000 per request"
LOGLINE = "[context-cap] the host refused this turn as too long (host cap 12000, host estimate 14000; about 15000 tokens here)"


class Cap(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(qs.parse_cap(RELAY), 16000)
        self.assertEqual(qs.parse_cap(LOGLINE), 12000)
        self.assertEqual(qs.parse_cap("the host takes at most 9000 tokens per request; slice it"), 9000)
        self.assertIsNone(qs.parse_cap("nothing here"))
        self.assertIsNone(qs.parse_cap(None))
        self.assertEqual(qs.parse_cap(LOGLINE + "\n" + "(host cap 8000, host estimate 9000"), 8000)   # the last one wins

    def test_parse_matches_mini_ctx(self):
        try:
            sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "mini_ext"))
            import mini_ctx
        except Exception:
            self.skipTest("mini venv not importable here")
        self.assertEqual(mini_ctx.host_cap(Exception(RELAY))[1], qs.parse_cap(RELAY))

    def test_too_long(self):
        self.assertTrue(qs.is_prompt_too_long("FAIL prompt-too-long run: x class=SIZE"))
        self.assertTrue(qs.is_prompt_too_long("exit_status PromptTooLong"))
        self.assertFalse(qs.is_prompt_too_long("FAIL step-2 LimitsExceeded class=SIZE"))
        self.assertFalse(qs.is_prompt_too_long(None))

    def test_learn_and_lane_cap(self):
        c = qs.learn({}, "lane-a", 16000, 100.0, "j1")
        self.assertEqual(qs.lane_cap("lane-a", c, 0, now=200.0), 16000)
        self.assertEqual(qs.lane_cap("lane-b", c, 0, now=200.0), 0)                    # unknown
        self.assertEqual(qs.lane_cap("lane-b", c, 5000, now=200.0), 5000)              # config default
        self.assertEqual(qs.lane_cap("lane-a", c, 5000, now=100.0 + qs.CAP_TTL_S + 1), 5000)   # stale: back to the default
        self.assertEqual(qs.lane_cap("lane-a", c, 0, now=100.0 + qs.CAP_TTL_S + 1), 0)
        before = dict(c)
        qs.learn(c, "lane-a", 8000, 300.0)
        self.assertEqual(c, before)                                                    # input not mutated
        self.assertEqual(qs.learn(c, "lane-a", 0, 1.0), c)
        self.assertEqual(qs.learn(c, None, 5, 1.0), c)

    def test_start_ceiling(self):
        self.assertEqual(qs.start_ceiling(16000), 14400)
        self.assertEqual(qs.start_ceiling(100000), 32000)       # never above mini's default
        self.assertEqual(qs.start_ceiling(0), 32000)
        self.assertEqual(qs.start_ceiling(None), 32000)
        self.assertEqual(qs.ceiling_from_env({"MINI_LANE_PROMPT_CAP": "16000"}), 14400)
        self.assertIsNone(qs.ceiling_from_env({}))
        self.assertIsNone(qs.ceiling_from_env({"MINI_LANE_PROMPT_CAP": "x"}))


class Admit(unittest.TestCase):
    CAPS = {"a": 16000, "b": 64000, "c": 0}

    def test_fits(self):
        self.assertTrue(qs.fits(20000, 0))
        self.assertTrue(qs.fits(0, 100))
        self.assertTrue(qs.fits(16000, 16000))
        self.assertFalse(qs.fits(16001, 16000))

    def test_ok_keeps_order(self):
        r = qs.admit(10000, ["a", "b"], self.CAPS)
        self.assertEqual((r["action"], r["lanes"]), ("ok", ["a", "b"]))

    def test_routes_to_larger(self):
        r = qs.admit(20000, ["a", "b"], self.CAPS)
        self.assertEqual((r["action"], r["lanes"]), ("ok", ["b"]))

    def test_unknown_cap_is_not_blocked(self):
        self.assertEqual(qs.admit(90000, ["a", "c"], self.CAPS)["lanes"], ["c"])

    def test_reject_reason(self):
        r = qs.admit(90000, ["a", "b"], self.CAPS)
        self.assertEqual((r["action"], r["lanes"]), ("reject", []))
        self.assertIn("too big for every lane: split it", r["reason"])
        self.assertIn("90000", r["reason"])
        self.assertIn("64000", r["reason"])

    def test_avoid(self):
        self.assertEqual(qs.admit(100, ["a", "b"], self.CAPS, avoid=["a"])["lanes"], ["b"])
        r = qs.admit(100, ["a"], self.CAPS, avoid=["a"])           # nothing left only because of avoid: not a size reject
        self.assertEqual((r["action"], r["lanes"]), ("ok", []))

    def test_no_estimate_never_blocks(self):
        self.assertEqual(qs.admit(0, ["a"], self.CAPS)["lanes"], ["a"])


class Reroute(unittest.TestCase):
    CAPS = {"a": 16000, "b": 64000, "c": 0, "d": 12000}

    def test_reroutes_to_larger_cap(self):
        r = qs.reroute_decide(20000, "a", ["a", "b"], self.CAPS)
        self.assertEqual(r, {"action": "reroute", "lane": "b"})

    def test_never_same_lane_or_smaller(self):
        r = qs.reroute_decide(20000, "a", ["a", "d"], self.CAPS)
        self.assertEqual(r["action"], "needs-split")
        self.assertEqual(qs.reroute_decide(20000, "a", ["a"], self.CAPS)["action"], "needs-split")

    def test_larger_lane_must_fit_the_job(self):
        r = qs.reroute_decide(90000, "a", ["a", "b"], self.CAPS)
        self.assertEqual(r["action"], "needs-split")
        self.assertIn("estimate 90000", r["reason"])
        self.assertIn("largest cap 64000 on b", r["reason"])

    def test_lane_without_a_cap_takes_it_when_no_known_larger_one_fits(self):
        self.assertEqual(qs.reroute_decide(20000, "a", ["a", "c"], self.CAPS), {"action": "reroute", "lane": "c"})
        self.assertEqual(qs.reroute_decide(20000, "a", ["a", "c", "b"], self.CAPS)["lane"], "b", "a known larger lane comes first")
        self.assertEqual(qs.reroute_decide(20000, "a", ["a", "c"], self.CAPS, already_rerouted=True)["action"], "needs-split")

    def test_once_only(self):
        r = qs.reroute_decide(20000, "a", ["a", "b"], self.CAPS, already_rerouted=True)
        self.assertEqual(r["action"], "needs-split")

    def test_failed_lane_cap_unknown(self):
        self.assertEqual(qs.reroute_decide(5000, "c", ["c", "b"], self.CAPS), {"action": "reroute", "lane": "b"})

    def test_reliable_size_hook_is_empty(self):
        self.assertIsNone(qs.reliable_size("any-model"))


if __name__ == "__main__":
    unittest.main()
