#!/usr/bin/env python3
"""claude_api_stream: the result object is written intact, progress payloads hold only the id and numbers, no text from
the stream reaches a payload, progress is throttled to one per 15 s (fake clock), and no result line leaves the output
file empty. A made-up stream; no network."""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import claude_api_stream as s

SECRET = "SECRET-PROMPT-TEXT"
RESULT = {"type": "result", "subtype": "success", "is_error": False, "result": "final " + SECRET, "total_cost_usd": 0.5,
          "num_turns": 3, "usage": {"input_tokens": 10, "output_tokens": 20}}


def usage(i, o, r, c):
    return {"input_tokens": i, "output_tokens": o, "cache_read_input_tokens": r, "cache_creation_input_tokens": c}


def assistant(mid, blocks, u):
    return json.dumps({"type": "assistant", "message": {"id": mid, "role": "assistant", "content": blocks, "usage": u}})


def stream(with_result=True):
    lines = [json.dumps({"type": "system", "subtype": "init", "cwd": "/tmp/x", "tools": ["Read"], "prompt": SECRET}),
             assistant("m1", [{"type": "text", "text": SECRET}, {"type": "tool_use", "id": "t1", "name": "Read",
                                                                 "input": {"file_path": SECRET}}], usage(1, 2, 3, 4)),
             json.dumps({"type": "user", "message": {"role": "user", "content": [
                 {"type": "tool_result", "tool_use_id": "t1", "content": SECRET}]}}),
             "not json at all " + SECRET,
             assistant("m2", [{"type": "tool_use", "id": "t2", "name": "Bash", "input": {"command": SECRET}},
                              {"type": "tool_use", "id": "t3", "name": "Bash", "input": {"command": SECRET}}],
                       usage(10, 20, 30, 40)),
             assistant("m3", [{"type": "text", "text": SECRET}], usage(100, 200, 300, 400))]
    if with_result:
        lines.append(json.dumps(RESULT))
    return lines


class Clock:
    def __init__(self, ticks):
        self.ticks = list(ticks)

    def __call__(self):
        return self.ticks.pop(0) if len(self.ticks) > 1 else self.ticks[0]


class StreamTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.out = os.path.join(self.dir.name, "result.json")
        self.posts = []

    def tearDown(self):
        self.dir.cleanup()

    def run_stream(self, lines, ticks):
        return s.process(lines, "run-a", self.out, post=lambda *a: self.posts.append(a), clock=Clock(ticks))

    def test_result_written_intact(self):
        self.run_stream(stream(), [0])
        self.assertEqual(json.load(open(self.out)), RESULT)

    def test_counts(self):
        turns, tokens, tools = self.run_stream(stream(), [0])
        self.assertEqual((turns, tools), (3, 3))
        self.assertEqual(tokens, 10 + 100 + 1000)

    def test_payloads_numbers_only_no_text(self):
        # clock: start 0, then 16 s at m1, 20 s at m2 (throttled), 40 s at m3
        self.run_stream(stream(), [0, 16, 20, 40])
        self.assertTrue(self.posts)
        for p in self.posts:
            self.assertEqual(p[0], "run-a")
            self.assertTrue(all(isinstance(v, int) for v in p[1:]), p)
            self.assertNotIn(SECRET, json.dumps(p))

    def test_throttle_one_per_15s(self):
        self.run_stream(stream(), [0, 16, 20, 40])
        self.assertEqual([p[4] for p in self.posts], [16, 40])
        self.assertEqual(self.posts[0][1:4], (1, 10, 1))        # turns, tokens, tool_uses after m1
        self.run_stream(stream(), [0, 1, 2, 3])
        self.assertEqual(self.posts, self.posts[:2])            # nothing new inside 15 s

    def test_reporter_command_carries_numbers_only(self):
        sent = []
        real = s.subprocess.Popen
        s.subprocess.Popen = lambda cmd, **kw: sent.append(cmd) or type("P", (), {"poll": lambda self: 0})()
        try:
            s.post_progress("run-a", 3, 99, 2, 40, _spawned=[])
        finally:
            s.subprocess.Popen = real
        self.assertEqual(sent[0][2:], ["progress", "run-a", "3", "99", "2", "40"])

    def test_no_result_line_leaves_empty_file(self):
        self.run_stream(stream(with_result=False), [0])
        self.assertEqual(open(self.out).read(), "")

    def test_garbage_lines_never_fail(self):
        self.run_stream(["", "[]", "{", json.dumps({"type": "assistant", "message": "x"})], [0])
        self.assertEqual(open(self.out).read(), "")

    def test_heartbeat_posts_while_no_line_arrives(self):
        import time

        def slow():
            yield assistant("m1", [{"type": "text", "text": SECRET}], usage(1, 2, 3, 4))
            time.sleep(1.6)                                    # nothing on the stream for a while
            yield json.dumps(RESULT)
        n = s.process(slow(), "run-a", self.out, post=lambda *a: self.posts.append(a), heartbeat_s=0.5)
        self.assertEqual(n[0], 1)
        beats = [p for p in self.posts if p[1:4] == (1, 10, 0)]
        self.assertGreaterEqual(len(beats), 2, self.posts)      # the held-up gap still produced progress events
        self.assertNotIn(SECRET, json.dumps(self.posts))
        self.assertEqual(s.HEARTBEAT_S, 60)

    def test_error_keeps_draining_and_exits_zero(self):
        import subprocess
        script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "claude_api_stream.py")
        bad = os.path.join(self.dir.name, "no-such-dir", "result.json")        # unwritable result path
        data = ("\n".join(stream()) + "\n").encode() * 2000                    # far more than one pipe buffer
        p = subprocess.run([sys.executable, script, "run-a", bad], input=data, capture_output=True, timeout=60)
        self.assertEqual(p.returncode, 0)
        self.assertEqual(len(p.stderr.strip().splitlines()), 1)
        self.assertNotIn(SECRET.encode(), p.stderr)


if __name__ == "__main__":
    unittest.main()
