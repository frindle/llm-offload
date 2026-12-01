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
PEERS.write_text(json.dumps([{"name": "alpha", "hosts": ["192.0.2.10"], "user": "u1", "key": "~/k/id_x"}]))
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


if __name__ == "__main__":
    unittest.main()
