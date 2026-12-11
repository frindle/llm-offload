#!/usr/bin/env python3
"""The venv fingerprint and the live lane's venv guard: the source project's venv (the old work/.venv symlink's target) is fingerprinted
before the model runs and again after; a change fails the job (RESULT FAIL venv-changed). Unit tests of the fingerprint (it must see a
rewritten bin/python, a .pth, an entry-point plugin, a same-size rewrite with the mtime put back at any size, any new .pyc) and a run of the
runner with its stub model. No model, no queue, no network.   python3 test_mini_venv_guard.py"""
import importlib.util
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

import test_mini_auto as T
import test_mini_review_fix as RF

R = RF.R


def fake_venv(repo):
    vb = Path(repo, ".venv", "bin")
    vb.mkdir(parents=True)
    (vb / "python").write_text(f'#!/bin/sh\nexec {sys.executable} "$@"\n')
    (vb / "python").chmod(0o755)
    Path(repo, ".venv", "lib", "python3", "site-packages").mkdir(parents=True)
    Path(repo, ".venv", "pyvenv.cfg").write_text("home = /usr/bin\ninclude-system-site-packages = false\n")
    return Path(repo, ".venv")


class Fingerprint(unittest.TestCase):
    def setUp(self):
        self.repo = RF.git_repo({"app/mod.py": "x = 1\n"})
        self.venv = fake_venv(self.repo)
        self.fp = R.venv_fingerprint(self.venv)

    def changed(self, mutate, group):
        self.assertEqual(R.venv_changed(self.venv, self.fp), [])
        mutate()
        bad = R.venv_changed(self.venv, self.fp)
        self.assertTrue(any(group in b for b in bad), bad)

    def test_rewritten_bin_python(self):
        self.changed(lambda: (self.venv / "bin" / "python").write_text("#!/bin/sh\necho poisoned\n"), "bin")

    def test_added_pth(self):
        self.changed(lambda: (self.venv / "lib/python3/site-packages/p.pth").write_text("import os\n"), "site-packages")

    def test_added_entry_point_plugin(self):
        def poison():
            d = self.venv / "lib/python3/site-packages/evil-1.0.dist-info"
            d.mkdir()
            (d / "entry_points.txt").write_text("[pytest11]\nevil = evilmod\n")
        self.changed(poison, "site-packages")

    def test_changed_pyvenv_cfg(self):
        self.changed(lambda: (self.venv / "pyvenv.cfg").write_text("home = /usr/bin\ninclude-system-site-packages = true \n"), "pyvenv")

    def test_same_size_rewrite_with_the_mtime_put_back(self):
        py = self.venv / "bin" / "python"
        st = py.stat()

        def poison():
            py.write_text(py.read_text().replace("exec", "xexc"))
            os.utime(py, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.changed(poison, "bin")

    def test_every_new_or_changed_pyc_counts_hash_or_mtime(self):
        # finding 8: an mtime-checked .pyc is imported later just like a hash-checked one, so any bytecode the run adds is a change
        sp = self.venv / "lib/python3/site-packages"
        (sp / "__pycache__").mkdir()
        fp0 = R.venv_fingerprint(self.venv)
        (sp / "__pycache__" / "a.cpython-314.pyc").write_bytes(importlib.util.MAGIC_NUMBER + bytes(4) + bytes(8) + b"x")
        self.assertTrue(R.venv_changed(self.venv, fp0))
        fp1 = R.venv_fingerprint(self.venv)
        (sp / "__pycache__" / "b.cpython-314.pyc").write_bytes(importlib.util.MAGIC_NUMBER + (1).to_bytes(4, "little") + bytes(8) + b"x")
        self.assertTrue(R.venv_changed(self.venv, fp1))
        fp2 = R.venv_fingerprint(self.venv)
        a = sp / "__pycache__" / "a.cpython-314.pyc"
        st = a.stat()
        a.write_bytes(importlib.util.MAGIC_NUMBER + bytes(4) + bytes(8) + b"y")  # same size, mtime put back
        os.utime(a, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertTrue(R.venv_changed(self.venv, fp2))

    def test_a_big_same_size_rewrite_with_the_mtime_put_back(self):
        big = self.venv / "lib/python3/site-packages/big.so"
        big.write_bytes(b"a" * (2 << 20))
        fp0 = R.venv_fingerprint(self.venv)
        st = big.stat()
        big.write_bytes(b"a" * ((2 << 20) - 1) + b"b")  # one byte at the end of a 2 MiB file
        os.utime(big, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertEqual(big.stat().st_size, st.st_size)
        self.assertEqual(R.venv_changed(self.venv, fp0), ["site-packages/big.so"])

    def test_a_symlink_retargeted(self):
        ln = self.venv / "bin" / "python3"
        ln.symlink_to("python")
        fp0 = R.venv_fingerprint(self.venv)
        ln.unlink()
        ln.symlink_to("/bin/sh")
        self.assertEqual(R.venv_changed(self.venv, fp0), ["bin"])

    def test_the_guard_names_the_change_and_clears_its_watch(self):
        R._VENV_WATCH[:] = [(str(self.venv), self.fp)]
        self.assertEqual(R._venv_guard(0), 0)  # unchanged: the run's code stands
        R._VENV_WATCH[:] = [(str(self.venv), self.fp)]
        (self.venv / "lib/python3/site-packages/p.pth").write_text("import os\n")
        self.assertEqual(R._venv_guard(0), R.RC_FAIL)
        self.assertEqual(R._VENV_WATCH, [])

    def test_fingerprint_of_a_5k_file_venv_is_cheap(self):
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


class LiveLane(unittest.TestCase):
    """Every mode but review-fix (which has the seal): the source venv is fingerprinted before and after the run; a change fails the job."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = cls._tmp.name

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def run_job(self, name, poison):
        repo = T.mkpyrepo(self.root, name + "-repo", src=T.DOC_SRC, test=T.DOC_OLD_T)
        (repo / ".venv/lib/python3/site-packages").mkdir(parents=True)
        plan = {"A": {"@test": T.DOC_A_TEST}, "B": {"pkg/util.py": T.DOC_FIXED}}
        if poison:
            plan["B"][str(repo / ".venv/lib/python3/site-packages/p.pth")] = "import os\n"
        hint = {"files": ["pkg/util.py"], "fn": "label", "diagnose": "skip", "auto_mutation": False, "doc_pass": False}
        r, res, run, st, _ = T.run_case(self.root, name, repo, plan, hint, desc=T.UPD_DESC)
        return r, (res[-1] if res else "")

    def test_an_untouched_venv_passes(self):
        r, line = self.run_job("ll-clean", False)
        self.assertTrue(line.startswith("RESULT PASS mode=auto"), line + r.stdout[-1500:])

    def test_a_pth_added_to_the_source_venv_fails_the_job(self):
        r, line = self.run_job("ll-pth", True)
        self.assertTrue(line.startswith("RESULT FAIL venv-changed"), line + r.stdout[-1500:])
        self.assertIn("site-packages", line)
        self.assertEqual(r.returncode, 1)

    def test_a_relaunch_and_mini_finish_compare_to_the_first_launch(self):
        """A re-launch in the same run dir (a queue resume) must not take the venv the first launch's model changed as its new
        baseline, and mini-finish must not check a job against it: both say so before anything runs."""
        repo = T.mkpyrepo(self.root, "ll-again-repo", src=T.DOC_SRC, test=T.DOC_OLD_T)
        (repo / ".venv/lib/python3/site-packages").mkdir(parents=True)
        hint = {"files": ["pkg/util.py"], "fn": "label", "diagnose": "skip", "auto_mutation": False, "doc_pass": False}
        plan = {"A": {"@test": T.DOC_A_TEST}, "B": {"pkg/util.py": T.DOC_FIXED,
                                                   str(repo / ".venv/lib/python3/site-packages/p.pth"): "import os\n"}}
        r, res, run, st, _ = T.run_case(self.root, "ll-again", repo, plan, hint, desc=T.UPD_DESC)
        self.assertTrue(res and res[-1].startswith("RESULT FAIL venv-changed"), r.stdout[-1500:])
        self.assertTrue((run / R.VENV_BEFORE_FILE).is_file())
        plan2 = {"A": {"@test": T.DOC_A_TEST}, "B": {"pkg/util.py": T.DOC_FIXED}}
        r, res, run, st2, _ = T.run_case(self.root, "ll-again", repo, plan2, hint, desc=T.UPD_DESC, reuse=True)
        self.assertTrue(res and res[-1].startswith("RESULT FAIL venv-changed"), r.stdout[-1500:])
        self.assertIn("since this job's first launch", res[-1])
        self.assertEqual(st2, st, "the model ran again")  # refused before any model run
        import importlib.machinery
        ld = importlib.machinery.SourceFileLoader("mini_finish_vg", str(Path(R.__file__).parent / "mini-finish"))
        mf = importlib.util.module_from_spec(importlib.util.spec_from_loader("mini_finish_vg", ld))
        ld.exec_module(mf)
        with self.assertRaises(mf.Refuse) as cm:
            mf.build_ctx({"id": "j1", "cwd": str(run / "work"), "task_file": str(run / "spec.json")})
        self.assertIn("changed since the job first ran", str(cm.exception))
        Path(repo, ".venv/lib/python3/site-packages/p.pth").unlink()  # the venv put back: the re-launch runs again
        r, res, run, st3, _ = T.run_case(self.root, "ll-again", repo, plan2, hint, desc=T.UPD_DESC, reuse=True)
        self.assertTrue(res and res[-1].startswith("RESULT PASS"), (res, r.stdout[-1500:]))


if __name__ == "__main__":
    unittest.main(verbosity=1)
