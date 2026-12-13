"""Fake-data tests: an oversize single line is counted unreviewed; review-post only trusts the bot's own comment.

    python3 -m pytest -q test_review_fix_findings.py
"""
import os
from importlib.machinery import SourceFileLoader

HERE = os.path.dirname(os.path.abspath(__file__))
cra = SourceFileLoader("cra_fix", os.path.join(HERE, "code-review-agent.py")).load_module()
rp = SourceFileLoader("rp_fix", os.path.join(HERE, "review-post.py")).load_module()


def test_single_overlong_line_counts_unreviewed():
    h = cra.Hunk("a.py", "@@ -1,1 +1,1 @@", ["+" + "x" * 500])
    assert cra.count_overbudget(cra.group_hunks([h], 100), 100) == 1
    ok = cra.Hunk("a.py", "@@ -1 +1 @@", ["+ok"])
    assert cra.count_overbudget(cra.group_hunks([ok], 100), 100) == 0


def test_post_query_filters_by_author():
    q = rp.own_marker_query("review-bot")
    assert 'select(.user.login == "review-bot")' in q and rp.MARK in q
