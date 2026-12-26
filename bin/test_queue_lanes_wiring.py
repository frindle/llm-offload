"""ollama-queue.py wiring of queue_lanes: lane health, stall pause/resume, extra Darkbloom lanes, work log.
Made-up peers and data; nothing is started, no live queue state or daemon is touched."""
import importlib.util
import json
import os
import signal
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
TMP = tempfile.mkdtemp(prefix="lanes-test-")
PEERS = Path(TMP) / "peers.json"
PEERS.write_text(json.dumps([{"name": "alpha", "hosts": ["192.0.2.10"], "user": "u1", "key": "~/k/id_x", "private_ok": True}]))
os.environ.update({"EXTRA_DARKBLOOM_LANES": "alpha", "EXTRA_LANES_PEERS": str(PEERS), "EXTRA_LANE_PORT_BASE": "18100",
                   "LOCAL_WORK_LOG_DIR": TMP, "LANE_STALL_MIN": "15", "OLLAMA_QUEUE_NO_NOTIFY": "1"})
sys.path.insert(0, HERE)
_spec = importlib.util.spec_from_file_location("oq_lanes_under_test", os.path.join(HERE, "ollama-queue.py"))
m = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(m)

LANE = m.DARKBLOOM_LANE
PROBE = ('@@local\n{"port": 8123, "api_key": "k-test"}\n@@loaded\n{"models": ["model-a"]}\n'
         "@@status\ndarkbloom 1.2.3\nDaemon: running\n0 unfinished requests\nRequests served: 7\nWarm models: model-a\n")


class R:
    def __init__(self, out, rc=0):
        self.stdout, self.returncode = out, rc


def reset():
    for k in ("obs", "health", "probe_at", "served", "paid_at", "ours", "host"):
        m._XL[k].clear()
    m._XL["probing"].clear()


class Routes(unittest.TestCase):
    def setUp(self):
        reset()

    def test_route_and_lane_name(self):
        r = m._extra_lane_route("http://127.0.0.1:18100")
        self.assertEqual((r["lane"], r["peer"]), ("studio-db-alpha", "alpha"))
        self.assertIsNone(r["model"])
        self.assertEqual(m._lane_name("http://127.0.0.1:18100"), "studio-db-alpha")
        self.assertIsNone(m._extra_lane_route("http://127.0.0.1:18101"))

    def test_prompt_lanes_include_extra_after_darkbloom(self):
        old = (m._darkbloom_url, m._host_url_for)
        m._darkbloom_url = lambda: "http://127.0.0.1:19999"
        m._host_url_for = lambda w, n: "http://127.0.0.1:19998"
        try:
            self.assertEqual(m._prompt_lanes(None), ["http://127.0.0.1:19999", "http://127.0.0.1:18100",
                                                     "http://127.0.0.1:19998"])
        finally:
            m._darkbloom_url, m._host_url_for = old

    def test_probe_fills_route_and_launch_wait(self):
        calls = []
        old = m._xl_forward
        m._xl_forward = lambda *a: calls.append(a[0] + ":" + str(a[4]))
        try:
            m.extra_lane_tick(now=1000, peers=m._ql().load_peers(PEERS), run=lambda argv, script: R(PROBE), threaded=False)
        finally:
            m._xl_forward = old
        self.assertEqual(calls, ["alpha:8123"])
        r = m._extra_lane_route("http://127.0.0.1:18100")
        self.assertEqual((r["model"], r["api_key"]), ("model-a", "k-test"))
        self.assertIsNone(m.extra_lane_launch_wait("http://127.0.0.1:18100", now=1010))
        self.assertIn("no fresh probe", m.extra_lane_launch_wait("http://127.0.0.1:18100", now=1000 + 10 ** 5))
        self.assertEqual(m._route_lane("http://127.0.0.1:18100")["model"], "model-a")

    def test_peer_whose_tunnel_is_dead_gets_no_jobs(self):
        m._xl_forward, old = (lambda *a: None), m._xl_forward
        try:
            cfg, seen = m._ql().load_peers(PEERS)["alpha"], []
            m._xl_probe("alpha", 0, cfg, 1000, run=lambda a, s: R(PROBE), answers=lambda base, key: seen.append((base, key)))
            self.assertEqual(seen, [("http://127.0.0.1:18100", "k-test")])
            self.assertIn("no fresh probe", m.extra_lane_launch_wait("http://127.0.0.1:18100", now=1005))
            m._xl_probe("alpha", 0, cfg, 1030, run=lambda a, s: R(PROBE), answers=lambda base, key: True)
            self.assertIsNone(m.extra_lane_launch_wait("http://127.0.0.1:18100", now=1035))
        finally:
            m._xl_forward = old

    def test_xl_answers_only_on_200(self):
        import http.server
        import threading

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200 if self.headers.get("Authorization") == "Bearer k-test" else 401)
                self.end_headers()

            def log_message(self, *a):
                pass
        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % srv.server_port
        try:
            self.assertTrue(m._xl_answers(base, "k-test"))
            self.assertFalse(m._xl_answers(base, "wrong"))
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertFalse(m._xl_answers(base, "k-test", timeout=1))

    def test_busy_or_cold_remote_waits(self):
        m._xl_forward, old = (lambda *a: None), m._xl_forward
        try:
            busy = PROBE.replace("0 unfinished", "2 unfinished")
            m.extra_lane_tick(now=1000, peers=m._ql().load_peers(PEERS), run=lambda a, s: R(busy), threaded=False)
            self.assertIn("unfinished", m.extra_lane_launch_wait("http://127.0.0.1:18100", now=1005))
            reset()
            cold = PROBE.replace("Warm models: model-a", "").replace('{"models": ["model-a"]}', "{}")
            m.extra_lane_tick(now=1000, peers=m._ql().load_peers(PEERS), run=lambda a, s: R(cold), threaded=False)
            self.assertIn("no model", m.extra_lane_launch_wait("http://127.0.0.1:18100", now=1005))
            reset()
            m.extra_lane_tick(now=1000, peers=m._ql().load_peers(PEERS), run=lambda a, s: R("", 255), threaded=False)
            self.assertIn("no fresh probe", m.extra_lane_launch_wait("http://127.0.0.1:18100", now=1005))
        finally:
            m._xl_forward = old

    def test_paid_cooldown_after_served_moves(self):
        m._xl_forward, old = (lambda *a: None), m._xl_forward
        try:
            peers = m._ql().load_peers(PEERS)
            m.extra_lane_tick(now=1000, peers=peers, run=lambda a, s: R(PROBE), threaded=False)
            m.extra_lane_tick(now=1100, peers=peers, run=lambda a, s: R(PROBE.replace("served: 7", "served: 9")), threaded=False)
            self.assertIn("paid", m.extra_lane_launch_wait("http://127.0.0.1:18100", now=1110))
            self.assertIsNone(m.extra_lane_launch_wait("http://127.0.0.1:18100", now=1100 + 70))
        finally:
            m._xl_forward = old


class PromptNoSwap(unittest.TestCase):
    def test_a_prompt_job_uses_a_loaded_model_and_never_swaps_one(self):
        old = m.PROMPT_JOB_MODELS
        pom = m.prompt_ollama_model
        try:
            m.PROMPT_JOB_MODELS = ()
            self.assertEqual(pom("u", "own:1", 6144, loaded=[]), ("own:1", 6144))         # nothing loaded: load own
            self.assertIsNone(pom("u", "own:1", 6144, loaded=[("other:2", 32768)]))      # another model: skip
            self.assertEqual(pom("u", "own:1", 6144, loaded=[("Own:1", 32768)]), ("Own:1", 32768))  # as loaded
            self.assertIsNone(pom("u", "own:1", 6144, loaded=[("own:1", 4096)]))         # loaded context too small
            self.assertEqual(pom("u", "own:1", 6144, loaded=[("own:1", 0)]), ("own:1", 6144))       # old Ollama
            m._OLLAMA_PS["http://192.0.2.9:11434"] = (time.time(), None)                  # /api/ps unreadable: skip
            self.assertIsNone(pom("http://192.0.2.9:11434", "own:1", 6144))
            self.assertEqual(m.prompt_db_model(loaded=["x:9"]), "x:9")                    # no list: any loaded model
            m.PROMPT_JOB_MODELS = ("a:1", "b:2")
            self.assertEqual(pom("u", "own:1", 6144, loaded=[("x:9", 8192), ("b:2", 8192)]), ("b:2", 8192))
            self.assertIsNone(pom("u", "own:1", 6144, loaded=[("own:1", 8192)]))         # loaded but not proven
            self.assertEqual(m.prompt_db_model(loaded=["x:9", "a:1"]), "a:1")
            self.assertIsNone(m.prompt_db_model(loaded=["x:9"]))
            self.assertIsNone(pom("u", "qwen3-vl:8b", 6144, loaded=[("a:1", 8192)]))  # image job: only its vision model
            self.assertEqual(pom("u", "qwen3-vl:8b", 6144, loaded=[("qwen3-vl:8b", 8192)]), ("qwen3-vl:8b", 8192))
        finally:
            m.PROMPT_JOB_MODELS = old


class Health(unittest.TestCase):
    def setUp(self):
        reset()
        self.killed = []
        self._kill = os.kill
        os.kill = lambda pid, sig: self.killed.append((pid, sig))
        self.alerts = []

    def tearDown(self):
        os.kill = self._kill

    def job(self, now, idle_s):
        log = Path(TMP) / "job.log"
        log.write_text("x")
        os.utime(log, (now - idle_s, now - idle_s))
        return {"id": "j1", "label": "resell-triage", "status": "running", "pid": 4242, "lane": LANE,
                "log_path": str(log), "launched_epoch": now - idle_s - 5}

    def alert(self, key, msg, now=None, tag=None, **kw):
        self.alerts.append((key, tag, msg))

    def test_stall_down_pause_resume_and_status(self):
        now = time.time()
        m._XL["obs"]["local"] = {"at": now, "ok": True, "status": {"daemon_running": True, "warm": ["model-a"]}, "loaded": ["model-a"]}
        state = {"jobs": [self.job(now, 20 * 60)]}
        self.assertTrue(m.lane_health_eval(state, now, alert=self.alert))
        self.assertEqual(self.killed, [(4242, signal.SIGTERM)])
        j = state["jobs"][0]
        self.assertEqual((j["preempt_intent"], j["preempt_kind"]), (m.LANE_DOWN_REASON, "lane_down"))
        self.assertTrue(m.lane_down_wait(LANE).startswith("lane down: studio-db: job j1"))
        self.assertEqual(len(self.alerts), 1)
        self.assertEqual(self.alerts[0][:2], ("lane-down-studio-db", m.INFRA_ALERT_TAG))
        self.assertIn("lane down: studio-db", m.lane_down_header_lines(state)[0])
        # next tick: one alert per stall, no second SIGTERM
        m.lane_health_eval(state, now + 30, alert=self.alert)
        self.assertEqual((len(self.alerts), len(self.killed)), (1, 1))
        # reap: paused by our SIGTERM -> lane_down -> back to pending, waiting as an infra wait
        j.update(status="paused", pid=None, pause_reason="external_sigterm", resume_transcript="/t.json")
        self.assertTrue(m._apply_gate_preempt_override(j))
        self.assertEqual(j["pause_reason"], m.LANE_DOWN_REASON)
        self.assertEqual(m.lane_down_resume(state), ["j1"])
        self.assertEqual((j["status"], j["yield_resume"], j["resume_transcript"]), ("pending", True, "/t.json"))
        note = m.wait_note("infra-lane-down", "x", "y", {"kind": "infra", "detail": "d", "lanes": [LANE]})
        self.assertEqual(m.infra_wait_recheck(j, note, now + 60), note)
        self.assertIn("infra-lane-down", m.INFRA_WAIT_CODES)
        # recovery after the cooldown with a warm model
        m._XL["obs"]["local"]["at"] = now + 700
        m.lane_health_eval(state, now + 700, alert=self.alert)
        self.assertIsNone(m.lane_down_wait(LANE))
        self.assertEqual(m.lane_down_header_lines(state), [])
        self.assertIsNone(m.infra_wait_recheck(j, note, now + 700))

    def test_inflight_request_is_not_a_stall(self):
        now = time.time()
        m._XL["obs"]["local"] = {"at": now, "ok": True, "status": {"daemon_running": True, "warm": ["a"], "unfinished": 1}, "loaded": ["a"]}
        state = {"jobs": [self.job(now, 40 * 60)]}
        m.lane_health_eval(state, now, alert=self.alert)
        self.assertEqual((self.alerts, self.killed), ([], []))

    def test_no_model_marks_down_after_grace_without_killing_fresh_job(self):
        now = time.time()
        m._XL["obs"]["local"] = {"at": now, "ok": True, "status": {"daemon_running": True}, "loaded": []}
        state = {"jobs": [self.job(now, 60)]}
        m.lane_health_eval(state, now, alert=self.alert)
        self.assertIsNone(m.lane_down_wait(LANE))
        m._XL["obs"]["local"]["at"] = now + 130
        m.lane_health_eval(state, now + 130, alert=self.alert)
        self.assertIn("no model", m.lane_down_wait(LANE))
        self.assertEqual(len(self.alerts), 1)
        self.assertEqual(self.killed, [])      # progress is recent: the job is not stuck, only the lane is marked
        m._XL["obs"]["local"].update(at=now + 200, status={"daemon_running": True, "warm": ["a"]}, loaded=["a"])
        m.lane_health_eval(state, now + 200, alert=self.alert)
        self.assertIsNone(m.lane_down_wait(LANE))

    def test_unreachable_extra_lane(self):
        now = time.time()
        m._XL["obs"]["alpha"] = {"at": now, "ok": False}
        state = {"jobs": []}
        m.lane_health_eval(state, now, alert=self.alert)
        m._XL["obs"]["alpha"] = {"at": now + 200, "ok": False}
        m.lane_health_eval(state, now + 200, alert=self.alert)
        self.assertIn("not reachable", m.lane_down_wait("studio-db-alpha"))
        self.assertIsNone(m.lane_down_wait(LANE))

    def test_work_log_on_reap_shape(self):
        job = {"label": "plex-sweep", "launched_epoch": 100}
        m._ql().append_work(job, "studio-db-alpha", 130)
        rec = json.loads((Path(TMP) / "local-work-alpha.jsonl").read_text().splitlines()[-1])
        self.assertEqual(rec, {"start": 100, "end": 130, "purpose": "personal", "label": "plex-sweep"})


class KeyOverride(unittest.TestCase):
    def test_env_key_wins_only_when_flagged(self):
        import queue_config as qc
        old = qc.darkbloom_remote_record
        qc.darkbloom_remote_record = lambda refresh=True: {"api_key": "agent-key", "base_url": "http://127.0.0.1:1"}
        try:
            os.environ["DARKBLOOM_API_KEY"] = "env-key"
            os.environ.pop("DARKBLOOM_KEY_FROM_ENV", None)
            self.assertEqual(qc.darkbloom_apply_env({}, refresh=False)["api_key"], "agent-key")
            os.environ["DARKBLOOM_KEY_FROM_ENV"] = "1"
            self.assertEqual(qc.darkbloom_apply_env({}, refresh=False)["api_key"], "env-key")
        finally:
            qc.darkbloom_remote_record = old
            os.environ.pop("DARKBLOOM_KEY_FROM_ENV", None)
            os.environ.pop("DARKBLOOM_API_KEY", None)


class FallbackBase(unittest.TestCase):
    """EXTRA_LANES_MODE=fallback and EXTRA_LANE_MODELS_OK: fakes only, nothing is probed or launched."""
    LOCAL = "http://127.0.0.1:19999"
    XTRA = "http://127.0.0.1:18100"

    def setUp(self):
        reset()
        self._old = (m._darkbloom_url, m._host_url_for, m.lane_down_wait)
        self.local_down = False
        m._darkbloom_url = lambda: self.LOCAL
        m._host_url_for = lambda w, n: "http://127.0.0.1:19998"
        m.lane_down_wait = lambda lane: "lane down: x" if (self.local_down and lane == m.DARKBLOOM_LANE) else None
        m._XL["obs"]["alpha"] = {"at": 1.0, "ok": True, "status": {"warm": ["model-b"]}, "loaded": ["model-b"]}
        os.environ["EXTRA_LANES_MODE"] = "fallback"
        os.environ.pop("EXTRA_LANE_MODELS_OK", None)

    def tearDown(self):
        m._darkbloom_url, m._host_url_for, m.lane_down_wait = self._old
        os.environ.pop("EXTRA_LANES_MODE", None)
        os.environ.pop("EXTRA_LANE_MODELS_OK", None)

    def job(self, model="model-b", **kw):
        j = {"id": "j", "model": model, "host_pref": "auto"}
        j.update(kw)
        return j


class FallbackMode(FallbackBase):
    def test_default_mode_unchanged(self):
        os.environ.pop("EXTRA_LANES_MODE")
        self.assertEqual(m._prompt_lanes(None), [self.LOCAL, self.XTRA, "http://127.0.0.1:19998"])
        self.assertEqual(m.fallback_extra_lanes(self.job()), [])

    def test_prompt_lanes_skip_extra_while_local_up(self):
        self.assertEqual(m._prompt_lanes(None), [self.LOCAL, "http://127.0.0.1:19998"])

    def test_prompt_lanes_use_extra_before_unraid_when_local_down(self):
        self.local_down = True
        self.assertEqual(m._prompt_lanes(None), [self.LOCAL, self.XTRA, "http://127.0.0.1:19998"])

    def test_prompt_lanes_extra_when_local_unreachable(self):
        m._darkbloom_url = lambda: None
        self.local_down = True              # no endpoint: down only after the grace (see LocalReachability)
        self.assertEqual(m._prompt_lanes(None), [self.XTRA, "http://127.0.0.1:19998"])

    def test_ordinary_job_gets_extra_only_while_local_down(self):
        self.assertEqual(m.fallback_extra_lanes(self.job()), [])
        self.local_down = True
        self.assertEqual(m.fallback_extra_lanes(self.job()), [("studio-db-alpha", self.XTRA)])
        self.local_down = False                       # ingen is back: new work goes to ingen again
        self.assertEqual(m.fallback_extra_lanes(self.job()), [])

    def test_job_not_wanting_darkbloom_gets_no_fallback(self):
        self.local_down = True
        self.assertEqual(m.fallback_extra_lanes(self.job(host_pref="unraid")), [])

    def test_size_overflow_also_held_back_while_local_up(self):
        self.assertEqual(m._size_extra_lanes(self.job()), [])
        self.local_down = True
        self.assertEqual(len(m._size_extra_lanes(self.job())), 1)

    def test_paid_first_wait_still_applies_to_the_extra_lane(self):
        self.local_down = True
        self.assertIn("no fresh probe", m.extra_lane_launch_wait(self.XTRA, now=10 ** 6))

    def test_model_mismatch_refused_unless_listed(self):
        self.local_down = True
        self.assertEqual(m.fallback_extra_lanes(self.job(model="model-a")), [])
        os.environ["EXTRA_LANE_MODELS_OK"] = json.dumps({"model-a": ["model-b"]})
        self.assertEqual(len(m.fallback_extra_lanes(self.job(model="model-a"))), 1)
        self.assertEqual(m.fallback_extra_lanes(self.job(model="model-c")), [])

    def test_unknown_lane_model_refused_even_if_listed(self):
        self.local_down = True
        m._XL["obs"]["alpha"] = {"at": 1.0, "ok": True, "status": {"warm": []}, "loaded": []}
        os.environ["EXTRA_LANE_MODELS_OK"] = json.dumps({"model-a": ["model-b"]})
        self.assertEqual(m.fallback_extra_lanes(self.job(model="model-a")), [])

    def test_substitute_model_is_what_the_runner_gets(self):
        os.environ["EXTRA_LANE_MODELS_OK"] = json.dumps({"model-a": ["model-b"]})
        job = {"id": "j", "model": "model-a", "runner": "x.py", "num_ctx": 1, "cwd": "/c", "task_file": "/t"}
        old = m.ALLOWED_RUNNERS
        m.ALLOWED_RUNNERS = set(old) | {"x.py"}
        try:
            cmd = m._build_cmd(job, self.XTRA, "model-b")
        finally:
            m.ALLOWED_RUNNERS = old
        self.assertEqual(cmd[cmd.index("--model") + 1], "model-b")


class LocalReachability(FallbackBase):
    """Defect 1: a dead local Mac (container setup: no lane facts, no job) is down after the grace, not before."""
    def setUp(self):
        super().setUp()
        m._XL["local_reach"] = {}
        os.environ["EXTRA_LANES_DOWN_GRACE_S"] = "300"
        self.up = True

    def tearDown(self):
        m._XL["local_reach"] = {}
        os.environ.pop("EXTRA_LANES_DOWN_GRACE_S", None)
        super().tearDown()

    def tick(self, now):
        m._XL["local_reach"].pop("at", None)             # past the probe throttle
        m._local_reach_tick(now, probe=lambda: ["model-b"] if self.up else None)

    def run_probes(self, start, end, step=30):
        for t in range(start, end + 1, step):
            self.tick(t)
        return end

    def extra(self, now):
        real = m.time.time
        m.time.time = lambda: now
        try:
            return m.fallback_extra_lanes(self.job())
        finally:
            m.time.time = real

    def test_dead_local_lane_past_grace_falls_back(self):
        self.up = False
        self.run_probes(1000, 1000 + 301)
        self.assertEqual(self.extra(1000 + 301), [("studio-db-alpha", self.XTRA)])

    def test_before_grace_not_down(self):
        self.up = False
        self.run_probes(1000, 1000 + 240)
        self.assertEqual(self.extra(1000 + 240), [])

    def test_six_hours_unreachable_stays_down(self):
        self.up = False
        self.run_probes(1000, 1000 + 6 * 3600, 600)
        self.assertEqual(self.extra(1000 + 6 * 3600), [("studio-db-alpha", self.XTRA)])

    def test_first_success_recovers(self):
        self.up = False
        self.run_probes(1000, 1400)
        self.up = True
        self.tick(1410)
        self.assertEqual(self.extra(1410), [])

    def test_single_failed_probe_amid_successes_never_down(self):
        self.run_probes(1000, 1100)
        self.up = False
        self.tick(1130)
        self.up = True
        self.tick(1160)
        self.up = False
        self.tick(1190)
        self.assertEqual(self.extra(1500), [])

    def test_default_mode_never_probes(self):
        os.environ.pop("EXTRA_LANES_MODE")
        m._XL["local_reach"] = {}
        self.tick(1000)
        self.assertEqual(m._XL["local_reach"], {})

    def test_reach_tick_reuses_primed_ids_without_refetch(self):
        m._XL["local_reach"] = {}
        old = m._DB_SERVED.copy()
        m._DB_SERVED.update(at=1000.0, ids=["model-b"])
        self.addCleanup(lambda: (m._DB_SERVED.clear(), m._DB_SERVED.update(old)))
        called = []
        oldf = m.darkbloom_served_ids
        m.darkbloom_served_ids = lambda *a, **k: called.append(1) or None
        self.addCleanup(setattr, m, "darkbloom_served_ids", oldf)
        m._local_reach_tick(1010.0)
        self.assertEqual(called, [])
        self.assertIsNotNone(m._XL["local_reach"].get("at"))


class PrivateRows(FallbackBase):
    """Defect 2: docsum rows and prompt jobs go to a peer only with private_ok."""
    DOCSUM = {"runner": "/x/bin/docsum_run.py", "host_pref": "darkbloom"}
    PROMPT = {"runner": "/x/bin/prompt-json-runner.py", "host_pref": "prompt"}

    def write_peers(self, private_ok):
        ent = {"name": "alpha", "hosts": ["192.0.2.10"], "user": "u1", "key": "~/k/id_x"}
        if private_ok is not None:
            ent["private_ok"] = private_ok
        p = Path(TMP) / "peers-priv.json"
        p.write_text(json.dumps([ent]))
        self._old_peers = os.environ["EXTRA_LANES_PEERS"]
        os.environ["EXTRA_LANES_PEERS"] = str(p)
        self.addCleanup(lambda: os.environ.update(EXTRA_LANES_PEERS=self._old_peers))

    def test_docsum_refused_by_non_private_peer_accepted_by_private_ok(self):
        self.local_down = True
        for flag in (None, False, "true"):
            self.write_peers(flag)
            self.assertEqual(m.fallback_extra_lanes(self.job(**self.DOCSUM)), [], flag)
            self.assertEqual(m._size_extra_lanes(self.job(**self.DOCSUM)), [], flag)
        self.write_peers(True)
        self.assertEqual(len(m.fallback_extra_lanes(self.job(**self.DOCSUM))), 1)

    def test_plain_row_unaffected_by_private_ok(self):
        self.local_down = True
        self.write_peers(None)
        self.assertEqual(len(m.fallback_extra_lanes(self.job())), 1)

    def test_prompt_job_same(self):
        self.local_down = True
        self.write_peers(None)
        self.assertEqual(m._prompt_lanes(None), [self.LOCAL, "http://127.0.0.1:19998"])
        self.write_peers(True)
        self.assertEqual(m._prompt_lanes(None), [self.LOCAL, self.XTRA, "http://127.0.0.1:19998"])

    def test_prompt_job_in_overflow_mode_also_gated(self):
        os.environ.pop("EXTRA_LANES_MODE")
        self.write_peers(False)
        self.assertEqual(m._prompt_lanes(None), [self.LOCAL, "http://127.0.0.1:19998"])

    def test_approval_refuses_private_row_on_non_private_peer(self):
        self.write_peers(False)
        self.assertIsNone(m._xl_approve_model(self.job(**self.PROMPT), self.XTRA))
        self.write_peers(True)
        self.assertEqual(m._xl_approve_model(self.job(**self.PROMPT), self.XTRA), "model-b")

    def test_private_row_reason(self):
        self.write_peers(False)
        self.assertEqual(m._xl_refusal_why(self.job(**self.DOCSUM), self.XTRA), "private row, peer needs private_ok")
        self.assertEqual(m._xl_refusal_why(self.job(model="model-a"), self.XTRA), "no approved model for this job now")
        self.write_peers(True)
        self.assertEqual(m._xl_refusal_why(self.job(**self.DOCSUM), self.XTRA), "no approved model for this job now")


class ApprovedModel(FallbackBase):
    """Defect 3: the model checked at approval is the one the launch uses."""
    def build(self, lane_model, job=None):
        job = job or {"id": "j", "model": "model-b", "runner": "x.py", "num_ctx": 1, "cwd": "/c", "task_file": "/t"}
        old = m.ALLOWED_RUNNERS
        m.ALLOWED_RUNNERS = set(old) | {"x.py"}
        try:
            return m._build_cmd(job, self.XTRA, lane_model)
        finally:
            m.ALLOWED_RUNNERS = old

    def test_cache_change_after_approval_does_not_change_model(self):
        os.environ["EXTRA_LANE_MODELS_OK"] = json.dumps({"model-a": ["model-b"]})
        job = {"id": "j", "model": "model-a", "runner": "x.py", "num_ctx": 1, "cwd": "/c", "task_file": "/t"}
        approved = m._xl_approve_model(job, self.XTRA)
        self.assertEqual(approved, "model-b")
        m._XL["obs"]["alpha"] = {"at": 2.0, "ok": True, "status": {"warm": ["model-z"]}, "loaded": ["model-z"]}
        cmd = self.build(approved, job)
        self.assertEqual(cmd[cmd.index("--model") + 1], "model-b")

    def test_probe_lost_model_after_approval_still_not_none(self):
        approved = m._xl_approve_model({"id": "j", "model": "model-b"}, self.XTRA)
        m._XL["obs"]["alpha"] = {"at": 2.0, "ok": True, "status": {"warm": []}, "loaded": []}
        cmd = self.build(approved)
        self.assertEqual(cmd[cmd.index("--model") + 1], "model-b")

    def test_worker_argv_uses_approved_model(self):
        m._XL["obs"]["alpha"] = {"at": 2.0, "ok": True, "status": {"warm": ["model-z"]}, "loaded": ["model-z"]}
        import tempfile as _t
        tf = Path(TMP) / "task.txt"
        tf.write_text("do it")
        job = {"id": "j", "model": "model-a", "cwd": "/c", "task_file": str(tf), "num_ctx": 1, "api": "ollama",
               "host_pref": "auto"}
        cmd = m._build_cmd(job, self.XTRA, "model-b")
        self.assertEqual(cmd[cmd.index("--model") + 1], "model-b")

    def test_no_approved_model_refuses_launch(self):
        with self.assertRaises(ValueError):
            self.build(None)

    def test_approval_none_when_model_not_accepted_or_missing(self):
        self.assertIsNone(m._xl_approve_model({"id": "j", "model": "model-a"}, self.XTRA))
        m._XL["obs"]["alpha"] = {"at": 2.0, "ok": True, "status": {"warm": []}, "loaded": []}
        self.assertIsNone(m._xl_approve_model({"id": "j", "model": "model-b"}, self.XTRA))


class MappedId(FallbackBase):
    """Defect 4: a legacy tag runs on the local lane under its mapped id; a peer warm with that id takes it."""
    def test_mapped_id_accepted_via_job_tag(self):
        self.local_down = True
        old = m._darkbloom_model
        m._darkbloom_model = lambda tag: "model-b" if tag == "name:27b-q4_K_M" else tag
        try:
            self.assertEqual(len(m.fallback_extra_lanes(self.job(model="name:27b-q4_K_M"))), 1)
            self.assertEqual(m.fallback_extra_lanes(self.job(model="other:7b")), [])
        finally:
            m._darkbloom_model = old

    TAGS = ("qwen3.8:27b-q4_K_M", "foo:7b")

    def mapped_to_b(self):
        old = m._darkbloom_model
        m._darkbloom_model = lambda tag: "model-b" if tag in self.TAGS else tag
        self.addCleanup(setattr, m, "_darkbloom_model", old)

    def test_default_mode_ignores_mapped_id(self):
        os.environ.pop("EXTRA_LANES_MODE")
        self.mapped_to_b()
        for t in self.TAGS:
            self.assertEqual(m._size_extra_lanes(self.job(model=t)), [], t)
            self.assertIsNone(m._xl_approve_model(self.job(model=t), self.XTRA), t)
        self.assertEqual(len(m._size_extra_lanes(self.job(model="model-b"))), 1)

    def test_fallback_mode_maps_tags_in_size_and_approval(self):
        self.local_down = True
        self.mapped_to_b()
        for t in self.TAGS:
            self.assertEqual(len(m._size_extra_lanes(self.job(model=t))), 1, t)
            self.assertEqual(m._xl_approve_model(self.job(model=t), self.XTRA), "model-b", t)


if __name__ == "__main__":
    unittest.main()
