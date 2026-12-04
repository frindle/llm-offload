import os, re, sys, tempfile, time, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import local_llm_influx as L

M = {"model": "qwen3.6-35b-a3b, vl:mtp=x y", "status": "converged", "verify_passed": True, "wall_time_s": 12.34,
     "sum_prompt_tokens": 412767, "sum_completion_tokens": 4253,
     "task_preview": "SECRET prompt text", "transcript_path": "/home/u/secret/path", "host": "http://192.0.2.134:1"}


class T(unittest.TestCase):
    def test_line_shape_and_escaping(self):
        ln = L.line_from_metrics(M, "coding", M["host"], machine="Isla Sorna", lane="darkbloom", ts_ns=5)
        self.assertEqual(ln, 'local_llm_job,kind=coding,lane=darkbloom,machine=Isla\\ Sorna,'
                             'model=qwen3.6-35b-a3b\\,\\ vl:mtp\\=x\\ y completion_tokens=4253i,prompt_tokens=412767i'
                             .replace("completion_tokens=4253i,prompt_tokens=412767i", "prompt_tokens=412767i,completion_tokens=4253i")
                             + ",duration_ms=12340i,ok=t 5")

    def test_int_fields_and_no_free_text(self):
        ln = L.line_from_metrics(M, "coding", M["host"], lane="studio", ts_ns=1)
        for bad in ("SECRET", "/home", "192.0.2.134", "prompt text"):
            self.assertNotIn(bad, ln)
        fields = ln.split(" ")[-2]
        for kv in fields.split(","):
            k, v = kv.split("=")
            self.assertTrue(re.fullmatch(r"\d+i|t|f", v), kv)

    def test_enums_clamped_and_control_chars(self):
        ln = L.build_line("m\nx", "mod\x00el\r\n", "evil lane", "free text kind", 1, 1, ts_ns=1)
        self.assertIn("lane=other", ln); self.assertIn("kind=other", ln)
        self.assertNotIn("\n", ln); self.assertNotIn("\x00", ln)
        self.assertEqual(len(ln.splitlines()), 1)

    def test_bad_numbers(self):
        self.assertIsNone(L.build_line("m", "x", "studio", "coding", 0, 0))
        self.assertIsNone(L.build_line("m", "x", "studio", "coding", None, "abc"))
        ln = L.build_line("m", "x", "studio", "coding", 5.0, float("nan"), duration_ms=-3, ts_ns=1)
        self.assertIn("prompt_tokens=5i,completion_tokens=0i,ok=f", ln)
        self.assertNotIn("duration_ms", ln)

    def test_ok_false_on_failed_verify(self):
        m = dict(M, verify_passed=False)
        self.assertIn("ok=f", L.line_from_metrics(m, "coding", "", lane="studio", ts_ns=1))
        self.assertIn("ok=f", L.line_from_metrics(dict(M, status="unconverged"), None, "", lane="studio", ts_ns=1))

    def test_lane_for_host(self):
        db = ("http://127.0.0.1:8000",)
        self.assertEqual(L.lane_for_host("http://127.0.0.1:8000/v1", db), "darkbloom")
        self.assertEqual(L.lane_for_host("http://s:1", db, studio_url="http://s:1/"), "studio")
        self.assertEqual(L.lane_for_host("http://u:1", db, unraid_url="http://u:1"), "unraid")
        self.assertEqual(L.lane_for_host("http://x", db), "other")
        self.assertEqual(L.lane_for_host(None, db), "other")

    def test_machine_mapping(self):
        d = {"http://127.0.0.1:8000": "Ingen", "http://198.51.100.145:11434": "Unraid", "http://127.0.0.1:18100": "Isla Sorna"}
        r = lambda h, env=None: L.resolve_machine(h, env or {}, d)
        self.assertEqual(r("http://127.0.0.1:8000/v1"), "Ingen")
        self.assertEqual(r("http://198.51.100.145:11434/"), "Unraid")
        self.assertEqual(r("HTTP://127.0.0.1:18100"), "Isla Sorna")
        self.assertEqual(r("http://127.0.0.1:18100", {"LOCAL_LLM_MACHINES": "http://127.0.0.1:18100=Isla Nublar, bad"}), "Isla Nublar")
        self.assertEqual(r("http://new:1", {"LOCAL_LLM_MACHINES": "new:1=Ingen"}), "unknown")  # scheme mismatch is not a match

    def test_unknown_fallback_never_lane_default(self):
        for h in (None, "", "http://other:9", "http://127.0.0.1:11434"):
            self.assertEqual(L.resolve_machine(h, {}, {"http://127.0.0.1:8000": "Ingen"}), "unknown")
        ln = L.line_from_metrics(M, "coding", "http://other:9", lane="darkbloom", ts_ns=1, env={}, defaults={})
        self.assertIn("machine=unknown", ln)
        for old in ("M4", "Max", "Mac\\ Studio", "lease"):
            self.assertNotIn(old, ln)

    def test_default_host_map_from_config_and_peers(self):
        env = {"EXTRA_DARKBLOOM_LANES": "sorna,nublar", "EXTRA_LANE_URL_NUBLAR": "http://203.0.113.94:5/"}
        m, peers = L.default_host_map(env)
        self.assertEqual(m["http://127.0.0.1:18100"], "Isla Sorna")
        self.assertEqual(m["http://203.0.113.94:5"], "Isla Nublar")
        self.assertEqual(peers, {"http://127.0.0.1:18100", "http://203.0.113.94:5"})
        self.assertEqual(L.lane_for_host("http://203.0.113.94:5", peer_hosts=peers), "peer")

    def test_loopback_studio_is_ingen_outside_container_only(self):
        from unittest import mock
        import queue_config as qc
        with mock.patch.object(qc, "studio_url", return_value="http://127.0.0.1:11434"), \
                mock.patch.object(qc, "in_container", return_value=False):
            m, _ = L.default_host_map({})
            self.assertEqual(m["http://127.0.0.1:11434"], "Ingen")
        with mock.patch.object(qc, "studio_url", return_value="http://192.0.2.7:11434"), \
                mock.patch.object(qc, "in_container", return_value=False):
            m, _ = L.default_host_map({})
            self.assertNotIn("http://192.0.2.7:11434", m)   # a LAN studio host is never guessed
        with mock.patch.object(qc, "studio_url", return_value="http://127.0.0.1:11434"), \
                mock.patch.object(qc, "in_container", return_value=True):
            m, _ = L.default_host_map({})
            self.assertNotIn("http://127.0.0.1:11434", m)

    def test_machine_name_escaped_in_line(self):
        ln = L.build_line("Isla Nublar", "m", "peer", "coding", 1, 1, ts_ns=1)
        self.assertIn("machine=Isla\\ Nublar,", ln)
        self.assertEqual(len(ln.split(" ")), 4)  # space only separates tags/fields/ts (names escaped)

    def test_failed_write_does_not_raise_and_is_counted(self):
        logs = []
        with tempfile.TemporaryDirectory() as d:
            def boom(line): raise RuntimeError("secret-token-xyz")
            self.assertFalse(L.record_job(M, "coding", "http://x", log=logs.append, state_dir=d, write=boom))
            self.assertFalse(L.record_job(M, "coding", "http://x", log=logs.append, state_dir=d,
                                          write=lambda l: ("fail", "retry 503")))
            self.assertIn('"fail": 2', (Path(d) / "local-llm-influx.json").read_text())
        self.assertTrue(all("secret-token" not in x for x in logs)); self.assertEqual(len(logs), 2)

    def test_log_function_that_raises(self):
        def bad(_): raise OSError("x")
        self.assertFalse(L.record_job(M, "coding", "h", log=bad, write=lambda l: ("fail", "x")))

    def test_hung_write_is_bounded(self):
        old = L.WRITE_BUDGET_S; L.WRITE_BUDGET_S = 0.2
        try:
            t = time.time()
            self.assertFalse(L.record_job(M, "coding", "h", log=lambda m: None, write=lambda l: time.sleep(5)))
            self.assertLess(time.time() - t, 1.5)
        finally:
            L.WRITE_BUDGET_S = old

    def test_skip_logged_once_and_ok_path(self):
        logs = []; flag = [False]
        for _ in range(3):
            L.record_job(M, "coding", "h", log=logs.append, write=lambda l: ("skip", "no token"), _logged_skip=flag)
        self.assertEqual(len(logs), 1)
        seen = []
        self.assertTrue(L.record_job(M, "coding", "h", write=lambda l: (seen.append(l), ("ok", ""))[1]))
        self.assertTrue(seen[0].startswith("local_llm_job,"))

    def test_kill_switch_and_zero_tokens(self):
        os.environ["LOCAL_LLM_INFLUX"] = "0"
        try:
            self.assertFalse(L.record_job(M, "coding", "h", write=lambda l: self.fail("wrote")))
        finally:
            del os.environ["LOCAL_LLM_INFLUX"]
        self.assertFalse(L.record_job({"model": "m"}, "coding", "h", write=lambda l: self.fail("wrote")))

    def test_default_write_without_token_skips(self):
        env = {k: os.environ.pop(k) for k in ("BLOOM_INFLUX_TOKEN",) if k in os.environ}
        import bloom_influx as bi
        orig = bi.Ctx.token; bi.Ctx.token = lambda self: None
        try:
            self.assertEqual(L._default_write("x")[0], "skip")
        finally:
            bi.Ctx.token = orig; os.environ.update(env)

    def test_worker_wiring(self):
        s = (Path(__file__).resolve().parent / "ollama-worker.py").read_text()
        self.assertIn("_lli.record_job(metrics, _INFLUX_TASK_KIND", s)
        self.assertIn("_INFLUX_TASK_KIND = args.task_kind", s)


if __name__ == "__main__":
    unittest.main()
