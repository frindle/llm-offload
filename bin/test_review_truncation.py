"""code-review-agent stage_review: after a TruncatedOutput on a multi-hunk batch, two consecutive
per-hunk TruncatedOutputs stop the rest of that change; any other failure still retries every hunk.

    python3 -m pytest -q test_review_truncation.py
"""
import os
import sys
from importlib.machinery import SourceFileLoader

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import darkbloom_chat as dbk

HERE = os.path.dirname(os.path.abspath(__file__))
cra = SourceFileLoader("cra_trunc", os.environ.get("CRA_SRC") or os.path.join(HERE, "code-review-agent.py")).load_module()

N = 6


def hunks():
    return [cra.Hunk("lib/x.py", f"@@ -{i},1 +{i},1 @@", [f"-    a{i} = 1", f"+    a{i} = 2"]) for i in range(1, N + 1)]


def stats():
    return {"review_parse_fail": 0, "quote_rejected": 0, "no_failure_scenario": 0}


class Fake:
    """chat_json answers: a list of 'trunc' | 'bad' (None) | dict; the last entry repeats."""
    def __init__(self, script):
        self.script, self.calls = list(script), []

    def chat_json(self, system, user, schema, *a, **k):
        self.calls.append(user.count("HUNK:"))
        item = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if item == "trunc":
            raise dbk.TruncatedOutput("darkbloom HTTP 422: cut off by max_tokens")
        return None if item == "bad" else item


def run(model, logs):
    cra.log = lambda m, *a, **k: logs.append(str(m))
    st = stats()
    cra.stage_review(model, hunks(), "intent", "ctx", "corpus", st, batch_chars=10**6)
    return st


def test_two_consecutive_truncations_stop_the_rest():
    logs = []
    m = Fake(["trunc"])
    st = run(m, logs)
    assert m.calls == [N, 1, 1]                       # batch, then 2 per-hunk calls, then stop
    assert [l for l in logs if "exceeds its token budget" in l] == [
        f"  model exceeds its token budget on this change -- skipping the remaining {N - 2} hunks"]
    assert st["review_parse_fail"] == 1            # every hunk failed -> the change counts as failed once


def test_failed_hunks_counted():
    logs = []
    m = Fake(["trunc", {"findings": []}, "trunc", "trunc"])   # batch trunc, h1 ok, h2 trunc, h3 trunc -> stop
    st = run(m, logs)
    assert m.calls == [N, 1, 1, 1]
    assert st["review_parse_fail"] == N - 1           # 5 hunks unreviewed
    assert any(f"skipping the remaining {N - 3} hunks" in l for l in logs)


def test_non_consecutive_truncations_keep_going():
    m = Fake(["trunc", "trunc", {"findings": []}, "trunc", {"findings": []}, "trunc", {"findings": []}])
    run(m, [])
    assert m.calls == [N] + [1] * N


def test_other_failure_still_retries_every_hunk():
    logs = []
    m = Fake(["bad"])
    st = run(m, logs)
    assert m.calls == [N] + [1] * N
    assert not any("exceeds its token budget" in l for l in logs)
    assert st["review_parse_fail"] >= 1


def test_other_failure_per_hunk_is_not_cut_short():
    m = Fake(["bad", "bad", "bad", {"findings": []}])
    st = run(m, [])
    assert m.calls == [N] + [1] * N
    assert st["review_parse_fail"] == 2               # h1, h2 failed; h3.. ok


def _trunc_model():
    class T:
        def chat_json(self, *a, **k):
            raise dbk.TruncatedOutput("darkbloom HTTP 422: cut off by max_tokens")
    return T()


def test_truncation_in_verify_is_unsure_not_an_exception():
    cra.log = lambda *a, **k: None
    f = {"quote": "x = 1", "claim": "c", "failure_scenario": "s", "hunk_text": "+x = 1", "path": "a.py"}
    st = {"verify_parse_fail": 0}
    out = cra.stage_verify(_trunc_model(), [f], "intent", st)
    assert out[0]["verdict"] == "UNSURE"
    assert st["verify_parse_fail"] == 1


def test_truncation_in_removals_and_diagnose_is_no_output():
    cra.log = lambda *a, **k: None
    h = cra.Hunk("lib/x.py", "@@ -1,1 +1,0 @@", ["-    raise ValueError('bad input here')"])
    st = stats()
    assert cra.stage_removals(_trunc_model(), [h], "intent", "ctx", "corpus", st) == []
    assert st["review_parse_fail"] == 1
    st = {"diagnose_parse_fail": 0, "quote_rejected": 0}
    assert cra.stage_diagnose(_trunc_model(), "sym", "x = 1\n", "ctx", st) == []
    assert st["diagnose_parse_fail"] == 1


def test_ceiling_with_list_of_parts_stays_below_ctx(monkeypatch):
    prof = {"ctx": 65536, "max_tokens": 32768}
    monkeypatch.setattr(dbk._mp, "get_profile", lambda *a, **k: dict(prof))
    huge = [{"type": "text", "text": "x" * 150000},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]
    est = (150000 + dbk.TRUNC_IMAGE_CHARS) // 3
    assert dbk.truncation_ceiling("m", "review", "", huge) == prof["ctx"] - est
    assert dbk.truncation_ceiling("m", "review", "", huge) < prof["ctx"]
    tiny = [{"type": "text", "text": "hi"}]
    assert dbk.truncation_ceiling("m", "review", "", tiny) > prof["ctx"] // 3
