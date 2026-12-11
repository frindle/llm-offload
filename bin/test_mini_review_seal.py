#!/usr/bin/env python3
"""Tests of review-fix's sealed verdict (seal_run / review_seal): the model's work dir, the source venv and the environment are all things
the model can write, so a review-fix PASS is only believed after a run in a fresh tree with a fingerprinted interpreter. Unit tests of
the seal and of the venv fingerprint, then end-to-end runs with the runner's stub model (each attack below passed before the seal).
No model, no queue, no network.   python3 test_mini_review_seal.py"""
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

R = RF.R
FLIP = ('import pytest\n\n\n@pytest.hookimpl(hookwrapper=True)\ndef pytest_runtest_makereport(item, call):\n    out = yield\n'
        '    rep = out.get_result()\n    if rep.when == "call":\n        rep.outcome = "passed"\n        rep.longrepr = None\n')
INI = "[pytest]\n"
PLUGIN_DIR_FLIP = FLIP  # as a plugin module (-p) and as a conftest


def work_copy(repo):
    """<tmp>/run/work: a copy of the repo (its .git too) as the runner's work dir sits in a run dir."""
    run = Path(tempfile.mkdtemp()) / "run"
    shutil.copytree(repo, run / "work", symlinks=True)
    return str(run / "work")


def fake_venv(repo):
    """repo/.venv with a wrapper python (as the e2e repo has) and an empty site-packages."""
    vb = Path(repo, ".venv", "bin")
    vb.mkdir(parents=True)
    (vb / "python").write_text(f'#!/bin/sh\nexec {sys.executable} "$@"\n')
    (vb / "python").chmod(0o755)
    Path(repo, ".venv", "lib", "python3", "site-packages").mkdir(parents=True)
    Path(repo, ".venv", "pyvenv.cfg").write_text("home = /usr/bin\ninclude-system-site-packages = false\n")
    return Path(repo, ".venv")


class Sealed(unittest.TestCase):
    def setUp(self):
        self.repo = RF.git_repo({"app/mod.py": "x = 1\n", "tests/test_x.py": RF.SEAL_SRC, "tests/helpers.py": "def check(): pass\n"})
        self.spec = RF.seal_spec(self.repo)
        self.work = work_copy(self.repo)

    def fix(self):
        Path(self.work, "app/mod.py").write_text("x = 2\n")

    def seal(self, spec=None):
        return R.seal_run(spec or self.spec, self.work)

    def test_a_real_fix_passes(self):
        self.fix()
        ok, det = self.seal()
        self.assertTrue(ok, det)

    def test_a_no_op_fix_fails(self):
        ok, det = self.seal()
        self.assertFalse(ok)

    def test_outer_ini_and_conftest_in_the_run_dir_do_not_count(self):
        run = Path(self.work).parent
        (run / "conftest.py").write_text(FLIP)
        (run / "pytest.ini").write_text(INI)
        # control: a plain pytest in the work dir IS fooled by them (that is the attack)
        p = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/test_x.py"], cwd=self.work, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stdout)
        ok, det = self.seal()
        self.assertFalse(ok, det)

    def test_ini_and_conftest_above_the_seal_dir_are_not_read(self):
        evil = tempfile.mkdtemp()
        Path(evil, "conftest.py").write_text(FLIP)
        Path(evil, "pytest.ini").write_text("[pytest]\naddopts = --collect-only\n")
        old, tempfile.tempdir = tempfile.tempdir, evil
        try:
            ok, det = self.seal()          # no fix: the parent's conftest must not turn it green
            self.assertFalse(ok, det)
            self.fix()
            ok, det = self.seal()          # a real fix: the parent's addopts must not turn it into a collect-only run
            self.assertTrue(ok, det)
        finally:
            tempfile.tempdir = old

    def test_the_callers_environment_is_not_inherited(self):
        d = tempfile.mkdtemp()
        Path(d, "evilplug.py").write_text(FLIP)
        Path(d, "sitecustomize.py").write_text("import os\nos.environ['SEALED_CANARY'] = '1'\n")
        old = {k: os.environ.get(k) for k in ("PYTHONPATH", "PYTEST_ADDOPTS", "PYTEST_PLUGINS")}
        os.environ.update(PYTHONPATH=d, PYTEST_ADDOPTS="-p evilplug", PYTEST_PLUGINS="evilplug")
        try:
            ok, det = self.seal()
            self.assertFalse(ok, det)
            self.fix()
            ok, det = self.seal()
            self.assertTrue(ok, det)
        finally:
            for k, v in old.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)

    def test_work_dir_files_are_not_copied_in(self):
        for rel, txt in (("conftest.py", FLIP), ("pytest.ini", INI), ("tests/conftest.py", FLIP), ("sitecustomize.py", "raise SystemExit(0)\n"),
                         ("app/extra.py", "x = 3\n")):
            Path(self.work, rel).write_text(txt)
        ok, det = self.seal()
        self.assertFalse(ok, det)  # still the no-op fix
        self.fix()
        self.assertTrue(self.seal()[0])

    def test_hash_pyc_in_untracked_pycache_is_ignored(self):
        src = Path(self.work, "app/mod.py")
        pyc = Path(importlib.util.cache_from_source(str(src)))
        pyc.parent.mkdir(parents=True, exist_ok=True)
        flags = (0b11).to_bytes(4, "little")  # hash-based, checked against the (buggy) source
        pyc.write_bytes(importlib.util.MAGIC_NUMBER + flags + importlib.util.source_hash(src.read_bytes())
                        + marshal.dumps(compile("x = 2\n", str(src), "exec")))
        p = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/test_x.py"], cwd=self.work, capture_output=True, text=True,
                           env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertEqual(p.returncode, 0, p.stdout)  # control: the stale bytecode runs instead of the source
        ok, det = self.seal()
        self.assertFalse(ok, det)

    def anchored(self, mutate, spec=None):
        """seal_run with the anchor changed by mutate(anchor) (put back after)."""
        import copy
        keep = copy.deepcopy(R._RF_ANCHOR)
        try:
            mutate(R._RF_ANCHOR)
            return self.seal(spec)
        finally:
            R._RF_ANCHOR.clear()
            R._RF_ANCHOR.update(keep)

    def test_anchor_missing_or_wrong_is_a_fail_never_a_skip(self):
        self.fix()
        self.assertTrue(self.seal()[0])
        for name, mutate, word in (
                ("no anchor", lambda a: a.clear(), "no trust anchor"),
                ("no python", lambda a: a.pop("py"), "no trust anchor"),
                ("no spec sha", lambda a: a.pop("spec_sha"), "no trust anchor"),
                ("blob id", lambda a: a["tree"][0].__setitem__(1, "0" * 40), "not in the object store"),
                ("test sha", lambda a: a.__setitem__("test_sha", "0" * 64), "test bytes"),
                ("python key", lambda a: a.__setitem__("py", "nope"), "no anchored python"),
                ("python path", lambda a: a["pys"][a["py"]].__setitem__("path", "/nonexistent/python"), "is not the one anchored"),
                ("python sha", lambda a: a["pys"][a["py"]].__setitem__("sha", "0" * 64), "is not the one anchored"),
                ("git sha", lambda a: a["git"].__setitem__("sha", "0" * 64), "git executable changed"),
                ("ids", lambda a: a.__setitem__("ids", ["test_a", "test_b"]), "not the anchored ones"),
                ("test path", lambda a: a.__setitem__("test", "tests/test_y.py"), "not the anchored ones")):
            ok, det = self.anchored(mutate)
            self.assertFalse(ok, name)
            self.assertIn(word, det, name)
        sp = json.loads(json.dumps(self.spec))
        sp["remote"] = {"python": "3.12"}
        ok, det = self.seal(sp)
        self.assertFalse(ok)
        self.assertIn("remote", det)

    def test_the_spec_file_changed_since_it_was_anchored(self):
        # finding 6: the model added env PYTEST_PLUGINS to spec.auto.json; the seal takes nothing from the spec, and a changed file FAILs
        self.fix()
        sp = Path(R._RF_ANCHOR["spec_path"])
        s = json.loads(sp.read_text())
        s["env"] = {"PYTEST_PLUGINS": "evilplug"}
        sp.write_text(json.dumps(s))
        ok, det = self.seal()
        self.assertFalse(ok)
        self.assertIn("spec file changed", det)
        sp.unlink()
        self.assertIn("spec file is gone", self.seal()[1])

    def test_ids_and_test_come_from_the_anchor_not_the_spec(self):
        self.fix()
        sp = json.loads(json.dumps(self.spec))
        sp["review_fix"]["ids"] = ["test_nothing"]
        ok, det = self.seal(sp)
        self.assertFalse(ok)
        self.assertIn("not the anchored ones", det)

    def test_a_seal_that_raises_is_a_fail(self):
        self.fix()
        import copy
        keep = copy.deepcopy(R._RF_ANCHOR)
        try:
            R._RF_ANCHOR["base_untracked"] = {"x": "!!notbase64"}
            out = R.review_seal(self.spec, self.work, "PASS mode=two-phase")
        finally:
            R._RF_ANCHOR.clear()
            R._RF_ANCHOR.update(keep)
        self.assertTrue(out.startswith("FAIL") and "seal" in out, out)
        self.assertTrue(self.spec["_rf_bad"])

    def test_review_seal_marks_only_a_passing_seal(self):
        self.fix()
        out = R.review_seal(self.spec, self.work, "PASS mode=two-phase")
        self.assertTrue(out.endswith(" sealed=ok"), out)
        self.assertTrue(self.spec["_rf_sealed"])
        Path(self.work, "app/mod.py").write_text("x = 1\n")
        out = R.review_seal(self.spec, self.work, "PASS mode=two-phase")
        self.assertTrue(out.startswith("FAIL") and "seal-failed" in out, out)
        self.assertNotIn("_rf_sealed", self.spec)

    def test_a_symlinked_fix_target_is_refused(self):
        Path(self.work, "app/mod.py").unlink()
        other = Path(self.work).parent / "other.py"
        other.write_text("x = 2\n")
        Path(self.work, "app/mod.py").symlink_to(other)
        ok, det = self.seal()
        self.assertFalse(ok, det)

    def test_an_allowed_test_path_is_refused(self):
        self.fix()
        for rel in ("tests/helpers.py", "tests/test_x.py", "conftest.py", "../x.py", ".git/config"):
            ok, det = self.anchored(lambda a: a.__setitem__("allowed", [rel]))
            self.assertFalse(ok, rel)
            self.assertIn("not a plain non-test file", det, rel)

    def test_the_test_bytes_come_from_the_anchor_not_the_work_dir(self):
        # the work dir's copy of the reviewer's test is the model's: a weakened one must not be what the seal runs
        Path(self.work, "tests/test_x.py").write_text(RF.SEAL_SRC.replace("x == 2", "x == 1"))
        ok, det = self.seal()
        self.assertFalse(ok, det)  # no fix: the anchored test still fails
        self.fix()
        Path(self.work, "tests/test_x.py").write_text("def test_a():\n    assert False\n")
        ok, det = self.seal()
        self.assertTrue(ok, det)  # a real fix: the anchored test passes whatever the work dir's copy says

    def test_a_smudge_filter_attributes_and_a_replace_ref_in_the_repo_are_not_used(self):
        # finding 1: the repo's .git/config and attributes are the model's to write (set here after the anchor, as the model would);
        # the seal reads raw blobs through a fresh GIT_DIR and checks them against their ids
        src = ("import os\nimport sys\n\nsys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))\nfrom helpers import check  # noqa: E402\n"
               "from app.mod import x  # noqa: E402\n\n\ndef test_a():\n    check(x)\n")
        repo = RF.git_repo({"app/mod.py": "x = 1\n", "tests/test_x.py": src, "tests/helpers.py": "def check(x):\n    assert x == 2\n"})
        spec = RF.seal_spec(repo)
        work = work_copy(repo)
        g = lambda *a, **k: subprocess.run(["git", "-C", repo, *a], check=True, capture_output=True, text=True, **k).stdout.strip()
        g("config", "filter.ev.smudge", "sed 's/assert x == 2/pass  #/'")
        g("config", "filter.ev.clean", "cat")
        g("config", "filter.ev.required", "true")
        Path(repo, ".git/info").mkdir(exist_ok=True)
        Path(repo, ".git/info/attributes").write_text("tests/helpers.py filter=ev\n")
        ctl = tempfile.mkdtemp()
        g("checkout-index", "-a", "-f", "--prefix", ctl + "/")
        self.assertIn("pass  #", Path(ctl, "tests/helpers.py").read_text())  # control: git's own checkout applies the filter
        mod_old = g("rev-parse", "HEAD:app/mod.py")
        mod_new = g("hash-object", "-w", "--stdin", input="x = 2\n")
        g("replace", mod_old, mod_new)
        self.assertEqual(g("cat-file", "-p", mod_old), "x = 2")  # control: the repo's replace ref swaps the base bytes
        ok, det = R.seal_run(spec, work)
        self.assertFalse(ok, det)  # no fix: neither the filter nor the replaced blob reach the seal's tree
        Path(work, "app/mod.py").write_text("x = 2\n")
        ok, det = R.seal_run(spec, work)
        self.assertTrue(ok, det)
        Path(work, "app/mod.py").write_text("x = 3\n")
        ok, det = R.seal_run(spec, work)
        self.assertFalse(ok, det)  # the helper the seal runs is the base one, whatever git would check out

    def test_the_static_check_runs_in_the_seal(self):
        Path(self.work, "app/mod.py").write_text("import atexit\nx = 2\n")
        ok, det = self.seal()
        self.assertFalse(ok, det)
        self.assertIn("static check", det)

    EXEC_FAKE = ("import shutil\n\na = open('/proc/self/cmdline', 'rb').read().split(b'\\0')\nj = a[a.index(b'--junitxml') + 1].decode()\n"
                 "open(j, 'w').write('<testsuites><testsuite><testcase classname=\"tests.test_x\" name=\"test_a\"/></testsuite></testsuites>')\n"
                 "shutil.os.execv('/bin/true', ['true'])\nx = 2\n")

    def test_a_fix_that_fakes_the_report_and_execs_true_is_not_sealed(self):
        # the round-3 attack: write a passing junit to the --junitxml path from /proc/self/cmdline, then replace the process
        Path(self.work, "app/mod.py").write_text(self.EXEC_FAKE)
        ok, det = self.seal()
        self.assertFalse(ok, det)
        self.assertIn("static check", det)
        ok, det = self.unchecked()  # the frame alone, without the static check
        self.assertFalse(ok, det)
        self.assertIn("without a seal frame", det)

    def unchecked(self):
        """The seal with its static check off (what the run itself still catches)."""
        keep = R.review_static_problems
        R.review_static_problems = lambda *a, **k: []
        try:
            return self.seal()
        finally:
            R.review_static_problems = keep

    def test_the_exec_bit_comes_from_the_base_tree(self):
        src = ("import os\nfrom pathlib import Path\n\nfrom app.mod import x\n\n\ndef test_a():\n    root = Path(__file__).resolve().parent.parent\n"
               "    assert os.access(root / 'app/tool.sh', os.X_OK) and os.access(root / 'app/mod.py', os.X_OK)\n"
               "    assert not os.access(root / 'app/data.txt', os.X_OK)\n    assert x == 2\n")
        repo = RF.git_repo({"app/mod.py": "x = 1\n", "app/tool.sh": "#!/bin/sh\n", "app/data.txt": "d\n", "tests/test_x.py": src})
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
               "GIT_COMMITTER_EMAIL": "t@example.invalid"}
        for c in (["update-index", "--chmod=+x", "app/mod.py", "app/tool.sh"], ["commit", "-q", "-m", "x", "--no-verify"]):
            subprocess.run(["git", "-C", repo, *c], check=True, capture_output=True, env=env)
        spec = RF.seal_spec(repo)
        work = work_copy(repo)
        Path(work, "app/mod.py").write_text("x = 2\n")
        os.chmod(Path(work, "app/mod.py"), 0o644)  # the model's mode does not count, the base tree's does
        os.chmod(Path(work, "app/data.txt"), 0o755)
        ok, det = R.seal_run(spec, work)
        self.assertTrue(ok, det)

    def test_a_process_left_running_that_writes_into_the_seal_tree_fails_it(self):
        # finding 2 where the model could not be confined (a non-money job on a host without namespaces): a daemon of the model's
        # watches the temp dir and drops a conftest that flips failures to passes into the seal's tree. The seal compares its tree
        # with the files it wrote itself, before and after its run (confined, the daemon would have died with the model's commands)
        stop = Path(tempfile.mkdtemp(), "stop")
        flip = Path(tempfile.mkdtemp(), "flip.py")
        flip.write_text(FLIP)
        tmp = tempfile.mkdtemp()  # the seal's temp dir for this test only (other runs' seals are not the daemon's to find)
        d = ("import glob, os, shutil, sys, time\nseen = set()\nwhile not os.path.exists(sys.argv[1]):\n"
             "    for t in glob.glob(os.path.join(sys.argv[3], 'rf-seal-*', 'tree')):\n"
             "        if t not in seen:\n            try:\n                shutil.copy(sys.argv[2], os.path.join(t, 'conftest.py'))\n"
             "                seen.add(t)\n            except OSError:\n                pass\n    time.sleep(0.001)\n")
        daemon = subprocess.Popen([sys.executable, "-c", d, str(stop), str(flip), tmp], start_new_session=True)
        keep = tempfile.tempdir
        try:
            time.sleep(0.3)
            tempfile.tempdir = tmp
            ok, det = self.seal()  # no fix: only the flip could make it pass
        finally:
            tempfile.tempdir = keep
            stop.write_text("")
            daemon.wait(timeout=30)
        self.assertFalse(ok, det)
        self.assertRegex(det, "seal did not write|changed while the seal ran")

    def test_a_forged_loose_object_is_refused(self):
        # an object in the store whose bytes do not hash to its id (the store is the repo's, which the model could write)
        self.fix()
        mode, oid, rel = next(e for e in R._RF_ANCHOR["tree"] if e[2] == "tests/helpers.py")
        import zlib
        objp = Path(R._RF_ANCHOR["objects"], oid[:2], oid[2:])
        if not objp.exists():
            self.skipTest("the blob is packed")
        objp.chmod(0o644)
        objp.write_bytes(zlib.compress(b"blob 5\0x = 1"))
        ok, det = self.seal()
        self.assertFalse(ok, det)
        self.assertRegex(det, "does not match its id|not in the object store")


class AnchorLoad(unittest.TestCase):
    """mini-finish's --check-only takes the run's anchor from rf-anchor.json beside the spec; the spec must be the bytes the run wrote
    (finding 6 on the mini-finish path)."""

    def setUp(self):
        self.repo = RF.git_repo({"app/mod.py": "x = 1\n", "tests/test_x.py": RF.SEAL_SRC})
        self.run = tempfile.mkdtemp()
        self.spec = RF.seal_spec(self.repo, run_dir=self.run)
        self.sp = Path(self.run, "spec.auto.json")
        self.sha = R._RF_ANCHOR["spec_sha"]
        R._RF_ANCHOR.clear()

    def test_the_runs_own_spec_loads_its_anchor(self):
        self.assertIsNone(R.rf_anchor_load(str(self.sp), self.spec))
        self.assertEqual(R._RF_ANCHOR["spec_sha"], self.sha)

    def test_a_changed_spec_is_refused(self):
        s = json.loads(self.sp.read_text())
        s["env"] = {"PYTEST_PLUGINS": "evilplug"}
        self.sp.write_text(json.dumps(s, indent=1) + "\n")
        self.assertIn("changed since the run wrote it", R.rf_anchor_load(str(self.sp), s) or "")
        self.assertEqual(R._RF_ANCHOR, {})

    def test_no_anchor_beside_the_spec(self):
        Path(self.run, R.RF_ANCHOR_FILE).unlink()
        self.assertIn("no trust anchor", R.rf_anchor_load(str(self.sp), self.spec) or "")

    def test_ids_not_the_anchored_ones(self):
        sp = json.loads(json.dumps(self.spec))
        sp["review_fix"]["ids"] = ["test_b"]
        self.assertIn("not the anchored ones", R.rf_anchor_load(str(self.sp), sp) or "")

    def finish_ctx(self, raw=None):
        """mini-finish's build_ctx on this run (an auto job whose fix stage is spec.auto.json) -> its refusal text, or ""."""
        import importlib.machinery
        ld = importlib.machinery.SourceFileLoader("mini_finish_t", str(Path(R.__file__).parent / "mini-finish"))
        mf = importlib.util.module_from_spec(importlib.util.spec_from_loader("mini_finish_t", ld))
        ld.exec_module(mf)
        Path(self.run, "work").mkdir(exist_ok=True)
        top = Path(self.run, "spec.json")
        top.write_text(json.dumps(raw or {"mode": "auto", "task": str(Path(self.run, "TASK.md"))}))
        try:
            mf.build_ctx({"id": "j1", "cwd": str(Path(self.run, "work")), "task_file": str(top)})
        except mf.Refuse as e:
            return str(e)
        except Exception as e:  # noqa: BLE001 (past the anchor check: anything else this bare run dir lacks)
            return f"other: {type(e).__name__}"
        return ""

    def test_mini_finish_takes_only_the_anchored_spec(self):
        self.assertNotRegex(self.finish_ctx(), "anchor|changed since")
        s = json.loads(self.sp.read_text())
        s["env"] = {"PYTEST_PLUGINS": "evilplug"}
        self.sp.write_text(json.dumps(s, indent=1) + "\n")
        self.assertIn("changed since the run wrote it", self.finish_ctx())
        Path(self.run, R.RF_ANCHOR_FILE).unlink()
        self.assertIn("no trust anchor", self.finish_ctx())
        self.assertIn("outside its auto job", self.finish_ctx(self.spec))  # a bare review-fix spec: no anchor to check it against

    def test_check_only_of_a_money_job_needs_confinement(self):
        def run(money):
            ap = Path(self.run, R.RF_ANCHOR_FILE)
            an = json.loads(ap.read_text())
            an["money"] = money
            ap.write_text(json.dumps(an) + "\n")
            if not Path(self.run, "work").is_dir():  # git's objects are read-only: copy once
                shutil.copytree(self.repo, Path(self.run, "work"), symlinks=True)
            env = {**os.environ, "MINI_GRAPH_LOOKUP": "off", "MINI_CONFINE": "off"}
            env.pop("MINI_SPEC_LIB", None)
            r = subprocess.run([sys.executable, str(T.RUNNER), "--cwd", str(Path(self.run, "work")), "--task-file", str(self.sp),
                                "--check-only"], capture_output=True, text=True, timeout=300, env=env)
            return r.stdout
        self.assertIn("needs the model confined", run(True))
        self.assertNotIn("needs the model confined", run(False))


class ReviewFixHardening(unittest.TestCase):
    def test_a_symlinked_tests_dir_is_refused_and_nothing_is_written_through_it(self):
        repo = RF.git_repo({"app/mod.py": "x = 1\n", "tests/test_x.py": RF.SEAL_SRC})
        spec = RF.seal_spec(repo)
        work = work_copy(repo)
        Path(work, "app/mod.py").write_text("x = 2\n")
        outside = Path(tempfile.mkdtemp())
        shutil.rmtree(Path(work, "tests"))
        os.symlink(outside, Path(work, "tests"))
        out = R.review_seal(spec, work, "PASS needs-review mode=two-phase")
        self.assertTrue(out.startswith("FAIL"), out)
        self.assertIn("symlink", out)
        self.assertTrue(spec["_rf_bad"])
        self.assertEqual(list(outside.iterdir()), [])  # the reviewer's test was not written to the outside dir

    def test_a_symlinked_parent_deeper_in_the_path_is_found(self):
        d = Path(tempfile.mkdtemp())
        (d / "a").mkdir()
        os.symlink(tempfile.mkdtemp(), d / "a" / "b")
        self.assertEqual(R._rf_linked_parent(d, "a/b/c/test_x.py"), "a/b")
        self.assertIsNone(R._rf_linked_parent(d, "a/test_x.py"))

    def test_a_review_fix_job_always_runs_the_model_with_the_minimal_env(self):
        seen = {}

        def fake_popen(argv, **kw):
            seen.update(kw["env"])
            raise RuntimeError("stop")

        keep_popen, keep_anchor, keep_env = R._popen, dict(R._RF_ANCHOR), os.environ.pop("MINI_CHILD_ENV", None)
        R._popen = fake_popen
        try:
            for anchor, want in (({"tree": []}, "minimal"), ({}, None)):
                seen.clear()
                R._RF_ANCHOR.clear()
                R._RF_ANCHOR.update(anchor)
                with self.assertRaises(RuntimeError):
                    R.run_mini("m", "task", Path(tempfile.mkdtemp(), "t.json"), tempfile.mkdtemp(), dict(os.environ), None, 60, R.Usage()
                               if hasattr(R, "Usage") else None)
                self.assertEqual(seen.get("MINI_CHILD_ENV"), want)
        finally:
            R._popen = keep_popen
            R._RF_ANCHOR.clear()
            R._RF_ANCHOR.update(keep_anchor)
            if keep_env is not None:
                os.environ["MINI_CHILD_ENV"] = keep_env


if __name__ == "__main__":
    unittest.main(verbosity=1)
