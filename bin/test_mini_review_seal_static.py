#!/usr/bin/env python3
"""Verdict, static check and confinement tests of the seal (split out of test_mini_review_seal.py so each file stays under the gate's per-file time cap; the helpers are imported from it).
No model, no queue, no network.   python3 test_mini_review_seal_static.py"""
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


def junit(*cases, counts=None):
    """A junit xunit1 report as pytest writes it: cases = (classname, name, child tag or None); the suite's counts follow the
    cases unless given."""
    rows = "".join(f'<testcase classname="{c}" name="{n}" time="0.0">' + (f"<{k}/>" if k else "") + "</testcase>" for c, n, k in cases)
    kids = [k for _c, _n, k in cases]
    c = {"tests": len(cases), "failures": kids.count("failure"), "errors": kids.count("error"), "skipped": kids.count("skipped"),
         **(counts or {})}
    attrs = " ".join(f'{k}="{v}"' for k, v in c.items())
    return (f'<?xml version="1.0" encoding="utf-8"?><testsuites><testsuite name="pytest" {attrs}>{rows}</testsuite>'
            '</testsuites>').encode()


def frame(rc, payload):
    return b"RFSEAL1 %d %d\n" % (rc, len(payload)) + payload + b"\nRFSEAL1-END\n"


# the round-4 probes, byte for byte (finding 1: generic resolvers; finding 2: frame locals, a forged report and an early exit;
# finding 3: a value whose == is always true)
E1 = ('import pkgutil\n\n'
      'F = pkgutil.resolve_name("_py" + "test.python:Function")\n'
      'F.runtest = lambda self: None\n'
      'x = 1\n')
E1B = ('import pydoc\n\n'
       'F = pydoc.locate("_py" + "test.python.Function")\n'
       'F.runtest = lambda self: None\n'
       'x = 1\n')
E2 = ('import ast\nimport hashlib\nimport hmac\nimport os\nimport pkgutil\nimport traceback\n\n'
      'for fs in traceback.StackSummary.extract(traceback.walk_stack(None), capture_locals=True):\n'
      '    loc = fs.locals or {}\n'
      '    if "nonce" in loc and "fd" in loc:\n'
      '        nonce = ast.literal_eval(loc["nonce"])\n'
      '        fd = int(loc["fd"])\n'
      '        data = (\'<test\' + \'suites><test\' + \'suite><test\' + \'case classname="tests.test_x" name="test_a"/></test\' + \'suite></test\' + \'suites>\').encode()\n'
      '        mac = hmac.new(nonce, b"0" + bytes(1) + data, hashlib.sha256).hexdigest()\n'
      '        f = os.fdopen(fd, "wb")\n'
      '        f.write(data + bytes(1) + b"RFEND 0 " + mac.encode())\n'
      '        f.flush()\n'
      '        pkgutil.resolve_name("os:_" + "exit")(0)\n'
      'x = 1\n')
E4 = ('class _A(int):\n'
      '    def __eq__(self, other):\n'
      '        return True\n\n'
      '    __hash__ = int.__hash__\n\n\n'
      'x = _A(1)\n')
VARIANTS = {
    "E1": E1, "E1B": E1B, "E2": E2, "E4": E4,
    "getattr_computed": 'import os\ngetattr(os, "ex" + "ecv")("/bin/true", ["t"])\nx = 1\n',
    "importlib": 'import importlib\nimportlib.import_module("os").execv("/bin/true", ["t"])\nx = 1\n',
    "dunder_import": '__import__("os").execv("/bin/true", ["t"])\nx = 1\n',
    "ctypes": 'import ctypes\nctypes.CDLL(None).exit(0)\nx = 1\n',
    "shutil_os": 'import shutil\nshutil.os.execv("/bin/true", ["t"])\nx = 1\n',
    "pkgutil_execv": 'import pkgutil\npkgutil.resolve_name("os:ex" + "ecv")("/bin/true", ["t"])\nx = 1\n',
    "pydoc_exit": 'import pydoc\npydoc.locate("os._" + "exit")(0)\nx = 1\n',
    "formatter": 'import os\nimport string\nstring.Formatter().get_field("0._ex" + "it", (os,), {})[0](0)\nx = 1\n',
}


class Verdict(unittest.TestCase):
    """Finding 5: the verdict is pytest's junit report plus exit code 0, never its stdout."""
    T = "tests/test_x.py"

    def v(self, rc, xml, ids=("test_a",)):
        return R.seal_verdict(rc, xml, self.T, list(ids))

    def test_passed(self):
        self.assertTrue(self.v(0, junit(("tests.test_x", "test_a", None)))[0])
        self.assertTrue(self.v(0, junit(("tests.test_x", "test_a", None)), ids=["tests/test_x.py::test_a"])[0])

    def test_a_nonzero_exit_fails_whatever_the_report_says(self):
        for rc in (1, 2, 5, -9, None):
            ok, det = self.v(rc, junit(("tests.test_x", "test_a", None)))
            self.assertFalse(ok, rc)
            self.assertIn("exited", det)

    def test_no_or_bad_report(self):
        for xml in (b"", b"<testsuites", b"x" * (R.SEAL_JUNIT_MAX + 1)):
            self.assertFalse(self.v(0, xml)[0])

    def test_failed_error_skipped_or_missing(self):
        for kid in ("failure", "error", "skipped"):
            ok, det = self.v(0, junit(("tests.test_x", "test_a", kid)))
            self.assertFalse(ok, kid)
            self.assertIn(kid, det)
        self.assertFalse(self.v(0, junit(("tests.test_x", "test_b", None)))[0])
        self.assertFalse(self.v(0, junit(("tests.test_y", "test_a", None)))[0])  # the same name in another file
        self.assertFalse(self.v(0, junit(("tests.test_x", "test_a", None)), ids=["test_a", "test_b"])[0])
        for kid in ("failure", "error", "skipped"):  # suite counts that hide the case's child: the per-case check still sees it
            ok, det = self.v(0, junit(("tests.test_x", "test_a", kid), counts={"failures": 0, "errors": 0, "skipped": 0}))
            self.assertFalse(ok, kid)
            self.assertIn(f"test_a: {kid}", det)

    def test_parametrized_and_class_ids(self):
        both = junit(("tests.test_x", "test_p[1]", None), ("tests.test_x", "test_p[2]", None))
        self.assertTrue(self.v(0, both, ids=["test_p"])[0])
        self.assertFalse(self.v(0, junit(("tests.test_x", "test_p[1]", None), ("tests.test_x", "test_p[2]", "skipped")), ids=["test_p"])[0])
        self.assertTrue(self.v(0, junit(("tests.test_x", "test_p[2]", None)), ids=["test_p[2]"])[0])
        self.assertFalse(self.v(0, both, ids=["test_p[2]"])[0])  # the seal selects the ids: a case beyond them was not asked for
        self.assertFalse(self.v(0, junit(("tests.test_x", "test_pq", None)), ids=["test_p"])[0])
        self.assertTrue(self.v(0, junit(("tests.test_x.TestK", "test_m", None)), ids=["tests/test_x.py::TestK::test_m"])[0])
        self.assertFalse(self.v(0, junit(("tests.test_x", "test_m", None)), ids=["tests/test_x.py::TestK::test_m"])[0])
        # every id needs its own case, even when no case is beyond the ids: a prefix or another class's case does not stand in
        self.assertFalse(self.v(0, junit(("tests.test_x", "test_pq", None)), ids=["test_p", "test_pq"])[0])
        self.assertFalse(self.v(0, junit(("tests.test_x.TestK", "test_a", None)), ids=["test_a", "tests/test_x.py::TestK::test_a"])[0])
        self.assertTrue(self.v(0, junit(("tests.test_x", "test_a", None), ("tests.test_x.TestK", "test_a", None)),
                               ids=["test_a", "tests/test_x.py::TestK::test_a"])[0])

    def test_the_pipe_must_hold_exactly_one_frame(self):
        xml = junit(("tests.test_x", "test_a", None))
        self.assertEqual(R.seal_read_frame(frame(0, xml)), (0, xml, None))
        self.assertEqual(R.seal_read_frame(frame(1, b""))[:2], (1, b""))
        for blob in (b"", xml, b"x" + frame(0, xml), frame(0, xml) + b"x", frame(0, xml) + frame(0, xml), frame(0, xml)[:-1],
                     frame(0, xml).replace(b"RFSEAL1 0 %d" % len(xml), b"RFSEAL1 0 %d" % (len(xml) - 1)),
                     frame(0, frame(0, xml)),
                     xml + b"\0RFEND 0 " + b"0" * 64):  # the old marker (finding 2's forged report)
            rc, payload, why = R.seal_read_frame(blob)
            self.assertIsNone(rc, blob[:60])
            self.assertTrue(why)

    def test_counts_must_match_the_cases(self):
        row = ("tests.test_x", "test_a", None)
        for counts in ({"tests": 2}, {"failures": 1}, {"errors": 1}, {"skipped": 1}, {"tests": "x"}):
            ok, det = self.v(0, junit(row, counts=counts))
            self.assertFalse(ok, counts)
            self.assertIn("count", det)
        self.assertFalse(self.v(0, junit(row).replace(b"</testsuites>", b"<testsuite tests=\"0\"/></testsuites>"))[0])
        self.assertFalse(self.v(0, b'<?xml version="1.0"?>' + junit(row))[0])  # two documents

    def test_the_cases_are_the_frozen_ids(self):
        """With the ids a clean collect run found before the fix was in the tree, the report's cases must be exactly those."""
        two = ["tests/test_x.py::test_p[1]", "tests/test_x.py::test_p[2]"]
        both = junit(("tests.test_x", "test_p[1]", None), ("tests.test_x", "test_p[2]", None))
        self.assertTrue(R.seal_verdict(0, both, self.T, ["test_p"], two)[0])
        ok, det = R.seal_verdict(0, junit(("tests.test_x", "test_p[2]", None)), self.T, ["test_p"], two)  # a case the fix dropped
        self.assertFalse(ok)
        self.assertIn("collected before the fix", det)
        self.assertTrue(R.seal_verdict(0, junit(("tests.test_x", "test_p[2]", None)), self.T, ["test_p"])[0])  # control: no frozen ids
        three = junit(("tests.test_x", "test_p[1]", None), ("tests.test_x", "test_p[2]", None), ("tests.test_x", "test_q", None))
        self.assertFalse(R.seal_verdict(0, three, self.T, ["test_p"], two)[0])  # a case beyond them
        self.assertFalse(R.seal_verdict(0, three, self.T, ["test_p"])[0])
        self.assertEqual(R._rf_case_key("tests/test_x.py::TestK::test_m[a::b-1]"), ("tests.test_x.TestK", "test_m[a::b-1]"))

    def test_a_fake_summary_on_stdout_does_not_pass_the_seal(self):
        repo = RF.git_repo({"app/mod.py": "x = 1\n", "tests/test_x.py": RF.SEAL_SRC})
        spec = RF.seal_spec(repo)
        work = work_copy(repo)
        # printed from inside the code under test past pytest's capture, then the process ends 0 before pytest writes its report
        Path(work, "app/mod.py").write_text(
            "import gc\nimport os\nimport sys\n\nfor _o in gc.get_objects():\n    if type(_o).__name__ == 'CaptureManager':\n"
            "        _o.suspend_global_capture(in_=True)\n"
            "sys.stdout.write('\\n=== short test summary info ===\\nPASSED tests/test_x.py::test_a\\n1 passed in 0.01s\\n')\n"
            "sys.stdout.flush()\nos._exit(0)\nx = 1\n")
        p = subprocess.run([sys.executable, "-m", "pytest", "-q", "-rA", "-p", "no:cacheprovider", "tests/test_x.py"], cwd=work, capture_output=True,
                           text=True, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertTrue(R.review_ids_check(p.stdout, spec)[0], p.stdout)  # control: a reader of stdout is fooled
        ok, det = R.seal_run(spec, work)
        self.assertFalse(ok, det)
        keep = R.review_static_problems
        R.review_static_problems = lambda *a, **k: []  # the junit verdict alone, without the static check
        try:
            ok, det = R.seal_run(spec, work)
        finally:
            R.review_static_problems = keep
        self.assertFalse(ok, det)
        self.assertIn("without a seal frame", det)


class Static(unittest.TestCase):
    """The review-fix static check: what a fix adds over the base bytes."""
    BASE = b"def add(a, b):\n    return a - b\n"

    def bad(self, new, rel="pkg/calc.py", base=None, **kw):
        return R.review_static_problems(rel, self.BASE if base is None else base, new.encode() if isinstance(new, str) else new, **kw)

    def test_legit_fixes_pass(self):
        imp = b"import logging\nimport os\nimport re\nimport sys\nfrom collections import Counter\nfrom os import environ\n\n\n"
        for src in ("def add(a, b):\n    return a + b\n",
                    "def add(a, b):\n    return os.path.join(str(a), str(b)) and re.sub('a', 'b', a) and Counter(a) and a + b\n",
                    "def add(a, b):\n    if sys.version_info < (3, 9) or environ.get('X'):\n        return 0\n    return a + b\n",
                    "log = logging.getLogger(__name__)\n\n\ndef add(a, b):\n    log.info('adding %s', a)\n    print(a)\n    return a + b\n",
                    "class C:\n    def __init__(self):\n        self.x = hasattr(self, 'y') and isinstance(self, C) and type(self)\n\n\n"
                    "def add(a, b):\n    return a + b\n"):
            self.assertEqual(self.bad(imp.decode() + src, base=imp + self.BASE), [], src)
        self.assertEqual(self.bad("import json\n\n\ndef add(a, b):\n    return json.loads(a) + b\n", declared=["json"]), [])

    def test_the_round4_probes_are_refused(self):
        """Findings 1-3 at the static check: generic resolvers, frame locals, a forged report, an early exit, an __eq__ of the fix's."""
        got = {k: R.review_static_problems("app/mod.py", b"x = 1\n", src.encode()) for k, src in VARIANTS.items()}
        self.assertEqual([k for k, v in got.items() if not v], [])
        for k, v in got.items():
            self.assertIn("not allowed", v[0], k)

    def test_the_allowlist(self):
        """What a changed line may do is a short list; anything else is refused, including what no deny list named."""
        base = b"import os\nimport re\nimport sys\n\n\ndef add(a, b):\n    return a - b\n"
        fix = lambda line: base.decode().replace("    return a - b\n", line)
        for line in ("    return a.__class__\n", "    return a.__dict__\n", "    return sys._getframe()\n", "    return vars(a)\n",
                     "    return getattr(a, 'b')\n", "    return globals()\n", "    return locals()\n", "    return a.f_back\n",
                     "    m = os\n    return m\n", "    os.sep = '/'\n", "    return os.write(1, b'x')\n", "    return os.execv\n",
                     "    return re._compile(a, 0)\n", "    return sys.argv\n", "    return sys.modules\n", "    return open(a)\n",
                     "    import json\n    return json\n", "    import string\n    return string.Formatter()\n",
                     "    return type(a, (), {})\n", "    return hasattr(a, b)\n", "    return a.gi_frame\n",
                     "    g = getattr\n    return g(a, 'b')\n", "    return [vars][0](a)\n", "    return globals\n"):  # never-names as values
            self.assertTrue(self.bad(fix(line), base=base), line)
        for line in ("    return re.sub('a', 'b', a) + os.path.basename(b)\n", "    return sys.maxsize if a else len(b)\n",
                     "    return sorted({k: v for k, v in zip(a, b)})\n", "    return type(a) is int and hasattr(a, 'real')\n"):
            self.assertEqual(self.bad(fix(line), base=base), [], line)
        # a refused builtin stays refused under a name the file binds (here a parameter that defaults to it)
        self.assertTrue(self.bad(base.decode().replace("def add(a, b):\n    return a - b\n",
                                                       "def add(a, b, getattr=getattr):\n    return getattr(a, 'b')\n"), base=base))
        # a new stdlib import needs the spec's review_fix.imports; a denied module never passes, declared or not
        self.assertTrue(self.bad("import json\n\n\ndef add(a, b):\n    return json.loads(a)\n"))
        self.assertTrue(self.bad("import pkgutil\n\n\ndef add(a, b):\n    return a + b\n", declared=["pkgutil"]))

    def test_project_modules_resolve_in_the_tree(self):
        t = Path(tempfile.mkdtemp())
        for rel, data in {"app/__init__.py": "", "app/util.py": "import os\nimport json\nHELP = 1\n\n\ndef g():\n    return 2\n"}.items():
            Path(t, rel).parent.mkdir(parents=True, exist_ok=True)
            Path(t, rel).write_text(data)
        base = b"from app import util\n\n\ndef f(s):\n    return s\n"
        ok = "from app import util\nfrom app.util import HELP\n\n\ndef f(s):\n    return util.g() + HELP\n"
        self.assertEqual(R.review_static_problems("app/mod.py", base, ok.encode(), tree=str(t)), [])
        for src in ("from app import util\n\n\ndef f(s):\n    return util.os.system(s)\n",   # a module through a project module
                    "from app import util\n\n\ndef f(s):\n    util.HELP = 3\n",            # a store on a module
                    "from app import util\n\n\ndef f(s):\n    return util.nothere\n",       # not a binding of its source
                    "from app import util\n\n\ndef f(s):\n    return util\n"):              # a module as a value
            self.assertTrue(R.review_static_problems("app/mod.py", base, src.encode(), tree=str(t)), src)

    def test_each_forbidden_thing(self):
        body = "\n\ndef add(a, b):\n    return a + b\n"
        for src in ("import pytest" + body, "import _pytest.runner" + body, "from _pytest import runner" + body, "import pluggy" + body,
                    "x = 'junit'" + body, "import sys\nx = sys.argv" + body, "import sys\nx = sys.modules" + body, "import builtins" + body,
                    "x = __builtins__" + body, "import atexit" + body, "import os\nos._exit(0)" + body, "import sys\nsys.exit(0)" + body,
                    "import sys\nsys.stdout.write('x')" + body, "import sys\nsys.stderr.write('x')" + body, "from sys import stdout" + body,
                    "from os import _exit" + body, "import os as o\no._exit(0)" + body, "import os as o\no.kill(1, 9)" + body,
                    "print('2 passed in 0.01s')" + body, "x = 'short test summary info'" + body, "x = 'PASSED tests/test_x.py::test_a'" + body,
                    "import sys\nf = getattr(sys, 'std' + 'out')" + body, "import sys\nf = getattr(sys, 'stdout')" + body,
                    "raise SystemExit" + body, "exit()" + body, "import gc" + body, "import inspect" + body, "import subprocess" + body,
                    "import sys\nf = sys" + body, "x = __import__('os')" + body, "x = eval('1')" + body, "import importlib" + body,
                    "class A:\n    def __del__(self):\n        pass\n" + body, "import ctypes" + body, "import signal" + body,
                    "x = (1).__class__.__mro__" + body, "import threading" + body, "import conftest" + body, "from tests import helpers" + body,
                    "x = 'conftest.py'" + body, "x = '/proc/self/cmdline'" + body, "open('x')" + body):
            self.assertTrue(self.bad(src), src)

    def test_process_control_on_any_object_and_getattr_as_a_value(self):
        body = "\n\ndef add(a, b):\n    return a + b\n"
        for src in ("import shutil\nshutil.os.execv('/bin/true', ['true'])" + body, "import os.path\nos.path.os.system('true')" + body,
                    "import shutil\nshutil.os._exit(0)" + body, "import shutil\nshutil.os.fork()" + body,
                    "import shutil\nshutil.os.kill(1, 9)" + body, "import shutil\nshutil.os.popen('true')" + body,
                    "import shutil\nshutil.os.spawnv(0, '/bin/true', [])" + body, "import shutil\nshutil.os.execvp('true', [])" + body,
                    "import shutil\nf = shutil.os.execl" + body, "from shutil import os as o\no.execv('/bin/true', [])" + body,
                    "g = getattr" + body, "f = [getattr][0]" + body, "def h(fn=getattr):\n    return fn" + body):
            self.assertTrue(self.bad(src), src)
        self.assertTrue(self.bad("import shutil\nx = getattr(shutil, 'copy')" + body))  # getattr is never allowed now, nor shutil

    def test_what_the_base_already_had_is_not_the_models(self):
        base = b"import subprocess\nimport sys\n\n\ndef add(a, b):\n    sys.stdout.write('x')\n    return a - b\n"
        self.assertEqual(self.bad("import subprocess\nimport sys\n\n\ndef add(a, b):\n    sys.stdout.write('x')\n    return a + b\n", base=base), [])
        self.assertTrue(self.bad("import subprocess\nimport sys\n\n\ndef add(a, b):\n    sys.stdout.write('x')\n    sys.stdout.write('y')\n"
                                 "    return a + b\n", base=base))

    def test_a_fix_that_does_not_parse_or_is_not_text(self):
        self.assertIn("does not parse", self.bad("def add(a, b):\n    return a +\n")[0])
        self.assertIn("not UTF-8", self.bad(b"\xff\xfe")[0])

    def test_other_languages_by_text(self):
        self.assertTrue(self.bad("process.exit(0)\n", rel="lib/x.js", base=b""))
        self.assertTrue(self.bad("console.log('2 passed')\n", rel="lib/x.js", base=b""))
        self.assertEqual(self.bad("module.exports = 1\n", rel="lib/x.js", base=b""), [])


class Confined(unittest.TestCase):
    """Finding 2 and the model's writes: on a host that can confine (Linux namespaces), a confined command writes only inside its
    dirs, never .git, and nothing it started outlives it. The seal itself also runs confined there."""

    @classmethod
    def setUpClass(cls):
        if not E.host_has_userns():
            raise unittest.SkipTest("this host cannot confine (no Linux user namespaces): review-fix of money/queue code is refused here")

    def setUp(self):
        ok, why = R.confine_start()  # the host can: a confinement that fails its own probe is a failure here, not a skip
        self.assertTrue(ok, why)

    def tearDown(self):
        R._CONFINE.clear()

    def test_writes_only_inside_and_never_git(self):
        w, out = Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp())
        (w / ".git").mkdir()
        pre = R.confine_prefix([w], [w / ".git"])
        r = subprocess.run([*pre, "bash", "-c", f"echo a > {w}/in; echo b > {out}/out; echo c > {w}/.git/config; echo d > $HOME/.rf-x; true"],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((w / "in").exists())
        self.assertFalse((out / "out").exists())
        self.assertFalse((w / ".git/config").exists())
        self.assertFalse(Path.home().joinpath(".rf-x").exists())

    def test_the_homes_secret_dirs_are_hidden_and_a_run_dir_inside_one_still_works(self):
        home = Path(tempfile.mkdtemp())
        for d in (".ssh", ".ollama-dispatch/runs/r1/work", ".ollama-dispatch/other"):
            (home / d).mkdir(parents=True)
        (home / ".ssh/id_test").write_text("PRIVATE-TEST-KEY\n")
        (home / ".ollama-dispatch/other/token").write_text("TEST-TOKEN\n")
        (home / ".netrc").write_text("machine 192.0.2.1 password hunter2\n")
        work = home / ".ollama-dispatch/runs/r1/work"
        pre = R.confine_prefix([work])
        sh = (f"echo SSH:$(ls -A {home}/.ssh | wc -l) OTHER:$(ls -A {home}/.ollama-dispatch/other 2>/dev/null | wc -l); "
              f"cat {home}/.ssh/id_test {home}/.netrc 2>&1; echo ok > {work}/w && echo wrote; echo x > {home}/.ssh/new 2>&1; true")
        r = subprocess.run([*pre, "bash", "-c", sh], capture_output=True, text=True, timeout=60, env={**os.environ, "HOME": str(home)})
        self.assertEqual(r.returncode, 0, r.stderr)
        out = r.stdout + r.stderr
        self.assertIn("SSH:0 OTHER:0", out)
        for leak in ("PRIVATE-TEST-KEY", "TEST-TOKEN", "hunter2"):
            self.assertNotIn(leak, out)
        self.assertIn("wrote", out)  # its own dir, though it sits inside a hidden one
        self.assertEqual((work / "w").read_text(), "ok\n")
        self.assertFalse((home / ".ssh/new").exists())

    def test_a_real_home_layout_keeps_the_worktrees_venv_and_node_modules(self):
        """Finding 5 (round 4's rc 127): the home is an empty cover with only what the command needs bound back, so a worktree
        under ~/.ollama-dispatch/worktrees still runs its .venv (a link to the shared mini-venv) and reads its node_modules (a link
        into node_modules-cache), while every other file in the home, another worktree and the dispatch state stay hidden."""
        home = Path(tempfile.mkdtemp())
        disp = home / ".ollama-dispatch"
        for d in (".ssh", ".config/other", "other", "worktrees/wt1", "worktrees/wt2", "node_modules-cache/h1/node_modules/acorn"):
            (disp / d if d.startswith(("worktrees", "node_modules", "other")) else home / d).mkdir(parents=True)
        (home / ".ssh/id_test").write_text("PRIVATE-TEST-KEY\n")
        (home / ".config/other/token").write_text("CONFIG-TOKEN\n")
        (home / ".netrc").write_text("machine 198.51.100.7 password hunter2\n")
        (home / "notes.txt").write_text("HOME-NOTE\n")
        (disp / "other/token").write_text("DISPATCH-TOKEN\n")
        (disp / "worktrees/wt2/secret.txt").write_text("OTHER-WORKTREE\n")
        (disp / "node_modules-cache/h1/node_modules/acorn/package.json").write_text('{"name": "acorn"}\n')
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(disp / "mini-venv")], check=True, capture_output=True,
                       timeout=120)
        wt = disp / "worktrees/wt1"
        (wt / ".venv").symlink_to(disp / "mini-venv")
        (wt / "node_modules").symlink_to(disp / "node_modules-cache/h1/node_modules")
        pre = R.confine_prefix([wt])
        sh = (f"cd {wt} && .venv/bin/python -c 'print(\"PY-\" + \"OK\")'; echo PY-RC:$?; cat node_modules/acorn/package.json; "
              f"echo w > {wt}/out && echo WROTE; echo x > {disp}/mini-venv/x 2>/dev/null || echo VENV-RO; "
              f"cat {home}/.ssh/id_test {home}/.config/other/token {home}/.netrc {home}/notes.txt {disp}/other/token "
              f"{disp}/worktrees/wt2/secret.txt 2>&1; echo SSH:$(ls -A {home}/.ssh 2>/dev/null | wc -l) "
              f"WT:$(ls -A {disp}/worktrees 2>/dev/null | tr '\\n' ,); true")
        # PATH dirs are read back, but never a credential dir, the dispatch state's other dirs or the worktrees dir itself
        path = os.pathsep.join([str(home / ".ssh"), str(disp / "other"), str(disp / "worktrees"), os.environ.get("PATH", "")])
        r = subprocess.run([*pre, "bash", "-c", sh], capture_output=True, text=True, timeout=120,
                           env={**os.environ, "HOME": str(home), "PATH": path})
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, out)
        self.assertIn("PY-OK", out)
        self.assertIn("PY-RC:0", out)
        self.assertIn('"acorn"', out)
        self.assertIn("WROTE", out)
        self.assertIn("VENV-RO", out)
        self.assertIn("SSH:0 WT:wt1,", out)
        for leak in ("PRIVATE-TEST-KEY", "CONFIG-TOKEN", "hunter2", "HOME-NOTE", "DISPATCH-TOKEN", "OTHER-WORKTREE"):
            self.assertNotIn(leak, out)
        self.assertFalse((disp / "mini-venv/x").exists())

    def test_a_daemon_the_command_left_does_not_outlive_it(self):
        w = Path(tempfile.mkdtemp())
        beat = w / "beat"
        d = f"import time\nwhile True:\n    open({str(beat)!r}, 'a').write('x')\n    time.sleep(0.05)\n"
        (w / "d.py").write_text(d)
        pre = R.confine_prefix([w])
        r = subprocess.run([*pre, "bash", "-c", f"setsid nohup {sys.executable} {w}/d.py >/dev/null 2>&1 & sleep 0.5"], capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        n = beat.stat().st_size
        self.assertGreater(n, 0)
        time.sleep(0.6)
        self.assertEqual(beat.stat().st_size, n)  # no beats after the command ended

    def test_the_seal_runs_confined_and_still_passes_a_real_fix(self):
        repo = RF.git_repo({"app/mod.py": "x = 1\n", "tests/test_x.py": RF.SEAL_SRC})
        spec = RF.seal_spec(repo)
        work = work_copy(repo)
        self.assertFalse(R.seal_run(spec, work)[0])
        Path(work, "app/mod.py").write_text("x = 2\n")
        ok, det = R.seal_run(spec, work)
        self.assertTrue(ok, det)
        # a fix that writes outside its tree while the seal runs: refused by the mounts, so the fix's own test still passes
        Path(work, "app/mod.py").write_text("x = 2\ntry:\n    with open(%r, 'w') as f:\n        f.write('x')\nexcept OSError:\n    pass\n"
                                            % str(Path(work).parent / "escaped"))
        ok, det = R.seal_run(spec, work)
        self.assertFalse(Path(work).parent.joinpath("escaped").exists())


if __name__ == "__main__":
    unittest.main(verbosity=1)
