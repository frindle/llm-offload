"""notify-operator.py: the bloom-ledger /v1/notify relay comes first, with this Mac's ledger token, LAN only."""
import importlib.util
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("notify_operator_t", HERE / "notify-operator.py")
N = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(N)

TOKEN = "tok-" + "x" * 20


class _Server:
    """A real local HTTP server: answers every POST with `code` (and `location` for a redirect), records requests."""

    def __init__(self, code=200, location=None):
        seen = self.seen = []

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                seen.append({"path": self.path, "auth": self.headers.get("Authorization"),
                             "body": json.loads(self.rfile.read(n) or b"{}")})
                self.send_response(code)
                if location:
                    self.send_header("Location", location)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *a):
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), H)
        self.url = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def _home(d, url, mid="mac-1"):
    Path(d, "ledger.json").write_text(json.dumps({"ingest_url": url, "machine_id": mid, "server_id": "s"}))
    return d


class LanUrl(unittest.TestCase):
    def test_only_lan_literals(self):
        for ok in ("http://127.0.0.1:8787", "http://localhost:8787", "http://203.0.113.148:8787", "https://192.0.2.218",
                   "http://203.0.113.122:8787", "http://[::1]:8787"):
            self.assertTrue(N._lan_url(ok), ok)
        for bad in ("http://example.com:8787", "ftp://203.0.113.148", "http://user:pw@203.0.113.148", "", "not a url",
                    "http://100.128.0.1"):
            self.assertFalse(N._lan_url(bad), bad)


class Body(unittest.TestCase):
    def test_limits_and_link(self):
        b = N._ledger_body("t" * 300, "m" * 2000, "https://example.com/x")
        self.assertEqual(len(b["title"]), 100)
        self.assertLessEqual(len(b["message"]), 1000)
        self.assertTrue(b["message"].endswith("\nhttps://example.com/x"))

    def test_empty_parts_never_rejected(self):
        b = N._ledger_body("  \n ", "   ")
        self.assertEqual(b, {"title": "alert", "message": "-"})

    def test_newlines_in_title_collapsed(self):
        self.assertEqual(N._ledger_body("a\nb", "m")["title"], "a b")


class Relay(unittest.TestCase):
    def test_sends_bearer_and_body_to_notify(self):
        s = _Server(200)
        try:
            with tempfile.TemporaryDirectory() as d:
                asked = []
                ok = N._ledger("Sandbox", "re-enroll needed", "https://example.com/enroll", home=_home(d, s.url + "/"),
                               keychain=lambda svc, acct: asked.append((svc, acct)) or TOKEN)
            self.assertTrue(ok)
            self.assertEqual(asked, [("bloom-ledger-ingest", "mac-1")])
            self.assertEqual(len(s.seen), 1)
            self.assertEqual(s.seen[0]["path"], "/v1/notify")
            self.assertEqual(s.seen[0]["auth"], "Bearer " + TOKEN)
            self.assertEqual(s.seen[0]["body"]["title"], "Sandbox")
            self.assertIn("https://example.com/enroll", s.seen[0]["body"]["message"])
        finally:
            s.close()

    def test_not_configured_or_rate_limited_is_false(self):
        for code in (503, 429, 401, 502):
            s = _Server(code)
            try:
                with tempfile.TemporaryDirectory() as d:
                    self.assertFalse(N._ledger("t", "m", home=_home(d, s.url), keychain=lambda *a: TOKEN), code)
            finally:
                s.close()

    def test_redirect_is_never_followed(self):
        target = _Server(200)
        s = _Server(302, location=target.url + "/v1/notify")
        try:
            with tempfile.TemporaryDirectory() as d:
                self.assertFalse(N._ledger("t", "m", home=_home(d, s.url), keychain=lambda *a: TOKEN))
            self.assertEqual(target.seen, [])          # the token never reached the redirect target
        finally:
            s.close()
            target.close()

    def test_public_address_never_gets_the_token(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertFalse(N._ledger("t", "m", home=_home(d, "http://example.com:8787"),
                                       keychain=lambda *a: self.fail("token read for a public address")))

    def test_missing_config_or_token(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertFalse(N._ledger("t", "m", home=d, keychain=lambda *a: TOKEN))         # no ledger.json
            Path(d, "ledger.json").write_text("[1]")
            self.assertFalse(N._ledger("t", "m", home=d, keychain=lambda *a: TOKEN))         # not an object
            _home(d, "http://127.0.0.1:9", mid="")
            self.assertFalse(N._ledger("t", "m", home=d, keychain=lambda *a: TOKEN))         # no machine id
            _home(d, "http://127.0.0.1:9")
            self.assertFalse(N._ledger("t", "m", home=d, keychain=lambda *a: None))          # no token in Keychain

    def test_unreachable_ledger_is_false_fast(self):
        s = _Server(200)
        url = s.url
        s.close()
        with tempfile.TemporaryDirectory() as d:
            self.assertFalse(N._ledger("t", "m", home=_home(d, url), keychain=lambda *a: TOKEN))


class Notify(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = (N.LOG, N.DEDUPE, N._ledger, N._keychain, N.queue_config.standby)
        N.LOG = Path(self.tmp.name, "log.jsonl")
        N.DEDUPE = Path(self.tmp.name, "dedupe.json")
        N.queue_config.standby = lambda: False

    def tearDown(self):
        N.LOG, N.DEDUPE, N._ledger, N._keychain, N.queue_config.standby = self.saved
        self.tmp.cleanup()

    def test_ledger_first_then_keychain_untouched(self):
        sent = []
        N._ledger = lambda t, m, u=None: sent.append((t, m, u)) or True
        N._keychain = lambda svc: self.fail("Keychain Pushover read after the ledger sent it")
        self.assertEqual(N.notify("T", "M", url="https://example.com/a", dedupe_s=0, now=1.0), "ledger")
        self.assertEqual(sent, [("T", "M", "https://example.com/a")])
        row = json.loads(N.LOG.read_text().splitlines()[-1])
        self.assertEqual(row["channel"], "ledger")

    def test_control_characters_stripped_from_payload(self):
        sent = []
        N._ledger = lambda t, m, u=None: sent.append((t, m)) or True
        N.notify("T\x1b[31m", "a\x00b\x07c\nd", dedupe_s=0, now=1.0)
        self.assertEqual(sent, [("T[31m", "abc\nd")])

    def test_falls_back_when_ledger_declines(self):
        N._ledger = lambda *a, **k: False
        asked = []
        N._keychain = lambda svc: asked.append(svc) or None
        ch = N.notify("T", "M", dedupe_s=0, now=1.0)
        self.assertEqual(asked, ["pushover-token", "pushover-user-key"])
        self.assertIn(ch, ("desktop", "none"))

    def test_real_relay_through_notify_and_no_token_in_log(self):
        s = _Server(200)
        try:
            with tempfile.TemporaryDirectory() as d:
                home = _home(d, s.url)
                real = self.saved[2]
                N._ledger = lambda t, m, u=None: real(t, m, u, home=home, keychain=lambda *a: TOKEN)
                self.assertEqual(N.notify("T", "M", dedupe_key="k", dedupe_s=60, now=100.0), "ledger")
                self.assertEqual(N.notify("T", "M", dedupe_key="k", dedupe_s=60, now=110.0), "deduped")
            self.assertEqual(len(s.seen), 1)
            self.assertNotIn(TOKEN, N.LOG.read_text())
        finally:
            s.close()

    def test_standby_never_sends(self):
        N.queue_config.standby = lambda: True
        N._ledger = lambda *a, **k: self.fail("standby sent through the ledger")
        self.assertEqual(N.notify("T", "M", dedupe_s=0, now=1.0), "standby")


if __name__ == "__main__":
    unittest.main()
