"""Pure tests for queue_lanes.py (made-up peers, no network, no queue state)."""
import json
import re
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import queue_lanes as ql

PEERS = [{"name": "alpha", "hosts": ["192.0.2.10", "192.0.2.11"], "user": "u1", "key": "~/k/id_x",
          "host_key_alias": "192.0.2.11", "lan_hosts": ["192.0.2.11"]},
         {"name": "beta", "hosts": ["192.0.2.20"], "user": "u1"}]


def parse_status(t):
    out = {}
    if "Daemon: running" in t:
        out["daemon_running"] = True
    if "Warm models: m1" in t:
        out["warm"] = ["m1"]
    if "unfinished: 2" in t:
        out["unfinished"] = 2
    if "served: 5" in t:
        out["served"] = 5
    return out


class Extra(unittest.TestCase):
    def test_enabled(self):
        self.assertEqual(ql.enabled_extra_lanes({}), [])
        self.assertEqual(ql.enabled_extra_lanes({"EXTRA_DARKBLOOM_LANES": "Alpha, beta alpha"}), ["alpha", "beta"])

    def test_lane_names(self):
        self.assertEqual(ql.lane_for_peer("alpha"), "studio-db-alpha")
        self.assertEqual(ql.peer_for_lane("studio-db-alpha"), "alpha")
        self.assertIsNone(ql.peer_for_lane("studio-db"))
        self.assertEqual(ql.mac_for_lane("studio-db"), "local")

    def test_peers_and_forward(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "peers.json"
            p.write_text(json.dumps(PEERS))
            peers = ql.load_peers(p)
            self.assertEqual(sorted(peers), ["alpha", "beta"])
            self.assertEqual(ql.load_peers(Path(d) / "none.json"), {})
        cmd = ql.ssh_forward_cmd(PEERS[0], "192.0.2.10", 18100, 8123)
        self.assertIn("127.0.0.1:18100:127.0.0.1:8123", cmd)
        self.assertNotIn("0.0.0.0", " ".join(cmd))
        self.assertEqual(cmd[-1], "u1@192.0.2.10")
        self.assertIn("HostKeyAlias=192.0.2.11", cmd)
        self.assertIn("ExitOnForwardFailure=yes", cmd)
        self.assertEqual(ql.ssh_probe_cmd(PEERS[1], "192.0.2.20")[-2:], ["u1@192.0.2.20", "bash -s"])
        self.assertEqual(ql.forward_port(1, {"EXTRA_LANE_PORT_BASE": "19000"}), 19001)
        self.assertEqual(ql.base_url(18100), "http://127.0.0.1:18100")

    def test_parse_probe(self):
        text = ('@@local\n{"port": 8123, "api_key": "k-test"}\n@@loaded\n{"models": [{"id": "m1"}]}\n'
                "@@status\nDaemon: running\nWarm models: m1\n")
        o = ql.parse_probe(text, parse_status)
        self.assertEqual((o["port"], o["api_key"], o["loaded"]), (8123, "k-test", ["m1"]))
        self.assertEqual(o["status"]["warm"], ["m1"])
        o = ql.parse_probe("@@local\nnot json\n@@loaded\n[\"a\",\"b\"]\n@@status\n", parse_status)
        self.assertEqual(o["loaded"], ["a", "b"])
        self.assertNotIn("port", o)
        self.assertEqual(ql.parse_probe("", parse_status)["status"], {})
        self.assertIsNone(o["pinned"])
        ap = {"configured": {"pinned_models": ["a", "b"]}, "live": {"pinned_models": ["b", "c"], "selected_models": ["a"]}}
        o = ql.parse_probe("@@status\n\n@@autopilot\n" + json.dumps(ap) + "\n", parse_status)
        self.assertEqual(o["pinned"], ["b", "c", "a"])
        self.assertIsNone(ql.parse_probe("@@autopilot\nnot json\n", parse_status)["pinned"])

    def test_parse_probe_file_without_final_newline(self):
        # Darkbloom writes local.json with no final newline, so a marker can land at the end of its last line
        text = ('@@local\n{"port": 8001, "base_url": "http://192.0.2.5:8001/v1", "api_key": "k-test"}@@loaded\n'
                '{"models": [{"id": "m1"}]}\n@@ram\n103079215104\n\n@@status\nDaemon: running\n')
        o = ql.parse_probe(text, parse_status)
        self.assertEqual((o["port"], o["base_url"], o["api_key"], o["loaded"]),
                         (8001, "http://192.0.2.5:8001/v1", "k-test", ["m1"]))

    def test_probe_script_starts_each_later_marker_on_a_new_line(self):
        src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "queue-peer-probe.sh")).read()
        markers = re.findall(r'(echo|printf) "(\\n)?@@(\w+)', src)
        self.assertEqual([m[2] for m in markers], ["local", "loaded", "ram", "status", "autopilot"])
        for kind, nl, name in markers[1:]:
            self.assertEqual((kind, nl), ("printf", "\\n"), name)


class Paid(unittest.TestCase):
    def ok(self, **kw):
        st = {"daemon_running": True, "warm": ["m1"], "unfinished": 0, "served": 5}
        st.update(kw)
        return {"status": st}

    def test_rules(self):
        self.assertIsNotNone(ql.remote_paid_wait(None, None, False, 100, 0)[0])
        self.assertIsNotNone(ql.remote_paid_wait({"status": {}}, None, False, 100, 0)[0])
        self.assertIsNotNone(ql.remote_paid_wait(self.ok(daemon_running=False), 5, False, 100, 0)[0])
        self.assertIsNotNone(ql.remote_paid_wait(self.ok(warm=[]), 5, False, 100, 0)[0])
        self.assertIn("unfinished", ql.remote_paid_wait(self.ok(unfinished=1), 5, False, 100, 0)[0])
        self.assertEqual(ql.remote_paid_wait(self.ok(), 5, False, 100, 0), (None, 0))

    def test_served_cooldown(self):
        why, t = ql.remote_paid_wait(self.ok(served=9), 5, False, 100, 0)
        self.assertIn("paid", why)
        self.assertEqual(t, 100)
        self.assertIsNotNone(ql.remote_paid_wait(self.ok(served=9), 9, False, 130, t)[0])
        self.assertIsNone(ql.remote_paid_wait(self.ok(served=9), 9, False, 170, t)[0])
        # our own job moved the counter: not paid
        self.assertEqual(ql.remote_paid_wait(self.ok(served=9), 5, True, 100, 0), (None, 0))


class Health(unittest.TestCase):
    def test_stalled_jobs(self):
        jobs = [{"id": "a", "log_path": "/a", "launched_epoch": 0}, {"id": "b", "log_path": "/b"},
                {"id": "c"}]
        mt = {"/a": 1000, "/b": 10}.get
        got = ql.stalled_jobs(jobs, 1000 + 20 * 60, 15, mtime=lambda p: mt(p))
        self.assertEqual([j["id"] for j, _ in got], ["a", "b"])
        got = ql.stalled_jobs(jobs, 1000 + 5 * 60, 15, mtime=lambda p: mt(p))
        self.assertEqual([j["id"] for j, _ in got], ["b"])
        self.assertEqual(ql.stalled_jobs([{"id": "z", "launched_epoch": 0}], 2000, 15, mtime=lambda p: None)[0][1], 2000)

    def test_stall_down_once_and_recover(self):
        h, ev = ql.health_step({}, {"stalled": True, "stall_reason": "job x idle 20 min"}, 1000)
        self.assertEqual(ev, [("down", "stalled", "job x idle 20 min")])
        self.assertEqual(ql.down_reason(h), "job x idle 20 min")
        h, ev = ql.health_step(h, {"stalled": True, "stall_reason": "job x idle 21 min"}, 1060)
        self.assertEqual(ev, [])
        # warm again but inside the cooldown: stays down
        h, ev = ql.health_step(h, {"stalled": False, "model": "warm", "reachable": True}, 1100)
        self.assertTrue(h["down"])
        h, ev = ql.health_step(h, {"stalled": False, "model": "warm", "reachable": True}, 1000 + 700)
        self.assertEqual(ev, [("up", "stalled")])
        self.assertIsNone(ql.down_reason(h))

    def test_stall_recovers_on_progress(self):
        h, _ = ql.health_step({}, {"stalled": True}, 1000)
        h, ev = ql.health_step(h, {"stalled": False, "progress": True, "model": "unknown"}, 1010)
        self.assertEqual(ev, [("up", "stalled")])

    def test_no_model_grace(self):
        o = {"model": "none", "reachable": True}
        h, ev = ql.health_step({}, o, 1000)
        self.assertEqual(ev, [])
        h, ev = ql.health_step(h, o, 1119)
        self.assertEqual(ev, [])
        h, ev = ql.health_step(h, o, 1121)
        self.assertEqual(ev[0][:2], ("down", "no-model"))
        h, ev = ql.health_step(h, {"model": "unknown"}, 1200)
        self.assertTrue(h["down"])
        h, ev = ql.health_step(h, {"model": "warm"}, 1300)
        self.assertEqual(ev, [("up", "no-model")])

    def test_blip_does_not_trip(self):
        h, _ = ql.health_step({}, {"model": "none"}, 1000)
        h, ev = ql.health_step(h, {"model": "warm"}, 1050)
        h, ev = ql.health_step(h, {"model": "none"}, 1200)
        self.assertEqual(ev, [])
        self.assertFalse(h.get("down"))

    def test_unreachable(self):
        h, _ = ql.health_step({}, {"reachable": False}, 1000)
        h, ev = ql.health_step(h, {"reachable": False}, 1200)
        self.assertEqual(ev[0][:2], ("down", "unreachable"))
        h, ev = ql.health_step(h, {"reachable": True}, 1300)
        self.assertEqual(ev, [("up", "unreachable")])


class Log(unittest.TestCase):
    def test_classify(self):
        self.assertEqual(ql.classify("resell-triage-1"), "business")
        self.assertEqual(ql.classify("bloom-ledger-x"), "business")
        self.assertEqual(ql.classify("plex-cleanup"), "personal")
        self.assertEqual(ql.classify("arr-thing"), "unclassified")
        self.assertEqual(ql.classify("x", bundle="resell-rt"), "business")
        env = {"LOCAL_WORK_PURPOSES": json.dumps({"arr-": "personal", "bogus": "nonsense"})}
        self.assertEqual(ql.classify("arr-thing", env=env), "personal")
        self.assertEqual(ql.classify("resell-x", env=env), "unclassified")

    def test_paths(self):
        env = {"LOCAL_WORK_LOG_DIR": "/tmp/x"}
        self.assertEqual(ql.work_log_path("alpha", env), Path("/tmp/x/local-work-alpha.jsonl"))
        env["LOCAL_WORK_LOG_ALPHA"] = "/tmp/y.jsonl"
        self.assertEqual(ql.work_log_path("alpha", env), Path("/tmp/y.jsonl"))

    def test_append(self):
        with tempfile.TemporaryDirectory() as d:
            env = {"LOCAL_WORK_LOG_DIR": d}
            job = {"label": "resell-triage", "launched_epoch": 100.4}
            r = ql.append_work(job, "studio-db", 160.9, env)
            self.assertEqual(r, {"start": 100, "end": 160, "purpose": "business", "label": "resell-triage"})
            ql.append_work({"label": "zzz", "launched_epoch": 5}, "studio-db-alpha", 9, env)
            self.assertIsNone(ql.append_work({"label": "no-start"}, "studio-db", 9, env))
            lines = (Path(d) / "local-work-local.jsonl").read_text().splitlines()
            self.assertEqual(len(lines), 1)
            self.assertEqual(json.loads(lines[0])["purpose"], "business")
            self.assertEqual(json.loads((Path(d) / "local-work-alpha.jsonl").read_text())["purpose"], "unclassified")


class FallbackModes(unittest.TestCase):
    def test_mode(self):
        self.assertEqual(ql.extra_lanes_mode({}), "overflow")
        self.assertEqual(ql.extra_lanes_mode({"EXTRA_LANES_MODE": "Fallback"}), "fallback")
        self.assertEqual(ql.extra_lanes_mode({"EXTRA_LANES_MODE": "bogus"}), "overflow")

    def test_models_ok_parse(self):
        self.assertEqual(ql.models_ok({}), {})
        self.assertEqual(ql.models_ok({"EXTRA_LANE_MODELS_OK": "not json"}), {})
        self.assertEqual(ql.models_ok({"EXTRA_LANE_MODELS_OK": '{"A": ["B", "c"], "d": "E"}'}),
                         {"a": ["b", "c"], "d": ["e"]})

    def test_model_accepted(self):
        ok = {"a": ["b"]}
        self.assertTrue(ql.model_accepted("A", "a", ok))
        self.assertTrue(ql.model_accepted("a", "B", ok))
        self.assertFalse(ql.model_accepted("a", "c", ok))
        self.assertFalse(ql.model_accepted("b", "a", ok))          # substitution is one-way
        self.assertFalse(ql.model_accepted("", "a", ok))
        self.assertFalse(ql.model_accepted("a", None, ok))
        self.assertFalse(ql.model_accepted("", "", ok))

    def test_model_accepted_mapped_id(self):
        ok = {"b": ["c"]}
        self.assertTrue(ql.model_accepted("name:27b-q4_K_M", "Served-B", ok, "served-b"))
        self.assertTrue(ql.model_accepted("name:27b-q4_K_M", "c", ok, "b"))     # a listed substitute of the mapped id
        self.assertFalse(ql.model_accepted("name:27b-q4_K_M", "served-b", ok))  # no mapped id given
        self.assertFalse(ql.model_accepted("a", "x", ok, "b"))
        self.assertFalse(ql.model_accepted("a", "b", ok, "c"))                  # one-way
        self.assertFalse(ql.model_accepted("a", "", ok, "a"))

    def test_private_row_rules(self):
        docsum = {"runner": "/h/bin/docsum_run.py"}
        prompt = {"runner": "/h/bin/prompt-json-runner.py", "host_pref": "prompt"}
        plain = {"runner": "/h/bin/mini-swe-runner.py", "host_pref": "auto"}
        self.assertTrue(ql.is_private_row(docsum))
        self.assertTrue(ql.is_private_row(prompt))
        self.assertTrue(ql.is_private_row({"host_pref": "prompt"}))
        self.assertFalse(ql.is_private_row(plain))
        self.assertFalse(ql.is_private_row(None))
        for cfg in (None, {}, {"private_ok": False}, {"private_ok": "true"}, {"private_ok": 1}):
            self.assertFalse(ql.peer_takes_row(docsum, cfg))
            self.assertTrue(ql.peer_takes_row(plain, cfg))
        self.assertTrue(ql.peer_takes_row(docsum, {"private_ok": True}))
        self.assertTrue(ql.peer_takes_row(prompt, {"private_ok": True}))

    def test_reach_grace(self):
        self.assertEqual(ql.down_grace_s({}), 300.0)
        self.assertEqual(ql.down_grace_s({"EXTRA_LANES_DOWN_GRACE_S": "60"}), 60.0)
        st = ql.reach_step({}, False, 100)
        self.assertFalse(ql.reach_down(st, 399, 300))
        st = ql.reach_step(st, False, 399)
        self.assertEqual(st["bad_since"], 100)
        self.assertTrue(ql.reach_down(st, 400, 300))
        self.assertEqual(ql.reach_step(st, True, 500), {})
        self.assertFalse(ql.reach_down({}, 10 ** 9, 300))


if __name__ == "__main__":
    unittest.main()
