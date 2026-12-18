#!/usr/bin/env python3
"""OCR lane: submit -> claim -> result, deadline drop, drain refusal, nothing written to disk.
Run on claude-sandbox (never on the Mac):  python3 -m unittest test_ocr_lane -v
Uses a stub handler over a real socket; the last class also drives the queue API's own Handler when ollama-queue-api.py
already has the ocr_lane hook (ocr_lane_api_hook.patch), else it is skipped. Photos and codes below are synthetic."""
import builtins
import http.server
import importlib.util
import json
import os
import socketserver
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import ocr_lane  # noqa: E402

OCR_TOKEN = "test-ocr-token-not-real-0000"
os.environ["QUEUE_OCR_TOKEN"] = OCR_TOKEN
os.environ.pop("QUEUE_OCR_TOKEN_FILE", None)
PHOTO = b"SYNTHETIC-PHOTO-BYTES-0001"
ANSWER = json.dumps({"ok": True, "candidates": [{"pin": "TESTCODE0000FAKE"}]}).encode()


class Stub(http.server.BaseHTTPRequestHandler):
    """Just enough Handler for ocr_lane.handle (which checks its own scoped token)."""
    drain = False

    def log_message(self, *a):
        pass

    def _refuse_unread(self, msg, status):
        out = json.dumps({"ok": False, "error": msg}).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def _drain_refuse(self):
        self._refuse_unread("draining", 503)

    def do_POST(self):
        ocr_lane.handle(self, lambda: Stub.drain, self._drain_refuse, lane=self.server.lane)


class Srv(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def post(base, path, body=b"x", headers=None, timeout=10):
    headers = dict(headers or {})
    headers.setdefault("Authorization", "Bearer " + OCR_TOKEN)
    req = urllib.request.Request(base + path, data=body, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read(), r.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers


def ms_from_now(s):
    return str(int((time.time() + s) * 1000))


class LaneTests(unittest.TestCase):
    def setUp(self):
        Stub.drain = False
        self.srv = Srv(("127.0.0.1", 0), Stub)
        self.srv.lane = ocr_lane.OcrLane()
        self.base = "http://127.0.0.1:%d" % self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()

    def caller(self, path, deadline_s, out, query=""):
        out.append(post(self.base, path + query, PHOTO, {"X-OCR-Deadline": ms_from_now(deadline_s),
                                                         "Content-Type": "multipart/form-data; boundary=zz"}, 30))

    def test_submit_claim_result_roundtrip(self):
        out = []
        t = threading.Thread(target=self.caller, args=("/api/ocr", 20, out, "?variants=a"))
        t.start()
        st, body, hd = post(self.base, "/api/ocr/claim")
        self.assertEqual((st, body), (200, PHOTO))
        self.assertEqual((hd["X-OCR-Kind"], hd["X-OCR-Query"]), ("ocr", "variants=a"))
        self.assertTrue(hd["Content-Type"].startswith("multipart/form-data"))
        st, _, _ = post(self.base, "/api/ocr/%s/result" % hd["X-OCR-Job"], ANSWER, {"X-OCR-Status": "200"})
        self.assertEqual(st, 200)
        t.join(5)
        self.assertEqual((out[0][0], out[0][1]), (200, ANSWER))
        self.assertEqual(post(self.base, "/api/ocr/%s/result" % hd["X-OCR-Job"], ANSWER, {"X-OCR-Status": "200"})[0], 404)

    def test_stats_counts_and_seconds_only(self):
        lane = self.srv.lane
        s = lane.stats()
        self.assertEqual((s["waiting"], s["reading_s"], s["worker_seen_s_ago"]), (0, [], None))
        out = []
        t = threading.Thread(target=self.caller, args=("/api/ocr", 20, out))
        t.start()
        st, body, hd = post(self.base, "/api/ocr/claim")
        self.assertEqual(st, 200)
        s = lane.stats()
        self.assertEqual((s["waiting"], len(s["reading_s"])), (0, 1))
        self.assertIsNotNone(s["worker_seen_s_ago"])
        post(self.base, "/api/ocr/%s/result" % hd["X-OCR-Job"], ANSWER, {"X-OCR-Status": "200"})
        t.join(5)
        s = lane.stats()
        self.assertEqual((s["reading_s"], s["hour"]["ok"]), ([], 1))
        self.assertIsNotNone(s["avg_read_s"])
        blob = repr(s)
        for secret in (hd["X-OCR-Job"], ANSWER.decode(errors="replace"), PHOTO.decode(errors="replace")):
            self.assertNotIn(secret, blob)
        late = []
        self.caller("/api/ocr", 0.3, late)          # nobody claims it: the caller's deadline passes
        self.assertEqual(late[0][0], 504)
        self.assertEqual(lane.stats()["hour"]["timeout"], 1)

    def test_worker_status_is_relayed_and_orient_kind(self):
        out = []
        t = threading.Thread(target=self.caller, args=("/api/ocr/orient", 20, out))
        t.start()
        _, _, hd = post(self.base, "/api/ocr/claim")
        self.assertEqual(hd["X-OCR-Kind"], "orient")
        post(self.base, "/api/ocr/%s/result" % hd["X-OCR-Job"], b'{"ok": false}', {"X-OCR-Status": "504"})
        t.join(5)
        self.assertEqual((out[0][0], out[0][1]), (504, b'{"ok": false}'))

    def test_fifo(self):
        outs = [[], []]
        ts = []
        for i in range(2):
            ts.append(threading.Thread(target=self.caller, args=("/api/ocr", 20, outs[i], "?n=%d" % i)))
            ts[-1].start()
            time.sleep(0.3)
        qs = [post(self.base, "/api/ocr/claim")[2]["X-OCR-Query"] for _ in range(2)]
        self.assertEqual(qs, ["n=0", "n=1"])

    def test_deadline_passes_gives_504_and_nothing_to_claim(self):
        out = []
        t = threading.Thread(target=self.caller, args=("/api/ocr", 1, out))
        t.start()
        t.join(10)
        self.assertEqual(out[0][0], 504)
        self.assertEqual(json.loads(out[0][1])["ok"], False)
        self.assertEqual(len(self.srv.lane._jobs), 0)

    def test_expired_job_is_dropped_not_handed_out(self):
        lane = ocr_lane.OcrLane()
        lane._fifo.append(ocr_lane.Job("ocr", "", "", PHOTO, time.time() - 1))
        self.assertIsNone(lane.claim(0.2))
        self.assertEqual(len(lane._fifo), 0)

    def test_drain_refuses_waiting_caller(self):
        out = []
        t = threading.Thread(target=self.caller, args=("/api/ocr", 30, out))
        t.start()
        time.sleep(0.5)
        Stub.drain = True
        t.join(8)
        self.assertEqual(out[0][0], 503)
        self.assertEqual(len(self.srv.lane._jobs), 0)

    def test_no_image_and_bad_status(self):
        self.assertEqual(post(self.base, "/api/ocr", b"")[0], 400)
        self.assertEqual(post(self.base, "/api/ocr/%s/result" % ("a" * 32), b"{}", {"X-OCR-Status": "x"})[0], 400)
        self.assertEqual(post(self.base, "/api/ocr/nope")[0], 404)

    def test_bodies_dropped_and_nothing_written(self):
        real_open, writes = builtins.open, []

        def spy(f, mode="r", *a, **k):
            if any(c in mode for c in "wax+"):
                writes.append(f)
            return real_open(f, mode, *a, **k)

        builtins.open = spy
        try:
            out = []
            t = threading.Thread(target=self.caller, args=("/api/ocr", 20, out))
            t.start()
            _, _, hd = post(self.base, "/api/ocr/claim")
            jobs = list(self.srv.lane._jobs.values())
            self.assertTrue(all(j.body is None for j in jobs))      # the worker holds the only copy
            post(self.base, "/api/ocr/%s/result" % hd["X-OCR-Job"], ANSWER, {"X-OCR-Status": "200"})
            t.join(5)
        finally:
            builtins.open = real_open
        self.assertEqual(writes, [])
        self.assertEqual(len(self.srv.lane._jobs), 0)


class AuthTests(unittest.TestCase):
    def test_scoped_token(self):
        self.assertIsNone(ocr_lane.auth_refusal({"Authorization": "Bearer " + OCR_TOKEN}))
        self.assertEqual(ocr_lane.auth_refusal({"Authorization": "Bearer wrong-token-0000000000000"})[0], 401)
        self.assertEqual(ocr_lane.auth_refusal({})[0], 401)
        self.assertEqual(ocr_lane.auth_refusal({"Authorization": "Bearer x"}, tok="")[0], 503)   # off: no token
        old = os.environ["QUEUE_OCR_TOKEN"]
        try:
            os.environ["QUEUE_OCR_TOKEN"] = "short"
            self.assertEqual(ocr_lane.token(), "")                       # too short to count: lane off
        finally:
            os.environ["QUEUE_OCR_TOKEN"] = old


def _api():
    p = os.path.join(HERE, "ollama-queue-api.py")
    if "ocr_lane" not in open(p).read():
        return None
    os.environ.setdefault("OLLAMA_QUEUE_NO_NOTIFY", "1")
    spec = importlib.util.spec_from_file_location("oqa_ocr", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class ApiHookTests(unittest.TestCase):
    """Through the real Handler: bearer token, drain gate, slot pool."""

    @classmethod
    def setUpClass(cls):
        cls.api = _api()
        if cls.api is None:
            raise unittest.SkipTest("ollama-queue-api.py has no ocr_lane hook")

    def test_pool_and_gate(self):
        a = self.api
        self.assertIs(a._pick_slot("/api/ocr/claim"), ocr_lane.SLOTS)
        ocr_lane.SLOTS.release()
        self.assertIn("/api/ocr", ocr_lane.GATED_PATHS)

    def test_token_required_then_roundtrip(self):
        a = self.api
        a._queue_api_token = lambda: "test-token-not-real"
        srv = a.ThreadingServer(("127.0.0.1", 0), a.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % srv.server_address[1]
        try:
            # the queue's own token never opens the OCR lane, even from loopback
            self.assertEqual(post(base, "/api/ocr/claim", b"", {"Authorization": "Bearer test-token-not-real"})[0], 401)
            self.assertEqual(post(base, "/api/ocr/claim", b"", {"X-Forwarded-For": "203.0.113.5",
                                                                 "Authorization": "Bearer nope"})[0], 401)
            out = []
            h = {"X-OCR-Deadline": ms_from_now(20)}
            t = threading.Thread(target=lambda: out.append(post(base, "/api/ocr", PHOTO, h, 30)))
            t.start()
            st, body, hd = post(base, "/api/ocr/claim", b"")
            self.assertEqual((st, body), (200, PHOTO))
            post(base, "/api/ocr/%s/result" % hd["X-OCR-Job"], ANSWER, {"X-OCR-Status": "200"})
            t.join(5)
            self.assertEqual(out[0][:2], (200, ANSWER))
        finally:
            srv.shutdown()


if __name__ == "__main__":
    unittest.main()
