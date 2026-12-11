"""resell-deploy-main with mocked subprocess/http/state. No network, no git, no submit.

    python3 -m unittest -q test_resell_deploy_main      (run on claude-sandbox, never on the Mac)
"""
import importlib.machinery
import importlib.util
import json
import os
import tempfile
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
_l = importlib.machinery.SourceFileLoader("rdm", os.path.join(HERE, "resell-deploy-main"))
_s = importlib.util.spec_from_loader("rdm", _l)
D = importlib.util.module_from_spec(_s)
_l.exec_module(D)

CUR = "1" * 40
MAIN = "2" * 40
NOW = 1_800_000_000.0


def runs(*pairs):
    return json.dumps({"check_runs": [{"name": n, "status": s, "conclusion": c} for n, s, c in pairs]})


class Fake:
    def __init__(self, ancestor=False, ci=None, files=None, sql=None, titles="fix a\nfeat b\n", submit_rc=0):
        self.ancestor = ancestor
        self.ci = ci if ci is not None else runs(("t", "completed", "success"), ("s", "completed", "skipped"))
        self.files = files or []
        self.sql = sql or {}
        self.titles = titles
        self.submit_rc = submit_rc
        self.calls = []

    def __call__(self, cmd, cwd=None):
        self.calls.append((cmd, cwd))
        R = lambda rc=0, out="": (rc, out, "")
        if cmd[0] == "git":
            g = cmd[3:]
            if g[0] == "fetch":
                return R()
            if g[0] == "rev-parse":
                return R(0, MAIN + "\n")
            if g[0] == "merge-base":
                return R(0 if self.ancestor else 1)
            if g[0] == "diff":
                return R(0, "\n".join(self.files))
            if g[0] == "show":
                return R(0, self.sql[g[1].split(":", 1)[1]])
            if g[0] == "log":
                return R(0, self.titles)
        if cmd[0] == "gh":
            return R(0, self.ci)
        if cmd[0] == "bash":
            return R()
        if cmd[0].endswith("runner-submit"):
            return R(self.submit_rc, "jobs/0999-x.sh\n")
        if cmd[0].endswith("vault-log-append"):
            return R()
        raise AssertionError(cmd)

    def submits(self):
        return [c for c in self.calls if c[0][0].endswith("runner-submit")]

    def logs(self):
        return [c[0][-1] for c in self.calls if c[0][0].endswith("vault-log-append")]


class DeployTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, "st", "state.json")
        self.scratch = os.path.join(self.tmp.name, "scratch")
        os.environ["RESELL_VERSION_URL"] = "http://192.0.2.10:3000/api/version"

    def go(self, fake, argv=(), now=NOW):
        out = []
        rc = D.main(list(argv), run=fake, http=lambda u: {"current": CUR, "latest": MAIN}, now=lambda: now,
                    say=out.append, state_path=self.state, scratch=self.scratch)
        return rc, out

    def test_up_to_date(self):
        f = Fake(ancestor=True)
        rc, out = self.go(f)
        self.assertEqual((rc, out), (0, ["up to date"]))
        self.assertFalse(f.submits())

    def test_ci_running_does_not_deploy(self):
        f = Fake(ci=runs(("t", "completed", "success"), ("b", "in_progress", None)))
        rc, out = self.go(f)
        self.assertEqual(rc, 0)
        self.assertIn("main CI running, not deploying yet", out)
        self.assertFalse(f.submits())

    def test_ci_failed_holds_and_logs(self):
        f = Fake(ci=runs(("t", "completed", "success"), ("lint", "completed", "failure")))
        rc, out = self.go(f)
        self.assertEqual(rc, 2)
        self.assertIn("HOLD", out[0])
        self.assertIn("lint", out[0])
        self.assertFalse(f.submits())
        self.assertEqual(len(f.logs()), 1)

    def test_destructive_migration_holds(self):
        for stmt in ("DROP TABLE x;", "alter table a rename to b;", "ALTER TABLE a ALTER COLUMN c TYPE int;",
                     "delete from t;", "UPDATE t SET a = 1;", "TRUNCATE t;"):
            f = Fake(files=["prisma/migrations/20260101_x/migration.sql"],
                     sql={"prisma/migrations/20260101_x/migration.sql": "-- c\n" + stmt + "\n"})
            rc, out = self.go(f)
            self.assertEqual(rc, 2, stmt)
            self.assertIn("migration.sql", out[0])
            self.assertFalse(f.submits())
            self.assertEqual(len(f.logs()), 1)

    def test_additive_migration_ok(self):
        p = "prisma/migrations/20260101_x/migration.sql"
        f = Fake(files=[p], sql={p: "ALTER TABLE a ADD COLUMN b TEXT;\nCREATE TABLE c (id int);\nCREATE INDEX i ON c(id);\n"})
        rc, out = self.go(f)
        self.assertEqual(rc, 0)
        self.assertEqual(len(f.submits()), 1)

    def test_fk_on_update_cascade_is_not_destructive(self):
        p = "prisma/migrations/20260101_y/migration.sql"
        f = Fake(files=[p], sql={p: 'CREATE TABLE "c" ("id" int, "a" int, FOREIGN KEY ("a") REFERENCES "a" ("id") ON DELETE CASCADE ON UPDATE CASCADE);\n'})
        rc, out = self.go(f)
        self.assertEqual(rc, 0)
        self.assertEqual(len(f.submits()), 1)

    def test_update_statement_still_holds(self):
        p = "prisma/migrations/20260101_z/migration.sql"
        f = Fake(files=[p], sql={p: 'UPDATE "Order" SET "x" = 1;\n'})
        rc, out = self.go(f)
        self.assertEqual(rc, 2)
        self.assertFalse(f.submits())

    def test_codeql_queued_on_main_does_not_block(self):
        f = Fake(ci=runs(("t", "completed", "success"), ("Analyze (python)", "queued", None),
                         ("Analyze (actions)", "completed", "failure"), ("Select languages", "in_progress", None)))
        rc, out = self.go(f)
        self.assertEqual(rc, 0)
        self.assertEqual(len(f.submits()), 1)

    def test_wait_min_polls_until_ci_finishes_then_deploys(self):
        seq = [runs(("t", "in_progress", None)), runs(("t", "in_progress", None)), runs(("t", "completed", "success"))]
        f = Fake()
        orig = f.__call__
        def call(cmd, cwd=None):
            if cmd[0] == "gh":
                f.calls.append((cmd, cwd))
                return 0, seq.pop(0) if len(seq) > 1 else seq[0], ""
            return orig(cmd, cwd)
        clock = [NOW]
        def sleep(s):
            clock[0] += s
        out = []
        rc = D.main(["--wait-min", "30"], run=call, http=lambda u: {"current": CUR, "latest": MAIN},
                    now=lambda: clock[0], say=out.append, state_path=self.state, scratch=self.scratch, sleep=sleep)
        self.assertEqual(rc, 0)
        self.assertEqual(len(f.submits()), 1)
        self.assertEqual(clock[0], NOW + 120)

    def test_wait_min_gives_up_without_deploying(self):
        f = Fake(ci=runs(("t", "in_progress", None)))
        clock = [NOW]
        def sleep(s):
            clock[0] += s
        out = []
        rc = D.main(["--wait-min", "5"], run=f, http=lambda u: {"current": CUR, "latest": MAIN},
                    now=lambda: clock[0], say=out.append, state_path=self.state, scratch=self.scratch, sleep=sleep)
        self.assertEqual(rc, 0)
        self.assertIn("main CI running, not deploying yet", out)
        self.assertFalse(f.submits())
        self.assertLessEqual(clock[0], NOW + 6 * 60)

    def test_submit_writes_script_and_state_and_logs(self):
        f = Fake()
        rc, out = self.go(f)
        self.assertEqual(rc, 0)
        (cmd, cwd), = f.submits()
        self.assertEqual(cmd[1], "deploy-reselling-main-2222222")
        self.assertEqual(cwd, D.HOMELAB)
        body = open(cmd[2]).read()
        self.assertIn("WANT=2222222", body)
        self.assertIn("#   - fix a", body)
        self.assertIn("in deployed history", body)
        self.assertNotIn("labels", body)
        st = json.load(open(self.state))
        self.assertEqual((st["sha"], st["submitted_at"]), (MAIN, NOW))
        self.assertEqual(len(f.logs()), 1)

    def test_dedupe_within_45_minutes(self):
        self.go(Fake())
        f = Fake()
        rc, out = self.go(f, now=NOW + 44 * 60)
        self.assertEqual((rc, out), (0, ["deploy already submitted"]))
        self.assertFalse(f.submits())

    def test_resubmits_after_45_minutes(self):
        self.go(Fake())
        f = Fake()
        self.go(f, now=NOW + 46 * 60)
        self.assertEqual(len(f.submits()), 1)

    def test_newer_sha_resubmits(self):
        os.makedirs(os.path.dirname(self.state))
        json.dump({"sha": "3" * 40, "submitted_at": NOW - 60}, open(self.state, "w"))
        f = Fake()
        self.go(f)
        self.assertEqual(len(f.submits()), 1)

    def test_dry_run_submits_nothing(self):
        f = Fake()
        rc, out = self.go(f, ["--dry-run"])
        self.assertEqual(rc, 0)
        self.assertFalse(f.submits())
        self.assertFalse(os.path.exists(self.state))
        self.assertFalse(f.logs())
        self.assertTrue(os.path.exists(os.path.join(self.scratch, "deploy-reselling-main-2222222.sh")))

    def test_failed_submit_records_no_state(self):
        f = Fake(submit_rc=1)
        rc, out = self.go(f)
        self.assertEqual(rc, 3)
        self.assertFalse(os.path.exists(self.state))


if __name__ == "__main__":
    unittest.main()
