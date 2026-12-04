#!/usr/bin/env python3
"""claude_api_report.py admit: exit 0 admit, 75 wait, 3 refuse (reason on stderr), and exit 0 with a stderr note when the
queue is unreachable or answers an error (fail open). A fake queue on 127.0.0.1; made-up ids and numbers."""
import contextlib
import io
import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import claude_api_report as r

GOT = []
ARGS = ["ca-20261203153000-1", "run-a", "model-x", "2", "200", "10.5"]


class H(BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n))
        GOT.append(body)
        rid = body.get("name")
        if rid == "boom":
            self.send_response(500)
            self.end_headers()
            self.wfile.write(b"oops")
            return
        if rid == "junk":
            ans = b"not json"
        else:
            d = {"admit": ("slot free", 0), "wait": ("3 of 3 slots in use", 3), "refuse": ("month cap: over", 3)}[rid]
            ans = json.dumps({"decision": rid, "why": d[0], "running": d[1], "max_running": 3}).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(ans)

    def log_message(self, *a):
        pass


class AdmitTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = HTTPServer(("127.0.0.1", 0), H)
        cls.base = "http://127.0.0.1:%d" % cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def ask(self, name, base=None):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = r.admit([ARGS[0], name] + ARGS[2:], base or self.base, {})
        return rc, err.getvalue()

    def test_admit(self):
        GOT.clear()
        rc, err = self.ask("admit")
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(GOT[0], {"event": "admit", "id": ARGS[0], "name": "admit", "model": "model-x",
                                  "budget_usd": 2.0, "cap_usd": 200.0, "month_spent_usd": 10.5})

    def test_wait(self):
        rc, err = self.ask("wait")
        self.assertEqual(rc, 75)
        self.assertIn("3 of 3 slots in use", err)

    def test_refuse(self):
        rc, err = self.ask("refuse")
        self.assertEqual(rc, 3)
        self.assertIn("month cap", err)

    def test_unreachable_fails_open(self):
        rc, err = self.ask("admit", "http://127.0.0.1:1")
        self.assertEqual(rc, 0)
        self.assertIn("going ahead", err)

    def test_http_error_fails_open(self):
        rc, err = self.ask("boom")
        self.assertEqual(rc, 0)
        self.assertIn("going ahead", err)

    def test_garbage_answer_fails_open(self):
        rc, err = self.ask("junk")
        self.assertEqual(rc, 0)
        self.assertIn("going ahead", err)

    def test_too_few_arguments_fail_open(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(r.admit(["only-id"], self.base, {}), 0)


class SpoolFlushTest(unittest.TestCase):
    """An admission sends the spool first, so a spooled "end" frees its slot even if no later report is made."""

    def test_admit_flushes_spool_before_posting(self):
        import tempfile
        from pathlib import Path
        seen = []

        class Rec(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
                seen.append(body.get("event") or body.get("state"))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"decision": "admit", "why": "slot free"}).encode())

            def log_message(self, *a):
                pass
        srv = HTTPServer(("127.0.0.1", 0), Rec)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        d = tempfile.mkdtemp()
        os.environ["CLAUDE_API_STATE"] = d
        try:
            sp = Path(d) / "queue-spool.jsonl"
            sp.write_text(json.dumps({"id": "ca-20261203000000-1", "state": "done", "source": "claude-api"}) + "\n")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = r.admit(ARGS, "http://127.0.0.1:%d" % srv.server_address[1], {})
            self.assertEqual(rc, 0)
            self.assertEqual(seen, ["done", "admit"])             # the spooled end went first
            self.assertEqual(sp.read_text(), "")                  # and left the spool
        finally:
            srv.shutdown()
            srv.server_close()
            del os.environ["CLAUDE_API_STATE"]

    def test_unreachable_queue_keeps_spool_and_stays_quick(self):
        import tempfile
        import time
        from pathlib import Path
        d = tempfile.mkdtemp()
        os.environ["CLAUDE_API_STATE"] = d
        try:
            sp = Path(d) / "queue-spool.jsonl"
            line = json.dumps({"id": "ca-20261203000000-1", "state": "done"}) + "\n"
            sp.write_text(line)
            t = time.monotonic()
            with contextlib.redirect_stderr(io.StringIO()):
                rc = r.admit(ARGS, "http://127.0.0.1:1", {})     # nothing listens: fail open
            self.assertEqual(rc, 0)
            self.assertEqual(sp.read_text(), line)
            self.assertLess(time.monotonic() - t, r.FLUSH_BUDGET_S + 5)
        finally:
            del os.environ["CLAUDE_API_STATE"]


if __name__ == "__main__":
    unittest.main()
