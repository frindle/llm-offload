#!/usr/bin/env python3
"""Tests for merge-when-green with a fake gh. Run: python3 -m pytest -q test-merge-when-green.py"""
import importlib.machinery
import importlib.util
import json
import os
import types

HERE = os.path.dirname(os.path.abspath(__file__))
_loader = importlib.machinery.SourceFileLoader("mwg", os.path.join(HERE, "merge-when-green"))
_spec = importlib.util.spec_from_loader("mwg", _loader)
M = importlib.util.module_from_spec(_spec)
_loader.exec_module(M)

SHA = "a" * 40
REPO = "example/repo"


class FakeGh:
    """Scripted gh: views/checks are lists consumed one per call (last one repeats)."""

    def __init__(self, views, checks, merge_ok=True, checks_rc=None):
        self.views = list(views)
        self.checks = list(checks)
        self.checks_rc = checks_rc
        self.merge_ok = merge_ok
        self.merged = False
        self.calls = []

    def _next(self, lst):
        return lst.pop(0) if len(lst) > 1 else lst[0]

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        sub = argv[1:3]
        if sub == ["pr", "view"]:
            v = dict(self._next(self.views))
            if self.merged:
                v["state"] = "MERGED"
            return types.SimpleNamespace(returncode=0, stdout=json.dumps(v), stderr="")
        if sub == ["pr", "checks"]:
            rows = self._next(self.checks)
            if rows == "none":
                return types.SimpleNamespace(returncode=1, stdout="", stderr="no checks reported on the 'x' branch")
            pending = any(r["bucket"] == "pending" for r in rows)
            rc = self.checks_rc if self.checks_rc is not None else (8 if pending else 0)
            return types.SimpleNamespace(returncode=rc, stdout=json.dumps(rows), stderr="")
        if sub == ["pr", "merge"]:
            if self.merge_ok:
                self.merged = True
                return types.SimpleNamespace(returncode=0, stdout="", stderr="")
            return types.SimpleNamespace(returncode=1, stdout="", stderr="Head branch was modified")
        raise AssertionError(argv)

    def merge_calls(self):
        return [c for c in self.calls if c[1:3] == ["pr", "merge"]]


def view(**kw):
    v = {"state": "OPEN", "headRefOid": SHA, "mergeable": "MERGEABLE", "isDraft": False}
    v.update(kw)
    return v


def go(fake, timeout=3600, no_checks=900, dry=False):
    t = [0.0]
    out = []

    def clock():
        return t[0]

    def sleep(s):
        t[0] += s
    rc = M.run(REPO, 7, SHA, timeout, 60, no_checks, dry, runner=fake, clock=clock, sleep=sleep, say=out.append)
    return rc, out


def test_merges_after_pending_turns_green_and_pins_the_sha():
    f = FakeGh([view()], [[{"name": "a", "bucket": "pending"}], [{"name": "a", "bucket": "pass"}, {"name": "b", "bucket": "skipping"}]])
    rc, out = go(f)
    assert rc == 0 and "merged" in out[-1]
    m = f.merge_calls()
    assert len(m) == 1
    assert m[0][m[0].index("--match-head-commit") + 1] == SHA
    assert "--squash" in m[0]
    assert not any(x in m[0] for x in ("--delete-branch", "--admin", "--auto", "-d"))


def test_a_pending_local_fix_claim_is_not_a_ci_check():
    f = FakeGh([view()], [[{"name": "a", "bucket": "pass"}, {"name": "local-fix", "bucket": "pending"}]])
    rc, out = go(f)
    assert rc == 0 and len(f.merge_calls()) == 1


def test_a_failed_check_never_merges():
    f = FakeGh([view()], [[{"name": "lint", "bucket": "fail"}, {"name": "b", "bucket": "pending"}]])
    rc, out = go(f)
    assert rc == 2 and "lint" in out[-1] and not f.merge_calls()


def test_a_cancelled_check_never_merges():
    f = FakeGh([view()], [[{"name": "a", "bucket": "cancel"}]])
    assert go(f)[0] == 2 and not f.merge_calls()


def test_head_moved_never_merges():
    f = FakeGh([view(headRefOid="b" * 40)], [[{"name": "a", "bucket": "pass"}]])
    rc, out = go(f)
    assert rc == 4 and not f.merge_calls()


def test_head_moves_while_waiting():
    f = FakeGh([view(), view(headRefOid="b" * 40)], [[{"name": "a", "bucket": "pending"}], [{"name": "a", "bucket": "pass"}]])
    assert go(f)[0] == 4 and not f.merge_calls()


def test_conflicting_closed_and_draft():
    assert go(FakeGh([view(mergeable="CONFLICTING")], [[{"name": "a", "bucket": "pass"}]]))[0] == 5
    assert go(FakeGh([view(state="CLOSED")], [[{"name": "a", "bucket": "pass"}]]))[0] == 3
    assert go(FakeGh([view(isDraft=True)], [[{"name": "a", "bucket": "pass"}]]))[0] == 3


def test_already_merged_is_success_without_a_merge_call():
    f = FakeGh([view(state="MERGED")], [[{"name": "a", "bucket": "pass"}]])
    assert go(f)[0] == 0 and not f.merge_calls()


def test_unknown_mergeable_waits_then_merges():
    f = FakeGh([view(mergeable="UNKNOWN"), view()], [[{"name": "a", "bucket": "pass"}]])
    rc, out = go(f)
    assert rc == 0 and len(f.merge_calls()) == 1


def test_no_checks_gives_up_and_never_merges():
    f = FakeGh([view()], ["none"])
    rc, out = go(f, no_checks=600)
    assert rc == 6 and "no checks" in out[-1] and not f.merge_calls()


def test_empty_check_list_is_not_green():
    f = FakeGh([view()], [[]])
    assert go(f, no_checks=300)[0] == 6 and not f.merge_calls()


def test_timeout_while_pending():
    f = FakeGh([view()], [[{"name": "a", "bucket": "pending"}]])
    rc, out = go(f, timeout=600)
    assert rc == 6 and "timed out" in out[-1] and not f.merge_calls()


def test_merge_refused_reports_and_fails():
    f = FakeGh([view()], [[{"name": "a", "bucket": "pass"}]], merge_ok=False)
    rc, out = go(f)
    assert rc == 7 and "refused" in out[-1]


def test_dry_run_never_merges():
    f = FakeGh([view()], [[{"name": "a", "bucket": "pass"}]])
    rc, out = go(f, dry=True)
    assert rc == 0 and "would merge" in out[-1] and not f.merge_calls()


def test_unparseable_checks_wait_not_merge():
    class Bad(FakeGh):
        def __call__(self, argv, **kw):
            if argv[1:3] == ["pr", "checks"]:
                self.calls.append(argv)
                return types.SimpleNamespace(returncode=1, stdout="garbage", stderr="boom")
            return super().__call__(argv, **kw)
    f = Bad([view()], [[]])
    rc, out = go(f, timeout=300)
    assert rc == 6 and not f.merge_calls()


def test_args_validation():
    import pytest
    for bad in (["example/repo", "1", "abc"], ["example/repo", "1", SHA.upper()], ["bad repo", "1", SHA]):
        with pytest.raises(SystemExit):
            M.main(bad)
