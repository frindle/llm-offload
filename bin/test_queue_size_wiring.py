"""ollama-queue.py wiring of queue_size: learned lane caps, launch admission, one reroute on prompt-too-long.
Made-up lanes, logs and numbers; nothing is started, no live queue state is touched."""
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
TMP = tempfile.mkdtemp(prefix="size-test-")
PEERS = Path(TMP) / "peers.json"
PEERS.write_text(json.dumps([{"name": "alpha", "hosts": ["192.0.2.10"], "user": "u1", "key": "~/k/id_x"}]))
os.environ.update({"EXTRA_DARKBLOOM_LANES": "alpha", "EXTRA_LANES_PEERS": str(PEERS), "EXTRA_LANE_PORT_BASE": "18100",
                   "LOCAL_WORK_LOG_DIR": TMP, "OLLAMA_QUEUE_NO_NOTIFY": "1", "QUEUE_CONFIG": str(Path(TMP) / "none.toml")})
for _k in list(os.environ):
    if _k.startswith("QUEUE_LANES_PROMPT_CAP"):
        del os.environ[_k]
sys.path.insert(0, HERE)
_spec = importlib.util.spec_from_file_location("oq_size_under_test", os.path.join(HERE, "ollama-queue.py"))
m = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(m)

LOCAL = "http://127.0.0.1:19999"
XTRA = "http://127.0.0.1:18100"
LANE = m.DARKBLOOM_LANE
XLANE = "studio-db-alpha"
MODEL = "model-a"
LOG_REFUSED = ("[context-cap] the host refused this turn as too long (host cap 16000, host estimate 17000; about 16500 tokens here)\n"
               "RESULT FAIL prompt-too-long run: the host takes at most 16000 tokens per request class=SIZE\n")


def job(**kw):
    j = {"id": "j1", "label": "x", "status": "failed", "model": MODEL, "runner": "/x/mini-swe-runner.py",
         "failure_detail": "mini-swe-runner RESULT: FAIL prompt-too-long run: x class=SIZE", "est_prompt_tokens": 20000}
    j.update(kw)
    return j


class Base(unittest.TestCase):
    def setUp(self):
        self._old = (m._darkbloom_url, m._candidate_lanes)
        m._darkbloom_url = lambda: LOCAL
        m._candidate_lanes = lambda j, w: [LOCAL]
        for k in ("obs", "health", "probe_at", "served", "paid_at", "ours", "host"):
            m._XL[k].clear()

    def tearDown(self):
        m._darkbloom_url, m._candidate_lanes = self._old

    def alpha_serves(self):
        m._XL["obs"]["alpha"] = {"at": 1.0, "ok": True, "status": {"warm": [MODEL]}, "loaded": [MODEL]}


class Learn(Base):
    def test_learns_from_log_and_persists_in_state(self):
        lp = Path(TMP) / "refused.log"
        lp.write_text(LOG_REFUSED)
        st = {}
        self.assertTrue(m.size_learn_from_log(job(log_path=str(lp)), st, LANE, now=100.0))
        self.assertEqual(st["lane_caps"][LANE]["cap"], 16000)
        self.assertEqual(m.size_lane_cap(st, LANE, now=200.0), 16000)
        self.assertFalse(m.size_learn_from_log(job(log_path=str(lp)), st, LANE, now=101.0))   # unchanged: no rewrite
        self.assertEqual(m.size_lane_cap(st, XLANE, now=200.0), 0)

    def test_non_mini_or_no_refusal_learns_nothing(self):
        lp = Path(TMP) / "plain.log"
        lp.write_text("all fine\n")
        self.assertFalse(m.size_learn_from_log(job(log_path=str(lp)), {}, LANE))
        lp.write_text(LOG_REFUSED)
        self.assertFalse(m.size_learn_from_log(job(log_path=str(lp), runner=None), {}, LANE))


class Admit(Base):
    def test_no_estimate_or_no_caps_untouched(self):
        self.assertEqual(m.size_admit_launch(job(est_prompt_tokens=0), [LOCAL], {}), ([LOCAL], None))
        self.assertEqual(m.size_admit_launch(job(), [LOCAL], {}), ([LOCAL], None))      # cap unknown: never blocked

    def test_fits_stays(self):
        st = {"lane_caps": {LANE: {"cap": 30000, "at": 1.0}}}
        self.assertEqual(m.size_admit_launch(job(), [LOCAL], st, now=2.0), ([LOCAL], None))

    def test_too_big_routes_to_larger_extra_lane_that_serves_the_model(self):
        self.alpha_serves()
        st = {"lane_caps": {LANE: {"cap": 16000, "at": 1.0}, XLANE: {"cap": 64000, "at": 1.0}}}
        self.assertEqual(m.size_admit_launch(job(), [LOCAL], st, now=2.0), ([XTRA], None))

    def test_extra_lane_not_serving_the_model_is_not_used(self):
        m._XL["obs"]["alpha"] = {"at": 1.0, "ok": True, "status": {"warm": ["other"]}, "loaded": ["other"]}
        st = {"lane_caps": {LANE: {"cap": 16000, "at": 1.0}, XLANE: {"cap": 64000, "at": 1.0}}}
        urls, why = m.size_admit_launch(job(), [LOCAL], st, now=2.0)
        self.assertEqual(urls, [])
        self.assertIn("too big for every lane: split it", why)

    def test_too_big_for_every_lane(self):
        self.alpha_serves()
        st = {"lane_caps": {LANE: {"cap": 16000, "at": 1.0}, XLANE: {"cap": 18000, "at": 1.0}}}
        urls, why = m.size_admit_launch(job(), [LOCAL], st, now=2.0)
        self.assertEqual(urls, [])
        self.assertIn("estimate 20000", why)
        self.assertIn("largest cap 18000", why)

    def test_avoid_lane_after_reroute(self):
        self.alpha_serves()
        st = {"lane_caps": {XLANE: {"cap": 64000, "at": 1.0}}}
        urls, why = m.size_admit_launch(job(avoid_lanes=[LANE], est_prompt_tokens=100), [LOCAL], st, now=2.0)
        self.assertEqual((urls, why), ([XTRA], None))


class Reap(Base):
    def test_reroutes_once_to_a_larger_lane_never_the_same(self):
        self.alpha_serves()
        st = {"lane_caps": {LANE: {"cap": 16000, "at": 1.0}, XLANE: {"cap": 64000, "at": 1.0}}}
        j = job()
        msg = m.size_reap(j, st, LOCAL, None, now=2.0)
        self.assertIn("SIZE REROUTE", msg)
        self.assertEqual((j["status"], j["avoid_lanes"], j["size_rerouted"]["to"], j["failure_class"]),
                         ("pending", [LANE], XLANE, None))
        # the second prompt-too-long (anywhere) is needs-split, never another reroute
        j.update(status="failed", failure_detail="mini-swe-runner RESULT: FAIL prompt-too-long x class=SIZE")
        msg2 = m.size_reap(j, st, XTRA, None, now=3.0)
        self.assertIn("NEEDS-SPLIT", msg2)
        self.assertEqual(j["status"], "failed")
        self.assertTrue(j["needs_split"])
        self.assertIn("estimate 20000", j["error"])

    def test_no_larger_lane_is_needs_split_with_estimate_and_cap(self):
        st = {"lane_caps": {LANE: {"cap": 16000, "at": 1.0}}}
        j = job()
        self.assertIn("NEEDS-SPLIT", m.size_reap(j, st, LOCAL, None, now=2.0))
        self.assertEqual(j["status"], "failed")
        self.assertIn("estimate 20000 tokens", j["failure_detail"])
        self.assertIn("largest cap 16000", j["failure_detail"])

    def test_other_failures_untouched(self):
        for d in ("mini-swe-runner RESULT: FAIL APIConnectionError: boom class=INFRA",
                  "mini-swe-runner RESULT: FAIL step-2 LimitsExceeded class=SIZE",
                  "mini-swe-runner RESULT: FAIL tests failed class=MODEL"):
            j = job(failure_detail=d)
            self.assertIsNone(m.size_reap(j, {}, LOCAL, None))
            self.assertEqual((j["status"], j.get("size_rerouted")), ("failed", None))
        self.assertIsNone(m.size_reap(job(status="done"), {}, LOCAL, None))
        self.assertIsNone(m.size_reap(job(runner=None), {}, LOCAL, None))


if __name__ == "__main__":
    unittest.main()
