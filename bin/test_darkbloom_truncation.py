"""darkbloom_chat.chat(): a 422 "cut off by max_tokens" gets a real budget raise, no temperature
retry, and a TruncatedOutput at the ceiling. A fake Darkbloom on 127.0.0.1 answers from a script;
the key/base come from patched helpers, so no real endpoint or key file is touched.

    python3 -m pytest -q test_darkbloom_truncation.py
"""
import http.server
import json
import os
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import darkbloom_chat as dbk

TRUNC = ('{"error":"The output was cut off by max_tokens before the structured (response_format) '
         'answer was complete. Raise max_tokens or lower the reasoning effort, and retry."}')
INTERNAL = '{"error":"Internal inference failure."}'
SCHEMA = {"type": "object", "properties": {"findings": {"type": "array"}}, "required": ["findings"]}
GOOD = '{"findings": []}'
MODEL = "unprofiled-model-for-test"     # no profile entry -> fallback: max_tokens 8192, ctx 16384


def ok(content, finish="stop"):
    return (200, json.dumps({"choices": [{"message": {"content": content}, "finish_reason": finish}],
                             "usage": {"prompt_tokens": 1, "completion_tokens": 1}}))


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setitem(dbk.STATS, "truncated", 0)   # one run per test
    state = {"script": [], "seen": []}

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state["seen"].append({"max_tokens": body.get("max_tokens"), "effort": body.get("reasoning_effort"),
                                  "temperature": body.get("temperature"),
                                  "schema": "response_format" in body})
            code, text = state["script"].pop(0)
            self.send_response(code)
            self.end_headers()
            self.wfile.write(text.encode())

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    monkeypatch.setattr(dbk, "base_url", lambda: f"http://127.0.0.1:{srv.server_port}")
    monkeypatch.setattr(dbk, "_record", lambda: {"api_key": "test-key"})
    yield state
    srv.shutdown()
    srv.server_close()


def run(fake, script, user="u" * 3000, model=MODEL, **kw):
    fake["script"][:] = script
    return dbk.chat("h", model, "s", user, schema=SCHEMA, **kw)


def test_budget_raised_x4_and_capped_by_ctx(fake):
    # prompt estimate 1000 tokens -> ceiling 16384-1000 = 15384 (< 4 x 8192)
    content, _ = run(fake, [(422, TRUNC), ok(GOOD)])
    assert content == GOOD
    assert [s["max_tokens"] for s in fake["seen"]] == [8192, 15384]
    assert [s["schema"] for s in fake["seen"]] == [True, True]


def test_budget_x4_when_room_and_bounded_by_context(fake, monkeypatch):
    real = dbk._mp.get_profile

    def prof(model, role="author", lane=None, data=None):
        p = dict(real(model, role, lane, data))
        p.update(ctx=500000, max_tokens=3000)
        return p
    monkeypatch.setattr(dbk._mp, "get_profile", prof)
    run(fake, [(422, TRUNC), ok(GOOD)])
    assert [s["max_tokens"] for s in fake["seen"]] == [3000, 12000]
    fake["seen"].clear()
    monkeypatch.setattr(dbk._mp, "get_profile", lambda *a, **k: dict(prof(*a, **k), max_tokens=20000))
    run(fake, [(422, TRUNC), ok(GOOD)])
    assert [s["max_tokens"] for s in fake["seen"]] == [20000, 80000]     # 4x: above 32768 when ctx has room
    fake["seen"].clear()
    monkeypatch.setattr(dbk._mp, "get_profile", lambda *a, **k: dict(prof(*a, **k), max_tokens=20000, ctx=40000))
    run(fake, [(422, TRUNC), ok(GOOD)])
    got = [s["max_tokens"] for s in fake["seen"]]
    assert got[0] == 20000 and 20000 < got[1] <= 40000                    # never past the context window


def test_still_truncated_at_raised_budget_raises_truncated_output(fake):
    with pytest.raises(dbk.TruncatedOutput) as ei:
        run(fake, [(422, TRUNC), (422, TRUNC)])
    assert isinstance(ei.value, RuntimeError)
    assert len(fake["seen"]) == 2          # no third rung, no temperature retry


def test_no_room_to_raise_raises_at_once(fake):
    with pytest.raises(dbk.TruncatedOutput):
        run(fake, [(422, TRUNC)], user="u" * 45000)     # ceiling ~1400 < the 8192 already asked
    assert len(fake["seen"]) == 1


def test_no_temperature_retry_after_truncation(fake):
    bad = ok("not json at all", "length")
    # strict truncated, relaxed refused for another reason, none-rung answer unusable
    with pytest.raises(dbk.TruncatedOutput):
        run(fake, [(422, TRUNC), (422, INTERNAL), bad])
    assert len(fake["seen"]) == 3
    assert fake["seen"][2]["max_tokens"] == 15384


def test_unusable_answer_without_truncation_still_retries_at_temperature(fake):
    # Control: the same shape with no truncation keeps the temperature>0 retry.
    with pytest.raises(RuntimeError) as ei:
        run(fake, [(422, INTERNAL), (422, INTERNAL), ok("not json", "stop"), ok("still not json", "stop")])
    assert not isinstance(ei.value, dbk.TruncatedOutput)
    assert str(ei.value).startswith("darkbloom: schema rungs exhausted")
    assert len(fake["seen"]) == 4
    assert fake["seen"][3]["temperature"] >= dbk.RETRY_TEMPERATURE


def test_other_422_is_unchanged(fake):
    content, _ = run(fake, [(422, INTERNAL), ok(GOOD)])
    assert content == GOOD
    assert [s["max_tokens"] for s in fake["seen"]] == [8192, 16384]      # the old x2 on relaxed
    fake["seen"].clear()
    with pytest.raises(RuntimeError) as ei:
        run(fake, [(422, INTERNAL)] * 3)
    assert not isinstance(ei.value, dbk.TruncatedOutput)
    assert str(ei.value).startswith("darkbloom HTTP 422")
    assert len(fake["seen"]) == 3


def test_is_truncation_422():
    assert dbk.is_truncation_422(422, TRUNC)
    assert not dbk.is_truncation_422(422, INTERNAL)
    assert not dbk.is_truncation_422(500, TRUNC)


def test_truncation_on_the_last_rung_raises(fake):
    # "none" is the only rung: there is no later rung to carry a bigger budget
    with pytest.raises(dbk.TruncatedOutput):
        run(fake, [(422, TRUNC)], schema_start="none")
    assert len(fake["seen"]) == 1


def test_real_profile_budget_really_raised(fake):
    # qwen3.6-35b-a3b: profile max_tokens 32768, ctx 131072 -> the retry must exceed 32768
    # and stay inside ctx minus the prompt estimate (1000 tokens here).
    fake["script"][:] = [(422, TRUNC), ok(GOOD)]
    dbk.chat("h", "qwen3.6-35b-a3b", "s", "u" * 3000, schema=SCHEMA)
    first, second = [s["max_tokens"] for s in fake["seen"]]
    assert first == 32768
    assert 32768 < second <= 131072 - 1000


def test_stop_finish_after_truncation_still_gets_temperature_retry(fake):
    # strict truncated, relaxed refused, none-rung answer is "stop" but fails the schema
    with pytest.raises(RuntimeError) as ei:
        run(fake, [(422, TRUNC), (422, INTERNAL), ok("not json", "stop"), ok("still not json", "stop")])
    assert not isinstance(ei.value, dbk.TruncatedOutput)
    assert len(fake["seen"]) == 4
    assert fake["seen"][3]["temperature"] >= dbk.RETRY_TEMPERATURE


def test_length_finish_without_422_truncation_keeps_retry(fake):
    # no 422 truncation seen: a "length" finish still gets the repetition-penalty retry
    content, _ = run(fake, [(422, INTERNAL), (422, INTERNAL), ok("not json", "length"), ok(GOOD)])
    assert content == GOOD
    assert len(fake["seen"]) == 4


def test_truncation_effort_retries_same_rung_at_lower_effort_same_budget(fake, monkeypatch):
    # Inkling-style profile: low effort, a truncated reply retries strict at none, never a raised budget.
    real = dbk._mp.get_profile

    def prof(model, role="author", lane=None, data=None):
        p = dict(real(model, role, lane, data))
        p.update(reasoning_effort="low", truncation_effort="none")
        return p
    monkeypatch.setattr(dbk._mp, "get_profile", prof)
    content, _ = run(fake, [(422, TRUNC), ok(GOOD)])
    assert content == GOOD
    assert [(s["max_tokens"], s["effort"], s["schema"]) for s in fake["seen"]] == [(8192, "low", True), (8192, "none", True)]


def test_truncation_effort_second_cut_is_final(fake, monkeypatch):
    real = dbk._mp.get_profile
    monkeypatch.setattr(dbk._mp, "get_profile",
                        lambda m, role="author", lane=None, data=None: dict(real(m, role, lane, data), truncation_effort="none"))
    with pytest.raises(dbk.TruncatedOutput):
        run(fake, [(422, TRUNC), (422, TRUNC)])
    assert [(s["max_tokens"], s["effort"]) for s in fake["seen"]] == [(8192, None), (8192, "none")]


def test_inkling_review_profile_sends_low_and_steps_to_none():
    f = dbk._mp.build_request_fields("thinkingmachines/Inkling-2-Mini", "review", "openai")
    assert f["reasoning_effort"] == "low" and f["max_tokens"] == 16384
    assert dbk._mp.get_profile("thinkingmachines/Inkling-2-Mini", "review")["truncation_effort"] == "none"
    assert "reasoning_effort" not in dbk._mp.build_request_fields("gemma-4-26b-qat-4bit", "review", "openai")


CLUSTER = "glm-5.3-flash"


def sse(content, finish="stop", n=3):
    parts = [{"choices": [{"delta": {"reasoning_content": "hmm"}}]}] * n + [
        {"choices": [{"delta": {"content": content}, "finish_reason": finish}], "usage": {"completion_tokens": n}}]
    return (200, ": keep-alive\n\n" + "".join("data: " + json.dumps(p) + "\n\n" for p in parts) + "data: [DONE]\n\n")


def test_cluster_answer_is_streamed_and_read_like_a_plain_one(fake):
    assert run(fake, [sse(GOOD)], model=CLUSTER, reasoning_effort="high") == (GOOD, "stop")


def test_cluster_cut_off_asks_again_at_low_effort_with_the_same_room(fake):
    assert run(fake, [sse("", "length"), sse(GOOD)], model=CLUSTER, reasoning_effort="high") == (GOOD, "stop")
    assert [(s["effort"], s["max_tokens"]) for s in fake["seen"]] == [("high", 16384), ("low", 16384)]


def test_a_run_that_keeps_overrunning_is_stopped(fake):
    dbk.STATS["truncated"] = dbk.MAX_OVERRUNS - 1
    with pytest.raises(RuntimeError, match="stopped: looping, 3 answers"):
        run(fake, [sse("", "length")], model=CLUSTER, reasoning_effort="high")


def test_keep_alives_without_words_end_the_answer_as_stuck():
    now = iter([0, 1, 2, 700, 701])
    with pytest.raises(ConnectionError, match="stuck"):
        dbk._read_stream([b'data: {"choices":[{"delta":{"reasoning_content":"x"}}]}', b": keep-alive", b": keep-alive"], clock=lambda: next(now))


def test_the_models_own_words_reach_the_log_behind_a_bar(capsys):
    d = lambda **k: b"data: " + json.dumps({"choices": [{"delta": k}]}).encode()
    lines = [d(reasoning_content="Wait,"), d(reasoning_content=" FAIL: no\nActually"), d(reasoning_content=" fine " + "w " * 90),
             d(content='{"a":'), d(content="1}"), b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}', b"data: [DONE]"]
    got = dbk._read_stream(lines)
    out = capsys.readouterr().out.splitlines()
    assert got["choices"][0]["message"]["content"] == '{"a":1}'          # thinking never leaks into the answer
    assert out[:3] == ["  [model] thinking:", "  | Wait, FAIL: no", "  | Actually fine " + "w " * 89 + "w"]
    assert out[-2:] == ["  [model] answer:", '  | {"a":1}']


def test_cluster_stream_that_dies_midway_is_an_error_not_an_empty_answer(fake):
    with pytest.raises(RuntimeError, match="before the answer was complete"):
        run(fake, [(200, 'data: {"choices": [{"delta": {"content": "{"}}]}\n\n')], model=CLUSTER)


def test_long_thought_prints_a_line_a_minute(capsys):
    now = iter(range(0, 10000, 31))
    lines = [b'data: {"choices": [{"delta": {"reasoning_content": "x"}}]}\n'] * 6 + [
        b'data: {"choices": [{"delta": {"content": "y"}, "finish_reason": "stop"}]}\n']
    assert dbk._read_stream(lines, clock=lambda: next(now))["choices"][0]["message"]["content"] == "y"
    assert "still thinking: about" in capsys.readouterr().out
