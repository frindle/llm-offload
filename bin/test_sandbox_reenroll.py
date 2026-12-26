"""sandbox_reenroll: fake targets, fake ssh, fake log text. Run on claude-sandbox, never on the Mac.

    python3 -m unittest -q test_sandbox_reenroll test_sandbox_watch
"""
import importlib.util
import json
import sys
import subprocess
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sp = importlib.util.spec_from_file_location("sandbox_reenroll_t", HERE / "sandbox_reenroll.py")
R = importlib.util.module_from_spec(sp)
sp.loader.exec_module(R)
NOW = 1_800_000_000.0

START = "darkbloom-sandbox info agent_starting host_id=x version=1.3.3\n"
BAD = START + ("darkbloom-sandbox warn session_proof_failed reason=key_cannot_sign\n" * 3 +
               "darkbloom-sandbox error app_attest_key_unusable detail=x\n")
GOOD = START + "darkbloom-sandbox info session_established session_id=u epoch=1 proven=true\n"
ENR = "darkbloom-sandbox info enrollment_finished host_id=y previous_host_id=x\n"
LINK_LOG = ("  Approve this Mac in your browser:\n      https://api-sandbox.darkbloom.dev/device?code=ABCD-EFGH\n"
            "    Code: ABCD-EFGH. Check the Mac shown\n")
OK_LOG = LINK_LOG + "  ✓ Waiting for approval\n  ✓ Enrolled\n    Host e5a...\n"


def agent_json(lin, mac):
    return json.dumps({"workers": {"linux_arm64": {"slots": lin}, "macos_arm64": {"slots": mac}}})


class FakeTarget(R.Target):
    def __init__(self, name="sorna", label="Isla Sorna", local=False, log=GOOD, slots=(3, 2), reenroll="",
                 running=False, launch_result="LAUNCHED", enroll=""):
        super().__init__(name, label, None, local)
        self.enroll = enroll
        self.log, self.slots, self.reenroll, self.running = log, slots, reenroll, running
        self.launch_result, self.launches = launch_result, []

    def fetch(self):
        return {"RUNNING": self.running, "AGENTJSON": agent_json(*self.slots), "LOG": self.log,
                "REENROLL": self.reenroll, "ENROLLJSON": self.enroll}

    def launch(self, linux, macos):
        self.launches.append((linux, macos))
        return self.launch_result


class Base(unittest.TestCase):
    def make(self, *targets, marker=False):
        self.sent, self.state, self.markers = [], {}, []
        self.marker = marker
        self.rn = R.Reenroller(list(targets), self.state,
                               lambda title, msg, url=None, dedupe_key=None: self.sent.append((title, msg, url, dedupe_key)),
                               marker_active=lambda: self.marker, set_run_marker=lambda: self.markers.append("set"),
                               clear_run_marker=lambda: self.markers.append("clear"), out=lambda s: None)
        self.t = targets[0]

    def tick(self, now):
        self.rn.step(now)

    def go_launch(self, t):
        """Healthy tick, then bad held past HOLD_S, returns the time of the launch tick."""
        self.tick(NOW)                       # healthy: records slots
        t.log = BAD
        self.tick(NOW + 60)
        self.tick(NOW + 60 + R.HOLD_S)
        return NOW + 60 + R.HOLD_S


class Detect(Base):
    def test_parse(self):
        self.assertTrue(R.log_state(BAD)["bad"])
        self.assertFalse(R.log_state(GOOD)["bad"])
        self.assertTrue(R.log_state(GOOD)["healthy"])

    def test_session_after_failure_is_no_detect(self):
        self.assertFalse(R.log_state(BAD + "x info session_established id=1\n")["bad"])

    def test_old_failure_before_restart_is_no_detect(self):
        self.assertFalse(R.log_state(BAD + START)["bad"])
        self.assertFalse(R.log_state(BAD + ENR)["bad"])

    def test_session_before_failure_still_bad(self):
        self.assertTrue(R.log_state(GOOD + "x error app_attest_key_unusable\n")["bad"])

    def test_session_proof_failed_alone_is_not_enough(self):
        self.assertFalse(R.log_state(START + "x warn session_proof_failed reason=key_cannot_sign\n")["bad"])

    def test_hold_five_minutes(self):
        t = FakeTarget(log=BAD)
        self.make(t)
        self.tick(NOW)
        self.tick(NOW + R.HOLD_S - 1)
        self.assertEqual(t.launches, [])
        self.tick(NOW + R.HOLD_S)
        self.assertEqual(len(t.launches), 1)

    def test_hold_resets_when_session_appears(self):
        t = FakeTarget(log=BAD)
        self.make(t)
        self.tick(NOW)
        t.log = GOOD
        self.tick(NOW + 200)
        t.log = BAD
        self.tick(NOW + 250)
        self.tick(NOW + 250 + R.HOLD_S - 1)
        self.assertEqual(t.launches, [])
        self.tick(NOW + 250 + R.HOLD_S)
        self.assertEqual(len(t.launches), 1)

    def test_marker_blocks_launch(self):
        t = FakeTarget(log=BAD)
        self.make(t, marker=True)
        self.tick(NOW)
        self.tick(NOW + R.HOLD_S + 10)
        self.assertEqual(t.launches, [])
        self.marker = False
        self.tick(NOW + R.HOLD_S + 70)
        self.assertEqual(len(t.launches), 1)

    def test_unreachable_is_skipped(self):
        t = FakeTarget(log=BAD)
        t.fetch = lambda: None
        self.make(t)
        self.tick(NOW)
        self.tick(NOW + 1000)
        self.assertEqual(t.launches, [])


class Launch(Base):
    def test_one_at_a_time(self):
        t = FakeTarget(log=BAD, running=True)
        self.make(t)
        self.tick(NOW)
        self.tick(NOW + R.HOLD_S + 5)
        self.assertEqual(t.launches, [])

    def test_busy_result_is_not_a_run(self):
        t = FakeTarget(log=BAD, launch_result="BUSY")
        self.make(t)
        self.tick(NOW)
        self.tick(NOW + R.HOLD_S)
        self.assertEqual(len(t.launches), 1)
        self.assertNotIn("run", self.state["reenroll"]["sorna"])

    def test_studio_uses_last_known_good_slots(self):
        t = FakeTarget(log=GOOD, slots=(3, 2))
        self.make(t)
        self.tick(NOW)
        t.slots = (1, 1)                 # installer-style reset seen while bad
        t.log = BAD
        self.tick(NOW + 60)
        self.tick(NOW + 60 + R.HOLD_S)
        self.assertEqual(t.launches, [(3, 2)])

    def test_studio_falls_back_to_current_slots(self):
        t = FakeTarget(log=BAD, slots=(2, 1))
        self.make(t)
        self.tick(NOW)
        self.tick(NOW + R.HOLD_S)
        self.assertEqual(t.launches, [(2, 1)])

    def test_ingen_passes_current_slots(self):
        t = FakeTarget("ingen", "Ingen", local=True, log=GOOD, slots=(4, 1))
        self.make(t)
        self.tick(NOW)
        t.slots = (2, 1)                 # sandbox-slots.sh moved it
        t.log = BAD
        self.tick(NOW + 60)
        self.tick(NOW + 60 + R.HOLD_S)
        self.assertEqual(t.launches, [(2, 1)])
        self.assertIn("set", self.markers)

    def test_launch_script_shape(self):
        s = R.LAUNCH % (3, 2)
        self.assertIn("--linux-slots 3 --macos-slots 2", s)
        self.assertIn("--yes --no-browser", s)
        self.assertIn("sandbox-reenroll.log", s)
        self.assertIn("nohup", s)
        for bad in ("--force", " start", "provider", "report", "uninstall", "pause"):
            self.assertNotIn(bad, s)

    def test_busy_check_matches_a_manual_run(self):
        # A setup the owner starts by hand runs as `darkbloom sandbox setup` (PATH lookup, no "bin/" in argv).
        import re as _re
        pat = _re.search(r"pgrep -f '([^']+)'", R.LAUNCH).group(1)
        self.assertEqual(pat, _re.search(r"pgrep -f '([^']+)'", R.PROBE).group(1))
        for argv in ("darkbloom sandbox setup", "/x/.darkbloom/bin/darkbloom sandbox setup --yes --no-browser"):
            self.assertIsNotNone(_re.search(pat, argv))

    def test_local_runner_detaches_from_launchd_group(self):
        seen = {}

        def run(argv, **kw):
            seen.update(kw, argv=argv)
            return subprocess.CompletedProcess(argv, 0, stdout="LAUNCHED\n", stderr="")
        self.assertEqual(R.local_runner("echo hi", run=run), "LAUNCHED\n")
        self.assertEqual(seen["argv"], ["/bin/zsh", "-s"])
        self.assertEqual(seen["input"], "echo hi")
        self.assertTrue(seen["start_new_session"])


class Notify(Base):
    def run_to_link(self, t):
        at = self.go_launch(t)
        t.running = True
        t.reenroll = LINK_LOG
        return at

    def test_link_from_enroll_json_while_log_is_buffered(self):
        t = FakeTarget(log=BAD)
        self.make(t)
        at = self.go_launch(t)
        t.running = True
        t.enroll = json.dumps({"state": "enrolled", "verification_uri_complete":
                               "https://api-sandbox.darkbloom.dev/device?code=OLDD-CODE"})
        self.tick(at + 60)
        self.assertEqual([s for s in self.sent if s[2]], [])     # a finished enrollment's old code is not sent
        t.enroll = json.dumps({"state": "waiting_for_approval", "verification_uri":
                               "https://api-sandbox.darkbloom.dev/device", "verification_uri_complete":
                               "https://api-sandbox.darkbloom.dev/device?code=ABCD-EFGH"})
        self.tick(at + 120)
        self.tick(at + 180)
        links = [s for s in self.sent if s[2]]
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0][2], "https://api-sandbox.darkbloom.dev/device?code=ABCD-EFGH")
        t.reenroll = LINK_LOG                                     # the same code later flushed to the log: still one
        self.tick(at + 240)
        self.assertEqual(len([s for s in self.sent if s[2]]), 1)

    def test_enroll_link_rejects_junk(self):
        for junk in ("", "not json", "[1]", '{"state":"waiting_for_approval"}', None):
            self.assertEqual(R.enroll_link(junk), "")

    def test_link_notified_once_per_code(self):
        t = FakeTarget(log=BAD)
        self.make(t)
        at = self.run_to_link(t)
        self.tick(at + 60)
        self.tick(at + 120)
        links = [s for s in self.sent if s[2]]
        self.assertEqual(len(links), 1)
        title, msg, url, key = links[0]
        self.assertEqual(title, "Approve Isla Sorna in your browser")
        self.assertEqual(url, "https://api-sandbox.darkbloom.dev/device?code=ABCD-EFGH")
        self.assertIn("Code ABCD-EFGH", msg)
        self.assertIn("linux 3 / macos 2", msg)
        self.assertIn("ABCD-EFGH", key)
        t.reenroll = LINK_LOG.replace("ABCD-EFGH", "WXYZ-1234")
        self.tick(at + 180)
        self.assertEqual(len([s for s in self.sent if s[2]]), 2)

    def test_success(self):
        t = FakeTarget(log=BAD)
        self.make(t)
        at = self.run_to_link(t)
        self.tick(at + 60)
        t.reenroll = OK_LOG
        t.running = False
        t.log = BAD + ENR + GOOD.split("\n", 1)[1]
        self.tick(at + 120)
        done = [s for s in self.sent if s[0].startswith("Sandbox re-enrolled")]
        self.assertEqual(len(done), 1)
        self.assertEqual(done[0][0], "Sandbox re-enrolled: Isla Sorna")
        self.assertIn("Slots restored to linux 3 / macos 2.", done[0][1])
        self.assertNotIn("run", self.state["reenroll"]["sorna"])
        self.tick(at + 180)
        self.assertEqual(len([s for s in self.sent if s[0].startswith("Sandbox re-enrolled")]), 1)

    def test_success_slot_mismatch_alerts(self):
        t = FakeTarget(log=BAD, slots=(3, 2))
        self.make(t)
        at = self.run_to_link(t)
        self.tick(at + 60)
        t.reenroll, t.running, t.slots = OK_LOG, False, (1, 1)
        t.log = BAD + ENR + GOOD.split("\n", 1)[1]
        self.tick(at + 120)
        self.assertTrue(any("slots differ" in s[0] and "check them" in s[1] for s in self.sent))

    def test_enrolled_but_no_session_alerts(self):
        t = FakeTarget(log=BAD)
        self.make(t)
        at = self.run_to_link(t)
        t.reenroll, t.running = OK_LOG, False
        self.tick(at + 60)
        self.tick(at + 60 + R.ENROLLED_WAIT_S + 1)
        self.assertTrue(any("no session" in s[0] for s in self.sent))


class Retry(Base):
    def test_expired_code_retries_after_cooldown(self):
        t = FakeTarget(log=BAD)
        self.make(t)
        at = self.go_launch(t)
        t.running, t.reenroll = True, LINK_LOG
        self.tick(at + 60)
        t.running, t.reenroll = False, LINK_LOG + "  Code expired\n"
        self.tick(at + 120)                                   # exited without Enrolled
        self.assertNotIn("run", self.state["reenroll"]["sorna"])
        self.tick(at + 120 + R.HOLD_S + 60)                   # held again but still cooling down
        self.assertEqual(len(t.launches), 1)
        self.tick(at + 120 + R.COOLDOWN_S + R.HOLD_S)
        self.assertEqual(len(t.launches), 2)

    def test_daily_cap_and_alert(self):
        t = FakeTarget(log=BAD)
        self.make(t)
        now = NOW
        self.tick(now)
        for i in range(R.MAX_TRIES):
            now += R.COOLDOWN_S + R.HOLD_S + 60
            self.tick(now)                      # hold begins or launches
            if len(t.launches) == i:
                self.tick(now + R.HOLD_S)
            t.running = True
            self.tick(now + 90)
            t.running = False
            self.tick(now + 120)
            now += 120
        self.assertEqual(len(t.launches), R.MAX_TRIES)
        now += R.COOLDOWN_S + R.HOLD_S + 60
        self.tick(now)
        self.tick(now + R.HOLD_S)
        self.tick(now + R.HOLD_S + 60)
        self.assertEqual(len(t.launches), R.MAX_TRIES)
        caps = [s for s in self.sent if s[0].startswith("Sandbox re-enroll gave up")]
        self.assertEqual(len(caps), 1)
        # after 24 h the window frees up
        self.tick(now + R.WINDOW_S + 10)
        self.tick(now + R.WINDOW_S + 10 + R.HOLD_S)
        self.assertEqual(len(t.launches), R.MAX_TRIES + 1)

    def test_machines_are_independent(self):
        a, b = FakeTarget("sorna", "Isla Sorna", log=BAD), FakeTarget("nublar", "Isla Nublar", log=GOOD)
        self.make(a, b)
        self.tick(NOW)
        self.tick(NOW + R.HOLD_S)
        self.assertEqual((len(a.launches), len(b.launches)), (1, 0))


class DriftTarget(FakeTarget):
    def __init__(self, *a, jobs=0, fix_result="APPLIED", **k):
        super().__init__(*a, **k)
        self.jobs, self.fix_result, self.fixes = jobs, fix_result, []

    def fetch(self):
        f = super().fetch()
        f["STATUS"] = json.dumps({"jobs_running": self.jobs})
        return f

    def fix_slots(self, linux, macos):
        self.fixes.append((linux, macos))
        if self.fix_result == "APPLIED":
            self.slots = (linux, macos)
        return self.fix_result


class Drift(Base):
    DES = {"sorna": (3, 2)}

    def make(self, *targets, marker=False):
        super().make(*targets, marker=marker)
        self.rn.desired = dict(self.DES)

    def test_pure_drift(self):
        self.assertIsNone(R.drift((3, 2), (3, 2)))
        self.assertEqual(R.drift((3, 2), (2, 1)), (3, 2))
        self.assertIsNone(R.drift(None, (2, 1)))
        self.assertIsNone(R.drift((3, 2), None))

    def test_load_desired_skips_dynamic_and_bad(self):
        import tempfile, os
        d = tempfile.mkdtemp()
        p = os.path.join(d, "d.json")
        open(p, "w").write(json.dumps({"macs": {"a": {"linux": 3, "macos": 2}, "ingen": {"dynamic": True},
                                                "b": {"linux": "x", "macos": 1}, "c": {"linux": -1, "macos": 1}}}))
        self.assertEqual(R.load_desired(p), {"a": (3, 2)})
        self.assertEqual(R.load_desired(os.path.join(d, "missing.json")), {})

    def test_load_desired_zero_rules(self):
        import tempfile, os
        p = os.path.join(tempfile.mkdtemp(), "d.json")
        open(p, "w").write(json.dumps({"macs": {"a": {"linux": 0, "macos": 2}, "b": {"linux": 0, "macos": 0},
                                                "c": {"linux": 1, "macos": 3}, "d": {"linux": 3, "macos": -1}}}))
        self.assertEqual(R.load_desired(p), {"a": (0, 2)})

    def test_parse_slots_missing_platform_is_zero(self):
        self.assertEqual(R.parse_slots(json.dumps({"workers": {"macos_arm64": {"slots": 2}}})), (0, 2))
        self.assertIsNone(R.parse_slots(json.dumps({"workers": {}})))
        self.assertIsNone(R.parse_slots("junk"))

    def fix(self, linux, mac, cfg):
        import tempfile, os, re, subprocess as sp
        p = os.path.join(tempfile.mkdtemp(), "agent.json")
        open(p, "w").write(json.dumps(cfg))
        code = re.search(r"<<'EOFJ'.*?\n(.*?)\nEOFJ", R.FIXSLOTS % (linux, mac), re.S).group(1)
        r = sp.run([sys.executable, "-", p, str(linux), str(mac)], input=code, capture_output=True, text=True)
        return r.returncode, json.load(open(p))

    def test_fixslots_zero_linux_removes_worker(self):
        cfg = {"workers": {"linux_arm64": {"slots": 3}, "macos_arm64": {"slots": 1}},
               "disks": [{"linux_slots": 3, "macos_slots": 1}],
               "agent_sessions": {"enabled": True, "images_root": "/x/agent-images", "macos_images_root": "/x/m", "macos_worker": "/x/w"}}
        rc, out = self.fix(0, 2, cfg)
        self.assertEqual(rc, 0)
        self.assertEqual(out["workers"], {"macos_arm64": {"slots": 2}})
        self.assertEqual(out["disks"], [{"linux_slots": 0, "macos_slots": 2}])
        # what the installer wrote on Ingen at 0 Linux: images_root needs a linux worker, the macOS fields stay
        self.assertEqual(out["agent_sessions"], {"enabled": True, "macos_images_root": "/x/m", "macos_worker": "/x/w"})

    def test_fixslots_refuses_both_zero_and_missing_entry(self):
        cfg = {"workers": {"macos_arm64": {"slots": 2}}}
        self.assertNotEqual(self.fix(0, 0, cfg)[0], 0)
        rc, out = self.fix(3, 2, cfg)             # linux has no workers entry: error, nothing invented
        self.assertNotEqual(rc, 0)
        self.assertEqual(out, cfg)

    def test_matching_slots_do_nothing(self):
        t = DriftTarget(slots=(3, 2))
        self.make(t)
        self.tick(NOW)
        self.assertEqual(t.fixes, [])

    def test_drift_is_fixed_without_enroll(self):
        t = DriftTarget(slots=(2, 1))
        self.make(t)
        self.tick(NOW)
        self.assertEqual(t.fixes, [(3, 2)])
        self.assertEqual(t.launches, [])
        self.assertEqual(self.sent, [])
        self.tick(NOW + 60)                      # now matches: no second fix
        self.assertEqual(t.fixes, [(3, 2)])

    def test_never_fixes_under_a_running_job_or_unknown_jobs(self):
        t = DriftTarget(slots=(2, 1), jobs=1)
        self.make(t)
        self.tick(NOW)
        self.assertEqual(t.fixes, [])
        t2 = FakeTarget(slots=(2, 1))            # no STATUS at all
        self.make(t2)
        self.tick(NOW)
        self.assertFalse(hasattr(t2, "fixes"))

    def test_marker_and_running_setup_block_fix(self):
        t = DriftTarget(slots=(2, 1))
        self.make(t, marker=True)
        self.tick(NOW)
        self.assertEqual(t.fixes, [])
        t = DriftTarget(slots=(2, 1), running=True)
        self.make(t)
        self.tick(NOW)
        self.assertEqual(t.fixes, [])

    def test_failed_fix_alerts_once_cooldown_and_cap(self):
        t = DriftTarget(slots=(2, 1), fix_result="ERROR")
        self.make(t)
        self.tick(NOW)
        self.assertEqual(len(t.fixes), 1)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("drifted", self.sent[0][0])
        self.tick(NOW + 60)                      # cooldown
        self.assertEqual(len(t.fixes), 1)
        for i in range(1, 8):
            self.tick(NOW + i * R.DRIFT_COOLDOWN_S + i)
        self.assertEqual(len(t.fixes), R.MAX_TRIES)
        self.assertEqual(len(self.sent), 1)      # one alert for the whole drift

    def test_deferred_fix_is_not_a_try(self):
        t = DriftTarget(slots=(2, 1), fix_result="JOBS")
        self.make(t)
        for i in range(10):
            self.tick(NOW + i * 60)
        self.assertEqual(self.state["reenroll"]["sorna"]["drift_tries"], [])

    def test_setup_always_gets_desired_slots(self):
        t = DriftTarget(slots=(2, 1))
        self.make(t)
        self.tick(NOW)                           # healthy and drifted: fixed (slots now 3,2)
        t.slots = (1, 1)                         # installer-style reset while key is bad
        t.log = BAD
        self.tick(NOW + 60)
        self.tick(NOW + 60 + R.HOLD_S)
        self.assertEqual(t.launches, [(3, 2)])

    def test_no_entry_means_not_enforced(self):
        t = DriftTarget("ingen", "Ingen", local=True, slots=(2, 1))
        self.make(t)
        self.tick(NOW)
        self.assertEqual(t.fixes, [])

    def test_fix_script_shape(self):
        script = R.FIXSLOTS % (3, 2)
        self.assertIn('agent.json', script)
        self.assertNotIn("sudo", script)
        self.assertNotIn("darkbloom start", script)
        self.assertNotIn("rm ", script)


class Ssh(unittest.TestCase):
    PEER = {"name": "sorna", "hosts": ["h1", "h2"], "user": "u", "key": "~/.ssh/k", "host_key_alias": "alias"}

    def test_script_on_stdin_never_argv(self):
        calls = []

        def run(argv, input=None, **kw):
            calls.append((argv, input))
            return subprocess.CompletedProcess(argv, 0, stdout="@@RUNNING\nno\n@@END\n", stderr="")
        t = R.Target("sorna", "Isla Sorna", R.make_ssh_runner(self.PEER, run))
        self.assertFalse(t.fetch()["RUNNING"])
        argv, stdin = calls[0]
        self.assertEqual(argv[-2:], ["/bin/zsh", "-s"])
        self.assertIn("BatchMode=yes", argv)
        self.assertIn("ConnectTimeout=5", argv)
        self.assertIn("HostKeyAlias=alias", argv)
        self.assertNotIn("pgrep", " ".join(argv))
        self.assertIn("pgrep", stdin)

    def test_launch_over_ssh_and_host_fallback(self):
        calls = []

        def run(argv, input=None, **kw):
            calls.append(argv)
            if "u@h1" in argv:
                return subprocess.CompletedProcess(argv, 255, stdout="", stderr="no route")
            return subprocess.CompletedProcess(argv, 0, stdout="LAUNCHED\n", stderr="")
        t = R.Target("sorna", "Isla Sorna", R.make_ssh_runner(self.PEER, run))
        self.assertEqual(t.launch(3, 2), "LAUNCHED")
        self.assertEqual(len(calls), 2)

    def test_all_hosts_down_is_none(self):
        def run(argv, input=None, **kw):
            return subprocess.CompletedProcess(argv, 255, stdout="", stderr="")
        t = R.Target("sorna", "Isla Sorna", R.make_ssh_runner(self.PEER, run))
        self.assertIsNone(t.fetch())

    def test_probe_parse_and_log_parse(self):
        p = R.parse_probe("@@RUNNING\nyes\n@@AGENTJSON\n%s\n@@LOG\n%s@@REENROLL\n%s@@END\n" %
                          (agent_json(3, 2), BAD, LINK_LOG))
        self.assertTrue(p["RUNNING"])
        self.assertEqual(R.parse_slots(p["AGENTJSON"]), (3, 2))
        self.assertTrue(R.log_state(p["LOG"])["bad"])
        self.assertEqual(R.parse_reenroll_log(p["REENROLL"])["links"][0][0], "ABCD-EFGH")
        self.assertIsNone(R.parse_probe("garbage"))


class TickWiring(Base):
    def test_tick_runs_reenroll_and_alert_text(self):
        import tempfile
        sw = importlib.util.spec_from_file_location("sw_t", HERE / "sandbox-watch.py")
        W = importlib.util.module_from_spec(sw)
        sw.loader.exec_module(W)
        with tempfile.TemporaryDirectory() as td:
            r = Path(td)
            (r / "sb/agent").mkdir(parents=True)
            (r / "dk").mkdir()
            cfg = W.Cfg(r / "sb", r / "dk", r / "dk/s.json", r / "dk/m.json")
            cfg.log.write_text(BAD)
            t = FakeTarget(log=BAD)
            self.make(t)
            import os
            os.environ["INFRA_INCIDENTS_PATH"] = str(r / "inc.jsonl")
            pages = []
            W.tick(cfg, now=NOW, notify=lambda a, b: pages.append((a, b)), record=lambda *a, **k: None,
                   out=lambda s: None, reenroll=self.rn)
            W.tick(cfg, now=NOW + R.HOLD_S, notify=lambda a, b: pages.append((a, b)), record=lambda *a, **k: None,
                   out=lambda s: None, reenroll=self.rn)
            self.assertEqual(len(t.launches), 1)
            self.assertTrue(any("automatic" in b and "approval tap" in b for a, b in pages))
            st = json.loads((r / "dk/s.json").read_text())
            self.assertIn("sorna", st["reenroll"])


if __name__ == "__main__":
    unittest.main()
