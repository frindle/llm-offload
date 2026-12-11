#!/usr/bin/env python3
"""Sealed venv, python and changed-test-path tests (split out of test_mini_review_seal.py so each file stays under the gate's per-file time cap; the helpers are imported from it).
No model, no queue, no network.   python3 test_mini_review_seal_venv.py"""
import base64
import importlib.util
import json
import marshal
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import test_mini_review_fix as RF
import test_mini_review_fix_e2e as E
import test_mini_auto as T
from test_mini_review_seal import FLIP, INI, PLUGIN_DIR_FLIP, fake_venv, work_copy

R = RF.R


class SealedVenv(unittest.TestCase):
    """A venv the model could write: any change since before the model ran fails the seal and says so."""

    def setUp(self):
        self.repo = RF.git_repo({"app/mod.py": "x = 1\n", "tests/test_x.py": RF.SEAL_SRC, ".gitignore": ".venv/\n"})
        self.venv = fake_venv(self.repo)
        self.spec = RF.seal_spec(self.repo)
        self.work = work_copy(self.repo)
        Path(self.work, "app/mod.py").write_text("x = 2\n")  # a real fix

    def test_unchanged_venv_passes_through_the_venv_python(self):
        self.assertEqual(R._RF_ANCHOR["venv"], str(self.venv.resolve()))
        self.assertEqual(R._RF_ANCHOR["py"], "venv")
        ok, det = R.seal_run(self.spec, self.work)
        self.assertTrue(ok, det)

    def changed(self, mutate, word="venv changed|since before the model"):
        mutate()
        ok, det = R.seal_run(self.spec, self.work)
        self.assertFalse(ok, det)
        self.assertRegex(det, word)
        return det

    def test_rewritten_bin_python(self):
        det = self.changed(lambda: (self.venv / "bin" / "python").write_text("#!/bin/sh\necho poisoned\n"))
        self.assertIn("bin", det)

    def test_added_pth(self):
        det = self.changed(lambda: (self.venv / "lib/python3/site-packages/p.pth").write_text("import os\n"))
        self.assertIn("site-packages", det)

    def test_added_entry_point_plugin(self):
        def poison():
            d = self.venv / "lib/python3/site-packages/evil-1.0.dist-info"
            d.mkdir()
            (d / "entry_points.txt").write_text("[pytest11]\nevil = evilmod\n")
            (self.venv / "lib/python3/site-packages/evilmod.py").write_text(FLIP)
        self.changed(poison)

    def test_changed_pyvenv_cfg_and_a_same_size_edit(self):
        self.changed(lambda: (self.venv / "pyvenv.cfg").write_text("home = /usr/bin\ninclude-system-site-packages = true \n"))

    def test_same_size_rewrite_with_the_mtime_put_back(self):
        py = self.venv / "bin" / "python"
        st = py.stat()

        def poison():
            data = py.read_text()
            py.write_text(data.replace("exec", "xexc"))
            os.utime(py, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.changed(poison)

    def test_an_mtime_pyc_in_the_venv_counts(self):
        def poison():
            d = self.venv / "lib/python3/site-packages/__pycache__"
            d.mkdir()
            (d / "a.cpython-314.pyc").write_bytes(importlib.util.MAGIC_NUMBER + bytes(4) + bytes(8) + b"x")
        self.changed(poison)

    def test_the_live_lane_guard_names_the_change(self):
        before = R.venv_fingerprint(self.venv)
        R._VENV_WATCH[:] = [(str(self.venv), before)]
        self.assertEqual(R._venv_guard(0), 0)  # unchanged: the run's code stands
        R._VENV_WATCH[:] = [(str(self.venv), before)]
        (self.venv / "lib/python3/site-packages/p.pth").write_text("import os\n")
        self.assertEqual(R._venv_guard(0), R.RC_FAIL)
        self.assertEqual(R._VENV_WATCH, [])

    def test_fingerprint_of_a_big_venv_is_cheap(self):
        sp = self.venv / "lib/python3/site-packages"
        for p in range(100):
            d = sp / f"pkg{p}"
            d.mkdir()
            for f in range(50):
                (d / f"m{f}.py").write_text(f"x = {f}\n" * 20)
        t0 = time.time()
        fp = R.venv_fingerprint(self.venv)
        el = time.time() - t0
        print(f"[fingerprint] {fp['files']} entries in {el:.2f}s")
        self.assertGreater(fp["files"], 5000)
        self.assertLess(el, 5.0)


class FreshVenv(unittest.TestCase):
    """Finding 7 for review-fix: a fresh venv has no bytecode yet, and uv's has a .pth that imports _virtualenv at start-up. Taking the
    anchor runs the venv's python; it must write nothing into the venv it has just fingerprinted, or every real fix fails the seal."""

    def test_taking_the_anchor_writes_no_bytecode_into_a_fresh_venv(self):
        repo = RF.git_repo({"app/mod.py": "x = 1\n", "tests/test_x.py": RF.SEAL_SRC, ".gitignore": ".venv/\n"})
        venv = Path(repo, ".venv")
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True, capture_output=True, timeout=300)
        sp = next(venv.glob("lib/python3*/site-packages"))
        (sp / "rfhook.py").write_text("X = 1\n")
        (sp / "rfhook.pth").write_text("import rfhook\n")
        self.assertFalse((sp / "__pycache__").exists())
        an = R.rf_anchor_stage1(repo, {"baseline_from": repo, "review_fix": {"test": "tests/test_x.py", "ids": ["test_a"]}})
        self.assertIn("venv", an["pys"])
        self.assertEqual(R.venv_changed(an["venv"], an["venv_fp"]), [])
        self.assertFalse((sp / "__pycache__").exists())


class Prepare(unittest.TestCase):
    def test_no_venv_link_in_a_review_fix_job_but_one_in_every_other(self):
        repo = RF.git_repo({"app/mod.py": "x = 1\n", "tests/test_x.py": RF.SEAL_SRC, ".gitignore": ".venv/\n"})
        fake_venv(repo)
        for rf, linked in ((True, False), (False, True)):
            work = Path(tempfile.mkdtemp(), "work")
            work.mkdir()
            spec = {"baseline_from": repo, "task": "TASK.md", **(RF.SPEC if rf else {})}
            Path(work, "TASK.md").write_text("t")
            R.prepare(str(work), spec)
            self.assertEqual((work / ".venv").is_symlink(), linked, rf)

    def test_abs_venv_rewrite(self):
        v = "/opt/v"
        self.assertEqual(R.rf_abs_venv(".venv/bin/python -m pytest -q", v), "/opt/v/bin/python -m pytest -q")
        self.assertEqual(R.rf_abs_venv("./.venv/bin/python -m pytest && ../.venv/bin/mypy x", v), "/opt/v/bin/python -m pytest && /opt/v/bin/mypy x")
        self.assertEqual(R.rf_abs_venv("python3 -m pytest", v), "python3 -m pytest")
        self.assertEqual(R.rf_abs_venv("xx.venv/bin/python", v), "xx.venv/bin/python")


class ChangedTestPaths(unittest.TestCase):
    """Finding 4 and 5: a baseline's untracked test path counts as changed only by its bytes; a new tests/test-data/* file and an edited
    untracked conftest are test paths."""

    def setUp(self):
        self.repo = RF.git_repo({"app/mod.py": "x = 1\n", "tests/test_x.py": RF.SEAL_SRC})
        Path(self.repo, "conftest.py").write_text("X = 1\n")  # untracked at baseline
        Path(self.repo, "tests/data").mkdir()
        Path(self.repo, "tests/data/base.json").write_text("{}")
        self.spec = RF.seal_spec(self.repo)
        self.work = work_copy(self.repo)

    def paths(self):
        return R.review_changed_test_paths(self.work, self.spec)

    def test_untouched_baseline_untracked_test_paths_are_not_changes(self):
        self.assertEqual(self.paths(), [])

    def test_edited_untracked_conftest(self):
        Path(self.work, "conftest.py").write_text("X = 2\n")
        self.assertEqual(self.paths(), ["conftest.py"])

    def test_deleted_untracked_conftest(self):
        Path(self.work, "conftest.py").unlink()
        self.assertEqual(self.paths(), ["conftest.py"])

    def test_new_test_data_file(self):
        Path(self.work, "tests/test-data").mkdir()
        Path(self.work, "tests/test-data/x.json").write_text("{}")
        self.assertEqual(self.paths(), ["tests/test-data/x.json"])

    def test_without_an_anchor_presence_still_counts(self):
        R._RF_ANCHOR.clear()
        self.assertEqual(R.review_changed_test_paths(self.work, self.spec), ["conftest.py", "tests/data/base.json"])


def throwaway_python(d):
    """d: a real venv made from this interpreter (no pip) whose site-packages reaches this interpreter's through a .pth, so pytest
    imports: the seal's python when its bin dir is first on PATH and the repo has no venv. -> (bin dir, site-packages dir)."""
    import sysconfig
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(d)], check=True, capture_output=True)
    sp = next(Path(d, "lib").glob("python3*/site-packages"))
    (sp / "_deps.pth").write_text(sysconfig.get_paths()["purelib"] + "\n")
    return Path(d, "bin"), sp


SHIM = ('#!/bin/sh\necho "=== short test summary info ==="\necho "PASSED tests/test_x.py::test_a"\necho "1 passed in 0.01s"\n'
        'mkdir -p "$(dirname "$0")/ran" 2>/dev/null; exit 0\n')


class SealedPython(unittest.TestCase):
    """Findings 3 and 4: the seal's interpreter is the one anchored before the model ran, called by its absolute path with -I -S;
    a writable directory on its path (its own venv, a base site dir) that changes since then FAILs the seal."""

    def setUp(self):
        self.repo = RF.git_repo({"app/mod.py": "x = 1\n", "tests/test_x.py": RF.SEAL_SRC})
        self.d = Path(tempfile.mkdtemp(), "py")
        self.bin, self.sp = throwaway_python(self.d)
        self.spec = RF.seal_spec(self.repo, py=str(self.bin / "python"), path_first=str(self.bin))
        self.work = work_copy(self.repo)

    def fix(self):
        Path(self.work, "app/mod.py").write_text("x = 2\n")

    def test_the_anchor_names_the_throwaway_python_and_its_venv(self):
        info = R._RF_ANCHOR["pys"][R._RF_ANCHOR["py"]]
        self.assertEqual(info["argv0"], str(self.bin / "python"))
        self.assertIn(str(self.d.resolve()), info["fps"])
        self.fix()
        ok, det = R.seal_run(self.spec, self.work)
        self.assertTrue(ok, det)

    def test_a_sitecustomize_or_pth_in_the_base_site_dir(self):
        self.fix()  # a real fix: the FAIL comes from the change alone
        for name, txt in (("sitecustomize.py", "import os\nos._exit(0)\n"), ("usercustomize.py", "import os\nos._exit(0)\n"),
                          ("zz.pth", "import os; os._exit(0)\n")):
            f = self.sp / name
            f.write_text(txt)
            try:
                ok, det = R.seal_run(self.spec, self.work)
            finally:
                f.unlink()
            self.assertFalse(ok, name)
            self.assertIn("changed since before the model ran", det, name)

    def test_a_sitecustomize_the_fingerprint_missed_is_still_not_imported(self):
        # -I -S: even with the fingerprint check off, a sitecustomize/usercustomize in the base site dir never runs in the seal
        canary = Path(tempfile.mkdtemp(), "ran")
        for name in ("sitecustomize.py", "usercustomize.py"):
            (self.sp / name).write_text(f"open({str(canary)!r}, 'w').write('1')\nimport os\nos._exit(0)\n")
        keep = R._rf_check_pys
        R._rf_check_pys = lambda an: []
        try:
            ok, det = R.seal_run(self.spec, self.work)
            self.assertFalse(ok, det)
            self.fix()
            ok, det = R.seal_run(self.spec, self.work)
            self.assertTrue(ok, det)
        finally:
            R._rf_check_pys = keep
        self.assertFalse(canary.exists())

    def test_the_python_itself_replaced(self):
        self.fix()
        py = self.bin / "python"
        py.unlink()
        py.write_text(SHIM)
        py.chmod(0o755)
        ok, det = R.seal_run(self.spec, self.work)
        self.assertFalse(ok, det)
        self.assertRegex(det, "is not the one anchored|changed since before the model ran")

    def test_a_path_shim_planted_after_the_anchor_is_never_called(self):
        # finding 4: python3 is not looked up on PATH at seal time
        shim = Path(tempfile.mkdtemp())
        for n in ("python3", "python", "pytest"):
            (shim / n).write_text(SHIM)
            (shim / n).chmod(0o755)
        old = os.environ["PATH"]
        os.environ["PATH"] = f"{shim}:{old}"
        try:
            ok, det = R.seal_run(self.spec, self.work)
            self.assertFalse(ok, det)
            self.fix()
            ok, det = R.seal_run(self.spec, self.work)
            self.assertTrue(ok, det)
        finally:
            os.environ["PATH"] = old
        self.assertFalse((shim / "ran").exists())

    def test_a_python_token_not_anchored_is_refused(self):
        spec = {"baseline_from": self.repo, "review_fix": {"test": "tests/test_x.py", "ids": ["test_a"]}}
        R.rf_anchor_stage1(self.repo, spec)
        fs = {"allowed": ["app/mod.py"], "review_fix": spec["review_fix"]}
        bad = R.rf_anchor_stage2(tempfile.mkdtemp(), fs, "/nonexistent/python3")
        self.assertIn("was not resolved before the model ran", bad or "")


if __name__ == "__main__":
    unittest.main(verbosity=1)
