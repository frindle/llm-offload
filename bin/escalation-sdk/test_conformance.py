"""Runs escalate.py and escalate.ts (via node 22+) on the same fixtures; shapes, fingerprints and posted bodies must match."""
import json
import pathlib
import subprocess
import sys
import unittest

HERE = pathlib.Path(__file__).parent
sys.path.insert(0, str(HERE))
import escalate  # noqa: E402

SHAPERS = {"html": escalate.shape_html, "xml": escalate.shape_html, "json": escalate.shape_json, "txt": escalate.shape_text}


VOCAB = {"hello", "your", "refund", "of", "for", "order", "was", "sent", "to", "see", "details", "total", "due", "call"}


class FakeQueue:
    def __init__(self, status=200):
        self.status, self.bodies, self.calls = status, [], 0

    def __call__(self, url, headers, body, timeout):
        self.calls += 1
        if self.status == "throw":
            raise OSError("net")
        self.bodies.append(json.loads(body))
        return self.status


def reporter(q):
    return escalate.Reporter("example/repo", "conf", "http://queue.example.com/", "tok", post=q, today=lambda: "2026-01-01")


def py_run():
    out = {"shapes": {}, "bodies": {}, "status": {}}
    for f in sorted((HERE / "fixtures").iterdir()):
        shape = SHAPERS[f.suffix[1:]](f.read_text())
        out["shapes"][f.name] = shape
        if f.suffix == ".txt":
            out["shapes"][f.name + "+vocab"] = escalate.shape_text(f.read_text(), VOCAB)
        q = FakeQueue()
        r = reporter(q)
        sent = [r.note("selector", "page-drift", shape, None, {"leg": "optout", "bad_key": "x", "Bad-Key": "y", "Bad key": "z"}) for _ in range(4)]
        out["bodies"][f.name] = {"sent": sent, "bodies": q.bodies}
    for key, code in (("s400", 400), ("s500", 500), ("net", "throw")):
        q = FakeQueue(code)
        r = reporter(q)
        out["status"][key] = {"res": [r.note("parse", "sig", "shape\n") for _ in range(4)], "calls": q.calls}
    out["env"] = {"off": escalate.from_env("conf", {"ESCALATION_QUEUE_URL": "http://x.example.com", "ESCALATION_REPO": "a/b"}) is None,
                  "on": escalate.from_env("conf", {"ESCALATION_QUEUE_URL": "http://x.example.com", "ESCALATION_QUEUE_TOKEN": "t", "ESCALATION_REPO": "a/b"}) is not None}
    return out


class Conformance(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.py = py_run()
        p = subprocess.run(["node", str(HERE / "_conformance_run.ts")], capture_output=True, text=True, timeout=60)
        assert p.returncode == 0, p.stderr
        cls.ts = json.loads(p.stdout)

    def test_same_shapes(self):
        self.assertEqual(self.py["shapes"], self.ts["shapes"])

    def test_same_fingerprint_and_posted_body(self):
        self.assertEqual(self.py["bodies"], self.ts["bodies"])

    def test_posts_at_count_1_and_3_only_within_four_notes(self):
        for name, v in self.py["bodies"].items():
            self.assertEqual([b["count"] for b in v["bodies"]], [1, 3], name)
            self.assertEqual(v["sent"], [True, False, True, False])

    def test_4xx_drops_5xx_and_network_keep_trying(self):
        self.assertEqual(self.py["status"], self.ts["status"])
        self.assertEqual(self.py["status"]["s400"]["calls"], 1)
        self.assertEqual(self.py["status"]["s500"]["calls"], 2)
        self.assertEqual(self.py["status"]["net"]["res"], [False] * 4)

    def test_env_gate(self):
        self.assertEqual(self.py["env"], self.ts["env"])
        self.assertEqual(self.py["env"], {"off": True, "on": True})

    def test_no_values_in_shapes(self):
        shapes = {k: v for k, v in self.py["shapes"].items() if k != "notice.txt"}  # plain text keeps words by design
        bodies = {k: v for k, v in self.py["bodies"].items() if k != "notice.txt"}
        blob = json.dumps(shapes) + json.dumps(bodies)
        for leak in ("jane", "Jane", "12345", "123456", "Example Person", "California", "12.50", "secret"):
            self.assertNotIn(leak, blob)

    def test_body_fits_intake_limits(self):
        for v in self.py["bodies"].values():
            for b in v["bodies"]:
                self.assertLessEqual(len(b["fields"]), 8)
                self.assertTrue(all(len(x) <= 160 for x in b["fields"].values()))
                self.assertEqual(sorted(b["fields"]), ["bad_key", "leg", "shape"])
                self.assertRegex(b["fixture"]["name"], r"^[a-z0-9][a-z0-9_-]{0,47}\.txt$")
                self.assertRegex(b["fingerprint"], r"^[0-9a-f]{16}$")


class DefaultPost(unittest.TestCase):
    def test_refuses_a_non_http_url(self):
        for url in ("file:///etc/hostname", "ftp://queue.example.com/x", "queue.example.com/x"):
            with self.assertRaises(ValueError):
                escalate._default_post(url, {}, b"{}", 1)


class SplicedMarkup(unittest.TestCase):
    def test_removal_cannot_splice_a_script_or_comment_back_together(self):
        shape = escalate.shape_html((HERE / "fixtures" / "spliced.html").read_text())
        self.assertNotIn("script", shape)
        self.assertEqual(shape, "div @class\n  p @id\n")


if __name__ == "__main__":
    unittest.main()
