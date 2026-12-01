#!/usr/bin/env python3
"""claude_api_report: event shape (no text beyond names, failures marked), spool when the queue is down, spool sent
first and in order once it is back, spool bounded. A local stand-in queue; made-up ids and numbers."""
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import claude_api_report as r

GOT = []


class H(BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n))
        GOT.append((self.headers.get("Authorization"), body))
        self.send_response(400 if body.get("id") == "bad" else 401 if body.get("id") == "noauth" else 200)
        self.end_headers()
        self.wfile.write(b'{"ok":true}')

    def log_message(self, *a):
        pass


class T(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = "http://127.0.0.1:%d" % cls.srv.server_address[1]

    def setUp(self):
        GOT.clear()
        self.spool = Path(tempfile.mkdtemp()) / "queue-spool.jsonl"

    def test_start_event(self):
        ev = r.build_event(["start", "ca-1-2", "plex-review", "claude-sonnet-5-5", "2", "200", "31.5"])
        self.assertEqual(ev, {"id": "ca-1-2", "name": "plex-review", "model": "claude-sonnet-5-5", "source": "claude-api",
                              "state": "running", "budget_usd": 2.0, "cap_usd": 200.0, "month_spent_usd": 31.5})

    def test_end_event_numbers_only(self):
        meta = {"cost": 0.42, "duration_ms": 9000, "num_turns": 3, "is_error": False, "result": "SECRET REPLY",
                "usage": {"input_tokens": 1200, "output_tokens": 80, "cache_read_input_tokens": 500,
                          "cache_creation_input_tokens": True}}
        ev = r.build_event(["end", "ca-1-2", "n", "m", "2", "200", "32", "0", json.dumps(meta)])
        self.assertEqual(ev["state"], "done")
        self.assertEqual((ev["cost_usd"], ev["input_tokens"], ev["output_tokens"], ev["cache_read_tokens"], ev["turns"]),
                         (0.42, 1200, 80, 500, 3))
        self.assertNotIn("cache_write_tokens", ev)
        self.assertNotIn("SECRET", json.dumps(ev))

    def test_failures(self):
        self.assertEqual(r.build_event(["end", "ca-1-2", "n", "m", "2", "200", "1", "3", "{}"])["error"], "exit code 3")
        ev = r.build_event(["end", "ca-1-2", "n", "m", "2", "200", "1", "0",
                            json.dumps({"is_error": True, "subtype": "error_max_budget_usd"})])
        self.assertEqual((ev["state"], ev["error"]), ("failed", "error_max_budget_usd"))
        self.assertEqual(r.build_event(["end", "ca-1-2", "n", "m", "x", "y", "z", "0", "not json"])["state"], "done")
        self.assertIsNone(r.build_event(["start", "too", "few"]))

    def test_spools_when_down_then_sends_in_order(self):
        down = "http://127.0.0.1:9"
        for i in range(3):
            self.assertEqual(r.report({"id": "ca-%d-x" % i, "state": "running"}, down, {}, path=self.spool), 0)
        self.assertEqual(len(self.spool.read_text().splitlines()), 3)
        self.assertEqual(r.report({"id": "ca-9-x", "state": "done"}, self.base, {"Authorization": "Bearer t"}, path=self.spool), 4)
        self.assertEqual([g[1]["id"] for g in GOT], ["ca-0-x", "ca-1-x", "ca-2-x", "ca-9-x"])
        self.assertEqual(GOT[0][0], "Bearer t")
        self.assertEqual(self.spool.read_text(), "")

    def test_refused_for_good_is_dropped_auth_refusal_kept(self):
        r.report({"id": "bad", "state": "done"}, "http://127.0.0.1:9", {}, path=self.spool)
        self.assertEqual(r.report({"id": "ca-2-x", "state": "done"}, self.base, {}, path=self.spool), 2)
        self.assertEqual(self.spool.read_text(), "")
        self.assertEqual(r.report({"id": "noauth", "state": "done"}, self.base, {}, path=self.spool), 0)
        self.assertEqual(len(self.spool.read_text().splitlines()), 1)

    def test_spool_bounded(self):
        old = r.SPOOL_MAX
        r.SPOOL_MAX = 5
        try:
            for i in range(9):
                r.report({"id": "ca-%d-x" % i, "state": "running"}, "http://127.0.0.1:9", {}, path=self.spool)
        finally:
            r.SPOOL_MAX = old
        kept = [json.loads(x)["id"] for x in self.spool.read_text().splitlines()]
        self.assertEqual(kept, ["ca-4-x", "ca-5-x", "ca-6-x", "ca-7-x", "ca-8-x"])

    def test_bad_args_never_fail(self):
        self.assertEqual(r.main(["bogus"]), 0)


if __name__ == "__main__":
    unittest.main()
