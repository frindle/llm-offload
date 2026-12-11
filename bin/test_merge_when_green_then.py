"""merge-when-green --then: runs once after a merge, never changes the exit code.

    python3 -m unittest -q test_merge_when_green_then      (run on claude-sandbox, never on the Mac)
"""
import importlib.machinery
import importlib.util
import json
import os
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
_l = importlib.machinery.SourceFileLoader("mwg_then", os.path.join(HERE, "merge-when-green"))
_s = importlib.util.spec_from_loader("mwg_then", _l)
M = importlib.util.module_from_spec(_s)
_l.exec_module(M)

SHA = "b" * 40
ARGS = ["example/repo", "7", SHA, "--interval", "10"]


def fake_subprocess(state):
    """Scripted gh and shell: state is the PR state shown by `pr view`."""
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        if kw.get("shell"):
            return types.SimpleNamespace(returncode=kw_rc[0], stdout="deployed\n", stderr="")
        sub = argv[1:3]
        if sub == ["pr", "view"]:
            v = {"state": state[0], "headRefOid": SHA, "mergeable": "MERGEABLE", "isDraft": False}
            return types.SimpleNamespace(returncode=0, stdout=json.dumps(v), stderr="")
        if sub == ["pr", "checks"]:
            return types.SimpleNamespace(returncode=0, stdout=json.dumps([{"name": "a", "bucket": "fail" if state[0] == "FAIL" else "pass"}]), stderr="")
        if sub == ["pr", "merge"]:
            state[0] = "MERGED"
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")
        raise AssertionError(argv)
    kw_rc = [0]
    return run, calls, kw_rc


class ThenTest(unittest.TestCase):
    def go(self, state, extra, then_rc=0):
        run, calls, kw_rc = fake_subprocess([state])
        kw_rc[0] = then_rc
        # PR state "FAIL" is open with a failing check
        if state == "FAIL":
            real = run

            def run(argv, **kw):
                r = real(argv, **kw)
                if argv[1:3] == ["pr", "view"]:
                    d = json.loads(r.stdout)
                    d["state"] = "OPEN"
                    r = types.SimpleNamespace(returncode=0, stdout=json.dumps(d), stderr="")
                return r
        out = []
        orig_run, orig_then = M.run, M.run_then
        with mock.patch.object(M, "run", lambda *a, **k: orig_run(*a, runner=run, say=out.append, sleep=lambda s: None, **k)), \
                mock.patch.object(M, "run_then", lambda cmd: orig_then(cmd, runner=run, say=out.append)):
            rc = M.main(ARGS + extra)
        thens = [c for c in calls if isinstance(c, str)]
        return rc, thens, out

    def test_runs_once_after_merge(self):
        rc, thens, out = self.go("OPEN", ["--then", "echo deploy"])
        self.assertEqual(rc, 0)
        self.assertEqual(thens, ["echo deploy"])
        self.assertIn("deployed", "\n".join(out))

    def test_runs_after_already_merged(self):
        rc, thens, out = self.go("MERGED", ["--then", "echo deploy"])
        self.assertEqual((rc, thens), (0, ["echo deploy"]))

    def test_failing_then_keeps_exit_zero_and_warns(self):
        rc, thens, out = self.go("OPEN", ["--then", "false"], then_rc=3)
        self.assertEqual(rc, 0)
        self.assertTrue(any("rc=3" in l for l in out))

    def test_not_run_when_merge_does_not_happen(self):
        rc, thens, out = self.go("FAIL", ["--then", "echo deploy"])
        self.assertEqual(rc, 2)
        self.assertEqual(thens, [])

    def test_not_run_on_dry_run(self):
        rc, thens, out = self.go("OPEN", ["--then", "echo deploy", "--dry-run"])
        self.assertEqual((rc, thens), (0, []))

    def test_no_then_means_no_shell(self):
        rc, thens, out = self.go("OPEN", [])
        self.assertEqual((rc, thens), (0, []))

    def test_then_that_cannot_launch_never_raises(self):
        def boom(*a, **k):
            raise OSError("nope")
        out = []
        M.run_then("x", runner=boom, say=out.append)
        self.assertTrue(out and "warning" in out[0])


if __name__ == "__main__":
    unittest.main()
