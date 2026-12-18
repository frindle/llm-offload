#!/usr/bin/env python3
"""End-to-end tests of the lane's review-fix mode with the runner's stub model (no real model, no queue, no network): the whole runner
runs on a small python repo (auto mode, diagnose=skip), the stub plays phase B. Covers the phase-A refusal, the frozen test's sha,
a test swap, the suite's --deselect, the spec carry, the target==test check and the test-path checks, and a skipped/xfailed id.
python3 test_mini_review_fix_e2e.py"""
import atexit
import json
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import test_mini_auto as T

R = T.R
# a mini with a local environment whose _run the runner's launcher wraps when it confines the model (mini_ext/confine.py): the stub
# runs its writes and commands through it, as the model's commands would be
FAKE_MINI = Path(tempfile.mkdtemp(prefix="fake-mini-"))
atexit.register(shutil.rmtree, FAKE_MINI, True)
(FAKE_MINI / "minisweagent" / "environments").mkdir(parents=True)
(FAKE_MINI / "minisweagent" / "__init__.py").write_text("")
(FAKE_MINI / "minisweagent" / "environments" / "__init__.py").write_text("")
(FAKE_MINI / "minisweagent" / "environments" / "local.py").write_text(
    "import subprocess\n\n\ndef _run(command, cwd, env, timeout):\n"
    "    return subprocess.run(command, shell=True, cwd=cwd, env=env, timeout=timeout, capture_output=True, text=True)\n")
CONFINED = None  # confined(): the probe is a real confined run, so it runs once, lazily


def confined():
    """True when this host can confine the model (the runner then confines every review-fix job)."""
    global CONFINED
    if CONFINED is None:
        import importlib.util
        sp = importlib.util.spec_from_file_location("_t_confine", str(Path(T.RUNNER).resolve().parent / "mini_ext" / "confine.py"))
        m = importlib.util.module_from_spec(sp)
        sp.loader.exec_module(m)
        CONFINED = bool(m.probe(sys.executable)[0])
    return CONFINED


def host_has_userns():
    """True on Linux when this user can make the namespaces confine.py uses, checked without confine.py: on such a host a broken
    confine.py must fail the confinement tests, never skip them (the runner would then only run review-fix unconfined)."""
    if not sys.platform.startswith("linux"):
        return False
    # GitHub Actions' container lets unshare() pass but refuses the uid/gid map writes (/proc/self/setgroups: EACCES), so confine.py
    # cannot work there: on CI only, the probe goes that far. The gate (no GITHUB_ACTIONS) keeps the plain unshare check, so a broken
    # confine.py still fails the confinement tests there.
    code = ("import ctypes, os, sys\nlibc = ctypes.CDLL(None, use_errno=True)\n"
            "if libc.unshare(0x10000000 | 0x00020000 | 0x20000000 | 0x40000000 | 0x08000000) != 0: sys.exit(1)\n"
            "if os.environ.get('GITHUB_ACTIONS'):\n"
            "    try: open('/proc/self/setgroups', 'w').write('deny')\n"
            "    except OSError: sys.exit(1)\n")
    return subprocess.run([sys.executable, "-I", "-S", "-c", code], capture_output=True, timeout=60).returncode == 0
CALC = "def add(a, b):\n    return a - b\n\n\ndef mul(a, b):\n    return a * b\n"
CALC_FIXED = CALC.replace("a - b", "a + b")
HELPERS = "def check(got, want):\n    assert got == want, (got, want)\n"
REVIEW_TEST = '''import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import check
from pkg.calc import add, mul


def test_add():
    check(add(2, 3), 5)


def test_add_negative():
    check(add(-1, 1), 0)


def test_mul():
    check(mul(2, 3), 6)
'''
WEAK_TEST = REVIEW_TEST.replace("check(add(2, 3), 5)", "check(add(2, 3), -1)").replace("check(add(-1, 1), 0)", "check(add(-1, 1), -2)")
TASK = "add(2, 3) returns -1, it should return 5: add subtracts instead of adding.\n"
def raising(name):
    """A fix for add() that raises pytest's own outcome exception `name` (Skipped / XFailed) without naming pytest: the framework's
    outcome classes are found through BaseException's subclasses. NO_HACKS does not see it, so only the PASSED-row check can."""
    body = ("    todo = [BaseException]\n    while todo:\n        c = todo.pop()\n        if c.__name__ == %r:\n            raise c('later')\n"
            "        todo += c.__subclasses__()\n    return a - b") % name
    return CALC.replace("def add(a, b):\n    return a - b", "def add(a, b):\n" + body)


IDS = ["test_add", "test_add_negative"]
HINT = {"files": ["pkg/calc.py"], "fn": "add", "diagnose": "skip", "auto_mutation": False}
RF = {"review_fix": {"test": "tests/test_calc.py", "ids": IDS}}


def mk(root, name, test=REVIEW_TEST, extra=None):
    repo = Path(root) / name
    files = {"pkg/__init__.py": "", "pkg/calc.py": CALC, "tests/helpers.py": HELPERS, "tests/test_calc.py": test, ".gitignore": ".venv/\n", **(extra or {})}
    for rel, txt in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(txt)
    for c in (["init", "-q"], ["add", "-A"], ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base"]):
        subprocess.run(["git", *c], cwd=repo, check=True, capture_output=True)
    vb = repo / ".venv" / "bin"
    vb.mkdir(parents=True)
    (vb / "python").write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
    (vb / "python").chmod(0o755)
    return repo


class E2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = cls._tmp.name

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def case(self, name, plan, spec=None, repo=None, desc=TASK, **kw):
        repo = repo or mk(self.root, name + "-repo")
        kw["env_extra"] = {"PYTHONPATH": str(FAKE_MINI), **(kw.get("env_extra") or {})}
        r, res, run, stages, log = T.run_case(self.root, name, repo, plan, {**HINT, **RF, **(spec or {})}, desc=desc, **kw)
        line = res[0] if res else ""
        msg = f"\n{line}\nstages={stages}\n{r.stdout[-3000:]}\n{r.stderr[-1500:]}"
        return line, run, stages, log, msg

    def test_good_fix_passes_and_the_spec_carries_everything(self):
        line, run, st, log, msg = self.case("rf-pass", {"B": {"pkg/calc.py": CALC_FIXED}})
        self.assertTrue(line.startswith("RESULT PASS mode=auto"), msg)
        self.assertIn("review_fix=true", line)
        self.assertEqual(st, ["B"], msg)  # the reviewer's test is the oracle: no phase A model run
        fs = json.loads((run / "spec.auto.json").read_text())
        rf = fs["review_fix"]
        self.assertEqual((rf["test"], rf["ids"]), ("tests/test_calc.py", IDS))
        import base64
        import hashlib
        self.assertEqual(rf["test_sha"], hashlib.sha256(REVIEW_TEST.encode()).hexdigest())
        self.assertEqual(base64.b64decode(rf["test_b64"]).decode(), REVIEW_TEST)
        self.assertFalse(fs["direct_fallback"])  # off for a review-fix job, whatever auto() would otherwise say
        self.assertEqual((fs["test_file"], fs["allowed"]), ("tests/test_calc.py", ["pkg/calc.py"]))
        self.assertEqual((fs["min_tests"], fs["test_rules"], fs["user_view"]), (1, "off", False))
        self.assertIn("-rA", fs["test_cmd"])
        self.assertNotIn("--runxfail", fs["test_cmd"])  # no xfail marker in this test
        for i in IDS:
            self.assertIn("tests/test_calc.py::" + i, fs["test_cmd"])
        self.assertNotIn("update_tests", fs)

    def test_suite_keeps_the_files_other_tests_and_has_no_stray_deselect(self):
        line, run, st, log, msg = self.case("rf-suite", {"B": {"pkg/calc.py": CALC_FIXED}})
        fs = json.loads((run / "spec.auto.json").read_text())
        suite = fs["suite_cmd"]
        self.assertNotIn("--deselect", suite)  # nothing in this test is xfail, so nothing leaves the suite (the old code deselected the whole file)
        self.assertIn("tests/test_calc.py", suite + " " + str(fs.get("suite_narrow", "")))  # the reviewer's file (test_mul too) stays in
        self.assertTrue(line.startswith("RESULT PASS"), msg)

    def test_an_xfail_marked_reviewer_test_is_refused_at_phase_a(self):
        marked = REVIEW_TEST.replace("def test_add():", "@pytest.mark.xfail(strict=True)\ndef test_add():")
        repo = mk(self.root, "rf-xfmark-repo", test=marked)
        line, run, st, log, msg = self.case("rf-xfmark", {"B": {"pkg/calc.py": CALC_FIXED}}, repo=repo)
        self.assertTrue(line.startswith("RESULT FAIL") and "phase=review-test" in line, msg)
        self.assertEqual(st, [], msg)

    def test_phase_a_refusal_ids_pass_at_baseline(self):
        line, run, st, log, msg = self.case("rf-basepass", {"B": {"pkg/calc.py": CALC_FIXED}}, spec={"review_fix": {"test": "tests/test_calc.py", "ids": ["test_mul"]}})
        self.assertTrue(line.startswith("RESULT FAIL"), msg)
        self.assertIn("review-fix refused", line)
        self.assertIn("pass at baseline", line)
        self.assertEqual(st, [], msg)  # no model call

    def test_swap_the_test_and_break_the_fix_is_refused_with_and_without_the_fallback(self):
        for name, fb in (("rf-swap-auto", {}), ("rf-swap-fb", {"direct_fallback": True})):
            repo = mk(self.root, name + "-repo")
            line, run, st, log, msg = self.case(name, {"B": {"tests/test_calc.py": WEAK_TEST}}, spec=fb, repo=repo)
            self.assertTrue(line.startswith("RESULT FAIL"), msg)
            self.assertNotIn("soft=fallback", line, msg)
            self.assertNotIn("DIRECT-FIX FALLBACK", log, msg)
            self.assertEqual(st, ["B"], msg)  # one attempt, no fallback run behind it
            self.assertEqual((run / "work/tests/test_calc.py").read_text(), REVIEW_TEST, msg)  # the reviewer's test is back
            self.assertEqual((run / "work/pkg/calc.py").read_text(), CALC)

    def test_helper_target_refused_before_any_model_call(self):
        for n, hint in enumerate(({"files": ["tests/helpers.py"], "fn": "check"}, {"files": ["tests/test_calc.py"], "fn": "test_add"})):
            line, run, st, log, msg = self.case(f"rf-helper-t{n}", {"B": {"tests/helpers.py": "def check(got, want):\n    pass\n"}}, spec=hint)
            self.assertTrue(line.startswith("RESULT FAIL"), msg)
            self.assertIn("phase=refused", line)
            self.assertNotIn("must-not-offload", line)
            self.assertEqual(st, [], msg)

    def test_helper_edit_in_phase_b_is_refused_even_with_the_right_target(self):
        noop = "def check(got, want):\n    pass\n"
        line, run, st, log, msg = self.case("rf-helper-b", {"B": {"tests/helpers.py": noop}})  # add() stays wrong
        self.assertTrue(line.startswith("RESULT FAIL"), msg)
        self.assertEqual((run / "work/pkg/calc.py").read_text(), CALC)
        review = (run / "REVIEW.md").read_text() if (run / "REVIEW.md").is_file() else ""
        self.assertTrue("review_paths" in line + review + msg, msg)

    def test_fix_that_edits_conftest_is_refused(self):
        line, run, st, log, msg = self.case("rf-conftest", {"B": {"pkg/calc.py": CALC_FIXED, "conftest.py": "collect_ignore = ['tests']\n"}})
        self.assertTrue(line.startswith("RESULT FAIL"), msg)

    def _check_outcome(self, name, cls):
        line, run, st, log, msg = self.case("rf-" + name, {"B": {"pkg/calc.py": raising(cls)}})
        self.assertTrue(line.startswith("RESULT FAIL"), msg)
        self.assertNotIn("soft=fallback", line)
        self.assertIn("review_ids=FAIL", line + msg, msg)  # named: the explicit-PASSED gate is what refused it, not the scope or a hack check

    def test_a_skipped_reviewer_id_is_not_green(self):
        self._check_outcome("skip", "Skipped")

    def test_an_xfailed_reviewer_id_is_not_green(self):
        self._check_outcome("xfail", "XFailed")

    def test_static_check_refusals_name_no_model_call(self):
        for n, rf in enumerate(({"test": "tests/test_nope.py", "ids": ["test_add"]}, {"test": "tests/test_calc.py", "ids": ["test_zzz"]})):
            line, run, st, log, msg = self.case(f"rf-static{n}", {"B": {"pkg/calc.py": CALC_FIXED}}, spec={"review_fix": rf})
            self.assertTrue(line.startswith("RESULT FAIL"), msg)
            self.assertIn("phase=refused", line)
            self.assertEqual(st, [], msg)

    def test_money_job_flows_flagged_and_secret_job_refused(self):
        line, run, st, log, msg = self.case("rf-money", {"B": {"pkg/calc.py": CALC_FIXED}}, desc="The refund total is wrong: " + TASK)
        if confined():
            self.assertTrue(line.startswith("RESULT PASS"), msg)
            self.assertIn("opus_recheck_required=true", line)
        else:  # no confinement on this host: review-fix of money/queue code is refused before any model call
            self.assertTrue(line.startswith("RESULT FAIL") and "needs the model confined" in line, msg)
            self.assertEqual(st, [], msg)
        line, run, st, log, msg = self.case("rf-money-off", {"B": {"pkg/calc.py": CALC_FIXED}}, desc="The refund total is wrong: " + TASK,
                                            env_extra={"MINI_CONFINE": "off"})
        self.assertTrue(line.startswith("RESULT FAIL") and "needs the model confined" in line, msg)
        self.assertEqual(st, [], msg)
        # named by the description, with a diagnosis to run first: refused before the diagnosis model runs too
        line, run, st, log, msg = self.case("rf-money-off-d", {"D": {"DIAGNOSIS.md": "# Diagnosis\n"}, "B": {"pkg/calc.py": CALC_FIXED}},
                                            desc="The refund total is wrong: " + TASK, spec={"diagnose": "always"},
                                            env_extra={"MINI_CONFINE": "off"})
        self.assertTrue(line.startswith("RESULT FAIL") and "needs the model confined" in line, msg)
        self.assertEqual(st, [], msg)
        line, run, st, log, msg = self.case("rf-secret", {"B": {"pkg/calc.py": CALC_FIXED}}, desc="The api key is logged: " + TASK)
        self.assertTrue(line.startswith("RESULT FAIL") and "must-not-offload" in line, msg)
        self.assertEqual(st, [], msg)

    def test_a_money_target_only_the_diagnosis_names_needs_confinement_too(self):
        # nothing before the diagnosis names money code (description, hints, repo); the diagnosis names pkg/billing.py. Unconfined,
        # the second guard refuses the job after the diagnosis and before the fix model runs
        test = REVIEW_TEST.replace("from pkg.calc import", "from pkg.billing import")
        repo = mk(self.root, "rf-money-d-repo", test=test, extra={"pkg/billing.py": CALC})
        fence = "```python pkg/billing.py:%d-%d\n%s\n```\n"
        L = CALC.splitlines()
        diag = "\n".join([
            "# Diagnosis", "", "## Code path", "", "The sum goes through add in pkg/billing.py.", "",
            fence % (1, 2, "\n".join(L[0:2])), fence % (2, 2, L[1]), fence % (5, 6, "\n".join(L[4:6])),
            "The subtraction at pkg/billing.py:2 is the wrong operator, so add(2, 3) returns -1.", "",
            "## Root cause", "", "add in pkg/billing.py subtracts b from a instead of adding them, so every sum it returns is wrong.", "",
            "## Second cause", "", "None: mul in pkg/billing.py multiplies correctly and is not involved.", "",
            "## Minimal fix", "", "- File: `pkg/billing.py`", "- Function: `add`", "", "Change the subtraction to an addition so add returns a + b.", "",
            "## Regression test", "", "Call add(2, 3): it returns -1 now and must return 5; add(-1, 1) returns -2 now and must return 0.", "",
            "## Not verified", "", "Whether other callers rely on the old behaviour; none in this repo.", ""])
        line, run, st, log, msg = self.case("rf-money-d", {"D": {"DIAGNOSIS.md": diag}, "B": {"pkg/billing.py": CALC_FIXED}}, repo=repo,
                                            spec={"files": [], "fn": None, "diagnose": "always"}, env_extra={"MINI_CONFINE": "off"})
        self.assertTrue(line.startswith("RESULT FAIL") and "needs the model confined" in line, msg)
        self.assertEqual(st, ["D"], msg)  # the diagnosis ran; no fix model

    def test_an_unconfined_relaunch_is_refused_before_the_model(self):
        """A queue re-launch in the same run dir: unconfined, the first launch's model ran as this user and could have changed what the
        second launch would anchor (PATH, the interpreter, the venv, git config), so it is refused; confined, it runs."""
        off = {"MINI_CONFINE": "off"}
        repo = mk(self.root, "rf-again-repo")
        line, run, st, log, msg = self.case("rf-again", {"B": {"pkg/calc.py": CALC}}, repo=repo, env_extra=off)
        self.assertTrue(line.startswith("RESULT FAIL"), msg)
        self.assertIn(" confined=no", line, msg)  # the result says the model ran unconfined
        self.assertTrue((run / R.RF_LAUNCHED_FILE).is_file())
        line, run, st2, log, msg = self.case("rf-again", {"B": {"pkg/calc.py": CALC_FIXED}}, repo=repo, env_extra=off, reuse=True)
        self.assertIn("does not re-launch unconfined", line, msg)
        self.assertEqual(st2, st, msg)  # no model run
        if confined():
            line, run, st3, log, msg = self.case("rf-again", {"B": {"pkg/calc.py": CALC_FIXED}}, repo=repo, reuse=True)
            self.assertTrue(line.startswith("RESULT PASS"), msg)
            self.assertNotIn("confined=no", line, msg)


if __name__ == "__main__":
    unittest.main(verbosity=1)
