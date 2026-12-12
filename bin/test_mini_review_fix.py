#!/usr/bin/env python3
"""Tests of the lane's review-fix mode: the narrowed guard (AUTO_FORBID_REVIEW), auto mode's unchanged refusals, the refusals of a
malformed review-fix job, mini-submit's door check, mini-auto's spec and mini-lane's report flags. Fakes only: no model, no queue,
no network.   python3 test_mini_review_fix.py"""
import argparse
import importlib.machinery
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load(fname, modname):
    ld = importlib.machinery.SourceFileLoader(modname, str(HERE / fname))
    m = importlib.util.module_from_spec(importlib.util.spec_from_loader(modname, ld))
    sys.modules.setdefault(modname, m)
    ld.exec_module(m)
    return m


R = load("mini-swe-runner.py", "rf_runner")
L = load("mini-lane", "rf_lane")
S = load("mini-submit", "rf_submit")

SPEC = {"review_fix": {"test": "tests/test_x.py", "ids": ["test_a"]}}


def names(*pairs):
    return [("file hint", p) for p in pairs]


def git_repo(files):
    d = tempfile.mkdtemp()
    for rel, txt in files.items():
        p = Path(d, rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(txt)
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    for c in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "init", "--no-verify"]):
        subprocess.run(["git", "-C", d, *c], check=True, capture_output=True, env=env)
    return d


TEST_SRC = "import pytest\n\n@pytest.mark.xfail(strict=True)\ndef test_a():\n    assert 1 == 2\n\ndef test_b():\n    assert True\n"


class Guard(unittest.TestCase):
    def test_review_lets_money_and_queue_through(self):
        for n in ("billing.py", "app/refund.py", "resell_tracker/pricing.py", "bfmr/sync.py", "ollama-queue.py", "queue_events.py",
                  "computeTax", "payments/charge.py", "invoice_total", "accounting/ledger.py", "payout"):
            self.assertEqual(R.auto_forbidden(names(n), "", review=True), [], n)
        self.assertEqual(R.auto_forbidden([("repo", "resell-tracker")], "fix the refund and invoice totals, tax and payments", review=True), [])

    def test_review_still_refuses_secrets_auth_migrations_lane(self):
        for n in ("secrets.py", "keychain_util.py", "password_store.py", "app/auth.py", "oauth_flow.py", "jwt_helper.py", "login.py",
                  "migrations/0001.py", "crypto/encrypt.py", "api_key.py", "private_key.py", "mini-lane", "mini_spec.py", "scorecard.py",
                  "canary.py", "diag_check.py", "diag-check", "intake.py", "gates.py", "lane/gate", "judge.py", "bloomgauge",
                  "access_token.py", "credentials.json"):
            self.assertTrue(R.auto_forbidden(names(n), "", review=True), n)

    def test_review_camelcase(self):
        for n in ("checkAuth", "refreshToken", "loadSecrets", "runMigrations", "encryptBlob", "loginUser", "updateCanary"):
            self.assertTrue(R.auto_forbidden([("function hint", n)], "", review=True), n)
        for n in ("computeTax", "applyRefund", "sendInvoice", "queueJobs", "authorName", "tokenize"):
            self.assertEqual(R.auto_forbidden([("function hint", n)], "", review=True), [], n)

    def test_review_text(self):
        for t in ("rotate the API key", "the login page breaks", "add a migration", "the oauth callback", "decrypt the blob",
                  "change the offload gate", "the lane judge", "scorecard totals", "mini-submit refuses it", "store the password"):
            self.assertTrue(R.auto_forbidden([], t, review=True), t)
        for t in ("fix the refund total", "queue retries too often", "tax rounding", "billing run skips invoices", "resell price"):
            self.assertEqual(R.auto_forbidden([], t, review=True), [], t)

    def test_auto_mode_unchanged(self):
        for n in ("app/books/page.tsx", "bfmr_sync.py", "billing.py", "refund.py", "ollama-queue.py", "queue_events.py", "sale_price",
                  "computeTax", "payments/charge.py", "invoice_total", "secrets.py", "checkAuth", "migrations/1.py", "mini-lane",
                  "gates.py", "bloomgauge", "canary.py", "intake.py", "throttle.py", "pnl.py", "scorecard.py"):
            self.assertTrue(R.auto_forbidden(names(n), ""), n)
        for t in ("fix the refund total", "tax rounding", "billing run", "pay the invoice", "sale price", "p&l", "api key"):
            self.assertTrue(R.auto_forbidden([], t), t)
        self.assertEqual(R.auto_forbidden(names("utils.py"), "rename a variable"), [])
        self.assertEqual([h[0] for h in R.auto_forbidden([("repo", "billing")], "")], ["repo"])

    def test_bloomgauge_refused_in_both(self):
        self.assertTrue(R.auto_forbidden([("repo", "bloomgauge")], "", review=True))
        self.assertTrue(R.auto_forbidden([("repo", "bloomgauge")], ""))

    def test_guard_hits_picks_pair_by_frozen_test(self):
        nm = [("repo", "resell-tracker"), ("file hint", "billing.py")]
        hits, rc = R.guard_hits(SPEC, nm, "refund bug")
        self.assertEqual(hits, [])
        self.assertTrue(rc and rc[0][2])
        for spec in ({}, {"review_fix": None}, {"review_fix": {}}, {"review_fix": {"test": "t.py", "ids": []}},
                     {"review_fix": {"test": " ", "ids": ["a"]}}, {"review_fix": {"test": "t.py"}}, {"review_fix": "t.py"}):
            hits, rc = R.guard_hits(spec, nm, "refund bug")
            self.assertTrue(hits, spec)
            self.assertEqual(rc, [], spec)
        hits, rc = R.guard_hits(SPEC, [("file hint", "secrets.py")], "")
        self.assertTrue(hits)
        self.assertEqual(rc, [])

    def test_no_recheck_when_old_guard_is_clean(self):
        self.assertEqual(R.guard_hits(SPEC, names("utils.py"), "rename x"), ([], []))

    def test_review_tail(self):
        self.assertEqual(R.review_tail({}, []), "")
        self.assertEqual(R.review_tail({}, [("repo", "x", "billing")]), "")
        self.assertEqual(R.review_tail(SPEC, []), " review_fix=true")
        t = R.review_tail(SPEC, [("repo", "billing.py", "billing")])
        self.assertIn("review_fix=true", t)
        self.assertIn("opus_recheck_required=true", t)
        self.assertIn("recheck_hit=billing", t)


class Static(unittest.TestCase):
    FILES = ["tests/test_x.py", "app/mod.py"]

    def p(self, spec, edit=()):
        return R.review_fix_problems(spec, self.FILES, lambda t: TEST_SRC if t == "tests/test_x.py" else None, edit)

    def test_ok(self):
        self.assertEqual(self.p(SPEC, ["app/mod.py"]), [])
        self.assertEqual(self.p({"review_fix": {"test": "tests/test_x.py", "ids": ["tests/test_x.py::test_a", "test_b"]}}), [])
        self.assertEqual(self.p({"review_fix": {"test": "tests/test_x.py", "ids": ["test_a[param-1]"]}}), [])

    def test_test_file_not_in_repo(self):
        bad = self.p({"review_fix": {"test": "tests/test_nope.py", "ids": ["test_a"]}})
        self.assertTrue(bad and "not a tracked file" in bad[0])

    def test_id_not_found(self):
        self.assertTrue(self.p({"review_fix": {"test": "tests/test_x.py", "ids": ["test_a", "test_missing"]}}))
        self.assertTrue(self.p({"review_fix": {"test": "tests/test_x.py", "ids": ["tests/test_other.py::test_a"]}}))

    def test_test_file_in_edit_set(self):
        bad = self.p(SPEC, ["tests/test_x.py"])
        self.assertTrue(bad and "edit set" in bad[0])

    def test_missing_fields(self):
        self.assertTrue(self.p({"review_fix": {"test": "", "ids": ["a"]}}))
        self.assertTrue(self.p({"review_fix": {"test": "tests/test_x.py", "ids": []}}))

    def test_baseline_pass_refusal_text(self):
        self.assertIn("pass at baseline", R.review_test_refusal(["test passes at baseline (no evidence of the bug)"], True))
        self.assertIn("missing", R.review_test_refusal(["not written yet"], False))
        self.assertIn("failed its gate", R.review_test_refusal(["only 1 test(s) ran"], True))

    def test_cmd(self):
        c = R.review_fix_cmd("/py", "tests/test_x.py", ["test_a", "tests/test_x.py::test_b"], TEST_SRC)
        self.assertIn("--runxfail", c)
        self.assertIn("tests/test_x.py::test_a", c)
        self.assertIn("tests/test_x.py::test_b", c)
        self.assertNotIn("--runxfail", R.review_fix_cmd("/py", "t.py", ["a"], "def a(): pass"))
        self.assertEqual(c.count("tests/test_x.py::test_b"), 1)


class Door(unittest.TestCase):
    def ctx(self, spec, files, desc="refund bug"):
        d = git_repo(files)
        tp = Path(d, "TASK.md")
        tp.write_text(desc)
        spec = {"baseline_from": d, "task": str(tp), "mode": "auto", **spec}
        return types.SimpleNamespace(spec=spec, R=R, spec_path=Path(d, "spec.json"), spec_dir=Path(d))

    def test_c3_review_passes_money_with_flag(self):
        c = self.ctx(SPEC, {"billing.py": "x = 1\n", "tests/test_x.py": TEST_SRC})
        msg = S.c3_auto(c)
        self.assertIn("review-fix", msg)

    def test_c3_review_money_flags_recheck(self):
        d = tempfile.mkdtemp()
        d = Path(d, "resell-tracker")
        d.mkdir()
        subprocess.run(["git", "init", "-q", str(d)], check=True)
        Path(d, "TASK.md").write_text("refund bug")
        c = types.SimpleNamespace(spec={"baseline_from": str(d), "task": str(d / "TASK.md"), "mode": "auto", **SPEC}, R=R,
                                  spec_path=d / "spec.json", spec_dir=d)
        self.assertIn("opus_recheck_required", S.c3_auto(c))

    def test_c3_auto_still_refuses_money(self):
        c = self.ctx({"files": ["billing.py"]}, {"billing.py": "x = 1\n"})
        with self.assertRaises(S.Fail):
            S.c3_auto(c)

    def test_c3_review_still_refuses_secrets(self):
        c = self.ctx({**SPEC, "files": ["secrets.py"]}, {"secrets.py": "x = 1\n", "tests/test_x.py": TEST_SRC})
        with self.assertRaises(S.Fail):
            S.c3_auto(c)

    def test_c3_malformed_review_keeps_old_guard(self):
        c = self.ctx({"review_fix": {"test": "t.py", "ids": []}, "files": ["billing.py"]}, {"billing.py": "x = 1\n"})
        with self.assertRaises(S.Fail):
            S.c3_auto(c)

    def test_c1_refusals(self):
        files = {"app/mod.py": "x = 1\n", "tests/test_x.py": TEST_SRC}
        S.c1_auto(self.ctx({**SPEC, "files": ["app/mod.py"]}, files))
        for spec in ({"review_fix": {"test": "tests/test_none.py", "ids": ["test_a"]}, "files": ["app/mod.py"]},
                     {"review_fix": {"test": "tests/test_x.py", "ids": ["test_zzz"]}, "files": ["app/mod.py"]},
                     {**SPEC, "files": ["tests/test_x.py"]}):
            with self.assertRaises(S.Fail, msg=str(spec)):
                S.c1_auto(self.ctx(spec, files))


class AutoNew(unittest.TestCase):
    def test_spec_carries_review_fix(self):
        d = git_repo({"app/mod.py": "x = 1\n", "tests/test_x.py": TEST_SRC})
        wd = tempfile.mkdtemp()
        env = {**os.environ, "MINI_RUNS": str(Path(wd, "runs")), "MINI_WT_ROOT": str(Path(wd, "wt"))}
        Path(wd, "wt").mkdir()
        p = subprocess.run([sys.executable, str(HERE / "mini-auto"), "new", "--repo", d, "--name", "rf-one", "--file", "app/mod.py",
                            "--review-test", "tests/test_x.py", "--review-ids", "test_a, test_b", "fix the bug"],
                           capture_output=True, text=True, env=env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        spec = json.loads(Path(wd, "runs", "rf-one", "spec.json").read_text())
        self.assertEqual(spec["review_fix"], {"test": "tests/test_x.py", "ids": ["test_a", "test_b"]})
        p = subprocess.run([sys.executable, str(HERE / "mini-auto"), "new", "--repo", d, "--name", "rf-two", "--review-test", "tests/test_x.py",
                            "fix the bug"], capture_output=True, text=True, env=env)
        self.assertEqual(p.returncode, 2)
        p = subprocess.run([sys.executable, str(HERE / "mini-auto"), "new", "--repo", d, "--name", "rf-three", "--file", "app/mod.py", "--remote",
                            "--review-test", "tests/test_x.py", "--review-ids", "test_a", "fix the bug"], capture_output=True, text=True, env=env)
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)  # review-fix is local only: the seal runs where the anchor was taken
        self.assertIn("Drop --remote", p.stderr)
        self.assertFalse(Path(wd, "runs", "rf-three", "spec.json").exists())


class Lane(unittest.TestCase):
    def setUp(self):
        self.subs = []
        self._sub, self._pp = L.submit_job, L.packet_path
        L.submit_job = lambda *x, **k: (self.subs.append((x, k)) or "job1", "ok")
        L.packet_path = lambda job: None

    def tearDown(self):
        L.submit_job, L.packet_path = self._sub, self._pp

    def args(self, repo, task, **kw):
        tf = Path(tempfile.mkdtemp(), "task.txt")
        tf.write_text(task)
        base = dict(repo=repo, task_file=str(tf), judge="x", bakeoff=None, out=tempfile.mkdtemp(), record=False, base="HEAD", name=None,
                    coding_model=None, remote=False, wait_s=5, poll_s=0, review_test=None, review_ids=None)
        base.update(kw)
        return argparse.Namespace(**base)

    def judge(self, desc_file="app/mod.py", send=True):
        ans = iter(['{"decision":"%s","reason":"r"}' % ("send" if send else "refuse"),
                    json.dumps({"name": "rf", "file": desc_file, "task_md": "Fix the refund total bug carefully. " * 4}),
                    '{"verdict":"ok","reason":"fine"}', '{"report":"Job job1 passed. Land it."}'])
        return L.ClaudeJudge("haiku", runner=lambda p: next(ans))

    FILES = {"app/mod.py": "x = 1\n", "tests/test_x.py": TEST_SRC}

    def run_it(self, repo, task, **kw):
        a = self.args(repo, task, **kw)
        return L.run_lane(a, self.judge(kw.pop("desc_file", "app/mod.py")), sleep=lambda s: None,
                          show=lambda job, env=None: (True, "PASS gate=ok sealed=ok review_fix=true opus_recheck_required=true recheck_hit=refund",
                                                      " 1 file changed, 3 insertions(+), 1 deletions(-)"))

    def test_money_job_flows_and_flags(self):
        repo = git_repo(self.FILES)
        R_, rc = self.run_it(repo, "the refund total is wrong in app/mod.py", review_test="tests/test_x.py", review_ids="test_a")
        self.assertEqual((R_["status"], rc), ("done", 0))
        self.assertTrue(R_["review_fix"])
        self.assertTrue(R_["opus_recheck_required"])
        self.assertEqual(R_["recheck_hit"], "refund")
        self.assertIn("re-check before landing", R_["report"])
        self.assertLessEqual(R_["words"], 121)
        self.assertEqual(self.subs[0][1]["review"], ("tests/test_x.py", "test_a"))

    def test_lane_computes_old_guard_hit_itself(self):
        repo = git_repo(self.FILES)
        a = self.args(repo, "the refund total is wrong", review_test="tests/test_x.py", review_ids="test_a")
        R_, _ = L.run_lane(a, self.judge(), sleep=lambda s: None,
                           show=lambda job, env=None: (True, "PASS gate=ok sealed=ok", " 1 file changed, 3 insertions(+), 1 deletions(-)"))
        self.assertTrue(R_["opus_recheck_required"])
        self.assertTrue(R_["recheck_hit"])

    def test_clean_task_has_no_recheck_flag(self):
        repo = git_repo(self.FILES)
        a = self.args(repo, "rename a helper in app/mod.py", review_test="tests/test_x.py", review_ids="test_a")
        R_, _ = L.run_lane(a, self.judge(), sleep=lambda s: None,
                           show=lambda job, env=None: (True, "PASS gate=ok sealed=ok", " 1 file changed, 3 insertions(+), 1 deletions(-)"))
        self.assertTrue(R_["review_fix"])
        self.assertFalse(R_.get("opus_recheck_required"))
        self.assertNotIn("re-check", R_["report"])

    def test_a_pass_line_without_sealed_ok_is_not_a_pass(self):
        repo = git_repo(self.FILES)
        a = self.args(repo, "rename a helper in app/mod.py", review_test="tests/test_x.py", review_ids="test_a")
        R_, _ = L.run_lane(a, self.judge(), sleep=lambda s: None,
                           show=lambda job, env=None: (True, "PASS gate=ok review_fix=true", " 1 file changed, 3 insertions(+), 1 deletions(-)"))
        ck = R_["steps"]["checks"]
        self.assertFalse(ck["ok"])
        self.assertTrue(any("sealed" in b for b in ck["bad"]), ck)

    def test_remote_review_fix_is_refused_before_anything_is_submitted(self):
        repo = git_repo(self.FILES)
        a = self.args(repo, "rename a helper in app/mod.py", review_test="tests/test_x.py", review_ids="test_a")
        a.remote = True
        R_, _ = L.run_lane(a, self.judge(), sleep=lambda s: None, show=lambda job, env=None: (True, "PASS sealed=ok", ""))
        self.assertEqual(R_["steps"]["review_fix"], {"refused": ["remote"]})
        self.assertIn("local only", R_["report"])
        self.assertEqual(self.subs, [])

    def test_auto_money_job_refused_as_before(self):
        repo = git_repo(self.FILES)
        a = self.args(repo, "the refund total is wrong in app/mod.py")
        R_, rc = L.run_lane(a, self.judge(), sleep=lambda s: None, show=lambda job, env=None: (True, "PASS", ""))
        self.assertEqual(R_["status"], "refused")
        self.assertFalse(R_.get("review_fix"))
        self.assertEqual(self.subs, [])

    def test_secret_job_refused_in_review_mode(self):
        repo = git_repo(self.FILES)
        R_, _ = self.run_it(repo, "the api key is logged in app/mod.py", review_test="tests/test_x.py", review_ids="test_a")
        self.assertEqual(R_["status"], "refused")
        self.assertEqual(self.subs, [])

    def test_refusals(self):
        repo = git_repo(self.FILES)
        for kw, desc in (({"review_test": "tests/nope.py", "review_ids": "test_a"}, "app/mod.py"),
                         ({"review_test": "tests/test_x.py", "review_ids": "test_missing"}, "app/mod.py"),
                         ({"review_test": "tests/test_x.py", "review_ids": "test_a"}, "tests/test_x.py")):
            self.subs.clear()
            a = self.args(repo, "rename a helper", **kw)
            R_, rc = L.run_lane(a, self.judge(desc), sleep=lambda s: None, show=lambda job, env=None: (True, "PASS", ""))
            self.assertEqual((R_["status"], rc), ("refused", 0), kw)
            if kw["review_test"] == "tests/nope.py":
                self.assertIn("not in the repo", R_["report"])
            self.assertEqual(self.subs, [], kw)

    def test_baseline_pass_refusal_reaches_the_report(self):
        repo = git_repo(self.FILES)
        a = self.args(repo, "rename a helper in app/mod.py", review_test="tests/test_x.py", review_ids="test_a")
        line = "FAIL mode=auto phase=review-test review-fix refused: the reviewer's ids pass at baseline class=TEST review_fix=true"
        R_, _ = L.run_lane(a, self.judge(), sleep=lambda s: None, show=lambda job, env=None: (True, line, ""))
        self.assertEqual(R_["status"], "job_failed")
        self.assertTrue(R_["review_fix"])

    def test_submit_job_passes_review_args(self):
        L.submit_job, L.packet_path = self._sub, self._pp
        seen = []
        orig = L.sh
        L.sh = lambda cmd, **k: (seen.append(cmd) or (0, "job_id: j9\n", ""))
        try:
            L.submit_job("/r", "HEAD", "n", "task", "", "", None, False, {}, review=("tests/test_x.py", "test_a"))
            L.submit_job("/r", "HEAD", "n2", "task", "", "", None, False, {})
        finally:
            L.sh = orig
        c = seen[0]
        self.assertEqual(c[c.index("--review-test") + 1], "tests/test_x.py")
        self.assertEqual(c[c.index("--review-ids") + 1], "test_a")
        self.assertNotIn("--review-test", seen[1])

    def test_cli_pair_required(self):
        d = git_repo(self.FILES)
        tf = Path(tempfile.mkdtemp(), "t.txt")
        tf.write_text("x")
        self.assertEqual(L.main(["run", "--repo", d, "--task-file", str(tf), "--judge", "claude:haiku", "--review-test", "tests/test_x.py"]), 2)

    def test_triage_prompt_by_mode(self):
        seen = []

        class J(L.Judge):
            def call(s, system, text, max_tokens=700, images=()):
                seen.append(system)
                return {"decision": "send"}, {}
        L.judge_triage(J(), "r", "a")
        L.judge_triage(J(), "r", "a", review=True)
        self.assertIn("roughly 40", seen[0])
        self.assertNotIn("roughly 40", seen[1])
        self.assertIn("Money, tax, accounting, billing, payments", seen[1])


class GuardGaps(unittest.TestCase):
    """Round 1: names the review-fix guard still refuses (one case per pattern), and 'author' stays allowed."""

    def test_each_pattern_refused_in_names_and_text(self):
        for n in ("authorize", "authorization", "authorize_user.py", "authorizeUser", "app/Authorization.py", "bloomgauge", "bloomgauge.py",
                  "intake", "intake.py", "judge", "judge_lane.py", "migrate", "migrate_db.py", "crypto", "crypto_utils.py", "webauthn",
                  "webauthn_flow.py", "hmac", "hmac_sign.py", "totp", "totp.py", "signoff", "signoff.py", "sign_off.py", "land_job.py",
                  "land_all", "scope-check", "scope_check.py", "scopeCheck", "edit_guard", "edit_guard.py", "editGuard", "lane_remote",
                  "lane_remote.py", "laneRemote"):
            self.assertTrue(R.auto_forbidden([("file hint", n)], "", review=True), "name " + n)
        for t in ("fix authorize", "the authorization header", "authorisation fails", "bloomgauge totals", "the intake step", "the judge says no",
                  "migrate the table", "crypto helper", "webauthn assertion", "hmac compare", "totp drift", "signoff is skipped",
                  "land_job moves files", "the scope-check", "edit_guard refuses", "lane_remote retries"):
            self.assertTrue(R.auto_forbidden([], t, review=True), "text " + t)

    def test_author_is_not_refused(self):
        for n in ("author", "authors.py", "authorName", "app/author_page.py", "authored_by", "authoring.py", "authorList"):
            self.assertEqual(R.auto_forbidden([("file hint", n)], "", review=True), [], n)
        for t in ("show the author name", "the authors list is sorted wrong", "authored by", "judgement call on rounding"):
            self.assertEqual(R.auto_forbidden([], t, review=True), [], t)

    def test_new_patterns_also_in_auto_mode(self):
        for n in ("authorize.py", "hmac_sign.py", "totp.py", "webauthn.py", "signoff.py", "land_job.py", "scope_check.py", "edit_guard.py"):
            self.assertTrue(R.auto_forbidden([("file hint", n)], ""), n)


class TestPaths(unittest.TestCase):
    YES = ("tests/helpers.py", "test/helpers.py", "tests/sub/util.py", "conftest.py", "app/conftest.py", "tests/conftest.py", "test_x.py",
           "app/test_thing.py", "app/thing_test.py", "fixtures/data.json", "tests/fixtures/a.txt", "pytest.ini", "tox.ini", "setup.cfg",
           "pyproject.toml", "web/a.test.js", "web/a.spec.ts", "pkg/__tests__/x.js", "tests", "sitecustomize.py", "./tests/helpers.py")
    NO = ("app/mod.py", "pkg/calc.py", "src/contest.py", "app/latest.py", "docs/readme.md", "tests/__pycache__/x.cpython-312.pyc",
          "app/__pycache__/m.pyc", ".pytest_cache/v/cache", "app/attestation.py")

    def test_paths(self):
        for p in self.YES:
            self.assertTrue(R.review_test_path(p), p)
        for p in self.NO:
            self.assertFalse(R.review_test_path(p), p)

    def test_static_refuses_each_kind_in_edit_set(self):
        files = ["tests/test_x.py", "app/mod.py", "tests/helpers.py"]
        for e in ("tests/helpers.py", "conftest.py", "tests/conftest.py", "app/test_y.py", "app/y_test.py", "fixtures/f.py", "pytest.ini",
                  "tox.ini", "setup.cfg", "pyproject.toml", "test/util.py"):
            bad = R.review_fix_problems(SPEC, files, lambda t: TEST_SRC, [e])
            self.assertTrue(bad and "test path" in bad[0], e)
        self.assertEqual(R.review_fix_problems(SPEC, files, lambda t: TEST_SRC, ["app/mod.py"]), [])

    def test_changed_test_paths_in_a_work_dir(self):
        d = git_repo({"app/mod.py": "x = 1\n", "tests/test_x.py": TEST_SRC, "tests/helpers.py": "def check(): pass\n"})
        sp = {"review_fix": {"test": "tests/test_x.py", "ids": ["test_a"]}, "drop": ["tests/gone.py"]}
        self.assertEqual(R.review_changed_test_paths(d, sp), [])
        Path(d, "app/mod.py").write_text("x = 2\n")
        Path(d, "tests/__pycache__").mkdir()
        Path(d, "tests/__pycache__/h.pyc").write_text("x")
        self.assertEqual(R.review_changed_test_paths(d, sp), [])
        Path(d, "tests/helpers.py").write_text("def check(): return 1\n")
        Path(d, "conftest.py").write_text("x = 1\n")
        self.assertEqual(R.review_changed_test_paths(d, sp), ["conftest.py", "tests/helpers.py"])
        Path(d, "tests/test_x.py").write_text("changed\n")
        self.assertEqual(R.review_changed_test_paths(d, sp), ["conftest.py", "tests/helpers.py"])  # the test's own sha is checked apart


SEAL_SRC = "from app.mod import x\n\n\ndef test_a():\n    assert x == 2\n"


def seal_spec(repo, py=None, allowed=("app/mod.py",), run_dir=None, path_first=None):
    """A review-fix spec whose trust anchor is taken from `repo` the way auto() takes it: stage 1 before any model runs (with this
    interpreter's dir first on PATH, or path_first), stage 2 with the seal's python token py (default: this interpreter by its path),
    which writes spec.auto.json and rf-anchor.json to run_dir (default: a temp dir of its own)."""
    spec = {"baseline_from": repo, "review_fix": {"test": "tests/test_x.py", "ids": ["test_a"]}}
    old = os.environ.get("PATH", "")
    os.environ["PATH"] = (path_first or os.path.dirname(sys.executable)) + os.pathsep + old
    try:
        an = R.rf_anchor_stage1(repo, spec)
    finally:
        os.environ["PATH"] = old
    fspec = {"mode": "two-phase", "baseline_from": repo, "allowed": list(allowed), "drop": [], "test_file": "tests/test_x.py",
             "review_fix": {"test": "tests/test_x.py", "ids": ["test_a"], "test_sha": an["test_sha"], "test_b64": an["test_b64"]}}
    bad = R.rf_anchor_stage2(run_dir or tempfile.mkdtemp(), fspec, py or sys.executable)
    assert bad is None, bad
    return fspec


class Seal(unittest.TestCase):
    """review_seal: the final check, run on every result line."""

    def setUp(self):
        self.d = git_repo({"app/mod.py": "x = 1\n", "tests/test_x.py": SEAL_SRC, "tests/helpers.py": "def check(): pass\n"})
        self.spec = seal_spec(self.d)
        run = Path(tempfile.mkdtemp()) / "run"  # the work dir sits in a run dir of its own, as in the runner
        shutil.copytree(self.d, run / "work", symlinks=True)
        self.d = str(run / "work")
        Path(self.d, "app/mod.py").write_text("x = 2\n")  # the model's fix
        self.pass_line = "PASS needs-review soft=fallback mode=two-phase"

    def test_unchanged_passes(self):
        self.assertEqual(R.review_seal(self.spec, self.d, self.pass_line), self.pass_line + " sealed=ok")
        self.assertNotIn("_rf_bad", self.spec)
        self.assertTrue(self.spec["_rf_sealed"])

    def test_weakened_test_is_restored_and_refused(self):
        tp = Path(self.d, "tests/test_x.py")
        tp.write_text(SEAL_SRC.replace("x == 2", "x == 1"))
        out = R.review_seal(self.spec, self.d, self.pass_line)
        self.assertTrue(out.startswith("FAIL") and "test-changed" in out, out)
        self.assertTrue(self.spec["_rf_bad"])
        self.assertEqual(tp.read_text(), SEAL_SRC)  # put back from the spec

    def test_deleted_test_is_restored_and_refused(self):
        Path(self.d, "tests/test_x.py").unlink()
        out = R.review_seal(self.spec, self.d, self.pass_line)
        self.assertTrue(out.startswith("FAIL") and "deleted" in out, out)
        self.assertEqual(Path(self.d, "tests/test_x.py").read_text(), SEAL_SRC)

    def test_fail_line_passes_through_but_test_is_restored(self):
        tp = Path(self.d, "tests/test_x.py")
        tp.write_text("junk\n")
        self.assertEqual(R.review_seal(self.spec, self.d, "FAIL mode=two-phase x"), "FAIL mode=two-phase x")
        self.assertEqual(tp.read_text(), SEAL_SRC)

    def test_helper_edit_is_refused(self):
        Path(self.d, "tests/helpers.py").write_text("def check(): return 1\n")
        out = R.review_seal(self.spec, self.d, self.pass_line)
        self.assertTrue(out.startswith("FAIL") and "tests/helpers.py" in out, out)

    def test_no_frozen_sha_fails_closed(self):
        R._RF_ANCHOR.clear()  # no anchor taken: no frozen sha unless the spec or the run has one
        sp = {"review_fix": {"test": "tests/test_x.py", "ids": ["test_a"]}}
        self.assertTrue(R.review_seal(sp, self.d, self.pass_line).startswith("FAIL"))
        import hashlib
        fz = {"sha": hashlib.sha256(SEAL_SRC.encode()).hexdigest(), "bytes": SEAL_SRC.encode()}
        # the run's own frozen copy stands in for the sha and the bytes of the check above, but the seal needs the anchor
        out = R.review_seal(sp, self.d, self.pass_line, fz)
        self.assertTrue(out.startswith("FAIL") and "no trust anchor" in out, out)

    def test_other_jobs_untouched(self):
        Path(self.d, "tests/test_x.py").write_text("junk\n")
        self.assertEqual(R.review_seal({}, self.d, self.pass_line), self.pass_line)
        self.assertEqual(Path(self.d, "tests/test_x.py").read_text(), "junk\n")

    def test_every_result_goes_through_the_seal(self):
        import inspect
        src = inspect.getsource(R._two_phase)
        self.assertIn("review_seal(spec, cwd, line, seal)", src)
        self.assertIn("seal.update(sha=test_sha", src)
        self.assertIn('spec.get("_rf_bad")', inspect.getsource(R.two_phase))

    def test_fallback_is_off_for_review_fix(self):
        os.environ.pop("MINI_DIRECT_FALLBACK", None)
        self.assertTrue(R.fallback_on({"direct_fallback": True}))
        self.assertFalse(R.fallback_on({"direct_fallback": True, **SPEC}))
        self.assertFalse(R.fallback_on({"direct_fallback": True, "review_fix": {"test": "t.py", "ids": ["a"]}}))
        self.assertTrue(R.fallback_on({"direct_fallback": True, "review_fix": {"test": "t.py", "ids": []}}))  # not a review-fix job


class Outcomes(unittest.TestCase):
    """review_ids_check: every reviewer id needs an explicit PASSED row."""
    SPEC2 = {"review_fix": {"test": "tests/test_x.py", "ids": ["test_a", "tests/test_x.py::test_b"]}}
    HEAD = "\n=========================== short test summary info ============================\n"

    def chk(self, rows, spec=None):
        return R.review_ids_check("collected\n" + self.HEAD + rows, spec or self.SPEC2)

    def test_all_passed(self):
        ok, d = self.chk("PASSED tests/test_x.py::test_a\nPASSED tests/test_x.py::test_b\nPASSED tests/test_x.py::test_c\n")
        self.assertTrue(ok, d)

    def test_skipped_xfailed_xpassed_missing_failed_fail(self):
        a = "PASSED tests/test_x.py::test_a\n"
        for rows in ("SKIPPED [1] tests/test_x.py:7: no\n",                       # skipped: no PASSED row for test_b
                     "XFAIL tests/test_x.py::test_b - reason\n", "XPASS tests/test_x.py::test_b\n", "FAILED tests/test_x.py::test_b - x\n",
                     "ERROR tests/test_x.py::test_b\n", "", "PASSED tests/test_x.py::test_other\n"):
            ok, d = self.chk(a + rows)
            self.assertFalse(ok, rows)
            self.assertIn("test_b", d)
        ok, d = self.chk("SKIPPED [1] tests/test_x.py:3: s\nPASSED tests/test_x.py::test_b\n")
        self.assertFalse(ok)
        self.assertIn("test_a", d)

    def test_parametrized_all_cases_must_pass(self):
        sp = {"review_fix": {"test": "t.py", "ids": ["test_p"]}}
        self.assertTrue(R.review_ids_check(self.HEAD + "PASSED t.py::test_p[1]\nPASSED t.py::test_p[2]\n", sp)[0])
        self.assertFalse(R.review_ids_check(self.HEAD + "PASSED t.py::test_p[1]\nSKIPPED [1] t.py:1: x\nXFAIL t.py::test_p[2]\n", sp)[0])

    def test_no_summary_at_all_fails(self):
        self.assertFalse(R.review_ids_check("1 passed in 0.01s\n", self.SPEC2)[0])

    def test_a_forged_row_printed_before_the_real_summary_does_not_count(self):
        forged = "PASSED tests/test_x.py::test_a\nPASSED tests/test_x.py::test_b\n"
        out = forged + self.HEAD + "SKIPPED [1] tests/test_x.py:3: s\nSKIPPED [1] tests/test_x.py:7: s\n"
        self.assertFalse(R.review_ids_check(out, self.SPEC2)[0])

    def test_only_the_last_summary_counts(self):
        # a header and PASSED rows the code under test prints before pytest's own summary do not stand for it
        fake = self.HEAD + "PASSED tests/test_x.py::test_a\nPASSED tests/test_x.py::test_b\n"
        out = "collected\n" + fake + self.HEAD + "ERROR tests/test_x.py - ImportError\n"
        self.assertFalse(R.review_ids_check(out, self.SPEC2)[0])

    def test_cmd_has_rA(self):
        self.assertIn(" -rA", R.review_fix_cmd("/py", "t.py", ["a"], ""))

    def test_no_hacks_catches_framework_reach(self):
        hits = [rx for rx, _w in R.NO_HACKS]
        for line in ("    sys.modules['pytest'].skip()", "    sys.modules[\"pytest\"].xfail('x')", "    __import__('pytest').skip('x')",
                     "    importlib.import_module('pytest').skip()", "    pytest.skip('x')", "    raise unittest.SkipTest('x')",
                     "    from _pytest.outcomes import Skipped"):
            self.assertTrue(any(rx.search(line) for rx in hits), line)
        self.assertFalse(any(rx.search("    return a + b") for rx in hits))

    def test_xfail_ids(self):
        t = "import pytest\n\n@pytest.mark.xfail(strict=True)\ndef test_a():\n    pass\n\ndef test_b():\n    pass\n"
        self.assertEqual(R.review_xfail_ids(t, ["test_a", "test_b"]), ["test_a"])
        self.assertEqual(R.review_xfail_ids(t, ["t.py::test_a[1]", "test_b"]), ["t.py::test_a[1]"])
        self.assertEqual(R.review_xfail_ids("pytestmark = pytest.mark.xfail\ndef test_a(): pass\ndef test_b(): pass\n", ["test_a", "test_b"]),
                         ["test_a", "test_b"])
        self.assertEqual(R.review_xfail_ids("def test_a(): pass\n", ["test_a"]), [])


class SuiteForm(unittest.TestCase):
    W = "python3 -m pytest -q -p no:cacheprovider"

    def test_whole_pytest_re_takes_deselects(self):
        s = self.W + " --deselect tests/test_x.py::test_a --deselect 'tests/test_x.py::test_p[1]'"
        m = R.WHOLE_PYTEST_RE.fullmatch(s)
        self.assertTrue(m)
        self.assertEqual(m.group(1), "python3")
        self.assertTrue(R.WHOLE_PYTEST_RE.fullmatch(self.W))
        self.assertFalse(R.WHOLE_PYTEST_RE.fullmatch(self.W + " tests/test_x.py"))
        self.assertTrue(R.PYTEST_SUITE_RE.match(s))

    def test_narrowing_keeps_deselects_and_the_reviewers_file(self):
        ms = R._mini_spec_lib()
        tree = {"pkg/__init__.py": "", "pkg/calc.py": "def add(a, b):\n    return a - b\n", "tests/test_calc.py": "from pkg.calc import add\n\n\ndef test_add():\n    assert add(1, 1) == 2\n",
                "tests/test_more.py": "from pkg.calc import add\n\n\ndef test_m():\n    assert add(0, 0) == 0\n"}
        with tempfile.TemporaryDirectory() as d:
            for rel, txt in tree.items():
                Path(d, rel).parent.mkdir(parents=True, exist_ok=True)
                Path(d, rel).write_text(txt)
            files = sorted(tree)
            suite = self.W + " --deselect tests/test_calc.py::test_add"
            b = {"suite": suite, "tests": [("x", "tests/test_calc.py", "python3 -m pytest -q tests/test_calc.py")], "drop": [], "impact": {"rows": []}}
            plain = R.auto_narrow_suite(ms, d, files, "pkg/calc.py", b)
            self.assertTrue(plain.startswith(suite + " "), plain)  # the deselect words ride along
            self.assertNotIn("tests/test_calc.py", plain[len(suite):].split())
            kept = R.auto_narrow_suite(ms, d, files, "pkg/calc.py", b, keep_test="tests/test_calc.py")
            self.assertTrue(kept.startswith(suite + " "), kept)
            self.assertIn("tests/test_calc.py", kept[len(suite):].split())  # the reviewer's file stays in the narrowed run
            self.assertIn("tests/test_more.py", kept)


class LaneEditSet(unittest.TestCase):
    """mini-lane: the file the describe step names is neither the reviewer's test nor any test path."""

    def setUp(self):
        self.subs = []
        self._sub, self._pp = L.submit_job, L.packet_path
        L.submit_job = lambda *x, **k: (self.subs.append((x, k)) or "job1", "ok")
        L.packet_path = lambda job: None

    def tearDown(self):
        L.submit_job, L.packet_path = self._sub, self._pp

    FILES = {"app/mod.py": "x = 1\n", "tests/test_x.py": TEST_SRC, "tests/helpers.py": "def check(): pass\n", "conftest.py": "", "pytest.ini": "[pytest]\n"}

    def go(self, desc_file):
        repo = git_repo(self.FILES)
        tf = Path(tempfile.mkdtemp(), "task.txt")
        tf.write_text("rename a helper")
        a = argparse.Namespace(repo=repo, task_file=str(tf), judge="x", bakeoff=None, out=tempfile.mkdtemp(), record=False, base="HEAD", name=None,
                               coding_model=None, remote=False, wait_s=5, poll_s=0, review_test="tests/test_x.py", review_ids="test_a")
        ans = iter(['{"decision":"send","reason":"r"}', json.dumps({"name": "rf", "file": desc_file, "task_md": "Fix the helper carefully. " * 6}),
                    '{"verdict":"ok","reason":"fine"}', '{"report":"Job job1 passed."}'])
        return L.run_lane(a, L.ClaudeJudge("haiku", runner=lambda p: next(ans)), sleep=lambda s: None,
                          show=lambda job, env=None: (True, "PASS sealed=ok", " 1 file changed, 1 insertion(+)"))

    def test_each_test_path_kind_refused_nothing_submitted(self):
        for f in ("tests/helpers.py", "conftest.py", "pytest.ini", "tests/test_x.py"):
            self.subs.clear()
            R_, rc = self.go(f)
            self.assertEqual((R_["status"], rc), ("refused", 0), f)
            self.assertEqual(self.subs, [], f)

    def test_ordinary_file_goes_through(self):
        R_, rc = self.go("app/mod.py")
        self.assertEqual(R_["status"], "done")
        self.assertEqual(len(self.subs), 1)

    def test_review_problems_edit_files(self):
        repo = git_repo(self.FILES)
        self.assertTrue(L.review_problems(repo, "HEAD", "tests/test_x.py", "test_a", ["tests/helpers.py"]))
        self.assertEqual(L.review_problems(repo, "HEAD", "tests/test_x.py", "test_a", ["app/mod.py"]), [])


class RemoteGuards(unittest.TestCase):
    """remote_auto's static check before the relaxed guard, and what a remote run may bring back."""

    FILES = {"app/mod.py": "x = 1\n", "tests/test_x.py": TEST_SRC, "tests/helpers.py": "def check(): pass\n"}

    def run_remote(self, spec, files=None, task="the refund total is wrong"):
        d = git_repo(files or self.FILES)
        run = Path(tempfile.mkdtemp())
        (run / "work").mkdir()
        (run / "TASK.md").write_text(task)
        spec = {"mode": "auto", "baseline_from": d, "task": str(run / "TASK.md"), "diagnose": "skip", "fn": "f", **spec}
        import contextlib
        import io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = R.remote_auto(types.SimpleNamespace(cwd=str(run / "work")), spec)
        res = [x for x in buf.getvalue().splitlines() if x.startswith("RESULT ")]
        return rc, (res[0] if res else buf.getvalue())

    def test_static_refusals_come_before_the_guard(self):
        base = {"review_fix": {"test": "tests/test_x.py", "ids": ["test_a"]}, "files": ["app/mod.py"]}
        for spec in ({**base, "review_fix": {"test": "tests/test_none.py", "ids": ["test_a"]}},
                     {**base, "review_fix": {"test": "tests/test_x.py", "ids": ["test_zzz"]}},
                     {**base, "files": ["tests/test_x.py"]}, {**base, "files": ["tests/helpers.py"]}):
            rc, line = self.run_remote(spec)
            self.assertEqual(rc, R.RC_FAIL, spec)
            self.assertIn("phase=refused", line)
            self.assertNotIn("must-not-offload", line, spec)  # refused by the static check, not by the guard

    def test_valid_review_job_passes_both_and_stops_at_remote_config(self):
        rc, line = self.run_remote({"review_fix": {"test": "tests/test_x.py", "ids": ["test_a"]}, "files": ["app/mod.py"]})
        self.assertIn("remote must be an object", line)  # past the static check and the (relaxed) guard
        self.assertIn("opus_recheck_required=true", line)  # the old guard's hit on 'refund' is flagged, not refused

    def test_plain_auto_money_job_still_refused_by_the_guard(self):
        rc, line = self.run_remote({"files": ["app/mod.py"]})
        self.assertIn("must-not-offload", line)

    def test_remote_review_problems(self):
        sp = {"review_fix": {"test": "tests/test_x.py", "ids": ["test_a"]}}
        files = list(self.FILES)
        rd = lambda t: TEST_SRC
        ok = {"allowed": ["app/mod.py"], "test_file": "tests/test_x.py"}
        self.assertEqual(R.remote_review_problems(sp, files, rd, ok, ["app/mod.py"]), [])
        self.assertTrue(R.remote_review_problems(sp, files, rd, ok, ["app/mod.py", "tests/helpers.py"]))
        self.assertTrue(R.remote_review_problems(sp, files, rd, ok, ["conftest.py"]))
        self.assertTrue(R.remote_review_problems(sp, files, rd, {**ok, "allowed": ["tests/helpers.py"]}, []))
        self.assertTrue(R.remote_review_problems(sp, files, rd, {**ok, "update_tests": ["tests/helpers.py"]}, []))
        self.assertTrue(R.remote_review_problems(sp, files, rd, {**ok, "test_file": "tests/test_other.py"}, []))

    def test_remote_wiring(self):
        src = Path(R.__file__).read_text()
        self.assertIn('if fspec and spec.get("review_fix"):', src)
        self.assertIn("rbad = remote_review_problems(spec, files,", src)
        self.assertIn("_remote_overlay(cwd, man, work, fspec, review=review_fix_job(spec))", src)
        self.assertNotIn("[] and", src.split("def remote_review_problems", 1)[1].split("_RV_SUMMARY_RE", 1)[0])

    def test_overlay_lands_only_the_fix_file_for_a_review_job(self):
        cwd = Path(git_repo(self.FILES))
        fspec = {"allowed": ["app/mod.py"], "test_file": "tests/test_x.py", "update_tests": []}
        man = {"modes": {}, "deleted": [], "skipped": []}
        work = {"app/mod.py": b"x = 2\n", "tests/test_x.py": b"weak\n"}
        viol, notes, infra = R._remote_overlay(cwd, man, work, fspec, review=True)
        self.assertEqual((cwd / "app/mod.py").read_bytes(), b"x = 2\n")
        self.assertEqual((cwd / "tests/test_x.py").read_text(), TEST_SRC)  # the remote's copy of the reviewer's test is not landed
        self.assertEqual(viol, ["tests/test_x.py"])
        cwd2 = Path(git_repo(self.FILES))
        R._remote_overlay(cwd2, man, work, fspec)  # a plain auto job still lands its test
        self.assertEqual((cwd2 / "tests/test_x.py").read_bytes(), b"weak\n")


if __name__ == "__main__":
    unittest.main(verbosity=1)
