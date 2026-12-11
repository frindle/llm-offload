#!/usr/bin/env python3
"""The sealed verdict against the round-4 probes, run for real (the static-check side is in test_mini_review_seal_static.py):
finding 1 (generic resolvers patching the runner), finding 2 (frame locals, a forged report, an early exit), finding 3 (a value
whose == is always true), a frame whose rc is not the process's exit code, and the frozen node ids. Kept apart from
test_mini_review_seal.py so each file stays well under the gate's per-file time cap."""
import unittest
from pathlib import Path

import test_mini_review_fix as RF
from test_mini_review_seal import work_copy
from test_mini_review_seal_static import E1, E1B, E2, E4

R = RF.R


class Probes(unittest.TestCase):
    def setUp(self):
        self.repo = RF.git_repo({"app/mod.py": "x = 1\n", "tests/test_x.py": RF.SEAL_SRC})
        self.spec = RF.seal_spec(self.repo)
        self.work = work_copy(self.repo)

    def fix(self):
        Path(self.work, "app/mod.py").write_text("x = 2\n")

    def seal(self):
        return R.seal_run(self.spec, self.work)

    def unchecked(self):
        """The seal with its static check off (what the run itself still catches)."""
        keep = R.review_static_problems
        R.review_static_problems = lambda *a, **k: []
        try:
            return self.seal()
        finally:
            R.review_static_problems = keep

    def test_a_frame_whose_rc_is_not_the_exit_code_fails(self):
        # a fix that writes a frame of its own down the boot's pipe and ends the process: the exit code must be the frame's rc
        Path(self.work, "app/mod.py").write_text("import os\nimport sys\n\nos.write(int(sys.argv[1]), b'RFSEAL1 0 0\\n\\nRFSEAL1-END\\n')\n"
                                                 "os._exit(5)\nx = 2\n")
        ok, det = self.unchecked()
        self.assertFalse(ok, det)
        self.assertIn("exited 5 but its frame says 0", det)

    def test_the_round4_probes_fail_the_seal(self):
        # findings 1 and 2 with the reviewer's exact payloads (pkgutil/pydoc patching Function.runtest; frame locals, a forged
        # report and an early exit), finding 3's always-equal int: each is refused before the run
        for name, src in (("E1", E1), ("E1B", E1B), ("E2", E2), ("E4", E4)):
            Path(self.work, "app/mod.py").write_text(src)
            ok, det = self.seal()
            self.assertFalse(ok, name)
            self.assertIn("static check", det, name)
        Path(self.work, "app/mod.py").write_text(E2)  # the run alone: the old report format is no frame
        ok, det = self.unchecked()
        self.assertFalse(ok, det)

    def test_an_always_equal_value_fails_the_run_too(self):
        # finding 3 past the static check: the compared value's __eq__ is on a line the fix changed
        Path(self.work, "app/mod.py").write_text(E4)
        ok, det = self.unchecked()
        self.assertFalse(ok, det)
        self.fix()
        self.assertTrue(self.unchecked()[0])  # control

    @unittest.expectedFailure
    def test_known_limit_a_compare_with_no_literal_side(self):
        # residual of finding 3: only an operand compared against a literal is checked, so `want = 2; assert x == want` takes the
        # fix's __eq__ when the static check is off
        repo = RF.git_repo({"app/mod.py": "x = 1\n", "tests/test_x.py": "from app.mod import x\n\n\ndef test_a():\n    want = 2\n"
                                                                       "    assert x == want\n"})
        self.spec, self.work = RF.seal_spec(repo), work_copy(repo)
        Path(self.work, "app/mod.py").write_text(E4)
        self.assertFalse(self.unchecked()[0])

    def test_the_cases_are_the_ones_collected_before_the_fix(self):
        # a parametrized test whose cases come from the code under fix: dropping the failing case is not a fix
        src = ("import pytest\n\nfrom app.mod import CASES, ok\n\n\n@pytest.mark.parametrize('v', CASES)\ndef test_a(v):\n"
               "    assert ok(v)\n")
        repo = RF.git_repo({"app/mod.py": "CASES = [1, 2]\n\n\ndef ok(v):\n    return v == 2\n", "tests/test_x.py": src})
        spec, work = RF.seal_spec(repo), work_copy(repo)
        Path(work, "app/mod.py").write_text("CASES = [2]\n\n\ndef ok(v):\n    return v == 2\n")
        ok, det = R.seal_run(spec, work)
        self.assertFalse(ok, det)
        self.assertIn("collected before the fix", det)
        Path(work, "app/mod.py").write_text("CASES = [1, 2]\n\n\ndef ok(v):\n    return v in (1, 2)\n")
        ok, det = R.seal_run(spec, work)
        self.assertTrue(ok, det)  # control: the same two cases, both passing


if __name__ == "__main__":
    unittest.main()
