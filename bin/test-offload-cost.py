#!/usr/bin/env python3
"""offload-cost: what counts as Claude spend on a failure, and when it may call the local lane cheaper."""
import os
import types
import unittest

P = os.path.join(os.path.dirname(os.path.realpath(__file__)), "offload-cost")
oc = types.ModuleType("offload_cost")
oc.__file__ = P
exec(compile(open(P).read(), P, "exec"), oc.__dict__)
A, B = "50000000001", "50000000002"
SEEN = {A: oc.when("2026-12-20T10:00"), B: oc.when("2026-12-20T10:00")}


def call(cmd, out="", usd=1, ts="2026-12-20T10:30:00Z"):
    return {"ts": ts, "usd": usd, "cmds": [(cmd, out)]}


class Spend(unittest.TestCase):
    def test_from_first_look_to_push(self):
        calls = [call("ls"), call(f"gh run view {A} --log-failed"), call("vim x"), call("git add x && git push"), call("ls")]
        self.assertEqual(oc.spend(calls, SEEN), {A: 3})

    def test_run_list_output_is_not_work_on_a_run(self):
        self.assertEqual(oc.spend([call("gh run list", f"x\tfail\thttps://h/runs/{A}"), call("git push")], SEEN), {})

    def test_checks_count_only_failed_lines_and_share_the_cost(self):
        out = f"a\tfail\t1m\thttps://h/runs/{A}/job/1\nb\tfail\t1m\thttps://h/runs/{B}/job/1"
        self.assertEqual(oc.spend([call("gh pr checks 5", out), call("git push")], SEEN), {A: 1, B: 1})
        self.assertEqual(oc.spend([call("gh pr checks 5", out.replace("fail", "pass")), call("git push")], SEEN), {})

    def test_without_a_push_it_stops_at_the_last_look(self):
        self.assertEqual(oc.spend([call(f"gh run view {A}"), call(f"gh run view {A}"), call("other", usd=50)], SEEN), {A: 2})

    def test_old_failures_studied_later_do_not_count(self):
        self.assertEqual(oc.spend([call(f"gh run view {A}", ts="2026-12-23T10:00:00Z"), call("git push")], SEEN), {})


class Verdict(unittest.TestCase):
    def run_report(self, local, direct, repo="r"):
        rows = [{"run": f"l{i}", "repo": "r", "tries": "1"} for i in range(len(local))]
        rows += [{"run": f"d{i}", "repo": repo, "tries": "0"} for i in range(len(direct))]
        return oc.report(rows, {**{f"l{i}": v for i, v in enumerate(local)}, **{f"d{i}": v for i, v in enumerate(direct)}})

    def test_verdicts(self):
        self.assertIn("CHEAPER", self.run_report([0.1] * 12, [2, 3] * 6))
        self.assertIn("DEARER", self.run_report([5, 6] * 6, [1, 2] * 6))
        self.assertIn("NO PROVEN SAVING", self.run_report([0, 6] * 6, [1, 5] * 6))
        self.assertIn("TOO FEW", self.run_report([0] * 3, [2] * 12))
        self.assertIn("TOO FEW", self.run_report([0] * 12, [2] * 12, repo="other"))   # other repos are not a fair baseline

    def test_rows_file(self):
        self.assertEqual(oc.read_rows(f"noise\nR|{A}|r|5|2026-12-20T10:00|escalated|lint|2\nTOTAL 1")[0]["tries"], "2")


if __name__ == "__main__":
    unittest.main()
