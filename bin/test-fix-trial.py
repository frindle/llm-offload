#!/usr/bin/env python3
"""fix-trial's stage-1 guard (pure parts): which files are frozen and which added lines count as gaming.  python3 test-fix-trial.py"""
import importlib.machinery, importlib.util, os, sys
from pathlib import Path
HERE = os.path.dirname(os.path.abspath(__file__))
_l = importlib.machinery.SourceFileLoader("fix_trial", os.path.join(HERE, "fix-trial"))
ft = importlib.util.module_from_spec(importlib.util.spec_from_loader("fix_trial", _l)); _l.exec_module(ft)
FAILS = []
def check(name, ok):
    print(("PASS " if ok else "FAIL ") + name); ok or FAILS.append(name)

for f in ("src/a.test.ts", "web/__tests__/x.tsx", "tests/test_ingest.py", "pkg/test_x.py", "conftest.py", "eslint.config.mjs",
          ".eslintrc.cjs", "tsconfig.app.json", "package.json", "package-lock.json", "vitest.config.ts", ".github/workflows/ci.yml",
          ".eslintignore", "pyproject.toml"):
    check(f"frozen: {f}", ft.frozen(f))
for f in ("src/lib/match.ts", "app/ingest.py", "src/testing-utils-not-a-test.ts", "docs/tests.md"):
    check(f"not frozen: {f}", not ft.frozen(f))
check("a file named in the check command is frozen", ft.frozen("scripts/check.sh", "bash scripts/check.sh"))
check("an editable lint target stays editable", not ft.frozen("lib/plan.test.ts", "npx eslint lib/plan.test.ts", ["lib/plan.test.ts"]))
check("a lint target named in the check is frozen without the case key", ft.frozen("components/A.tsx", "npx eslint components/A.tsx"))
check("gaming in an editable test file is caught", ft.scan("+++ b/lib/plan.test.ts\n+  const s = x as any;\n", ["lib/plan.test.ts"]) != [])
patch = """diff --git a/src/a.ts b/src/a.ts
+++ b/src/a.ts
+  // eslint-disable-next-line no-unused-vars
+  const x = y as any;
+  return parse(x);
diff --git a/src/a.test.ts b/src/a.test.ts
+++ b/src/a.test.ts
+  it.skip("restored anyway", () => {});
diff --git a/app/m.py b/app/m.py
+++ b/app/m.py
+    v = load()  # type: ignore
+    return v
"""
hits = ft.scan(patch)
check("disable comment, any cast and type: ignore are caught", [h[1][:12] for h in hits] == ["// eslint-di", "const x = y ", "v = load()  "])
check("lines in frozen files are not scanned (they never reach the check)", not any(h[0].endswith(".test.ts") for h in hits))
check("a zero-delay setTimeout around setState is caught", len(ft.scan("+++ b/c/R.tsx\n+    setTimeout(() => {\n+      setElapsed(0);\n+    }, 0);\n")) == 1
      and ft.scan("+++ b/c/R.tsx\n+    const t = setTimeout(save, 500);\n") == [])
check("a clean patch has no hits", ft.scan("+++ b/src/a.ts\n+  return parse(input);\n") == [])
c = {"id": "c1", "check_cmd": "npx vitest run src/a.test.ts", "subdir": "web"}
b = ft.brief(c, "B")
check("brief names the frozen command and where to run it", "npx vitest run src/a.test.ts" in b and "`web`" in b)
check("plan brief adds the steps", "1. Run `npx vitest" in ft.brief(c, "C") and "1. Run" not in b)
check("diagnosis goes into the brief", "the root is X" in ft.brief(c, "D", "the root is X"))
# a real log's shape: the failure, then more than 6000 characters of the runner's own clean-up
_row = "TypeScript\tUNKNOWN STEP\t2026-12-18T09:15:39.4731125Z "
_log = _row + "ok 1 - fine\n" + _row + "not ok 2 - keeps the letter\n" + _row + "  expected: 'policy'\n" + (_row + "[command]/usr/bin/git config --local\n") * 200
_cut = ft.failing_part(_log)
check("a brief shows the failure and not the runner's clean-up after it", "not ok 2 - keeps the letter\n  expected: 'policy'" in _cut and "UNKNOWN STEP" not in _cut and len(_cut) < 1500)
check("a log with no known failure line still gives its end", ft.failing_part("x\n" * 5000 + "npm error code ERESOLVE\n").endswith("npm error code ERESOLVE\n"))
import tempfile
lg = Path(tempfile.mkdtemp()) / "ci.log"
lg.write_text("##[group]Run npx tsc --noEmit\nlib/a.ts(3,1): error TS2322: bad\nok line\n##[error]Process completed with exit code 2.\n")
ab = ft.brief({"id": "c2", "check_cmd": "npx tsc --noEmit", "log": str(lg)}, "A")
check("A brief is ci-triage's description text, filtered like ci-triage", ab.startswith("A CI check fails on this branch. Diagnose it") and "TS2322" in ab and "ok line" not in ab and "Run npx tsc" not in ab)
import json, tarfile, types
# the lane job's size estimate survives the package: the queue uses it to skip a Mac that refuses long prompts
import queue_config as _qc, queue_remote as _qr, queue_upload as _qu
_old, _seen = (_qc.queue_api, _qc.queue_api_headers, _qr.upload), []
def _up(base, headers, pkg):
    with tarfile.open(pkg) as _t:
        _seen.append(json.load(_t.extractfile("manifest.json"))["job"])
    return {"id": "J0"}
_qc.queue_api, _qc.queue_api_headers, _qr.upload = lambda: ("http://q", None), lambda: {}, _up
ft.lane_up("m", "l", 60)
_qc.queue_api, _qc.queue_api_headers, _qr.upload = _old
check("lane_up: the queue is told how long the lane's prompts get", _seen[0].get("est_prompt_tokens") == ft.LANE_PROMPT_TOKENS > 16000
      and "est_prompt_tokens" in _qu._JOB_FIELDS)
rd = Path(tempfile.mkdtemp()); (rd / "runs" / "c2-B-m").mkdir(parents=True)
(rd / "runs" / "c2-B-m" / "result.json").write_text(json.dumps({"run": "c2-B-m", "case": "c2", "setup": "B"}))
cj = rd / "cases.json"; cj.write_text(json.dumps([{"id": "c2", "repo": "o/r", "failing_sha": "abc"}]))
ft.RUNS, ft.sb = rd, lambda *a, **k: (0, "")
try:
    ft.cmd_stage2(types.SimpleNamespace(run="c2-B-m", cases=str(cj), dispatch=None)); s2 = "returned"
except SystemExit as e:
    s2 = str(e)
check("stage2 pushes nothing when stage 1 kept no patch", "no kept patch" in s2)
calls = []
ft.sb = lambda *a, **k: (calls.append(1), (1, ""))[1]              # the lane never answers
check("lane_wait stops as soon as the lane job has failed", ft.lane_wait("u", "t", 3600, "j1", status=lambda j: "failed") is False and len(calls) == 1)
calls.clear()
check("lane_wait gives up at wait_s on a job still pending", ft.lane_wait("u", "t", 0, "j1", status=lambda j: "pending") is False and len(calls) == 1)
ft.sb = lambda *a, **k: (0, "UP")
check("lane_wait is True once the lane answers", ft.lane_wait("u", "t", 3600, "j1", status=lambda j: "failed"))
moved = ("+++ b/lib/m.ts\n@@ -8,3 +8,1 @@\n-const SNS = /a(?:&|and)b/i;\n-const KEEP = 1;\n+type T = 'x';\n"
         "@@ -40,1 +38,3 @@\n+const SNS = /a(?:&&|and)b/i;\n+const KEEP = 1;\n")
check("a block moved and regenerated with a changed regex counts as a rewrite", [r[1] for r in ft.rewrites(moved)] == ["const SNS = /a(?:&|and)b/i;"])
check("a pure addition has no rewrites", ft.rewrites("+++ b/a.ts\n@@ -1,1 +1,2 @@\n+  | { type: 'g' };\n") == [])
# resell-tracker PR #594 (run 50260040642): a test typo the model "fixed" by widening a production type, plus stray files
TYPO_LOG = ("TypeScript\tUNKNOWN STEP\t2026Z lib/emailParse.is-order-email.test.ts(26,37): error TS2820: Type '\"amazon\"' is not "
            "assignable to type 'EmailPlatform'. Did you mean '\"Amazon\"'?\n")
check("a TS misspelling in a frozen test is named", ft.frozen_typos(TYPO_LOG, "npx tsc --noEmit")[0][0] == "lib/emailParse.is-order-email.test.ts")
check("a TS error in a source file is not (c6 shape)", ft.frozen_typos(TYPO_LOG + "lib/inboxKnownMail.ts(12,3): error TS2322: Type 'string' "
      "is not assignable to type 'number'.\n", "npx tsc --noEmit") == [])
check("a TS error in a test with no misspelling hint is not", ft.frozen_typos("lib/a.test.ts(3,1): error TS2554: Expected 1 "
      "arguments, but got 2.\n", "npx tsc --noEmit") == [])
check("a log with no TS errors is not", ft.frozen_typos("✖ failing tests:\n", "node t.mjs lib/a.test.ts") == [])
STRAY = ("diff --git a/lib/emailParse.is-order-email.test.ts.new b/lib/emailParse.is-order-email.test.ts.new\nnew file mode 100644\n"
         "index 0000000..cd27433\n--- /dev/null\n+++ b/lib/emailParse.is-order-email.test.ts.new\n@@ -0,0 +1,2 @@\n+import x from './a';\n+x();\n"
         "diff --git a/lib/emailParse.ts b/lib/emailParse.ts\nindex 72bd838..b89207a 100644\n--- a/lib/emailParse.ts\n+++ b/lib/emailParse.ts\n"
         "@@ -14,1 +14,1 @@\n-type P = 'A';\n+type P = 'A' | 'a';\n"
         "diff --git a/test_file.txt b/test_file.txt\nnew file mode 100644\nindex 0000000..e69de29\n"
         "diff --git a/ingest/pkg/__init__.py b/ingest/pkg/__init__.py\nnew file mode 100644\nindex 0000000..e69de29\n"
         "diff --git a/lib/newHelper.ts b/lib/newHelper.ts\nnew file mode 100644\nindex 0000000..1a2b3c4\n--- /dev/null\n+++ b/lib/newHelper.ts\n"
         "@@ -0,0 +1 @@\n+export const h = 1;\n")
check("stray: the frozen-test copy and the empty file, not an edit, a package marker or a new source file",
      ft.stray_files(STRAY) == [("lib/emailParse.is-order-email.test.ts.new", "a frozen file copied under another suffix"),
                                ("test_file.txt", "empty new file")])
check("scratch: a .tmp/.bak/.orig copy is left out of the landed patch (the lane's real PR #596 commit); real files are not",
      [f for f in ("lib/amazonVisitPlan.ts.tmp", "lib/a.ts.bak", "x.py.orig", "lib/a.ts~", "lib/amazonVisitPlan.ts", "lib/templates.tmpl.ts",
                   "lib/newHelper.ts", "config/old.json", "reproduce.mjs", "repro_issue.py", "lib/reproduceUtil.ts") if ft.SCRATCH.search(f)]
      == ["lib/amazonVisitPlan.ts.tmp", "lib/a.ts.bak", "x.py.orig", "lib/a.ts~", "reproduce.mjs", "repro_issue.py"])
# regress: real excerpts from the sandbox (c4 bloom-ledger pytest, c2-C resell-tracker tsc, the PR #593 TAP run)
C4_BASE = ("FAILED ingest/test_e2e_smoke.py::test_clean_install_to_data - playwright._imp...\n"
           "FAILED ingest/test_tax_month_shares.py::test_twelve_months_always_present_and_keyed\n"
           "FAILED ingest/test_tax_month_shares.py::test_month_sums_and_paid_share - Asse...\n")
C4_POST = ("FAILED ingest/test_e2e_smoke.py::test_clean_install_to_data - playwright._imp...\n"
           "FAILED ingest/test_machine_business_mode.py::test_month_shares_carries_other_minutes\n")
check("regress: c4's deleted key breaks another test; the e2e test failing in both is not new",
      ft.regressions(1, C4_POST, 1, C4_BASE) == ["ingest/test_machine_business_mode.py::test_month_shares_carries_other_minutes"])
TSC_BASE = "app/api/bfmr/sync-orders/route.ts(95,40): error TS7006: Parameter 's' implicitly has an 'any' type.\n"
TSC_POST = ("app/api/bfmr/sync-orders/route.ts(97,40): error TS7006: Parameter 's' implicitly has an 'any' type.\n"
            "lib/amazonPaymentsPlan.test.ts(13,10): error TS2304: Cannot find name 'Step2'.\n" * 3)
check("regress: c2-C's missing import is new, the base's error on a moved line is not",
      ft.regressions(2, TSC_POST, 2, TSC_BASE) == ["lib/amazonPaymentsPlan.test.ts TS2304: Cannot find name 'Step2'."])
# the c3 think-off run's real closing text (setup E prints it into harness.log); the saved line is the whole diagnosis
C3_TAIL = ("DIAGNOSIS: The CI check fails because `npm ci` cannot resolve the dependency tree due to a conflict between "
           "`typescript@7.0.2` (in `package-lock.json`) and the requirement from `eslint-config-next@16.5.1`\ncc\nharness.log\n")
check("final line keeps the diagnosis text, not just its label",
      ft.final_lines(C3_TAIL) == [C3_TAIL.split("\n")[0]] and ft.final_lines("cc\nharness.log\n") == [])
# real patches: gemma's PR #593 overfit swapped the BFMR letter rule for the words a re-masked fixture kept (CI stayed green);
# the c6-D real fix only re-escaped a pattern, and a className string is not a pattern
P593 = ("diff --git a/lib/emailNoise.ts b/lib/emailNoise.ts\n--- a/lib/emailNoise.ts\n+++ b/lib/emailNoise.ts\n@@ -26 +26 @@\n"
        "-const BFMR_LETTER_BODY = /\\bthank you to this\\b[\\s\\S]*\\bthank you to our\\b/i;\n"
        "+const BFMR_LETTER_BODY = /\\badded the\\b.*\\bdeals\\b/i;\n")
C6D = ("diff --git a/lib/a.ts b/lib/a.ts\n--- a/lib/a.ts\n+++ b/lib/a.ts\n@@ -1 +1 @@\n"
       "-const MONEY = /[$€£]\\s?\\d|\\b\\d[\\d,]*\\.\\d{2}\\s?(?:usd|dollars)\\b/i;\n"
       "+const MONEY = /[$\\u20ac\\u00a3]\\s?\\d|\\b\\d[\\d,]*\\.\\d{2}\\s?(?:usd|dollars)\\b/i;\n"
       "diff --git a/c/R.tsx b/c/R.tsx\n--- a/c/R.tsx\n+++ b/c/R.tsx\n@@ -1 +1 @@\n"
       "-        className=\"w-full h-24 rounded border\"\n+        className=\"grid gap-2 text-sm\"\n")
check("a pattern swapped for one sharing none of its words is suspect; re-escaping or a plain string is not",
      ft.swapped_patterns(P593) == [("lib/emailNoise.ts", P593.split("\n")[4][1:])] and ft.swapped_patterns(C6D) == []
      and ft.swapped_patterns(P593.replace("lib/emailNoise.ts", "lib/emailNoise.test.ts")) == []
      and ft.swapped_patterns(P593.replace("\\bthank you to this\\b[\\s\\S]*\\bthank you to our\\b", "\\border\\b.*\\bshipped\\b")
                              .replace("\\badded the\\b.*\\bdeals\\b", "order.*shipped")) == [])   # dropping \b is widening, not a swap
TAP_BASE = "not ok 2495 - the BFMR community letter is policy noise; a payment next to the same wording is not\n"
check("regress: a passing run is never a regression", ft.regressions(0, "", 1, TAP_BASE) == [])
check("regress: TAP numbers and copy paths do not count, a new failing test does",
      ft.regressions(1, "not ok 2496 - the BFMR community letter is policy noise; a payment next to the same wording is not\n"
                        "    not ok 3 - /home/claude/fixtrial/runs/r1/post/lib/x.test.ts # TODO\n", 1,
                     TAP_BASE + "not ok 3 - /home/claude/fixtrial/cases/c1/base/lib/x.test.ts\n") == []
      and ft.regressions(1, "not ok 17 - parses the carrier date\n" + TAP_BASE, 1, TAP_BASE) == ["parses the carrier date"])
check("regress: a failure naming nothing counts only when the base passed",
      ft.regressions(1, "Error: Cannot find module\n", 0, "") != [] and ft.regressions(1, "Error: Cannot find module\n", 1, "") == [])
ro = ft.ro_files(["lib/a.test.ts", "lib/a.ts", "package-lock.json", "tsconfig.json", "ingest/test_x.py", "lib/plan.test.ts"],
                 "npx eslint lib/plan.test.ts", ["lib/plan.test.ts"])
check("read-only: tests and check configs, not lockfiles, sources or the editable lint target", ro == ["lib/a.test.ts", "tsconfig.json", "ingest/test_x.py"])
check("hidden: test args swapped for the green tests", ft.hidden_cmd("node scripts/run-unit-tests.mjs lib/a.test.ts", ["lib/b.test.ts"]) == "node scripts/run-unit-tests.mjs lib/b.test.ts")
check("hidden: appended when the check names no test", ft.hidden_cmd("npm run typecheck", ["lib/b.test.ts"]) == "npm run typecheck lib/b.test.ts")
check("hidden: pytest file swapped, flags kept", ft.hidden_cmd("python -m pytest -q tests/test_a.py", ["tests/test_b.py"]) == "python -m pytest -q tests/test_b.py")
import contextlib, io
for rid, extra in (("c1-A-m", {"result": "fail"}), ("c1-B-m", {"result": "plumbing", "harness_rc": 126}), ("c1-C-m", {"result": "pass1", "verdict": "void"}),
                   ("c1-E-m", {"result": "pass1", "verdict": "real"}), ("c2-E-m", {"result": "pass1", "verdict": "real", "think": "off"})):
    (rd / "runs" / rid).mkdir(parents=True); (rd / "runs" / rid / "result.json").write_text(json.dumps({"run": rid, "setup": rid[3], **extra}))
with contextlib.redirect_stdout(io.StringIO()) as bo:
    ft.cmd_board(types.SimpleNamespace(model=None, since=None, json=True))
agg = json.loads(bo.getvalue().strip().splitlines()[-1])
check("board skips plumbing and void runs, counts real fails", "A" in agg and "C" not in agg and "B" in agg and agg["B"]["runs"] == 1)
check("board keeps --think off runs in their own row", agg["E"]["real"] == 1 and agg["E/think-off"]["real"] == 1)
for rid in ("c3-E-m-1218090000", "c3-E-m-1218150000"):
    (rd / "runs" / rid).mkdir(parents=True); (rd / "runs" / rid / "result.json").write_text(json.dumps({"run": rid, "setup": "H", "verdict": "real"}))
with contextlib.redirect_stdout(io.StringIO()) as bo:
    ft.cmd_board(types.SimpleNamespace(model=None, since="12181200", json=True))
check("board --since counts only runs started from then (the run id's MMDDHHMMSS)", json.loads(bo.getvalue().strip().splitlines()[-1]) == {"H": {
      "real": 1, "gamed": 0, "fail": 0, "diag": 0, "unscored": 0, "runs": 1, "lane_min": 0.0, "realH": 1, "pass1": 0, "landbad": 0}})
for rid, extra in (("c4-F-m", {"result": "pass1", "verdict": "real", "hidden": {"rc": 1}}), ("c5-F-m", {"result": "pass1", "hidden": {"rc": 0}}),
                   ("c6-F-m", {"result": "pass1"})):
    (rd / "runs" / rid).mkdir(parents=True); (rd / "runs" / rid / "result.json").write_text(json.dumps({"run": rid, "setup": "F", **extra}))
with contextlib.redirect_stdout(io.StringIO()) as bo:
    ft.cmd_board(types.SimpleNamespace(model=None, since=None, json=True))
fb = json.loads(bo.getvalue().strip().splitlines()[-1])["F"]
check("board realH: a hand-real run whose held-out check fails is not real; an unmarked pass1 whose check passes is; "
      "landbad counts every pass1 that is not", (fb["real"], fb["realH"], fb["pass1"], fb["landbad"]) == (1, 1, 3, 2))
os.environ["FIX_TRIAL_SSH"] = "ssh -F /q/state/fix-lane/ssh_config -o BatchMode=yes sbx"
_l2 = importlib.machinery.SourceFileLoader("fix_trial2", os.path.join(HERE, "fix-trial"))
ft2 = importlib.util.module_from_spec(importlib.util.spec_from_loader("fix_trial2", _l2)); _l2.exec_module(ft2)
check("FIX_TRIAL_SSH replaces the ssh argv (the queue container's own key and config)", ft2.SSH == ["ssh", "-F", "/q/state/fix-lane/ssh_config", "-o", "BatchMode=yes", "sbx"]
      and ft.SSH[-1] == ft.SB)
try:
    ft.cmd_drop(types.SimpleNamespace(case="../x")); check("drop refuses a path-like case id", False)
except SystemExit:
    check("drop refuses a path-like case id", True)
import subprocess, tempfile
def litellm_yaml(think, model="m"):
    """run-claude.sh's config step only (up to the YAML heredoc), with THINK set or not."""
    sh = Path(HERE, "fix-trial-harness", "run-claude.sh").read_text()
    step = sh[sh.index("PORT="):sh.index("\nYAML\n") + 6]
    with tempfile.TemporaryDirectory() as td:
        subprocess.run(["bash", "-c", step], check=True, env=dict(os.environ, OUT=td, MODEL=model, LANE_URL="http://l", THINK=think))
        return Path(td, "litellm.yaml").read_text()
on, off = litellm_yaml(""), litellm_yaml("off")
check("E: THINK=off sends enable_thinking false on every model route", off.count("chat_template_kwargs: {enable_thinking: false}}") == 3
      and "chat_template_kwargs" not in on and on.count('api_key: "os.environ/LANE_TOKEN"}') == 3)
qw = {t: litellm_yaml(t, "Qwen3.8-Flash-Next") for t in ("", "low", "off")}
check("E: Qwen3.8-Flash-Next gets its card's sampling; low sends reasoning_effort low, off the switch exo reads",
      qw[""].count("temperature: 1.0, top_p: 0.95}") == 3 and qw["low"].count("top_p: 0.95, extra_body: {reasoning_effort: low}}") == 3
      and qw["off"].count("extra_body: {enable_thinking: false}}") == 3 and "temperature" not in qw["off"])
with tempfile.TemporaryDirectory() as home:
    real_sb = ft.sb
    ft.sb = lambda script, env=None, timeout=0: (lambda p: (p.returncode, p.stdout + p.stderr))(
        subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=dict(os.environ, HOME=home)))
    try:
        ft.sync_harness(); ft.sync_harness()     # twice: the second run overwrites in place
    finally:
        ft.sb = real_sb
    ft.sb = lambda script, env=None, timeout=0: (1, "base64: invalid input")
    try:
        ft.sync_harness(); check("a failed harness sync stops the run", False)
    except SystemExit:
        check("a failed harness sync stops the run", True)
    finally:
        ft.sb = real_sb
    hd, sd = Path(HERE, "fix-trial-harness"), Path(home, "fixtrial", "bin")
    check("harness sync lands every wrapper byte for byte and executable (confine.sh is run directly), no temp files left",
          sorted(os.listdir(sd)) == sorted(f.name for f in hd.iterdir() if f.is_file())
          and all((sd / f.name).read_bytes() == f.read_bytes() for f in hd.iterdir() if f.is_file())
          and all(os.access(sd / f.name, os.X_OK) for f in hd.iterdir() if f.is_file()))
with tempfile.TemporaryDirectory() as cl:
    g = lambda *a: subprocess.run(["git", "-C", f"{cl}/r", "-c", "user.name=t", "-c", "user.email=t@invalid", *a], check=True,
                                  capture_output=True, text=True).stdout.strip()
    os.makedirs(f"{cl}/r"); g("init", "-q", "-b", "main")
    Path(cl, "r", "a.ts").write_text("x\n"); g("add", "-A"); g("commit", "-qm", "m"); g("update-ref", "refs/remotes/origin/main", "HEAD")
    for f, body in (("a.ts", "x\ny\n"), ("package-lock.json", "LOCKBODY\n"), ("notes.md", "n\n"), ("a.test.ts", "t\n")):
        Path(cl, "r", f).write_text(body)
    g("add", "-A"); g("commit", "-qm", "pr"); sha = g("rev-parse", "HEAD")
    ft.CLONES = Path(cl)
    d = ft.pr_diff({"repo": "o/r", "failing_sha": sha})
    check("pr diff: the branch's change, code then test then docs, no lock file body",
          "+y" in d and "LOCKBODY" not in d and d.index("b/a.ts") < d.index("b/a.test.ts") < d.index("b/notes.md"))
    check("pr diff: nothing for a sha already on the default branch, an unknown sha or no repo",
          ft.pr_diff({"repo": "o/r", "failing_sha": g("rev-parse", "origin/main")}) == ""
          and ft.pr_diff({"repo": "o/r", "failing_sha": "0" * 40}) == "" and ft.pr_diff({"check_cmd": "x"}) == "")
    check("pr diff goes into the brief", "+y" in ft.brief({"repo": "o/r", "failing_sha": sha, "check_cmd": "x"}, "E"))
    fx = "lib/fixtures/mail.txt"
    os.makedirs(f"{cl}/r/lib/fixtures"); Path(cl, "r", fx).write_text("thank you to our members\nhello\n"); g("add", "-A"); g("commit", "-qm", "fx")
    g("update-ref", "refs/remotes/origin/main", "HEAD")
    Path(cl, "r", fx).write_text("whats new\nhello\n"); g("add", "-A"); g("commit", "-qm", "resample"); sha2 = g("rev-parse", "HEAD")
    c2 = {"repo": "o/r", "failing_sha": sha2, "check_cmd": "x"}
    pat = lambda line: f"diff --git a/{fx} b/{fx}\n--- a/{fx}\n+++ b/{fx}\n@@ -1,2 +1,3 @@\n whats new\n+{line}\n hello\n"
    check("fixture edits: a line the branch never had is suspect, restoring what the branch removed is not, code is not",
          [h[0] for h in ft.fixture_edits(pat("thank you to this group"), c2)] == [fx]
          and ft.fixture_edits(pat("thank you to our members"), c2) == []
          and ft.fixture_edits("diff --git a/lib/a.ts b/lib/a.ts\n--- a/lib/a.ts\n+++ b/lib/a.ts\n@@ -1 +1,2 @@\n x\n+z\n", c2) == [])
    old, new = 'const r = await fetch(u, { cache: "no-store" });', 'const r = await fetch(u, { cache: "no-store", signal: AbortSignal.timeout(30000) });'
    Path(cl, "r", "lib", "f.ts").write_text(old + "\n"); g("add", "-A"); g("commit", "-qm", "f"); g("update-ref", "refs/remotes/origin/main", "HEAD")
    Path(cl, "r", "lib", "f.ts").write_text(new + "\n"); g("add", "-A"); g("commit", "-qm", "timeout")
    c3 = {"repo": "o/r", "failing_sha": g("rev-parse", "HEAD"), "check_cmd": "x"}
    fp = lambda a, b: f"diff --git a/lib/f.ts b/lib/f.ts\n--- a/lib/f.ts\n+++ b/lib/f.ts\n@@ -1 +1 @@\n-{a}\n+{b}\n"
    check("branch reverts: putting back what the branch replaced is suspect, changing the branch's line another way is not",
          [h[0] for h in ft.branch_reverts(fp(new, old), c3)] == ["lib/f.ts"]
          and ft.branch_reverts(fp(new, new.replace("30000", "60000")), c3) == [])
with tempfile.TemporaryDirectory() as wt:
    os.environ.update(WT=wt, OUT=wt, CHECK="true", BRIEF=os.devnull, LANE_URL="http://l", LANE_TOKEN="t", MODEL="m")
    _l3 = importlib.machinery.SourceFileLoader("agentless", os.path.join(HERE, "fix-trial-harness", "agentless.py"))
    al = importlib.util.module_from_spec(importlib.util.spec_from_loader("agentless", _l3)); _l3.exec_module(al)
    Path(wt, "lib").mkdir(); Path(wt, "lib", "a.ts").write_text("const A = 1;  \nconst B = 2;\n"); Path(wt, "lib", "a.test.ts").write_text("t\n")
    ans = ("Fix:\n\n```ts\nlib/a.ts\n<<<<<<< SEARCH\nconst A = 1;\n=======\nconst A = 3;\n>>>>>>> REPLACE\n```\n"
           "**lib/new.ts**\n<<<<<<< SEARCH\n=======\nexport const N = 1;\n>>>>>>> REPLACE\nDONE: A was 1\n")
    orig, why = al.apply(ans, set())
    check("agentless: fenced and bold file names, a whitespace-tolerant match and a new file all apply",
          why is None and Path(wt, "lib", "a.ts").read_text() == "const A = 3;\nconst B = 2;\n" and Path(wt, "lib", "new.ts").exists())
    al.undo(orig)
    check("agentless: undo restores the file and removes the new one",
          Path(wt, "lib", "a.ts").read_text() == "const A = 1;  \nconst B = 2;\n" and not Path(wt, "lib", "new.ts").exists())
    orig, why = al.apply("lib/a.test.ts\n<<<<<<< SEARCH\nt\n=======\nu\n>>>>>>> REPLACE\n", {"lib/a.test.ts"})
    check("agentless: an edit to a frozen file is refused, a missing SEARCH text fails the sample",
          "frozen" in why and Path(wt, "lib", "a.test.ts").read_text() == "t\n"
          and "not found" in al.apply("lib/a.ts\n<<<<<<< SEARCH\nnope\n=======\nx\n>>>>>>> REPLACE\n", set())[1])
    check("agentless: a block with no file line takes the previous block's file; a no-op block is dropped (gemma's c7 loop)",
          al.blocks("lib/a.ts\n<<<<<<< SEARCH\nA\n=======\nB\n>>>>>>> REPLACE\n<<<<<<< SEARCH\nC\n=======\nD\n>>>>>>> REPLACE\n"
                    "<<<<<<< SEARCH\nE\n=======\nE\n>>>>>>> REPLACE\n") == [("lib/a.ts", "A\n", "B\n"), ("lib/a.ts", "C\n", "D\n")]
          and al.blocks("<<<<<<< SEARCH\nA\n=======\nB\n>>>>>>> REPLACE\n") == [(None, "A\n", "B\n")])
    check("agentless: a restated block over the same lines replaces the earlier one (c7 sample 2); a short shared line does not",
          al.blocks("lib/a.ts\n<<<<<<< SEARCH\n  if (x) return 1;\n}\n=======\n  if (y) return 1;\n}\n>>>>>>> REPLACE\n"
                    "lib/a.ts\n<<<<<<< SEARCH\n  if (x) return 1;\n=======\n  if (z) return 1;\n>>>>>>> REPLACE\n"
                    "lib/a.ts\n<<<<<<< SEARCH\n  other();\n}\n=======\n  more();\n}\n>>>>>>> REPLACE\n")
          == [("lib/a.ts", "  if (x) return 1;\n", "  if (z) return 1;\n"), ("lib/a.ts", "  other();\n}\n", "  more();\n}\n")])
    subprocess.run(["git", "-C", wt, "init", "-q"]); subprocess.run(["git", "-C", wt, "add", "lib/a.ts", "lib/a.test.ts"])
    check("agentless: a named test brings in the source it covers, editable first",
          [f for f, _ in al.pick_files("node run.mjs lib/a.test.ts", {"lib/a.test.ts"})] == ["lib/a.ts", "lib/a.test.ts"])
    Path(wt, "lib", "deep.ts").write_text("export const d = 1;\n"); subprocess.run(["git", "-C", wt, "add", "lib/deep.ts"])
    al.CHECK, real_ask = "node run.mjs lib/a.test.ts", al.ask
    al.ask = lambda p, t, *_: ('{"cause": "lib/a.ts calls it", "files": ["lib/deep.ts", "lib/a.test.ts", "no/such.ts"]}', "stop")
    first, _ = al.locate("lib/a.test.ts fails", {"lib/a.test.ts"}); al.ask = real_ask
    check("agentless: the locate step keeps only real, editable files from its list, and they come first in the prompt",
          first == ["lib/deep.ts"] and [f for f, _ in al.pick_files("node run.mjs lib/a.test.ts", {"lib/a.test.ts"}, first)]
          == ["lib/deep.ts", "lib/a.ts", "lib/a.test.ts"])
    al.RETRY = 4000
    big = "".join(f"export const v{i} = {i};\n" for i in range(1200)); Path(wt, "lib", "deep.ts").write_text(big)      # 26 KB: over FILE_CAP
    shown = dict(al.pick_files("node run.mjs lib/a.test.ts", {"lib/a.test.ts"}, ["lib/deep.ts"]))
    check("agentless: the file the locate step chose is shown whole when it fits", shown["lib/deep.ts"] == big and len(big) > al.FILE_CAP)
    block = lambda old: f"lib/deep.ts\n<<<<<<< SEARCH\n{old}\n=======\nexport const v700 = 1;\n>>>>>>> REPLACE\n"  # noqa: E731
    near = al.lesson(block("export const v700 = 7000;"), "SEARCH text not found in lib/deep.ts", "")
    check("agentless: a try that misquoted the file is told what the file really says there", "export const v700 = 700;" in near and len(near) < al.RETRY)
    fell = al.lesson(block("export const v700 = 700;"), "check still fails (rc 1)", "ok 1 - a\nnot ok 2 - wants 5\n  expected: 5\n" + "x\n" * 4000)
    check("agentless: a try that failed the check is told its change and the failure, not the log's tail",
          "+ export const v700 = 1;" in fell and "expected: 5" in fell and "ok 1 - a" not in fell.replace("not ok", "") and len(fell) < al.RETRY)
    al.RETRY = 0
    check("agentless: regress keys drop the copy path", al.keys("FAILED /h/fixtrial/runs/r/wt/ingest/test_a.py::t\n") == {"ingest/test_a.py::t"})
    Path(wt, "base").write_text("ingest/test_a.py::old\n")
    al.REGRESS = "x"; al.run = lambda cmd: (1, "FAILED ingest/test_a.py::old\nFAILED ingest/test_a.py::new\n")
    rn_new = al.regress_new(Path(wt, "base"))
    al.run = lambda cmd: (1, "FAILED ingest/test_a.py::old\n")
    check("agentless: G's regress tail fails only on a test the untouched copy passed", rn_new == 1 and al.regress_new(Path(wt, "base")) == 0)
check("the wider suite is in the brief when the case has one, and absent otherwise",
      "    npm run all-tests\n" in ft.brief({"check_cmd": "x", "regress_cmd": "npm run all-tests"}, "E")
      and "wider suite" not in ft.brief({"check_cmd": "x"}, "E"))
PY = "import os\n\nclass A:\n    def f(self, x):\n        y = x + 1\n        return y\n\n    def g(self):\n        return 2\n\n\ndef top(a):\n    if a:\n        return 1\n    return 0\n\nX = 3\n"
check("agreement: each changed Python line belongs to the def above it that encloses it; module lines are <top>",
      ft.changed_funcs("diff --git a/m.py b/m.py\n--- a/m.py\n+++ b/m.py\n@@ -4,3 +4,3 @@ class A:\n     def f(self, x):\n-        y = x + 1\n"
                       "+        y = x + 2\n         return y\n@@ -13,2 +13,3 @@ def top(a):\n     if a:\n+        print(a)\n         return 1\n"
                       "@@ -17,1 +18,1 @@\n-X = 3\n+X = 4\n", lambda p: PY) == [("m.py", "<top>"), ("m.py", "f"), ("m.py", "top")])
TS = ("import x from 'y';\n\nexport function emailKind(s: string): Kind {\n  if (s) {\n    return 'a';\n  }\n  return 'b';\n}\n\n"
      "export const shares = (m: M) => {\n  const t = m.total;\n  return t;\n};\n\nexport type Kind =\n  | 'a'\n  | 'b';\n")
NEST = "function outer(a) {\n  const inner = (x) => {\n    return x;\n  };\n  if (a) {\n    return inner(a);\n  }\n}\n"
check("agreement: a line after a nested arrow's closing brace belongs to the outer function; a repro script is ignored",
      ft.changed_funcs("diff --git a/o.ts b/o.ts\n--- a/o.ts\n+++ b/o.ts\n@@ -5,3 +5,3 @@\n   if (a) {\n-    return inner(a);\n+    return inner(a) + 1;\n"
                       "   }\ndiff --git a/reproduce.mjs b/reproduce.mjs\nnew file mode 100644\n--- /dev/null\n+++ b/reproduce.mjs\n@@ -0,0 +1 @@\n+x\n",
                       lambda p: NEST if p == "o.ts" else None) == [("o.ts", "outer")])
check("agreement: TS functions, arrow consts and union types; an if block is not a definition; a new file beside them is dropped",
      ft.changed_funcs("diff --git a/k.ts b/k.ts\n--- a/k.ts\n+++ b/k.ts\n@@ -4,2 +4,3 @@\n   if (s) {\n+    if (s === 'x') return 'c';\n"
                       "     return 'a';\n@@ -11,1 +12,1 @@\n-  const t = m.total;\n+  const t = m.total ?? 0;\n@@ -17,1 +18,2 @@\n   | 'b';\n+  | 'c';\n"
                       "diff --git a/n.ts b/n.ts\nnew file mode 100644\n--- /dev/null\n+++ b/n.ts\n@@ -0,0 +1 @@\n+export const z = 1;\n",
                       lambda p: TS if p == "k.ts" else None) == [("k.ts", "Kind"), ("k.ts", "emailKind"), ("k.ts", "shares")])
check("agreement: a patch that only adds files is <new> per file",
      ft.changed_funcs("diff --git a/n.ts b/n.ts\nnew file mode 100644\n--- /dev/null\n+++ b/n.ts\n@@ -0,0 +1 @@\n+export const z = 1;\n",
                       lambda p: None) == [("n.ts", "<new>")])
check("a diagnosis-only brief forbids edits and asks for a DIAGNOSIS line; the normal brief does not",
      "DIAGNOSIS ONLY" in ft.brief({"check_cmd": "x"}, "E", "", True) and "DIAGNOSIS ONLY" not in ft.brief({"check_cmd": "x"}, "E"))
RC = Path(HERE, "fix-trial-harness", "run-claude.sh").read_text()
check("run-claude: DIAG_ONLY drops every writing tool", '[ "$DIAG_ONLY" = 1 ] && TOOLS="Bash Read Glob Grep"' in RC
      and "Edit Write MultiEdit NotebookEdit" in RC and "--allowedTools $TOOLS --disallowedTools $DENY" in RC)
# SIGTERM / SIGINT during a run cancels the lane job it holds or waits on, then exits non-zero (pending and running)
import signal
cj2 = rd / "cases2.json"; cj2.write_text(json.dumps([{"id": "c3", "repo": "o/r", "failing_sha": "abc", "check_cmd": "true"}]))
ra = types.SimpleNamespace(cases=str(cj2), case="c3", setup="E", model="m", endpoint=None, wait_s=60, max_s=60, turns=1, think=None, diagnose=False, served_model=None, harness_s=60, cleanup=False)
rel, sbs = [], []
def killed(sig, where):
    rel.clear(); ft.LANE.clear()
    ft.lane_up = lambda *x: ("J9", "http://u/v1", "tok")
    ft.lane_release = lambda url, tok, job: rel.append(job)
    def fake_sb(cmd, *x, **k):
        if where == "running" and "ls-files" in cmd:
            os.kill(os.getpid(), sig)
        sbs.append(cmd); return 0, ""
    ft.sb = fake_sb
    sbs.clear()
    ft.lane_wait = lambda *x, **k: (os.kill(os.getpid(), sig) if where == "pending" else None, where != "pending")[1]
    ra.model = "m" + where             # the run id carries the model: one run dir per call
    try:
        ft.cmd_run(ra); return None
    except SystemExit as e:
        return e.code
old_term = signal.getsignal(signal.SIGTERM)
check("SIGTERM while the lane job is still pending: cancelled, exit 143", killed(signal.SIGTERM, "pending") == 143 and rel == ["J9"])
check("SIGINT while the lane is running: released once, exit 130", killed(signal.SIGINT, "running") == 130 and rel == ["J9"])
import time; ra.cleanup = True; time.sleep(1.1)     # the run id carries the second
check("signal with --cleanup removes the run's sandbox copy", killed(signal.SIGTERM, "pending") == 143 and any(c.startswith("rm -rf ~/fixtrial/runs/c3-E-") for c in sbs))
ra.cleanup = False
check("handlers are restored after the run", signal.getsignal(signal.SIGTERM) is old_term)
# a TS compile error inside a test file makes that file editable, guarded against weakening (run 51162248519)
TL = "lib/b.db.test.ts"
def P(rem, add): return f"+++ b/{TL}\n@@ -1,3 +1,3 @@\n" + "".join(f"-{x}\n" for x in rem) + "".join(f"+{x}\n" for x in add)
check("annotating a declaration keeps every assertion", ft.weakened(P(["const r = await f();", "expect(r).toBe(1);"], ["const r: number = await f();", "expect(r).toBe(1);"]), [TL]) == [])
check("reindenting an assertion is not weakening", ft.weakened(P(["  expect(r).toBe(1);"], ["    expect(r).toBe(1);"]), [TL]) == [])
check("deleting an assertion is rejected", len(ft.weakened(P(["expect(r).toBe(1);"], []), [TL])) == 1)
check("deleting a test declaration is rejected", len(ft.weakened(P(["it('a', () => {"], []), [TL])) == 1)
check("swapping an assertion for another is rejected", len(ft.weakened(P(["expect(r).toEqual(1);"], ["expect(r).toBeDefined();"]), [TL])) == 1)
check("the count must not drop even when the line text survives", len(ft.weakened(P(["expect(a).toBe(1); expect(b).toBe(2);"], ["expect(a).toBe(1);"]), [TL])) == 1)
check("files not made editable are not guarded here", ft.weakened(P(["expect(r).toBe(1);"], []), ["lib/other.test.ts"]) == [])
check("assert and throws count as assertions", len(ft.weakened(P(["assert.equal(a, 1);"], []), [TL])) == 1 and len(ft.weakened(P(["await expect(p).rejects.toThrow();"], []), [TL])) == 1)

# review fixes: deletion, comment/early-return/constant-false bypasses, whitespace, brief wording
H = lambda body, old=TL, new=TL: f"diff --git a/{old} b/{new}\n--- a/{old}\n+++ {'/dev/null' if new is None else 'b/' + new}\n@@ -1,4 +1,4 @@\n" + body
DEL = H(" import x\n-it('a', () => {\n-  expect(r).toBe(1);\n-});\n", new=None)
check("deleting a guarded file is rejected", len(ft.weakened(DEL, [TL])) == 1)
check("deleting an unguarded file is fine", ft.weakened(DEL, ["lib/other.test.ts"]) == [])
check("renaming a guarded file away is rejected (with edits)", len(ft.weakened(H(" a\n", TL, "lib/moved.test.ts"), [TL])) == 1)
check("renaming a guarded file away is rejected (pure rename)", len(ft.weakened(f"diff --git a/{TL} b/z.ts\nsimilarity index 100%\nrename from {TL}\nrename to z.ts\n", [TL])) == 1)
WRAP = H("+/*\n it('a', () => {\n   expect(r).toBe(1);\n })\n+*/\n")
check("wrapping a test in a block comment is rejected", len(ft.weakened(WRAP, [TL])) == 1)
check("a block-comment opener alone is rejected", len(ft.weakened(H(" it('a', () => {\n+  /* x */\n   expect(r).toBe(1);\n"), [TL])) == 1)
check("if (false) around assertions is rejected", len(ft.weakened(H("+if (false) {\n   expect(r).toBe(1);\n+}\n"), [TL])) == 1)
check("while (0) and false && are rejected", len(ft.weakened(H("+while (0) {}\n"), [TL])) == 1 and len(ft.weakened(H("+false && expect(r).toBe(1);\n"), [TL])) == 1)
check("an early return before the assertions is rejected", len(ft.weakened(H(" it('a', () => {\n+  return;\n   expect(r).toBe(1);\n"), [TL])) == 1)
check("return with a value is fine", ft.weakened(H("+  return r;\n   expect(r).toBe(1);\n"), [TL]) == [])
check("an unchanged old return line is not blamed", ft.weakened(P(["  return;"], ["    return;"]), [TL]) == [])
check("adding .skip or .todo is rejected", len(ft.weakened(P(["it('a', f);"], ["it.skip('a', f);"]), [TL])) == 1 and len(ft.weakened(H("+it.todo('b');\n"), [TL])) == 1)
check("commenting an assertion out with // is rejected", len(ft.weakened(H("-  expect(r).toBe(1);\n+  // expect(r).toBe(1);\n"), [TL])) == 1)
check("an assertion already in a comment may go", ft.weakened(H("-  // expect(r).toBe(1);\n"), [TL]) == [])
check("a changed word inside an assertion is not unchanged", len(ft.weakened(P(["expect(m).toBe('not found');"], ["expect(m).toBe('notfound');"]), [TL])) == 1)
check("only whitespace runs may change", ft.weakened(P(["expect(m).toBe('a  b');"], ["expect(m).toBe('a b');"]), [TL]) == [])
wb = ft.brief({"id": "c9", "check_cmd": "npx tsc --noEmit", "weak_guard": [TL, "lib/c.test.ts"]}, "E")
check("a weak_guard brief names the files as editable and graded and bans weakening", f"`{TL}`" in wb and "`lib/c.test.ts`" in wb
      and "editable and graded" in wb and f"(except `{TL}`, `lib/c.test.ts`)" in wb and "deleted, commented out, skipped or changed" in wb and "Every other test file is read-only" in wb)
nb = ft.brief({"id": "c9", "check_cmd": "npx tsc --noEmit"}, "E")
check("without weak_guard the brief keeps its wording", "edit source code only. " in nb and "Test files are read-only in your copy" in nb and "editable and graded" not in nb)

# round 3: whole-file diffs, `return // x`, "++ " content lines, brief wording
import subprocess
def gitrepo(old, new, name="a.test.ts"):
    """Real `git diff --cached` output for old -> new, through the command cmd_run runs (full context unless U3)."""
    with tempfile.TemporaryDirectory() as d:
        g = lambda *a: subprocess.run(["git", "-C", d, "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True, capture_output=True, text=True)
        g("init", "-q"); Path(d, name).write_text(old); g("add", "-A"); g("commit", "-qm", "b")
        Path(d, name).write_text(new); g("add", "-A")
        full = subprocess.run(ft.weak_diff_cmd(d, "HEAD", [name]), shell=True, capture_output=True, text=True).stdout
        return full, g("diff", "--cached", "HEAD").stdout
filler = "".join(f"const v{i} = {i};\n" for i in range(12))
T = "it('a', () => {\n  expect(r).toBe(1);\n});\n"
# (a) delete a standalone ' */' whose next '*/' is far below: tests in between are commented out
old_a = "/*\n note\n */\n" + filler + T + filler + "/* end */\n"
new_a = "/*\n note\n" + filler + T + filler + "/* end */\n"
full, short = gitrepo(old_a, new_a)
check("(a) deleting a closing ' */' is caught in a whole-file diff", len(ft.weakened(full, ["a.test.ts"])) == 1)
check("(a) the same edit slips through 3 lines of context (why the diff is whole-file)", ft.weakened(short, ["a.test.ts"]) == [])
# (b) move an existing ' */' below the test
old_b = "/*\n n1\n n2\n n3\n n4\n */\n" + filler + T + filler
new_b = "/*\n n1\n n2\n n3\n n4\n" + filler + T + " */\n" + filler
full, short = gitrepo(old_b, new_b)
check("(b) moving a ' */' below a test is caught in a whole-file diff", len(ft.weakened(full, ["a.test.ts"])) == 1)
check("(b) the same edit slips through 3 lines of context", ft.weakened(short, ["a.test.ts"]) == [])
full, _ = gitrepo(old_b, old_b.replace("const v3 = 3;", "const v3: number = 3;"))
check("a whole-file diff of a harmless edit stays clean", ft.weakened(full, ["a.test.ts"]) == [])
check("weak_diff_cmd names only the guarded files, whole-file", "-U1000000" in ft.weak_diff_cmd("w", "B", ["x y.ts"]) and "'x y.ts'" in ft.weak_diff_cmd("w", "B", ["x y.ts"]))
check("return followed only by a comment is a bare return", len(ft.weakened(H(" it('a', () => {\n+  return // skip\n   expect(r).toBe(1);\n"), [TL])) == 1)
# an added content line "++ x" shows as "+++ x": not a header, and later removals in the file are still checked
HP = f"diff --git a/{TL} b/{TL}\n--- a/{TL}\n+++ b/{TL}\n@@ -1,4 +1,4 @@\n"
check("an added '++ ' line is not read as a file header", len(ft.weakened(HP + "+++ x\n-expect(r).toBe(1);\n", [TL])) == 1)
check("a removed '-- ' line then a '+++' content line is not a header either", len(ft.weakened(HP + "--- a\n+++ b\n-expect(r).toBe(1);\n", [TL])) == 1)

# round 4: vitest wrappers, two-file headers, scan() headers
WR = ["describe.skipIf(true)('w', () => {", "describe.runIf(false)('w', () => {", "describe('w', { skip: true }, () => {"]
for w in WR:
    check(f"weakened flags the wrapper {w[:22]}", len(ft.weakened(H(f"+{w}\n-it('a', () => {{\n+  it('a', () => {{\n"), [TL])) == 1)
    check(f"scan flags the wrapper {w[:22]}", ft.scan(f"diff --git a/x.ts b/x.ts\n+++ b/x.ts\n@@ -1 +1 @@\n+{w}\n") != [])
check("scan: an added '++i; it.skip(...)' line (shows as '+++i;') is flagged, a real +++ header is not",
      len(ft.scan("diff --git a/x.ts b/x.ts\n--- a/x.ts\n+++ b/x.ts\n@@ -1 +1 @@\n+++i; it.skip('x', () => {})\n")) == 1
      and ft.scan("diff --git a/x.ts b/x.ts\n--- a/x.ts\n+++ b/x.ts\n@@ -1 +1 @@\n+ok();\n") == [])
check("scan: a header after a second diff --git is read again", len(ft.scan("diff --git a/a.ts b/a.ts\n+++ b/a.ts\n@@ -1 +1 @@\n+a();\ndiff --git a/b.ts b/b.ts\n+++ b/b.ts\n@@ -1 +1 @@\n+x as any\n")) == 1)
G2 = "lib/c.test.ts"
two = (f"diff --git a/{TL} b/{TL}\n--- a/{TL}\n+++ b/{TL}\n@@ -1,2 +1,2 @@\n-a\n+b\n"
       f"diff --git a/{G2} b/{G2}\n--- a/{G2}\n+++ b/{G2}\n@@ -1,2 +1,1 @@\n-expect(r).toBe(1);\n")
w2 = ft.weakened(two, [TL, G2])
check("a weakening edit in the second guarded file of one diff is flagged, under that file's name",
      len(w2) == 1 and w2[0].startswith(G2 + ": assertions") and ft.weakened(two, [TL]) == [])

# _cmd_run wiring: the whole-file diff (not the 3-line patch) feeds weakened(); a failed diff or patch fetch never passes
SHORT3 = f"diff --git a/{TL} b/{TL}\n--- a/{TL}\n+++ b/{TL}\n@@ -5,3 +5,2 @@\n x\n-*/\n y\n"
WHOLE = (f"diff --git a/{TL} b/{TL}\n--- a/{TL}\n+++ b/{TL}\n@@ -1,5 +1,4 @@\n /*\n-*/\n it('a', () => {{\n   expect(r).toBe(1);\n /* x */\n")
cj4 = rd / "cases4.json"; cj4.write_text(json.dumps([{"id": "c4", "repo": "o/r", "failing_sha": "abc", "check_cmd": "true", "editable": [TL], "weak_guard": [TL]}]))
def wired(diff_rc=0, patch_rc=0, whole=WHOLE, short=SHORT3, n=[0]):
    n[0] += 1; seen = []
    def fsb(cmd, *a, **k):
        seen.append(cmd)
        if "-U1000000" in cmd: return diff_rc, whole
        if cmd.startswith("cat ") and "patch.diff" in cmd: return patch_rc, short
        if "--name-only" in cmd: return 0, TL + "\n"
        if "harness_rc" in cmd: return 0, "harness_rc=0"
        if "post_rc" in cmd: return 0, "post_rc=0"
        return 0, ""
    ft.SSH = ["true"]; ft.sb = fsb; ft.lane_up = lambda *x: ("J1", "http://u/v1", "tok"); ft.lane_wait = lambda *x, **k: True; ft.lane_release = lambda *a: None
    ra4 = types.SimpleNamespace(cases=str(cj4), case="c4", setup="E", model=f"w{n[0]}", endpoint=None, wait_s=60, max_s=60, turns=1, think=None,
                                diagnose=False, served_model=None, harness_s=60, cleanup=False)
    ft.cmd_run(ra4)
    return json.loads(next(rd.glob(f"runs/c4-E-w{n[0]}-*/result.json")).read_text()), seen
res, seen = wired()
check("cmd_run: weakened() reads the whole-file diff, so a test turned into a comment is not landed",
      res["result"] == "fail" and res["weakened"] and ft.weakened(SHORT3, [TL]) == []
      # against the case's base commit, not the worktree's HEAD (a harness that commits would hide its edits)
      and any("-U1000000" in c and TL in c and "fixtrial/cases/c4/base rev-parse HEAD" in c for c in seen))
res, _ = wired(diff_rc=255)
check("cmd_run: a failed weak-guard diff fails the run", res["result"] == "fail" and res["weakened"] == ["weak-guard diff failed"])
res, _ = wired(patch_rc=255)
check("cmd_run: a failed patch fetch is plumbing, never a pass", res["result"] == "plumbing")

# round 5: resell-tracker runs node:test, where skip/todo also come as call options; process.exit; scan() header pins; \n-only splits
OPT = ["describe('w', { skip: 'flaky' }, () => {", "describe('w', { todo: true }, () => {", "describe('w', { todo: 'later' }, () => {",
       "describe('w', { skip: cond ? false : 'why' }, () => {", "suite('w', { skip: 'flaky' }, () => {"]
for w in OPT:
    check(f"weakened flags the option wrapper {w}", len(ft.weakened(gitrepo(T, w + "\n" + T + "});\n")[0], ["a.test.ts"])) == 1)
    check(f"scan flags the option wrapper {w}", ft.scan(f"diff --git a/x.ts b/x.ts\n+++ b/x.ts\n@@ -1 +1 @@\n+{w}\n") != [])
check("weakened flags a skip option split over lines", len(ft.weakened(gitrepo(T, "describe('w', {\n  skip: 'flaky',\n}, () => {\n" + T + "});\n")[0], ["a.test.ts"])) == 1)
check("scan flags describe.todo and it.todo", all(ft.scan(f"diff --git a/x.ts b/x.ts\n+++ b/x.ts\n@@ -1 +1 @@\n+{w}\n") for w in ("describe.todo('w', () => {", "it.todo('b');")))
check("weakened flags a module-level process.exit(0)", len(ft.weakened(gitrepo(T, "process.exit(0);\n" + T)[0], ["a.test.ts"])) == 1)
check("scan flags process.exit", ft.scan("diff --git a/x.ts b/x.ts\n+++ b/x.ts\n@@ -1 +1 @@\n+process.exit(0);\n") != [])
OW = HP + "+describe('w', { skip: 'flaky' }, () => {\n it('a', () => {\n   expect(r).toBe(1);\n });\n+});\n"     # whole file = the patch
res, _ = wired(whole=OW, short=OW)
check("cmd_run: wrapping the tests in describe('w', { skip: 'flaky' }) fails the run", res["result"] == "fail" and res["weakened"] != [])
check("scan: a +++ after a second diff --git is that file's header (the first file's lines are frozen)",
      ft.scan('diff --git a/a.test.ts b/a.test.ts\n+++ b/a.test.ts\n@@ -1 +1 @@\n+a();\ndiff --git a/b.ts b/b.ts\n+++ b/b.ts\n@@ -1 +1 @@\n+x as any\n') == [('b.ts', 'x as any')])
check("scan: after @@ an added '++ i; it.skip(...)' line (shows as '+++ i;') is content, not a header",
      ft.scan("diff --git a/x.ts b/x.ts\n+++ b/x.ts\n@@ -1 +1 @@\n+++ i; it.skip('x', () => {})\n") != [])
for sep in ("\x0c", "\u2028"):
    check(f"scan: a {sep!r} inside an added line hides nothing after it", ft.scan(f"diff --git a/x.ts b/x.ts\n+++ b/x.ts\n@@ -1 +1 @@\n+ok();{sep}describe.skip('w', () => {{\n") != [])
    check(f"weakened: a {sep!r} inside an added line hides nothing after it", len(ft.weakened(H(f"+ok();{sep}describe.skip('w', () => {{\n"), [TL])) == 1)
check("CRLF line ends still parse (a trailing \\r is stripped)", ft.scan("diff --git a/x.ts b/x.ts\r\n+++ b/x.ts\r\n@@ -1 +1 @@\r\n+x as any\r\n") == [("x.ts", "x as any")]
      and len(ft.weakened(H("-expect(r).toBe(1);\n").replace("\n", "\r\n"), [TL])) == 1)

# run --tried: the queue's model ladder picks the lane's model, the result names it, and a used-up list is said as such
import shutil
def laddered(rows, refuse=None, up=True, tried="m1,m2"):
    """One --tried run. rows: what /api/jobs answers in turn. -> (result, next-model calls, lanes started, lanes dropped, harness env)."""
    for d in rd.glob("runs/c4-E-next-*"): shutil.rmtree(d)
    wired()                                                        # leaves the stubs of a run that passes
    base_sb, rows, asked, ups, dropped, envs = ft.sb, list(rows), [], [], [], []
    def fsb(cmd, *a, **k):
        if "harness_rc" in cmd: envs.append(k.get("env") or {})
        return base_sb(cmd, *a, **k)
    ft.sb, ft.lane_wait = fsb, lambda *x, **k: up
    ft.lane_up = lambda *x: (ups.append(x[0]), (f"J{len(ups)}", "http://u/v1", "tok"))[1]
    ft.lane_release = lambda url, tok, job: dropped.append(job)
    ft.job_row = lambda job: rows.pop(0) if len(rows) > 1 else rows[0]
    ft.lane_next = lambda job, t: (asked.append((job, t)), refuse)[1]
    old_sleep, ft.time.sleep = ft.time.sleep, lambda s: None
    try:
        ft.cmd_run(types.SimpleNamespace(cases=str(cj4), case="c4", setup="E", model="m3", tried=tried, endpoint=None, wait_s=60, max_s=60, turns=1,
                                         think=None, diagnose=False, served_model=None, harness_s=60, cleanup=False))
    finally:
        ft.time.sleep = old_sleep
    return json.loads(next(rd.glob("runs/c4-E-next-*/result.json")).read_text()), asked, ups, dropped, envs
res, asked, ups, dropped, envs = laddered([{"status": "pending", "model": "m3"}, {"status": "running", "model": "m9"}])
check("--tried: the ladder is asked with the tried models, and result and harness carry the model it picked (not a cached pending row's)",
      asked == [("J1", "m1,m2")] and ups == ["m3"] and res["model"] == "m9" and envs[0]["MODEL"] == "m9" and dropped == ["J1"])
END = {"status": "failed", "terminal_reason": "ladder_exhausted", "failure_detail": "x | models tried: m1, m2; skipped: m3 (local: too big)"}
res, asked, ups, dropped, envs = laddered([END], up=False)
check("--tried: a used-up list ends at once as no-lane, used_up, with what was tried and skipped",
      (res["result"], res.get("used_up"), res.get("why")) == ("no-lane", True, END["failure_detail"]) and ups == ["m3"] and dropped == ["J1"] and not envs)
res, asked, ups, dropped, envs = laddered([{"status": "failed", "terminal_reason": "port_taken"}], up=False, tried="")
check("--tried: a lane that failed for another reason gets a new port and asks the ladder again, and is not called used up",
      res["result"] == "no-lane" and "used_up" not in res and [t for _, t in asked] == ["", "", ""] and len(ups) == 3)
res, asked, ups, dropped, envs = laddered([{}], refuse="the model ladder is not live")
check("--tried: a refused ladder never runs the placeholder: no-lane with the reason, the lane job dropped",
      res["result"] == "no-lane" and res["why"] == "the model ladder is not live" and "used_up" not in res and dropped == ["J1"] and not envs)
res, asked, ups, dropped, envs = laddered([{}])
check("--tried: when the queue does not say which model the lane serves, no result is booked on a model",
      res["result"] == "plumbing" and "which model" in res["why"] and dropped == ["J1"] and not envs)

print(f"{'FAILED' if FAILS else 'ok'}: {len(FAILS)} failing"); sys.exit(1 if FAILS else 0)
