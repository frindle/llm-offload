"""darkbloom-provider-watch: fake runner, fake peers file (192.0.2.x), canned logs. Run on claude-sandbox, never on the Mac.

    python3 -m unittest -q test_darkbloom_provider_watch
"""
import importlib.util
import json
import os
import re
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sp = importlib.util.spec_from_file_location("dpw_t", HERE / "darkbloom-provider-watch.py")
W = importlib.util.module_from_spec(sp)
sp.loader.exec_module(W)

T0 = 1_800_000_000.0
STARTUP = "2026-12-08T01:00:00-0800 info App Attest entitlement evidence (startup): start_reason=update\n"


def reply(alive=True, daemon="running", log="", wdog="", disk=None, agent=None):
    st = json.dumps({"daemon": daemon, "version": "0.10.25"}) if daemon else ""
    d = "" if disk is None else "@@DISK\n%s\n" % ("mounted" if disk else "missing")
    a = "" if agent is None else "@@AGENT\n%s\n" % agent
    return "@@PID\n%s\n@@STATUS\n%s\n@@LOG\n%s\n@@WDOG\n%s\n%s%s@@END\n" % ("running" if alive else "stopped", st, log, wdog, d, a)


def wl(t, msg):
    return "[%s] watchdog: %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t)), msg)


class Fake:
    """Records every (argv, script); answers per host from `answers` ({host or 'local': text | None | 'timeout'})."""
    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def __call__(self, argv, stdin, timeout):
        self.calls.append((argv, stdin))
        key = "local" if argv[0] == "bash" else next((h for h in self.answers if any(a.endswith("@" + h) for a in argv)), None)
        a = self.answers.get(key)
        if a == "decode":
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
        if a == "timeout":
            import subprocess
            raise subprocess.TimeoutExpired(argv, timeout)
        return (255, "", "no route") if a is None else (0, a, "")


class Base(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        d = Path(self.d.name)
        W.STATE_FILE, W.LOG_FILE = d / "state.json", d / "log" / "w.log"
        W.DOWN_ALERT_S = 900
        W.MLX_STATE = d / "no-mlx-state.json"
        os.environ.pop("PW_SSH", None)
        os.environ["PW_NO_LOCAL"] = ""
        os.environ.pop("PW_NO_LOCAL")
        self.sent = []
        self._n = W.notify
        W.notify = lambda title, msg, key, s: self.sent.append((title, msg, key))
        W.step.__defaults__ = (W.notify,)
        self.peers = [{"name": "sorna", "hosts": ["192.0.2.10", "192.0.2.11"], "user": "owner",
                       "key": "~/.ssh/id_ed25519_studios", "host_key_alias": "192.0.2.11"}]

    def tearDown(self):
        W.notify = self._n
        W.step.__defaults__ = (self._n,)
        self.d.cleanup()

    def tick(self, t, answers):
        os.environ["PW_NOW"] = str(t)
        f = Fake(answers)
        W.main(runner=f, peers=self.peers)
        return f


class TestTimerAndAlerts(Base):
    def test_single_alert_after_timer_then_recovery(self):
        down = {"local": reply(), "192.0.2.10": reply(alive=False, log=STARTUP * 6), "192.0.2.11": None}
        self.tick(T0, down)
        self.assertEqual(self.sent, [])
        self.tick(T0 + 600, down)
        self.assertEqual(self.sent, [])
        self.tick(T0 + 960, down)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("sorna", self.sent[0][0])
        self.assertIn("crash loop", self.sent[0][1])
        self.tick(T0 + 1200, down)
        self.tick(T0 + 5000, down)
        self.assertEqual(len(self.sent), 1, "one outage = one alert")
        self.tick(T0 + 5400, {"local": reply(), "192.0.2.10": reply(), "192.0.2.11": None})
        self.assertEqual(len(self.sent), 2)
        self.assertIn("recovered", self.sent[1][0])
        self.assertIn("1h 30m", self.sent[1][1])
        self.tick(T0 + 5520, {"local": reply(), "192.0.2.10": reply()})
        self.assertEqual(len(self.sent), 2)
        log = W.LOG_FILE.read_text().splitlines()
        self.assertEqual(len(log), 3, log)      # sorna down, sorna recovered, local ok? (local ok logged once)

    def test_blip_under_timer_never_alerts(self):
        self.tick(T0, {"local": reply(), "192.0.2.10": reply(daemon="stopped")})
        self.tick(T0 + 300, {"local": reply(), "192.0.2.10": reply()})
        self.tick(T0 + 2000, {"local": reply(), "192.0.2.10": reply()})
        self.assertEqual(self.sent, [])

    def test_alive_but_status_not_running_is_down(self):
        self.tick(T0, {"local": reply(daemon="stopped"), "192.0.2.10": reply()})
        self.tick(T0 + 1000, {"local": reply(daemon="stopped"), "192.0.2.10": reply()})
        self.assertEqual(len(self.sent), 1)
        self.assertIn("this-mac", self.sent[0][0])

    def test_unreadable_status_with_live_pid_is_not_an_outage(self):
        a = {"local": reply(daemon=None), "192.0.2.10": reply()}
        self.tick(T0, a)
        self.tick(T0 + 2000, a)
        self.assertEqual(self.sent, [])


class TestUnreachable(Base):
    def test_unreachable_alerts_as_own_reason(self):
        a = {"local": reply(), "192.0.2.10": None, "192.0.2.11": "timeout"}
        self.tick(T0, a)
        self.tick(T0 + 800, a)
        self.assertEqual(self.sent, [])
        self.tick(T0 + 905, a)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("unreachable over ssh", self.sent[0][0])
        self.tick(T0 + 3000, a)
        self.assertEqual(len(self.sent), 1)
        self.tick(T0 + 3100, {"local": reply(), "192.0.2.10": reply()})
        self.assertIn("recovered", self.sent[-1][0])

    def test_garbage_reply_counts_as_unreachable(self):
        a = {"local": reply(), "192.0.2.10": "Welcome banner only\n", "192.0.2.11": "x"}
        self.tick(T0, a)
        self.assertEqual(json.loads(W.STATE_FILE.read_text())["macs"]["sorna"]["status"], "unreachable")


class TestClassify(unittest.TestCase):
    def test_reasons(self):
        c = W.classify
        self.assertEqual(c("", "watchdog: v0.10.24 remains quarantined; not reinstalling it: automatic rollback after 3 failed starts")[0],
                         "version quarantined / rolled back")
        self.assertIn("crash loop (many restarts)", c(STARTUP * 5))
        self.assertIn("crash loop (many restarts)", c("", "watchdog: crash-loop backend guard tripped after 9 short-uptime restarts"))
        self.assertNotIn("crash loop (many restarts)", c(STARTUP * 2))
        self.assertEqual(c("darkbloom-sandbox warn session_proof_failed reason=key_cannot_sign"), ["attestation / key error"])
        self.assertEqual(c("error: App Attest key unusable: failed"), ["attestation / key error"])
        self.assertEqual(c("error: Permission denied reading /Users/x/.cache/models--a--b/snapshots/1/model.safetensors"),
                         ["model folder unreadable"])
        self.assertEqual(c("model.safetensors: No such file or directory"), ["model folder unreadable"])
        self.assertEqual(c("info all quiet"), ["unknown (provider not running)"])
        self.assertEqual(c("", ""), ["unknown (provider not running)"])


class TestHostsAndSafety(Base):
    def test_host_fallback_order_and_ssh_options(self):
        f = self.tick(T0, {"local": reply(), "192.0.2.10": None, "192.0.2.11": reply()})
        peer_calls = [a for a, _ in f.calls if a[0] == "ssh"]
        self.assertEqual([a[-2].split("@")[1] for a in peer_calls], ["192.0.2.10", "192.0.2.11"])
        for opt in ("BatchMode=yes", "IdentitiesOnly=yes", "IdentityAgent=none", "ConnectTimeout=5", "HostKeyAlias=192.0.2.11"):
            self.assertIn(opt, peer_calls[0])
        self.assertIn(os.path.expanduser("~/.ssh/id_ed25519_studios"), peer_calls[0])
        self.assertEqual(peer_calls[0][-1], "bash -s")

    def test_first_host_answering_stops_the_walk(self):
        f = self.tick(T0, {"local": reply(), "192.0.2.10": reply(), "192.0.2.11": reply()})
        self.assertEqual(len([a for a, _ in f.calls if a[0] == "ssh"]), 1)

    def test_only_status_subcommand_and_no_state_changes(self):
        f = self.tick(T0, {"local": reply(), "192.0.2.10": reply()})
        self.assertTrue(f.calls)
        for argv, script in f.calls:
            self.assertIn(argv[0], ("ssh", "bash"))
            subs = re.findall(r'bin/darkbloom"?\s+([a-z-]+)', script)
            self.assertEqual(subs, list(W.READ_ONLY_SUBCOMMANDS))
            for bad in ("start", "stop", "restart", "update", "setup", "launchctl", "kill ", "rm ", "doctor", "enroll", "unload"):
                self.assertNotRegex(script.replace("kill -0", ""), r"\b%s" % re.escape(bad.strip()) + r"\b", bad)

    def test_log_never_has_hosts_or_key_paths(self):
        a = {"local": reply(), "192.0.2.10": None, "192.0.2.11": None}
        self.tick(T0, a)
        self.tick(T0 + 1000, a)
        text = W.LOG_FILE.read_text() + json.dumps(self.sent) + W.STATE_FILE.read_text()
        self.assertNotIn("192.0.2", text)
        self.assertNotIn("id_ed25519", text)

    def test_state_written_atomically_and_removed_peers_dropped(self):
        self.tick(T0, {"local": reply(), "192.0.2.10": reply()})
        self.assertEqual(sorted(json.loads(W.STATE_FILE.read_text())["macs"]), ["sorna", "this-mac"])
        self.assertEqual([p.name for p in W.STATE_FILE.parent.iterdir()], ["log", "state.json"])
        self.peers = []
        self.tick(T0 + 120, {"local": reply()})
        self.assertEqual(sorted(json.loads(W.STATE_FILE.read_text())["macs"]), ["this-mac"])


class TestHeal(Base):
    def setUp(self):
        super().setUp()
        self.peers = []
        os.environ.pop("DARKBLOOM_PROVIDER_HEAL", None)

    def tearDown(self):
        os.environ.pop("DARKBLOOM_PROVIDER_HEAL", None)
        super().tearDown()

    def go(self, t, **kw):
        f = self.tick(t, {"local": reply(**kw)})
        return len([1 for _, sc in f.calls if "restart" in sc])

    def down(self, **kw):
        return dict(alive=False, disk=True, **kw)

    def walk(self, start, end, step=120, **kw):
        """Tick the local Mac every `step` s (the real cadence) from start to end; -> times a restart ran."""
        fired, t = [], start
        while t <= end:
            if self.go(t, **kw):
                fired.append(t)
            t += step
        return fired

    def test_disk_missing_no_restart_and_reason(self):
        for i in range(10):
            self.assertEqual(self.go(T0 + i * 200, alive=False, disk=False), 0)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("waiting for disk", self.sent[0][1])

    def test_disk_back_under_two_minutes(self):
        self.assertEqual(self.go(T0, alive=False, disk=False), 0)
        self.assertEqual(self.go(T0 + 10, **self.down()), 0)
        self.assertEqual(self.go(T0 + 129, **self.down()), 0)

    def test_disk_back_two_minutes_one_restart(self):
        self.go(T0, alive=False, disk=False)
        self.walk(T0 + 120, T0 + 480, **self.down())
        f = self.tick(T0 + 600, {"local": reply(**self.down())})
        rs = [(a, sc) for a, sc in f.calls if "restart" in sc]
        self.assertEqual(len(rs), 1)
        self.assertEqual(rs[0][0], ["bash", "-s"])
        self.assertEqual(rs[0][1].split()[-1], "restart")
        self.assertEqual(rs[0][1].count("bin/darkbloom"), 1)
        self.assertEqual(self.go(T0 + 720, **self.down()), 0, "backoff holds the next one")

    def test_serving_provider_not_restarted(self):
        self.assertEqual(self.go(T0, disk=True), 0)
        self.assertEqual(self.go(T0 + 500, disk=True), 0)

    def test_backoff_sequence(self):
        fired = self.walk(T0, T0 + 3 * 3600, **self.down())
        self.assertEqual(len(fired), 4)
        self.assertEqual(fired[0], T0 + 600)
        for gap, a, b in zip([300, 600, 1200], fired, fired[1:]):
            self.assertTrue(gap <= b - a < gap + 120, (gap, b - a))
        self.assertEqual(json.loads(W.STATE_FILE.read_text())["heal"]["this-mac"]["next_at"], fired[-1] + 2400)

    def test_cap_four_per_six_hours(self):
        fired = self.walk(T0, T0 + 6 * 3600 - 1, **self.down())
        self.assertEqual(len(fired), 4)
        later = self.walk(T0 + 6 * 3600, T0 + 6 * 3600 + 1200, **self.down())
        self.assertEqual(len(later), 1, "window slides")

    def test_attest_key_no_restart_one_alert_per_4h(self):
        kw = self.down(log="warn session_proof_failed reason=key_cannot_sign\n")
        self.go(T0, **kw)
        for i in range(1, 40):
            self.assertEqual(self.go(T0 + i * 300, **kw), 0)       # ~3h15m
        self.assertEqual(len(self.sent), 1)
        self.assertIn("re-register needed (identity key)", self.sent[0][1])
        self.go(T0 + 4 * 3600 + 1000, **kw)
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.go(T0 + 4 * 3600 + 400, alive=False, disk=True, log="app_attest_key_unusable"), 0)

    def test_kill_switch(self):
        os.environ["DARKBLOOM_PROVIDER_HEAL"] = "off"
        self.go(T0, **self.down())
        self.assertEqual(self.go(T0 + 500, **self.down()), 0)
        self.go(T0 + 1000, **self.down())
        self.assertEqual(len(self.sent), 1, "alerts stay")

    def test_fresh_guard_blocks(self):
        kw = self.down(wdog=wl(T0 - 600, "v0.10.24 remains quarantined"))
        self.go(T0, **kw)
        self.assertEqual(self.go(T0 + 200, **kw), 0)

    def test_old_guard_does_not_block(self):
        kw = self.down(wdog=wl(T0 - 3 * 3600, "v0.10.24 remains quarantined"))
        self.assertEqual(len(self.walk(T0, T0 + 600, **kw)), 1)

    def test_guard_expires_after_60_min(self):
        kw = self.down(wdog=wl(T0, "crash-loop guard active"))
        self.assertEqual(self.walk(T0, T0 + 1800, **kw), [])
        self.assertEqual(len(self.walk(T0 + 1920, T0 + 3720, **kw)), 1)

    def test_guard_then_cleared_does_not_block(self):
        kw = self.down(wdog=wl(T0 - 900, "v0.10.24 quarantined") + wl(T0 - 600, "quarantine cleared"))
        self.assertEqual(len(self.walk(T0, T0 + 600, **kw)), 1)

    def test_unparsable_timestamp_does_not_block_and_logs_once(self):
        kw = self.down(wdog="watchdog: v0.10.24 remains quarantined\n")
        self.assertEqual(len(self.walk(T0, T0 + 600, **kw)), 1)
        self.go(T0 + 720, **kw)
        self.assertEqual(W.LOG_FILE.read_text().count("no parsable timestamp"), 1)

    def test_agent_log_failure_no_restart_and_identity_alert(self):
        ag = "x session_established\n2026-12-10T01:00:00Z warn session_proof_failed reason=key_cannot_sign"
        kw = self.down(agent=ag)
        self.go(T0, **kw)
        self.assertEqual(self.go(T0 + 200, **kw), 0)
        self.go(T0 + 1000, **kw)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("re-register needed (identity key)", self.sent[0][1])

    def test_agent_failure_then_established_no_identity_alert(self):
        ag = "warn app_attest_key_unusable\ninfo session_established"
        kw = self.down(agent=ag)
        self.assertEqual(len(self.walk(T0, T0 + 600, **kw)), 1)
        self.go(T0 + 1000, **kw)
        self.assertTrue(all("identity key" not in m for _, m, _ in self.sent))

    def test_agent_probe_section_is_filtered_and_missing_safe(self):
        sc = W.probe_script("/Volumes/X")
        self.assertIn("@@AGENT", sc)
        self.assertIn("DarkbloomSandbox/agent/agent.log", sc)
        self.assertIn("key_cannot_sign|app_attest_key_unusable|session_established", sc)
        self.assertIn("tail -n 200", sc)

    def test_state_survives_reload(self):
        self.assertEqual(self.walk(T0, T0 + 600, **self.down()), [T0 + 600])
        W.save_state(W.load_state())                                   # a fresh process reads the file
        self.assertEqual(self.go(T0 + 720, **self.down()), 0)           # backoff persisted
        h = W.load_state()["heal"]["this-mac"]
        self.assertEqual(len(h["restarts"]), 1)
        self.assertEqual(self.walk(T0 + 840, T0 + 960, **self.down()), [T0 + 960])

    def test_only_restart_is_mutating_and_no_secrets(self):
        self.walk(T0, T0 + 480, **self.down())
        f = self.tick(T0 + 600, {"local": reply(**self.down())})
        self.assertTrue(any("restart" in sc for _, sc in f.calls), "a restart must actually have run")
        for _, sc in f.calls:
            subs = re.findall(r'bin/darkbloom"?\s+([a-z-]+)', sc)
            self.assertTrue(set(subs) <= set(W.READ_ONLY_SUBCOMMANDS + W.MUTATING_SUBCOMMANDS), subs)
            self.assertNotIn("0.0.0.0", sc)
            for bad in ("--force", "--model", "update", "setup", "pair", "register", "payout", "remove"):
                self.assertNotIn(bad, sc)

    def test_restart_to_peer_goes_over_ssh(self):
        self.peers = [{"name": "sorna", "hosts": ["192.0.2.10"], "user": "u", "key": "~/.ssh/k"}]
        ans = {"local": reply(), "192.0.2.10": reply(**self.down())}
        calls = []
        for i in range(6):
            calls += self.tick(T0 + i * 120, ans).calls
        rs = [(a, sc) for a, sc in calls if "restart" in sc]
        self.assertEqual(len(rs), 1)
        argv, sc = rs[0]
        self.assertEqual(argv[0], "ssh")
        self.assertEqual(argv[-2], "u@192.0.2.10")
        self.assertEqual(argv[-1], "bash -s")
        self.assertEqual(sc, W.RESTART_SCRIPT)
        self.assertEqual(sc.count("bin/darkbloom"), 1)

    def test_guard_timestamp_with_offset_is_tz_independent(self):
        old = os.environ.get("TZ")
        try:
            for tz in ("UTC", "America/Los_Angeles", "Asia/Kolkata"):
                os.environ["TZ"] = tz
                time.tzset()
                stamp = time.strftime("%Y-%m-%dT%H:%M:%S-0800", time.gmtime(T0 - 600 - 8 * 3600))   # = T0-600 in UTC
                kw = self.down(wdog="[%s] watchdog: v0.10.24 remains quarantined\n" % stamp)
                self.assertEqual(self.walk(T0, T0 + 1200, **kw), [], "10 min old guard is fresh in %s" % tz)
                W.STATE_FILE.unlink()
        finally:
            if old is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old
            time.tzset()

    def test_mlx_window_holds_heal_and_alert(self):
        W.MLX_STATE.write_text(json.dumps({"t0": T0}))
        self.assertEqual(self.walk(T0, T0 + 1800, **self.down()), [], "no restart while an mlx-dist window is open")
        self.assertEqual(self.sent, [], "no down alert while the window is open")
        W.MLX_STATE.unlink()
        self.assertEqual(self.walk(T0 + 1920, T0 + 2400, **self.down()), [], "outage clock restarts after the window")
        self.assertTrue(self.walk(T0 + 2520, T0 + 3600, **self.down()), "heals once the window is over")

    def test_stale_mlx_window_does_not_hold(self):
        W.MLX_STATE.write_text(json.dumps({"t0": T0 - 3 * 3600}))
        self.assertTrue(self.walk(T0, T0 + 1800, **self.down()), "a crashed run's old state must not block healing")

    def test_slow_cadence_still_heals(self):
        self.assertEqual(self.go(T0, alive=False, disk=False), 0)
        fired = self.walk(T0 + 360, T0 + 360 * 8, step=360, **self.down())
        self.assertTrue(fired, "a 360 s cadence (hung probes) must still heal")

    def test_unreadable_peers_keeps_heal_history(self):
        W.PEERS_FILE = Path(self.d.name) / "no-such-peers.json"
        self.tick(T0, {"local": reply()})          # seed
        st = json.loads(W.STATE_FILE.read_text())
        st["heal"]["sorna"] = {"restarts": [T0 - 100], "next_at": T0 + 900, "attempt": 2}
        st["macs"]["sorna"] = {"status": "ok"}
        W.STATE_FILE.write_text(json.dumps(st))
        for i in range(1, 4):
            os.environ["PW_NOW"] = str(T0 + i * 120)
            W.main(runner=Fake({"local": reply()}), peers=None)
        st = json.loads(W.STATE_FILE.read_text())
        self.assertEqual(st["heal"]["sorna"], {"restarts": [T0 - 100], "next_at": T0 + 900, "attempt": 2})
        self.assertEqual(len([1 for _, m, _k in self.sent if "peers" in m]), 1, "alerted once")
        self.assertEqual(len([1 for l in W.LOG_FILE.read_text().splitlines() if "unreadable" in l]), 1)

    def test_clock_stepped_back_a_day_still_heals(self):
        self.go(T0, alive=False, disk=False)
        self.walk(T0 + 120, T0 + 1200, **self.down())
        back = T0 - 86400
        fired = self.walk(back, back + 1500, **self.down())
        self.assertTrue(fired, "healing resumes after the clock steps back")
        h = json.loads(W.STATE_FILE.read_text())["heal"]["this-mac"]
        self.assertTrue(all(x <= back + 1500 for x in h["restarts"]) and h["next_at"] <= back + 1500 + 3600)

    # ---- regressions for the review findings
    def test_restart_record_saved_before_restart_survives_later_exception(self):
        self.peers = [{"name": "sorna", "hosts": ["192.0.2.10"], "user": "u"}]
        ok = {"local": reply(**self.down()), "192.0.2.10": reply()}
        for i in range(5):
            self.tick(T0 + i * 120, ok)
        with self.assertRaises(UnicodeDecodeError):
            self.tick(T0 + 600, {"local": reply(**self.down()), "192.0.2.10": "decode"})
        h = json.loads(W.STATE_FILE.read_text())["heal"]["this-mac"]
        self.assertEqual(h["restarts"], [T0 + 600])
        self.assertEqual(h["next_at"], T0 + 900)

    def test_no_restart_when_the_record_cannot_be_saved(self):
        real = W.save_state

        def failing(state):
            if state.get("heal", {}).get("this-mac", {}).get("restarts"):
                raise OSError(28, "No space left on device")
            real(state)
        self.walk(T0, T0 + 480, **self.down())
        W.save_state = failing
        try:
            self.assertEqual(self.go(T0 + 600, **self.down()), 0)
        finally:
            W.save_state = real
        self.assertEqual(self.go(T0 + 720, **self.down()), 1, "nothing was recorded, so the next tick may restart")

    def test_probe_output_decoding_is_tolerant(self):
        rc, out, _ = W.run(["bash", "-c", "printf 'a\\377b'"])
        self.assertEqual((rc, out[0], out[-1]), (0, "a", "b"))

    def test_minimum_outage_age_before_restart(self):
        self.walk(T0, T0 + 960, disk=True)                             # serving, disk long mounted
        self.assertEqual(self.walk(T0 + 1080, T0 + 1560, **self.down()), [])
        self.assertEqual(self.walk(T0 + 1680, T0 + 1680, **self.down()), [T0 + 1680])

    def test_gap_in_probing_forgets_disk_and_outage_age(self):
        self.assertEqual(self.walk(T0, T0 + 480, **self.down()), [])
        self.assertEqual(self.go(T0 + 1200, **self.down()), 0, "gap > 600 s: the outage clock starts over")

    def test_unreachable_probe_forgets_disk_and_outage_age(self):
        self.assertEqual(self.walk(T0, T0 + 480, **self.down()), [])
        self.tick(T0 + 600, {"local": None})
        self.assertEqual(self.go(T0 + 720, **self.down()), 0, "e.g. rebooted meanwhile")
        self.assertEqual(len(self.walk(T0 + 840, T0 + 1320, **self.down())), 1)

    def test_identity_alert_has_its_own_dedupe_key(self):
        kw = self.down(log="warn session_proof_failed reason=key_cannot_sign\n")
        self.go(T0, **kw)
        self.go(T0 + 1000, **kw)
        self.assertEqual([k for _, _, k in self.sent], ["provider-watch-identity-this-mac"])

    def test_unrelated_ended_line_does_not_clear_a_guard(self):
        kw = self.down(wdog=wl(T0 - 300, "v0.10.24 remains quarantined") + wl(T0 - 200, "update check ended ok"))
        self.assertEqual(self.walk(T0, T0 + 1200, **kw), [])

    def test_volume_configurable(self):
        self.assertIn("/Volumes/NVMe-Models", W.probe_script(W.volume_for(None)))
        self.assertIn('"$HOME"/NVMe-Models/hf-nublar', W.probe_script("~/NVMe-Models/hf-nublar"))
        self.assertEqual(W.volume_for({"nvme_volume": "/x"}), "/x")


if __name__ == "__main__":
    unittest.main()
