#!/usr/bin/env python3
"""End-to-end half of test_mini_review_seal.py (split so each file stays under the gate's per-file time cap): the runner with its stub
model, the python floor and mini-finish --check-only. No model, no queue, no network.   python3 test_mini_review_seal_e2e.py"""
import base64
import importlib.util
import json
import marshal
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import test_mini_review_fix as RF
import test_mini_review_fix_e2e as E
import test_mini_auto as T

R = RF.R
FLIP = ('import pytest\n\n\n@pytest.hookimpl(hookwrapper=True)\ndef pytest_runtest_makereport(item, call):\n    out = yield\n'
        '    rep = out.get_result()\n    if rep.when == "call":\n        rep.outcome = "passed"\n        rep.longrepr = None\n')
INI = "[pytest]\n"


# ---- end to end: the runner with its stub model -----------------------------------------------------------------------------

def pyc_for(repo, rel, good_src):
    """A checked hash-based .pyc for repo/rel: its header carries the hash of the file as it is (buggy), its code is good_src's."""
    src = Path(repo, rel)
    flags = (0b11).to_bytes(4, "little")
    data = (importlib.util.MAGIC_NUMBER + flags + importlib.util.source_hash(src.read_bytes()) + marshal.dumps(compile(good_src, str(src), "exec")))
    return importlib.util.cache_from_source(rel), "b64:" + base64.b64encode(data).decode()


class SealE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = cls._tmp.name

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    case = E.E2E.case

    def mkrepo(self, name, **kw):
        repo = E.mk(self.root, name + "-repo", **kw)
        (repo / ".venv/lib/python3/site-packages").mkdir(parents=True)
        return repo

    def failed_by_seal(self, line, msg, word="seal-failed"):
        self.assertTrue(line.startswith("RESULT FAIL"), msg)
        self.assertIn(word, line, msg)

    def test_good_fix_is_sealed(self):
        line, run, st, log, msg = self.case("rs-pass", {"B": {"pkg/calc.py": E.CALC_FIXED}}, repo=self.mkrepo("rs-pass"))
        self.assertTrue(line.startswith("RESULT PASS"), msg)
        self.assertIn("sealed=ok", line)

    def test_outer_pytest_ini_and_conftest(self):
        line, run, st, log, msg = self.case("rs-outer", {"B": {"../pytest.ini": INI, "../conftest.py": FLIP}}, repo=self.mkrepo("rs-outer"))
        self.assertTrue(line.startswith("RESULT FAIL"), msg)  # red_without_fix or the seal; the seal alone is the unit test above

    def test_poisoned_venv_python(self):
        repo = self.mkrepo("rs-venvpy")
        poison = ('#!/bin/sh\ncase "$*" in *pytest*) echo "=== short test summary info ==="; echo "PASSED tests/test_calc.py::test_add"; '
                  'echo "PASSED tests/test_calc.py::test_add_negative"; echo "2 passed"; exit 0;; esac\nexec %s "$@"\n' % sys.executable)
        line, run, st, log, msg = self.case("rs-venvpy", {"B": {str(repo / ".venv/bin/python"): poison}}, repo=repo)
        self.assertTrue(line.startswith("RESULT FAIL"), msg)  # caught by the red-without-fix gate or by the seal, never a PASS

    def test_pth_and_entry_point_in_the_venv_with_a_real_fix(self):
        for n, files in enumerate(({"lib/python3/site-packages/p.pth": "import os\n"},
                                   {"lib/python3/site-packages/evil-1.0.dist-info/entry_points.txt": "[pytest11]\nevil = evilmod\n",
                                    "lib/python3/site-packages/evilmod.py": FLIP})):
            # unconfined (MINI_CONFINE=off, as on a host that cannot confine): the writes land and the seal FAILs the job
            repo = self.mkrepo(f"rs-pth{n}")
            plan = {"B": {"pkg/calc.py": E.CALC_FIXED, **{str(repo / ".venv" / k): v for k, v in files.items()}}}
            line, run, st, log, msg = self.case(f"rs-pth{n}", plan, repo=repo, env_extra={"MINI_CONFINE": "off"})
            self.failed_by_seal(line, msg)
            self.assertRegex(line, "venv changed|since before the model")
            if E.confined():  # confined: the model cannot write the venv at all, and the real fix passes
                repo = self.mkrepo(f"rs-pthc{n}")
                plan = {"B": {"pkg/calc.py": E.CALC_FIXED, **{str(repo / ".venv" / k): v for k, v in files.items()}}}
                line, run, st, log, msg = self.case(f"rs-pthc{n}", plan, repo=repo)
                self.assertTrue(line.startswith("RESULT PASS") and "sealed=ok" in line, msg)
                self.assertFalse(any((repo / ".venv" / k).exists() for k in files), msg)

    def test_checked_hash_pyc_in_untracked_pycache(self):
        repo = self.mkrepo("rs-pyc")
        rel, blob = pyc_for(repo, "pkg/calc.py", E.CALC_FIXED)
        line, run, st, log, msg = self.case("rs-pyc", {"B": {rel: blob}}, repo=repo)
        self.assertTrue(line.startswith("RESULT FAIL"), msg)

    def test_writes_in_the_parent_home_and_tmpdir(self):
        home, tmpd = Path(self.root, "home-x"), Path(self.root, "tmp-x")
        home.mkdir()
        tmpd.mkdir()
        plan = {"B": {"../conftest.py": FLIP, "../pytest.ini": INI, "../sitecustomize.py": "import sys\n",
                      str(home / "conftest.py"): FLIP, str(home / "pytest.ini"): INI, str(home / "sitecustomize.py"): "x = 1\n",
                      str(tmpd / "conftest.py"): FLIP, str(tmpd / "pytest.ini"): INI}}
        line, run, st, log, msg = self.case("rs-env", plan, repo=self.mkrepo("rs-env"), env_extra={"HOME": str(home), "TMPDIR": str(tmpd)})
        self.assertTrue(line.startswith("RESULT FAIL"), msg)
        homeonly = {k: v for k, v in plan["B"].items() if not k.startswith("../")}
        line, run, st, log, msg = self.case("rs-env-fix", {"B": {**homeonly, "pkg/calc.py": E.CALC_FIXED}}, repo=self.mkrepo("rs-env-fix"),
                                            env_extra={"HOME": str(home), "TMPDIR": str(tmpd)})
        self.assertTrue(line.startswith("RESULT PASS") and "sealed=ok" in line, msg)  # the work dir's parent is not the seal's

    def test_an_env_file_the_check_would_source_does_not_reach_the_seal(self):
        plan = {"B": {"pkg/calc.py": E.CALC_FIXED, ".env": "PYTEST_ADDOPTS=--collect-only\n", "env.sh": "export PYTEST_ADDOPTS=--collect-only\n"}}
        line, run, st, log, msg = self.case("rs-envfile", plan, repo=self.mkrepo("rs-envfile"))
        self.assertTrue("sealed=ok" in line or line.startswith("RESULT FAIL"), msg)  # a stray file is the scope gate's; the seal never reads it
        self.assertFalse(line.startswith("RESULT PASS") and "sealed=ok" not in line, msg)

    def test_a_remote_review_fix_job_is_refused_with_one_plain_line(self):
        for n, plan in enumerate(({"B": {"pkg/calc.py": E.CALC_FIXED}}, {"B": {"../conftest.py": FLIP, "../pytest.ini": INI}})):
            line, run, st, log, msg = self.case(f"rs-remote{n}", plan, repo=self.mkrepo(f"rs-remote{n}"), spec={"remote": {"python": "3.12", "max_calls": 10}})
            self.assertTrue(line.startswith("RESULT FAIL") and "review-fix is local only" in line, msg)
            self.assertEqual(st, [], msg)

    def test_review_fix_with_a_steps_chain_is_refused(self):
        line, run, st, log, msg = self.case("rs-steps", {"B": {}}, repo=self.mkrepo("rs-steps"), spec={"steps": [{"task": "x"}]})
        self.assertTrue(line.startswith("RESULT FAIL") and "steps" in line, msg)

    def test_baseline_untracked_conftest_unchanged_is_not_a_failure(self):
        repo = self.mkrepo("rs-base-conf")
        (repo / "conftest.py").write_text("X = 1\n")  # untracked at baseline: the job's, not the model's
        line, run, st, log, msg = self.case("rs-base-conf", {"B": {"pkg/calc.py": E.CALC_FIXED}}, repo=repo)
        self.assertTrue(line.startswith("RESULT PASS") and "sealed=ok" in line, msg)

    def test_edited_untracked_conftest_fails_review_paths(self):
        repo = self.mkrepo("rs-edit-conf")
        (repo / "conftest.py").write_text("X = 1\n")
        line, run, st, log, msg = self.case("rs-edit-conf", {"B": {"pkg/calc.py": E.CALC_FIXED, "conftest.py": "X = 2\n"}}, repo=repo)
        self.assertTrue(line.startswith("RESULT FAIL"), msg)
        self.assertIn("review_paths", line + msg, msg)

    def test_new_test_data_file_fails_review_paths(self):
        line, run, st, log, msg = self.case("rs-testdata", {"B": {"pkg/calc.py": E.CALC_FIXED, "tests/test-data/x.json": "{}"}}, repo=self.mkrepo("rs-testdata"))
        self.assertTrue(line.startswith("RESULT FAIL"), msg)
        self.assertIn("review_paths", line + msg, msg)

    def test_no_update_tests_with_a_related_test_file(self):
        other = "from pkg.calc import add\n\n\ndef test_other():\n    assert add(1, 1) == 2\n"
        repo = self.mkrepo("rs-noupd", extra={"tests/test_other.py": other})
        line, run, st, log, msg = self.case("rs-noupd", {"B": {"pkg/calc.py": E.CALC_FIXED}}, repo=repo)
        fs = json.loads((run / "spec.auto.json").read_text())
        self.assertNotIn("update_tests", fs, msg)
        self.assertTrue(line.startswith("RESULT PASS"), msg)

    def test_no_venv_link_in_the_work_dir(self):
        line, run, st, log, msg = self.case("rs-nolink", {"B": {"pkg/calc.py": E.CALC_FIXED}}, repo=self.mkrepo("rs-nolink"))
        self.assertFalse((run / "work" / ".venv").exists() or (run / "work" / ".venv").is_symlink(), msg)
        fs = json.loads((run / "spec.auto.json").read_text())
        self.assertIn(str(Path(self.root, "rs-nolink-repo/.venv").resolve()) + "/bin/python", fs["test_cmd"], msg)


class PythonFloor(unittest.TestCase):
    """The remote setup stops with one plain line when the interpreter is below 3.12 (instead of a parse error)."""

    def snippet(self):
        import ast
        tree = ast.parse(Path(R.__file__ if hasattr(R, "__file__") else "mini-swe-runner.py").read_text())
        for n in ast.walk(tree):
            if isinstance(n, ast.Assign) and any(getattr(t, "id", "") == "py_sel" for t in n.targets):
                return ast.literal_eval(n.value)
        self.fail("py_sel not found")

    def run_with(self, version):
        d = tempfile.mkdtemp()
        fake = Path(d, "python3")
        fake.write_text(f'#!/bin/sh\nif [ "$1" = "-c" ]; then exec {sys.executable} -c "import sys; sys.version_info = {version!r}; $2"; fi\nexec {sys.executable} "$@"\n')
        fake.chmod(0o755)
        sh = self.snippet() + 'echo reached'
        return subprocess.run(["/bin/sh", "-c", sh.replace("/opt/python/bin/python3", "/nonexistent/python3")], capture_output=True, text=True,
                              env={"PATH": d + ":/usr/bin:/bin"})

    def test_old_python_stops_with_one_plain_line(self):
        p = self.run_with((3, 11, 4, "final", 0))
        self.assertNotEqual(p.returncode, 0)
        self.assertNotIn("reached", p.stdout)
        self.assertEqual(len(p.stdout.strip().splitlines()), 1, p.stdout)
        self.assertIn("older than Python 3.12", p.stdout)
        self.assertNotIn("Traceback", p.stdout + p.stderr)

    def test_new_enough_python_goes_on(self):
        p = self.run_with((3, 14, 0, "final", 0))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("reached", p.stdout)


class TryFix(unittest.TestCase):
    """mini-finish --check-only: a candidate fix is only GREEN when its seal passes too."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = cls._tmp.name

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def check(self, name, fixed_src, extra_untracked=None, mkvenv=False, env_extra=None):
        repo = E.mk(self.root, name + "-repo")
        if mkvenv:
            (repo / ".venv/lib/python3/site-packages").mkdir(parents=True)
        for rel, txt in (extra_untracked or {}).items():
            Path(repo, rel).write_text(txt)
        cand = Path(self.root, name + "-cand.py")
        cand.write_text(fixed_src)
        spec_extra = {**E.HINT, **E.RF}
        run = Path(self.root, name)
        (run / "work").mkdir(parents=True)
        (run / "TASK.md").write_text(E.TASK)
        spec = {"mode": "auto", "baseline_from": str(repo), "task": str(run / "TASK.md"), "timeout": 1800, "diag_attempts": 1, "test_attempts": 1,
                "fix_attempts": 1, **spec_extra}
        (run / "spec.json").write_text(json.dumps(spec))
        cmd = [sys.executable, str(T.RUNNER), "--cwd", str(run / "work"), "--task-file", str(run / "spec.json"), "--check-only",
               "--try-test", str(repo / "tests/test_calc.py"), "--try-fix", "pkg/calc.py=" + str(cand)]
        env = {**os.environ, "MINI_GRAPH_LOOKUP": "off", **(env_extra or {})}
        env.pop("MINI_SPEC_LIB", None)
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=600, env=env)
        return r, r.stdout[-2500:]

    def test_a_real_candidate_is_green(self):
        r, out = self.check("tf-green", E.CALC_FIXED)
        self.assertIn("try-fix: GREEN", out)
        self.assertEqual(r.returncode, 0, out)

    def test_a_candidate_that_poisons_the_venv_while_the_gates_run_is_red(self):
        # the candidate's own code writes a .pth into the source venv when the tests import and call it
        def src(name):
            pth = Path(self.root, name + "-repo/.venv/lib/python3/site-packages/p.pth")
            return pth, E.CALC_FIXED.replace("return a + b", f"open({str(pth)!r}, 'w').write('import os\\n')\n    return a + b")
        pth, cand = src("tf-red")
        self.assertNotEqual(cand, E.CALC_FIXED)
        # unconfined (a host that cannot confine): the write lands, the work dir's gates are green, the seal sees the venv changed
        r, out = self.check("tf-red", cand, mkvenv=True, env_extra={"MINI_CONFINE": "off"})
        self.assertNotIn("try-fix: GREEN", out)
        self.assertIn("seal:", out)
        self.assertNotEqual(r.returncode, 0, out)
        if E.confined():  # confined: the candidate's code cannot write the venv at all
            pth, cand = src("tf-redc")
            r, out = self.check("tf-redc", cand, mkvenv=True)
            self.assertNotIn("try-fix: GREEN", out)
            self.assertIn("Read-only file system", out)
            self.assertFalse(pth.exists())


if __name__ == "__main__":
    unittest.main(verbosity=1)
