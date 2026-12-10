#!/usr/bin/env python3
"""Tests for the 12-05/12-06 triage noise rules (error_digest_noise.json) and the "(xN)" merge of repeated
"Not seen again" lines in error_digest.digest_view. stdlib unittest only."""
import json
import re
import sys
import unittest
from pathlib import Path

BIN = Path(__file__).resolve().parent
sys.path.insert(0, str(BIN))
import error_digest as ED  # noqa: E402

CRIT = ("Failed to create file system for \"remote:\": failed to make directory: "
        "/mnt/user/data is a file not a directory")

# (container, sample line the rule must fold)
SAMPLES = [
    ("*", "ERROR : app.log: corrupted on transfer: md5 hashes differ src(Local file system at /runner/logs) "
          "\"abc\" vs dst(S3) \"def\""),
    ("scrypted", "[Cam] rebroadcast disabled"),
    ("scrypted", "[x] RpcPeer has been killed"),
    ("scrypted", "[x] Mixin device creation failed"),
    ("scrypted", "[x] error Error: close"),
    ("scrypted", "ffmpeg input to image conversion failed"),
    ("dispatch-cpu-runner", '{"event": "ci_poll_error", "error": "boom"}'),
    ("AdGuard-Home", "[error] dnsproxy: response received upstream_type=bootstrap addr=192.0.2.53:53 "
                     "err=read udp: i/o timeout"),
    ("CloudflaredTunnel", "ERR AccessJWTValidator: failed to verify signature: context canceled"),
    ("arr-webhook", "Upgrade lane cap: Deluge read failed: boom"),
    ("arr-webhook", "Queue prioritization failed: HTTPConnectionPool Read timed out."),
    ("arr-webhook", "[watch] sabnzbd unreadable: ReadTimeout"),
    ("netmon", "During handling of the above exception, another exception occurred:"),
    ("netmon", "TimeoutError: The read operation timed out"),
    ("netmon", "RuntimeError: Connection failed"),
    ("netmon", "    raise RuntimeError('x')"),
    ("reselling-app-1", "[walmart/page:console] something printed by the page"),
    ("reselling-app-1", "[walmart] html capture failed: Target page, context or browser has been closed"),
]


class NoiseRules(unittest.TestCase):
    def test_json_loads_and_rules_compile(self):
        data = json.loads((BIN / "error_digest_noise.json").read_text())
        for r in data:
            self.assertIn(r["action"], ("routine", "skip"))
            re.compile(r["match"])
        self.assertEqual(len(ED.load_noise(BIN / "error_digest_noise.json")), len(data))

    def test_samples_fold_and_critical_line_does_not(self):
        rules = ED.load_noise(BIN / "error_digest_noise.json")
        for container, line in SAMPLES:
            self.assertEqual(ED.noise_action(rules, container, line), "routine", (container, line))
        for container in {c for c, _ in SAMPLES} - {"*"}:
            self.assertIsNone(ED.noise_action(rules, container, CRIT), container)
        self.assertIsNone(ED.noise_action(rules, "some-other", CRIT))


class NotSeenMerge(unittest.TestCase):
    def test_same_title_merged(self):
        def item(t, first):
            return {"title": t, "norm": [], "first": first, "since": "2026-11-15"}
        prev = {"app:a1": item("Resell", "first sample"), "app:a2": item("Resell", "second sample"),
                "app:a3": item("Resell", "third"), "app:b": item("Other", "only one")}
        rec = {"day": "2026-11-16", "alerts": {"owner": [], "held": [], "claude": [], "new_for_claude": []},
               "containers": {}, "before": {"day": "2026-11-15", "items": prev}, "extra": [{"app": a, "title": "T", "lines": ["3 synced"], "needs_you": False}
                                       for a in ("a1", "a2", "a3", "b")]}
        since = [t for k, t in ED.digest_view(rec)["since"] if k == "Not seen again"]
        self.assertEqual(len([t for t in since if t.startswith("Resell")]), 1, since)
        merged = [t for t in since if t.startswith("Resell")][0]
        self.assertTrue(merged.startswith("Resell (x3) (was: first sample"), merged)
        self.assertNotIn("second sample", merged)
        self.assertIn("Other (was: only one)", since)


if __name__ == "__main__":
    unittest.main()
