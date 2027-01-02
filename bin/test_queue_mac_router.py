"""Mac router: pure rules (queue_mac_router.py), direct-LAN probe mode and the queue wiring. Made-up peers, fake HTTP and
fake probes; nothing is started and no Mac or endpoint is contacted."""
import contextlib
import importlib.util
import io
import json
import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
TMP = tempfile.mkdtemp(prefix="macrouter-test-")
PEERS = Path(TMP) / "peers.json"
PEERS.write_text(json.dumps([
    {"name": "alpha", "hosts": ["192.0.2.10"], "user": "u1", "key": "~/k/id_x", "private_ok": True},
    {"name": "beta", "hosts": ["192.0.2.11"], "user": "u1", "key": "~/k/id_y"}]))
ENV = {"EXTRA_DARKBLOOM_LANES": "alpha,beta", "EXTRA_LANES_PEERS": str(PEERS), "EXTRA_LANE_PORT_BASE": "18100", "MAC_ROUTER": "1",
       "LOCAL_WORK_LOG_DIR": TMP, "OLLAMA_QUEUE_NO_NOTIFY": "1"}
os.environ.setdefault("OLLAMA_QUEUE_NO_NOTIFY", "1")
sys.path.insert(0, HERE)
import queue_lanes as ql          # noqa: E402
import queue_mac_router as mr     # noqa: E402

_spec = importlib.util.spec_from_file_location("oq_macrouter_under_test", os.path.join(HERE, "ollama-queue.py"))
m = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(m)

BIG = "qwen3.5-35b-a3b"
NEED = "Insufficient memory (21.1 GB free, need 29.8 GB) and all loaded models are actively serving"
CAP = '{"error": {"message": "Provider capacity is temporarily unavailable"}}'
LOCAL_URL = "http://127.0.0.1:19999"


def mac(name, loaded=None, fresh=True, budget=None, private=True):
    return {"name": name, "lane": name, "fresh": fresh, "loaded": None if loaded is None else set(loaded),
            "budget_gb": budget if budget is not None else mr.budget_gb(name), "takes_private": private}


MACS = lambda **kw: [mac("local", kw.get("local", [])), mac("sorna", kw.get("sorna", [])), mac("nublar", kw.get("nublar", []))]  # noqa: E731


class Pure(unittest.TestCase):
    def test_resident_ingen_first(self):
        d = mr.plan(BIG, MACS(local=[BIG], sorna=[BIG]), 100)
        self.assertEqual((d["action"], d["mac"], d["tier"]), ("go", "local", "resident"))

    def test_ingen_unfinished_requests_rank_only_never_wait(self):
        ms = MACS(local=[BIG], sorna=[BIG])
        ms[0]["unfinished"] = 2
        d = mr.plan(BIG, ms, 100)
        self.assertEqual((d["action"], d["mac"]), ("go", "sorna"))          # a free loaded Mac beats a loaded Ingen with requests in flight
        d = mr.plan(BIG, [ms[0]] + MACS()[1:], 100)
        self.assertEqual((d["action"], d["mac"], d["tier"]), ("go", "local", "resident"))   # ...but Ingen still beats loading elsewhere

    def test_resident_on_studio_when_not_on_ingen(self):
        d = mr.plan(BIG, MACS(nublar=[BIG]), 100)
        self.assertEqual((d["action"], d["mac"], d["tier"]), ("go", "nublar", "resident"))

    def test_ingen_never_fits_29_8gb_is_skipped(self):
        d = mr.plan(BIG, MACS(), 100)
        self.assertEqual((d["action"], d["mac"]), ("try", "sorna"))
        self.assertIn("never fits", d["skipped"]["local"])

    def test_small_model_tries_ingen_first(self):
        d = mr.plan("Qwen3.8-27B-mlx", MACS(), 100)
        self.assertEqual((d["action"], d["mac"]), ("try", "local"))

    def test_resident_wins_even_if_size_exceeds_budget_of_a_different_mac(self):
        d = mr.plan(BIG, MACS(sorna=[BIG.upper()]), 100)       # case-insensitive match
        self.assertEqual((d["action"], d["mac"]), ("go", "sorna"))

    def test_stale_probe_is_never_resident_nor_tried(self):
        macs = [mac("local", [BIG], fresh=False), mac("sorna", [BIG], fresh=False)]
        d = mr.plan(BIG, macs, 100)
        self.assertEqual(d["action"], "wait")
        self.assertIn("no fresh probe", d["skipped"]["sorna"])

    def test_unknown_loaded_list_is_not_resident(self):
        d = mr.plan(BIG, [mac("sorna", None)], 100)
        self.assertEqual(d["action"], "try")

    def test_refusal_moves_to_next_mac_and_learns_need(self):
        book, needs = {}, {}
        mr.note_refusal(book, "sorna", BIG, 100, NEED, 29.8, needs)
        d = mr.plan(BIG, MACS(), 101, refusals=book, needs=needs)
        self.assertEqual((d["action"], d["mac"]), ("try", "nublar"))
        self.assertEqual(needs[("sorna", BIG)]["gb"], 29.8)

    def test_learned_need_skips_a_mac_that_can_never_hold_it(self):
        needs = {("sorna", "mystery-model"): {"gb": 45.0, "at": 90}}
        macs = [mac("sorna", budget=40), mac("nublar", budget=96)]
        d = mr.plan("mystery-model", macs, 100, needs=needs)
        self.assertEqual((d["action"], d["mac"]), ("try", "nublar"))
        self.assertIn("never fits", d["skipped"]["sorna"])

    def test_all_refuse_waits_with_next_try(self):
        book, needs = {}, {}
        for n in ("sorna", "nublar"):
            mr.note_refusal(book, n, BIG, 100, CAP, None, needs)
        d = mr.plan(BIG, MACS(), 130, refusals=book, needs=needs)
        self.assertEqual(d["action"], "wait")
        self.assertEqual(d["next_try_at"], 220)
        self.assertIn("refused", d["reason"])

    def test_a_pin_is_not_made_on_a_mac_reserved_for_another_model(self):
        busy = {("alpha", "m1"): "m1"}
        loaded = {"alpha": {"m1"}}
        self.assertEqual(mr.pin_step({}, busy, loaded, {}, {}, 100), [("pin", "alpha", "m1")])
        self.assertEqual(mr.pin_step({}, busy, loaded, {}, {}, 100, reserved={"alpha": "other"}), [])
        self.assertEqual(mr.pin_step({}, busy, loaded, {}, {}, 100, reserved={"alpha": "m1"}), [("pin", "alpha", "m1")])

    def test_rest_after_cap_doubles_to_the_cap(self):
        self.assertEqual([mr.rest_after_cap(n) for n in range(7)], [600, 1200, 2400, 4800, 7200, 7200, 7200])

    def test_backoff_2min_doubling_cap_15min(self):
        self.assertEqual([mr.backoff_s(n) for n in range(1, 7)], [120, 240, 480, 900, 900, 900])

    def test_backoff_expires_then_tries_again(self):
        book = {}
        mr.note_refusal(book, "sorna", BIG, 100, CAP)
        self.assertEqual(mr.plan(BIG, MACS(), 219, refusals=book)["mac"], "nublar")
        self.assertEqual(mr.plan(BIG, MACS(), 221, refusals=book)["mac"], "sorna")

    def test_try_in_progress_waits_instead_of_a_second_try(self):
        d = mr.plan(BIG, MACS(), 100, tries={("sorna", BIG): {"state": "loading", "at": 99}})
        self.assertEqual((d["action"], d["mac"]), ("wait", "sorna"))

    def test_successful_try_counts_as_loaded_for_a_while(self):
        t = {("sorna", BIG): {"state": "ok", "at": 100}}
        self.assertEqual(mr.plan(BIG, MACS(), 150, tries=t)["tier"], "loaded")
        self.assertEqual(mr.plan(BIG, MACS(), 100 + mr.TRY_OK_TTL_S + 5, tries=t)["action"], "try")

    def test_pin_to_a_mac_that_never_fits_is_a_preference(self):
        d = mr.plan(BIG, MACS(), 100, pin="local")
        self.assertEqual((d["action"], d["mac"]), ("try", "sorna"))
        self.assertIn("pinned to local", d["pin_overridden"])

    def test_pin_to_a_mac_that_fits_goes_first(self):
        d = mr.plan(BIG, MACS(), 100, pin="nublar")
        self.assertEqual((d["action"], d["mac"]), ("try", "nublar"))
        self.assertIsNone(d["pin_overridden"])

    def test_private_row_needs_private_ok(self):
        macs = [mac("local", private=True, budget=100), mac("sorna", private=False), mac("nublar", private=True)]
        d = mr.plan("small-model", macs, 100, private=True)
        self.assertEqual(d["mac"], "local")
        macs[0]["fresh"] = False
        d = mr.plan("small-model", macs, 100, private=True)
        self.assertEqual(d["mac"], "nublar")
        self.assertIn("private_ok", d["skipped"]["sorna"])

    def test_parse_refusal(self):
        r = mr.parse_refusal(429, NEED)
        self.assertEqual((r["need_gb"], r["free_gb"]), (29.8, 21.1))
        self.assertIsNotNone(mr.parse_refusal(429, CAP))
        self.assertIsNone(mr.parse_refusal(400, NEED))
        self.assertIsNone(mr.parse_refusal(429, "rate limited, slow down"))
        self.assertIsNotNone(mr.parse_refusal(429, ""))

    def test_try_load_results(self):
        seen = {}

        def ok(url, h, body, t):
            seen.update(url=url, auth=h["Authorization"], body=json.loads(body))
            return 200, "{}"
        self.assertEqual(mr.try_load("http://h:1", "K", BIG, ok), {"state": "ok"})
        self.assertEqual(seen["url"], "http://h:1/v1/chat/completions")
        self.assertEqual((seen["auth"], seen["body"]["max_tokens"], seen["body"]["model"]), ("Bearer K", 1, BIG))
        r = mr.try_load("http://h:1", "K", BIG, lambda *a: (429, NEED))
        self.assertEqual((r["state"], r["need_gb"]), ("refused", 29.8))
        self.assertEqual(mr.try_load("http://h:1", "K", BIG, lambda *a: (404, "no such model"))["state"], "error")

        def boom(*a):
            raise OSError("no route")
        self.assertEqual(mr.try_load("http://h:1", "K", BIG, boom)["state"], "error")

    def test_wait_record_keeps_since_and_ages(self):
        d = {"action": "wait", "reason": "r", "next_try_at": 500, "skipped": {}}
        rec, ch = mr.wait_record(None, d, 1000)
        self.assertTrue(ch)
        self.assertEqual((rec["since"], rec["wait_age_s"]), (1000, 0))
        rec2, ch2 = mr.wait_record(rec, d, 1010)
        self.assertFalse(ch2)                       # same reason, age step not reached: no state write
        rec3, ch3 = mr.wait_record(rec2, d, 1100)
        self.assertEqual((rec3["since"], rec3["wait_age_s"], ch3), (1000, 100, True))
        self.assertEqual(mr.wait_record(rec3, {"action": "go"}, 1200), (None, True))

    def test_enabled_flag(self):
        self.assertFalse(mr.enabled({}))
        self.assertTrue(mr.enabled({"MAC_ROUTER": "1"}))
        self.assertFalse(mr.enabled({"MAC_ROUTER": "0"}))


def listed(mc, allowed, refused=None):
    """A Mac dict carrying what BloomGauge there said about its models (refused: {model_key: reason})."""
    refused = dict(refused or {})
    mc.update(allowed=set(allowed), refused_why=refused, list_seen=True,
              never={k: v for k, v in refused.items() if "memory eligibility" in v})
    return mc


class AllowedLists(unittest.TestCase):
    Q4 = "qwen4-35b-a3b"
    WHY = "Exceeds this Mac's memory eligibility"

    def test_refused_model_can_never_be_held_and_says_why(self):
        ok, why = mr.can_ever_hold(listed(mac("local"), [], {self.Q4: self.WHY}), self.Q4, {})
        self.assertFalse(ok)
        self.assertIn(self.WHY, why)
        self.assertIn("BloomGauge", why)

    def test_unknown_size_model_listed_nowhere_keeps_the_size_rule(self):
        self.assertTrue(mr.can_ever_hold(mac("local"), "made-up-model", {})[0])          # never listed: as before
        self.assertTrue(mr.can_ever_hold(listed(mac("local"), ["other"]), "made-up-model", {})[0])

    def test_allowed_model_is_not_refused(self):
        self.assertTrue(mr.can_ever_hold(listed(mac("sorna"), [self.Q4]), self.Q4, {})[0])

    def test_plan_never_tries_ingen_for_a_refused_model_and_picks_a_studio(self):
        ms = [listed(mac("local"), [], {self.Q4: self.WHY}), listed(mac("sorna"), [self.Q4]), listed(mac("nublar"), [self.Q4])]
        d = mr.plan(self.Q4, ms, 100)
        self.assertEqual((d["action"], d["mac"]), ("try", "sorna"))
        self.assertIn("BloomGauge", d["skipped"]["local"])

    def test_loaded_model_still_runs_even_if_a_list_says_refused(self):
        ms = [listed(mac("local", [self.Q4]), [], {self.Q4: self.WHY}), mac("sorna"), mac("nublar")]
        d = mr.plan(self.Q4, ms, 100)
        self.assertEqual((d["action"], d["mac"], d["tier"]), ("go", "local", "resident"))

    def test_a_refusal_that_can_clear_waits_and_never_ends_the_job(self):
        for why in ("Runtime requirements are not verified", "Not available in the local CLI model list"):
            ms = [listed(mac(n), [], {self.Q4: why}) for n in ("local", "sorna", "nublar")]
            self.assertTrue(mr.can_ever_hold(ms[0], self.Q4, {})[0])
            d = mr.plan(self.Q4, ms, 100)
            self.assertEqual(d["action"], "wait")
            self.assertIn(why, d["skipped"]["local"])
            self.assertIsNone(mr.reserve_pick(self.Q4, ms, 100))
        ms = [listed(mac("local"), ["other"], {self.Q4: self.WHY})]             # the RAM can never hold it: that one ends
        self.assertEqual(mr.plan(self.Q4, ms, 100)["action"], "fail")

    def test_no_list_ever_received_ingen_does_not_try_a_model_of_unknown_size(self):
        ms = MACS()
        ms[0]["list_seen"] = False
        d = mr.plan(self.Q4, ms, 100)
        self.assertEqual((d["action"], d["mac"]), ("try", "sorna"))
        self.assertEqual(mr.reserve_pick(self.Q4, ms, 100), "sorna")
        self.assertEqual(mr.plan(self.Q4, ms[:1], 100)["action"], "wait")       # no Studio: it waits
        self.assertEqual(mr.plan("Qwen3.8-27B-mlx", ms, 100)["mac"], "local")       # a known size keeps today's rule


class Exclusions(unittest.TestCase):
    """Darkbloom's .live.placement_exclusions: a (Mac, model) it refuses is never pinned, loaded or reserved."""
    def probe(self, ap):
        return ql.parse_probe("@@autopilot\n" + json.dumps(ap), lambda t: {})

    def test_parse_strings_objects_and_absence(self):
        self.assertEqual(self.probe({"live": {"placement_exclusions": ["a-1", " b-2 ", "a-1", 5, ""]}})["excluded"], ["a-1", "b-2"])
        got = self.probe({"live": {"placement_exclusions": [{"model": "m-1"}, {"model_id": "m-2"}, {"id": "m-3"}, {"x": 1}, None]}})
        self.assertEqual(got["excluded"], ["m-1", "m-2", "m-3"])
        self.assertEqual(self.probe({"live": {}})["excluded"], [])
        self.assertEqual(self.probe({"live": {"placement_exclusions": "nope"}})["excluded"], [])

    def macs(self):
        ms = MACS(sorna=[BIG], nublar=[BIG])
        ms[1]["excluded"] = {BIG}
        return ms

    def test_plan_skips_the_excluding_mac_and_waits_when_all_exclude(self):
        d = mr.plan(BIG, self.macs(), 100)
        self.assertEqual((d["action"], d["mac"]), ("go", "nublar"))
        self.assertIn("excludes", d["skipped"]["sorna"])
        ms = self.macs()
        ms[2]["excluded"] = {BIG}
        d = mr.plan(BIG, ms, 100, pin="sorna")
        self.assertNotEqual(d["mac"], "sorna")
        self.assertNotEqual(d["mac"], "nublar")
        self.assertIn(d["action"], ("wait", "try"))                      # never "go" to an excluding Mac, never a failed job
        self.assertNotEqual(d["action"], "fail")

    def test_reserve_pick_and_reserve_end_and_pin_step(self):
        ms = MACS(sorna=[], nublar=[])
        ms[1]["excluded"] = {BIG}
        self.assertEqual(mr.reserve_pick(BIG, ms, 100), "nublar")
        ms[2]["excluded"] = {BIG}
        self.assertIsNone(mr.reserve_pick(BIG, ms, 100))
        self.assertEqual(mr.reserve_end({"at": 100}, 101, 3, False, False, False, True, excluded=True)[0], "excluded")
        self.assertIsNone(mr.reserve_end({"at": 100}, 101, 3, False, False, False, True))
        busy, loaded = {("alpha", "m1"): "m1"}, {"alpha": {"m1"}}
        self.assertEqual(mr.pin_step({}, busy, loaded, {}, {}, 100, excluded={"alpha": {"m1"}}), [])
        self.assertEqual(mr.pin_step({}, busy, loaded, {}, {}, 100, excluded={"beta": {"m1"}}), [("pin", "alpha", "m1")])


class Probe(unittest.TestCase):
    def test_probe_script_comes_from_the_shipped_file(self):
        f = Path(HERE) / "queue-peer-probe.sh"
        self.assertEqual(ql.PROBE_SCRIPT, f.read_text())
        self.assertTrue(ql.PROBE_SCRIPT.startswith("#!/bin/bash"))
        self.assertTrue(f.stat().st_mode & stat.S_IXUSR)
        for part in ("@@local", "@@loaded", "@@status"):
            self.assertIn(part, ql.PROBE_SCRIPT)

    def test_known_hosts_option(self):
        cfg = {"user": "u", "key": "~/k", "known_hosts": "~/kh/known_hosts"}
        a = ql.ssh_argv(cfg)
        self.assertIn("UserKnownHostsFile=" + os.path.expanduser("~/kh/known_hosts"), a)
        self.assertEqual(a[a.index("UserKnownHostsFile=" + os.path.expanduser("~/kh/known_hosts")) - 1], "-o")
        self.assertFalse(any("UserKnownHostsFile" in x for x in ql.ssh_argv({"user": "u"})))
        self.assertIn("UserKnownHostsFile=/m/kh", ql.ssh_probe_cmd({"known_hosts": "/m/kh"}, "h"))

    def test_direct_base(self):
        self.assertEqual(ql.direct_base("http://192.0.2.10:8001/v1", {"192.0.2.10"}), "http://192.0.2.10:8001")
        self.assertEqual(ql.direct_base("https://mac.lan:8001", ["mac.lan"]), "https://mac.lan:8001")
        for bad in ("http://127.0.0.1:8001/v1", "http://localhost:8001", "http://[::1]:8001/v1", "http://0.0.0.0:8001", "", None, "ftp://x", "x"):
            self.assertIsNone(ql.direct_base(bad, {"127.0.0.1", "localhost", "x", "::1", "0.0.0.0", ""}), bad)

    def test_parse_probe_keeps_base_url_and_port(self):
        txt = '@@local\n{"base_url": "http://192.0.2.10:8001/v1", "api_key": "k"}\n@@loaded\n{"models": ["a"]}\n@@status\n'
        o = ql.parse_probe(txt, lambda t: {})
        self.assertEqual((o["base_url"], o["port"], o["api_key"], o["loaded"]), ("http://192.0.2.10:8001/v1", 8001, "k", ["a"]))


LOOPBACKS = ["http://localhost.:8001/v1", "http://LOCALHOST:8001", "http://[::]:8001/v1", "http://0:8001/v1",
             "http://[::ffff:127.0.0.1]:8001/v1", "http://127.1.2.3:8001/v1", "http://[::1]:8001/v1", "http://127.1:8001",
             "http://2130706433:8001", "http://0.0.0.0:8001"]


class Item1DirectHost(unittest.TestCase):
    def test_other_host_rejected_good_host_accepted(self):
        ok = {"192.0.2.10", "mac.lan"}
        self.assertIsNone(ql.direct_base("http://evil.example:8001/v1", ok))
        self.assertIsNone(ql.direct_base("http://203.0.113.7:8001/v1", ok))
        self.assertIsNone(ql.direct_base("http://192.0.2.10:8001/v1"))            # no allowed hosts: never direct
        self.assertEqual(ql.direct_base("http://192.0.2.10:8001/v1", ok), "http://192.0.2.10:8001")
        self.assertEqual(ql.direct_base("http://MAC.lan:8001/v1/", ok), "http://mac.lan:8001")

    def test_loopback_forms_rejected_even_if_listed(self):
        allowed = {"localhost", "localhost.", "::", "0", "::ffff:127.0.0.1", "127.1.2.3", "::1", "127.1", "2130706433", "0.0.0.0"}
        for u in LOOPBACKS:
            self.assertIsNone(ql.direct_base(u, allowed), u)

    def test_userinfo_rejected(self):
        self.assertIsNone(ql.direct_base("http://u:p@192.0.2.10:8001/v1", {"192.0.2.10"}))
        self.assertIsNone(ql.direct_base("http://evil.example@192.0.2.10:8001", {"192.0.2.10"}))


class R:
    def __init__(self, out, rc=0):
        self.stdout, self.returncode = out, rc


class Env(unittest.TestCase):
    """Sets this file's env per test and restores it (other test files in one pytest process set their own)."""
    def setUp(self):
        self._env = {k: os.environ.get(k) for k in ENV}
        os.environ.update(ENV)

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def reset():
    for k in ("obs", "health", "probe_at", "served", "paid_at", "ours", "host", "direct"):
        m._XL[k].clear()
    m._XL["probing"].clear()
    for k in ("refused", "needs", "tries", "go", "seen", "progress", "resv", "rest", "forced_ref", "alerted", "rest_n"):
        m._MR[k].clear()
    m._MR["restored"] = False
    m._BG_REMOTE["macs"].clear()
    m.BG_NEVER_PATH = Path(tempfile.mkdtemp(dir=TMP)) / "never.json"
    m._BG_NEVER["book"] = {"local": {}}              # Ingen's list was received once; tests of a first start clear it


def probe_out(base_url, loaded=("a",)):
    return ('@@local\n{"base_url": "%s", "api_key": "k-test"}\n@@loaded\n{"models": %s}\n'
            "@@status\ndarkbloom 1.2.3\nDaemon: running\n0 unfinished requests\nRequests served: 7\nWarm models: a\n"
            % (base_url, json.dumps(list(loaded))))


def bg_list(allowed, refused=None, never=(), age=0.0, mode="on", can=None, blocked=None):
    """One Mac's entry in the agent's reply."""
    return {"age_s": age, "mode": mode, "allowed": list(allowed), "refused": dict(refused or {}), "never": list(never),
            "can_switch": list(allowed if can is None else can), "blocked": blocked}


class DirectLanBase(Env):
    def setUp(self):
        super().setUp()
        reset()
        self.fwd = []
        self._f = m._xl_forward
        m._xl_forward = lambda *a: self.fwd.append(a)

    def tearDown(self):
        m._xl_forward = self._f
        super().tearDown()


class DirectLan(DirectLanBase):
    def test_lan_base_url_is_called_directly_without_forward(self):
        cfg = ql.load_peers()["alpha"]
        m._xl_probe("alpha", 0, cfg, time.time(), run=lambda argv, script: R(probe_out("http://192.0.2.10:8001/v1")))
        self.assertEqual(self.fwd, [])
        self.assertEqual(m._xl_base("alpha", 0), "http://192.0.2.10:8001")
        r = m._extra_lane_route("http://192.0.2.10:8001")
        self.assertEqual((r["lane"], r["api_key"]), ("studio-db-alpha", "k-test"))
        self.assertEqual(m._lane_name("http://192.0.2.10:8001"), "studio-db-alpha")

    def test_loopback_base_url_keeps_the_forward(self):
        cfg = ql.load_peers()["alpha"]
        m._xl_probe("alpha", 0, cfg, time.time(), run=lambda argv, script: R(probe_out("http://127.0.0.1:8001/v1")))
        self.assertEqual(len(self.fwd), 1)
        self.assertEqual(m._xl_base("alpha", 0), "http://127.0.0.1:18100")

    def test_operator_url_wins_over_direct(self):
        m._XL["direct"]["alpha"] = "http://192.0.2.10:8001"
        os.environ["EXTRA_LANE_URL_ALPHA"] = "http://198.51.100.9:7000/"
        try:
            self.assertEqual(m._xl_base("alpha", 0), "http://198.51.100.9:7000")
        finally:
            del os.environ["EXTRA_LANE_URL_ALPHA"]

    def test_restricted_key_ignores_the_command_and_stdin(self):
        """A forced-command key runs the fixed script whatever is asked: the probe sees only its output."""
        cfg = ql.load_peers()["alpha"]
        asked = []

        def run(argv, script):
            asked.append((argv[-1], script))       # sshd would drop both; the output is the fixed script's
            return R(probe_out("http://192.0.2.10:8001/v1", loaded=("m1",)))
        m._xl_probe("alpha", 0, cfg, time.time(), run=run)
        o = m._XL["obs"]["alpha"]
        self.assertTrue(o["ok"])
        self.assertEqual(o["loaded"], ["m1"])
        self.assertEqual(asked[0][0], "bash -s")
        self.assertNotIn("-L", ql.ssh_probe_cmd(cfg, "192.0.2.10"))        # the probe asks for no port forward


class Item1Probe(DirectLan):
    def test_foreign_base_url_falls_back_to_the_forward_and_logs_one_line(self):
        import contextlib
        import io
        cfg = ql.load_peers()["alpha"]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            for _ in range(2):
                m._xl_probe("alpha", 0, cfg, time.time(),
                            run=lambda argv, script: R(probe_out("http://evil.example:8001/v1").replace("k-test", "SECRETKEY")))
        self.assertEqual(len(self.fwd), 2)                                  # the ssh-forward path
        self.assertEqual(m._xl_base("alpha", 0), "http://127.0.0.1:18100")
        lines = [x for x in buf.getvalue().splitlines() if "direct" in x]
        self.assertEqual(len(lines), 1)
        self.assertNotIn("evil", buf.getvalue())
        self.assertNotIn("SECRETKEY", buf.getvalue())

    def test_loopback_forms_and_userinfo_keep_the_forward(self):
        cfg = ql.load_peers()["alpha"]
        for u in LOOPBACKS + ["http://u:p@192.0.2.10:8001/v1"]:
            self.fwd.clear()
            m._xl_probe("alpha", 0, cfg, time.time(), run=lambda argv, script, u=u: R(probe_out(u)))
            self.assertEqual(len(self.fwd), 1, u)
            self.assertNotIn("alpha", m._XL["direct"], u)

    def test_peer_listed_host_is_accepted(self):
        cfg = dict(ql.load_peers()["alpha"], hosts=["192.0.2.10", "192.0.2.77"])
        m._xl_probe("alpha", 0, cfg, time.time(), run=lambda argv, script: R(probe_out("http://192.0.2.77:8001/v1")))
        self.assertEqual(self.fwd, [])
        self.assertEqual(m._xl_base("alpha", 0), "http://192.0.2.77:8001")


class Item2NoKeyInWhy(Env):
    KEY = "sk-fakekey\r\nX-Evil: 1"

    def test_parse_probe_strips_or_drops_a_key_with_crlf(self):
        o = ql.parse_probe('@@local\n{"port": 1, "api_key": "  abc123\\r\\n"}\n', lambda t: {})
        self.assertEqual(o["api_key"], "abc123")
        o = ql.parse_probe('@@local\n{"port": 1, "api_key": "sk-fake\\r\\nX: y"}\n', lambda t: {})
        self.assertNotIn("api_key", o)

    def test_exception_text_with_the_bearer_header_never_surfaces(self):
        import contextlib
        import io
        reset()
        now = time.time()
        os.environ["EXTRA_LANE_KEY_ALPHA"] = self.KEY
        saved = (m._darkbloom_url, m._darkbloom_record, m._darkbloom_model)
        m._darkbloom_url, m._darkbloom_record, m._darkbloom_model = (lambda: LOCAL_URL), (lambda: {"api_key": "lk"}), (lambda x: x)
        m._XL["obs"]["local"] = {"at": now, "ok": True, "loaded": [], "status": {}}
        for n in ("alpha", "beta"):
            m._XL["obs"][n] = {"at": now, "ok": True, "loaded": [], "status": {"unfinished": 0, "daemon_running": True,
                                                                              "warm": ["o"]}}

        def post(url, headers, body, timeout):
            raise ValueError("Invalid header value b'%s'" % headers["Authorization"])
        job = {"id": "j9", "label": "x", "model": BIG, "host_pref": "studio-db"}
        out, err = io.StringIO(), io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                for t in (0, 1, 2000):
                    m._mac_router_step(job, {"jobs": []}, [LOCAL_URL], now + t, post, threaded=False)
        finally:
            m._darkbloom_url, m._darkbloom_record, m._darkbloom_model = saved
            os.environ.pop("EXTRA_LANE_KEY_ALPHA", None)
        blob = json.dumps([job, {str(k): v for k, v in m._MR["refused"].items()}]) + out.getvalue() + err.getvalue()
        for frag in ("sk-fakekey", "X-Evil", "Bearer", "Invalid header"):
            self.assertNotIn(frag, blob)
        self.assertIn("ValueError", json.dumps({str(k): v for k, v in m._MR["refused"].items()}))

    def test_try_load_error_and_echoed_refusal_carry_no_key(self):
        def boom(url, headers, body, timeout):
            raise OSError("bad Bearer sk-abcdef")
        r = mr.try_load("http://x", "sk-abcdef", "m", boom)
        self.assertEqual(r["state"], "error")
        self.assertNotIn("sk-abcdef", r["why"])
        self.assertIn("OSError", r["why"])
        r = mr.try_load("http://x", "sk-abcdef", "m", lambda *a: (500, "token sk-abcdef bad"))
        self.assertNotIn("sk-abcdef", r["why"])
        r = mr.try_load("http://x", "sk-abcdef", "m", lambda *a: (429, '{"error":{"message":"Provider capacity is temporarily unavailable sk-abcdef"}}'))
        self.assertEqual(r["state"], "refused")
        self.assertNotIn("sk-abcdef", r["why"])


class Item4SshArgv(unittest.TestCase):
    def test_strict_host_key_checking_and_single_argv_paths(self):
        a = ql.ssh_argv({"user": "u", "key": "/k/id_x", "known_hosts": "/m/known_hosts"})
        self.assertIn("StrictHostKeyChecking=yes", a)
        self.assertEqual(a[a.index("StrictHostKeyChecking=yes") - 1], "-o")
        self.assertEqual(a[a.index("-i") + 1], "/k/id_x")
        self.assertIn("UserKnownHostsFile=/m/known_hosts", a)

    def test_relative_or_spaced_paths_are_refused(self):
        for cfg in ({"known_hosts": "rel/kh"}, {"known_hosts": "/m/a b"}, {"key": "k_rel"}, {"key": "/k/a\tb"}):
            with self.assertRaises(ValueError):
                ql.ssh_argv(cfg)


class Item3Script(unittest.TestCase):
    def test_header_and_stdin(self):
        t = (Path(HERE) / "queue-peer-probe.sh").read_text()
        self.assertIn('from="<queue host>",restrict,command=', t)
        self.assertIn("exec </dev/null", t)
        self.assertIn("OUTSIDE any synced folder", t)


class WiringBase(Env):
    def setUp(self):
        super().setUp()
        reset()
        self.now = time.time()
        self.saved = (m._darkbloom_url, m._darkbloom_record, m._darkbloom_model)
        m._darkbloom_url = lambda: LOCAL_URL
        m._darkbloom_record = lambda: {"api_key": "local-key"}
        m._darkbloom_model = lambda x: x
        m._XL["obs"]["local"] = {"at": self.now, "ok": True, "loaded": [], "status": {}}
        for n in ("alpha", "beta"):
            m._XL["obs"][n] = {"at": self.now, "ok": True, "loaded": [], "status": {"unfinished": 0, "daemon_running": True,
                                                                                   "warm": ["other"]}, "api_key": "k-" + n}
        self.job = {"id": "j1", "label": "prr-1", "model": BIG, "host_pref": "studio-db"}
        self.posts = []

    def tearDown(self):
        m._darkbloom_url, m._darkbloom_record, m._darkbloom_model = self.saved
        super().tearDown()

    def step(self, job=None, post=None, now=None, lanes=None):
        return m._mac_router_step(job or self.job, {"jobs": []}, lanes if lanes is not None else [LOCAL_URL],
                                  now or self.now, post or self.post_ok, threaded=False)

    def post_ok(self, url, headers, body, timeout):
        self.posts.append((url, headers["Authorization"]))
        return 200, "{}"


class BloomGaugeLists(WiringBase):
    """The lists each Mac's BloomGauge gives, from the agent's reply to the router's choice and Ingen's control target."""
    Q4, OK = "qwen4-35b-a3b", "qwen3.6-35b-a3b-vl-mtp-mxfp8"
    WHY = "Exceeds this Mac's memory eligibility"

    def reply(self, **macs):
        m._bloomgauge_remote_round({"busy": False, "why": "", "target": None}, post=lambda p, b, timeout=0: {
            "mode": "on", "epoch": "e", "alerts": [], "macs": macs})

    def ingen(self, **kw):
        self.reply(local=bg_list([self.OK], {self.Q4: self.WHY}, [self.Q4], **kw))

    def row(self, **kw):
        return dict(self.job, id="q1", label="x", model=self.Q4, **kw)

    def pick(self):
        return mr.reserve_pick(self.Q4, m._mr_macs({}, self.now), self.now)

    def test_first_start_without_any_list_neither_tries_nor_reserves_ingen(self):
        m._BG_NEVER["book"] = {}
        self.assertEqual(self.pick(), "alpha")
        self.step(job=self.row())
        self.assertEqual([u for u, _k in self.posts], ["http://127.0.0.1:18100/v1/chat/completions"])

    def test_the_never_list_survives_a_restart(self):
        self.ingen()
        m._BG_REMOTE["macs"].clear()
        m._BG_NEVER["book"] = None                                          # the new process reads the file
        c = m._mr_catalog("local", self.now)
        self.assertEqual((c["never"], c["allowed"], c["list_seen"]), ({self.Q4: self.WHY}, None, True))
        self.assertEqual(self.pick(), "alpha")
        self.assertTrue(m._never_on_ingen(self.row()))
        self.reply(local=bg_list([], {self.Q4: self.WHY, self.OK: self.WHY}))    # no hardware reading: keeps what is known
        self.assertEqual(m._bg_never_book()["local"], {self.Q4: self.WHY})

    def test_rows_that_wait_for_the_pair_do_not_hold_ingens_target(self):
        m._BG_NEVER["book"] = {}
        pair, other = dict(self.row(), id="p1", model="pair-model"), dict(self.row(), id="q2", model=self.OK)
        for r in (pair, other):
            r.update(status="pending", host_pref=None)
        with mock.patch.object(m, "cluster_pair_only", lambda model: model == "pair-model"):
            self.assertEqual([i for i, _w in m.bloom_lane_work([pair, other])], ["q2"])
            self.assertEqual(m._bloomgauge_work({"jobs": [pair, other]}, lambda j: None, self.now)["target"], self.OK)

    def test_a_first_list_with_nothing_allowed_does_not_open_ingen_to_qwen4_once_it_is_stale(self):
        m._BG_NEVER["book"] = {}
        m._BG_REMOTE["macs"].clear()
        self.reply(local=bg_list([], {self.Q4: self.WHY, self.OK: self.WHY}))        # no hardware reading yet: everything refused
        self.assertEqual(m._bg_never_book(), {})                                     # says nothing, so Ingen is still "no list yet"
        t = time.time() + 400                                                        # the list is now older than BG_LIST_FRESH_S
        self.assertFalse(m._mr_catalog("local", t)["list_seen"])
        m._XL["obs"]["local"] = {"at": t, "ok": True, "loaded": [], "status": {"unfinished": 0, "daemon_running": True}}
        macs = [x for x in m._mr_macs(self.row(), t) if x["name"] == "local"]
        d = mr.plan(self.Q4, macs, t)
        self.assertNotEqual(d["mac"], "local")

    def test_a_refusal_counts_for_both_spellings_of_a_model(self):
        self.reply(local=bg_list([self.OK], {"gemma-4-26b-8bit": self.WHY}, ["gemma-4-26b-8bit"]))
        mac = next(x for x in m._mr_macs({}, self.now) if x["name"] == "local")
        for name in ("gemma-4-26b", "gemma-4-26b-8bit"):
            self.assertFalse(mr.can_ever_hold(mac, name)[0], name)
            self.assertIn(name, m._mr_catalog("local", time.time())["refused_why"])

    def test_a_list_is_as_old_as_its_read_not_as_the_reply(self):
        self.ingen(age=3 * 86400.0)
        c = m._mr_catalog("local", time.time())
        self.assertEqual((c["allowed"], c["refused_why"], c["can_switch"]), (None, {}, set()))
        self.assertIn(self.Q4, c["never"])                                  # RAM does not change: that part stays
        self.ingen(age=20.0)
        self.assertEqual(m._mr_catalog("local", time.time())["allowed"], {self.OK: self.OK})
        self.reply(alpha={"mode": "on", "allowed": [self.Q4]})              # an agent that sends no age: unknown
        self.assertIsNone(m._mr_catalog("alpha", time.time())["allowed"])

    def test_a_temporary_refusal_leaves_a_private_job_waiting(self):
        self.reply(local=bg_list([], {self.OK: "Not available in the local CLI model list"}))
        job = dict(self.job, id="p1", label="docsum", runner="docsum_run.py", model=self.OK)
        with mock.patch.object(ql, "load_peers", lambda *a, _f=ql.load_peers, **k: {n: dict(v, private_ok=False)
                                                                                     for n, v in _f(*a, **k).items()}):
            lanes, note, _ = self.step(job=job, now=time.time())
        self.assertNotIn(job.get("status"), ("failed", "error"))
        self.assertIsNone(job.get("terminal_reason"))
        self.assertIsNotNone(note)
        self.assertEqual(self.posts, [])

    def test_ingens_control_never_gets_a_model_its_ram_cannot_hold(self):
        self.ingen()
        pk = lambda j: j.get("bundle") or j["id"]                           # noqa: E731
        w = m._bloomgauge_work({"jobs": [self.row(status="pending")]}, pk, self.now)
        self.assertEqual((w["busy"], w["target"]), (False, None))
        ok = dict(self.job, id="q2", label="y", model=self.OK, status="pending")
        w = m._bloomgauge_work({"jobs": [self.row(status="pending"), ok]}, pk, self.now)
        self.assertEqual((w["busy"], w["target"]), (True, self.OK))


class Wiring(WiringBase):
    def test_flag_off_changes_nothing(self):
        os.environ["MAC_ROUTER"] = "0"
        self.assertEqual(self.step(), ([LOCAL_URL], None, False))
        self.assertEqual(self.posts, [])

    def test_resident_on_ingen_goes_local_without_a_request(self):
        m._XL["obs"]["local"]["loaded"] = [BIG]
        lanes, note, ch = self.step()
        self.assertEqual((lanes, note), ([LOCAL_URL], None))
        self.assertEqual(self.posts, [])
        self.assertEqual(self.job["mac_router_last"]["tier"], "resident")

    def test_pinned_to_ingen_that_never_fits_falls_through_to_a_studio(self):
        lanes, note, ch = self.step()                    # pass 1: the try runs (fake post OK)
        self.assertIsNotNone(note)                       # not launched this pass: the try was just made
        self.assertEqual(self.posts, [("http://127.0.0.1:18100/v1/chat/completions", "Bearer k-alpha")])
        self.assertTrue(self.job["mac_router_pin_logged"])
        lanes, note, ch = self.step(now=self.now + 1)    # pass 2: the model is loaded there -> go
        self.assertEqual((lanes, note), (["http://127.0.0.1:18100"], None))
        self.assertTrue(m._mr_approved(self.job, "alpha"))
        self.assertIsNone(self.job["mac_router"])
        # the peer lane's own gates accept it although its probe lists no such model
        self.assertEqual(m._xl_approve_model(self.job, "http://127.0.0.1:18100"), BIG)
        self.assertIsNone(m.extra_lane_launch_wait("http://127.0.0.1:18100", self.now + 2, self.job))
        self.assertFalse(m._mr_approved({"id": "other"}, "alpha"))

    def test_429_moves_to_the_next_mac_and_is_not_a_failure(self):
        calls = []

        def post(url, h, body, t):
            calls.append(url)
            return (429, NEED) if "18100" in url else (200, "{}")
        lanes, note, _ = self.step(post=post)            # alpha tried and refused
        self.assertIsNotNone(note)
        self.assertEqual(m._MR["needs"][("alpha", BIG)]["gb"], 29.8)
        lanes, note, _ = self.step(post=post, now=self.now + 1)     # beta next, at once
        self.assertIsNotNone(note)
        lanes, note, _ = self.step(post=post, now=self.now + 2)
        self.assertEqual(lanes, ["http://127.0.0.1:18101"])
        self.assertEqual(calls, ["http://127.0.0.1:18100/v1/chat/completions", "http://127.0.0.1:18101/v1/chat/completions"])
        self.assertNotEqual(self.job.get("status"), "failed")

    def test_all_refuse_job_waits_with_reason_age_and_backoff(self):
        def post(url, h, body, t):
            return 429, CAP
        self.step(post=post)
        self.step(post=post, now=self.now + 1)
        lanes, note, ch = self.step(post=post, now=self.now + 2)
        self.assertEqual(lanes, [])                                     # a waiting row gets no lane at all
        self.assertEqual(note["code"], "mac-router-wait")
        self.assertIsNone(note["waiting_on"]["mac"])                   # no Mac named: nothing is drained for it
        rec = self.job["mac_router"]
        self.assertIn("refused", rec["reason"])
        self.assertEqual(rec["since"], self.now)
        ref = m._MR["refused"][("alpha", BIG)]
        self.assertEqual(rec["next_try_at"], ref["at"] + 300)          # a Studio refusal: fixed 5 min cooldown
        calls = []
        lanes, note, ch = self.step(post=lambda *a: calls.append(a) or (200, "{}"), now=self.now + 90)   # inside the backoff
        self.assertEqual(calls, [])                                     # no new request (it used to assert on self.posts, which this fake never fills)
        self.assertEqual(self.job["mac_router"]["wait_age_s"], 90)
        self.assertEqual(self.job["mac_router"]["since"], self.now)       # since never moves while it waits
        n = {}

        def post2(url, h, body, t):
            n["c"] = n.get("c", 0) + 1
            return 429, CAP
        for _n in ("alpha", "beta"):
            m._XL["obs"][_n]["at"] = self.now + 300                          # the probes kept answering meanwhile
        self.step(post=post2, now=self.now + 305)                         # cooldown over: alpha tried again, 300 s again
        self.assertEqual(m._MR["refused"][("alpha", BIG)]["fails"], 2)
        self.assertEqual(m._MR["refused"][("alpha", BIG)]["next_try_at"] - m._MR["refused"][("alpha", BIG)]["at"], 300)

    def test_all_refuse_waits_and_a_row_with_ollama_lanes_does_not_spill_over(self):
        m._MR["refused"][("alpha", BIG)] = {"next_try_at": self.now + 500, "fails": 1, "why": "x"}
        m._MR["refused"][("beta", BIG)] = {"next_try_at": self.now + 500, "fails": 1, "why": "x"}
        lanes, note, _ = self.step(lanes=[LOCAL_URL, "http://unraid:11434"])
        self.assertEqual(lanes, [])                      # never the Unraid ollama lane while the router waits
        self.assertEqual(note["code"], "mac-router-wait")

    def test_no_spillover_in_the_pass_that_starts_a_load(self):
        lanes, note, _ = self.step(lanes=[LOCAL_URL, "http://unraid:11434", "http://127.0.0.1:18101"])
        self.assertEqual(self.posts, [("http://127.0.0.1:18100/v1/chat/completions", "Bearer k-alpha")])   # alpha load started
        self.assertEqual(lanes, [])
        self.assertIsNotNone(note)
        self.assertEqual(note["waiting_on"]["mac"], "alpha")      # the wait names the Mac the plan is loading on (the queue drains only that lane)

    def test_private_row_skips_a_peer_without_private_ok(self):
        job = dict(self.job, id="j2", runner="docsum_run.py", model="small-model")
        m._XL["obs"]["local"]["at"] = 0                  # Ingen has no fresh probe
        lanes, note, _ = self.step(job=job)
        self.assertEqual(self.posts[0][1], "Bearer k-alpha")
        m._MR["refused"][("alpha", "small-model")] = {"next_try_at": self.now + 500, "fails": 1, "why": "x"}
        m._MR["tries"].clear()
        lanes, note, _ = self.step(job=job, now=self.now + 1)
        self.assertIsNotNone(note)                       # beta has no private_ok: never tried for a private row
        self.assertEqual(len(self.posts), 1)

    def test_a_commitment_held_mac_is_never_chosen_or_loaded_and_never_fails_the_row(self):
        m._XL["obs"]["local"]["loaded"] = [BIG]          # resident on Ingen, but the commitment holds Ingen's lane
        job = dict(self.job)
        lanes, note, ch = m._mac_router_step(job, {"jobs": []}, [LOCAL_URL], self.now, self.post_ok, threaded=False,
                                             avoid_lanes={m.DARKBLOOM_LANE})
        self.assertNotIn(LOCAL_URL, lanes)
        self.assertFalse(any(u.startswith(LOCAL_URL) for u, _ in self.posts))      # no load started on the held Mac
        every = {m.DARKBLOOM_LANE} | {m._ql().lane_for_peer(n) for n in ("alpha", "beta")}
        job2 = dict(self.job, id="j2")
        lanes, note, ch = m._mac_router_step(job2, {"jobs": []}, [LOCAL_URL], self.now, self.post_ok, threaded=False,
                                             avoid_lanes=every)
        self.assertEqual(lanes, [])
        self.assertNotEqual(job2.get("status"), "failed")

    def test_prompt_and_unrelated_rows_are_not_touched(self):
        for job in (dict(self.job, host_pref="prompt"), dict(self.job, model=m.BONSAI_MODEL), dict(self.job, host_pref="unraid")):
            self.assertEqual(self.step(job=job), ([LOCAL_URL], None, False))
        self.assertEqual(self.posts, [])

    def test_launch_loop_calls_the_router_before_the_lane_checks(self):
        src = Path(HERE, "ollama-queue.py").read_text()
        i = src.index("_mac_router_step(job, state, _lanes_try,")
        self.assertLess(i, src.index("for lane_url in _lanes_try:", i))
        self.assertRegex(src, r"extra_lane_launch_wait\(\s*lane_url, job=job")


SMALL = "qwen3.8-27b"


def busy_mac(name, why="own job running", **kw):
    d = mac(name, **kw)
    d["busy"] = why
    return d


class Fix1Pure(unittest.TestCase):
    # item 2: a stable wait reason
    def test_wait_reason_has_no_countdown_and_ticks_do_not_force_a_save(self):
        book = {}
        for n in ("sorna", "nublar"):
            mr.note_refusal(book, n, BIG, 1000, "cap")
        rec, changes, reasons = None, [], set()
        for t in range(1001, 1031):
            d = mr.plan(BIG, MACS(), t, refusals=book)
            reasons.add(d["reason"])
            rec, ch = mr.wait_record(rec, d, t)
            changes.append(ch)
        self.assertEqual(len(reasons), 1)
        self.assertNotIn("next try in", d["reason"])
        self.assertEqual(changes, [True] + [False] * 29)         # only the first tick writes the row
        self.assertEqual(rec["next_try_at"], 1120)

    def test_next_try_at_alone_never_counts_as_a_change(self):
        d = {"action": "wait", "reason": "r", "next_try_at": 500, "skipped": {}}
        rec, _ = mr.wait_record(None, d, 1000)
        _, ch = mr.wait_record(rec, dict(d, next_try_at=777), 1001)
        self.assertFalse(ch)

    # item 3: pins and busy
    def test_pin_local_that_fits_wins_over_a_model_loaded_on_a_studio(self):
        d = mr.plan(SMALL, MACS(sorna=[SMALL]), 100, pin="local")
        self.assertEqual((d["action"], d["mac"]), ("try", "local"))
        self.assertIsNone(d["pin_overridden"])
        d = mr.plan(SMALL, MACS(local=[SMALL], sorna=[SMALL]), 100, pin="sorna")
        self.assertEqual((d["action"], d["mac"]), ("go", "sorna"))

    def test_pin_wins_even_when_the_pinned_mac_is_busy(self):
        macs = [busy_mac("local", loaded=[SMALL]), mac("sorna", [SMALL])]
        self.assertEqual(mr.plan(SMALL, macs, 100, pin="local")["mac"], "local")

    def test_pin_that_refused_lately_falls_through(self):
        book = {}
        mr.note_refusal(book, "sorna", SMALL, 100, CAP)
        d = mr.plan(SMALL, MACS(), 110, refusals=book, pin="sorna")
        self.assertEqual((d["action"], d["mac"]), ("try", "local"))
        self.assertIn("refused", d["pin_overridden"])

    def test_loaded_but_busy_loses_to_an_idle_mac(self):
        macs = [mac("local"), busy_mac("sorna", loaded=[SMALL]), mac("nublar")]
        d = mr.plan(SMALL, macs, 100)
        self.assertEqual((d["action"], d["mac"]), ("try", "local"))           # Ingen has room: first in order
        macs = [mac("local", budget=10), busy_mac("sorna", loaded=[SMALL]), mac("nublar")]
        d = mr.plan(SMALL, macs, 100)
        self.assertEqual((d["action"], d["mac"]), ("try", "nublar"))
        self.assertIn("busy", d["skipped"]["sorna"])

    def test_loaded_and_busy_still_wins_when_nobody_else_is_idle(self):
        macs = [busy_mac("local", budget=10), busy_mac("sorna", loaded=[SMALL])]
        d = mr.plan(SMALL, macs, 100)
        self.assertEqual((d["action"], d["mac"]), ("go", "sorna"))
        macs = [mac("local", budget=10), busy_mac("sorna", loaded=[SMALL]), mac("nublar")]
        book = {}
        mr.note_refusal(book, "nublar", SMALL, 100, CAP)
        self.assertEqual(mr.plan(SMALL, macs, 110, refusals=book)["mac"], "sorna")   # the idle one refused

    def test_order_is_loaded_then_ingen_then_a_studio_and_never_waits(self):
        d = mr.plan(SMALL, MACS(sorna=[SMALL]), 100)                     # loaded anywhere beats loading it on Ingen
        self.assertEqual((d["action"], d["mac"], d["tier"]), ("go", "sorna", "resident"))
        d = mr.plan(SMALL, MACS(sorna=["other"], nublar=["other"]), 100)  # nothing loaded: Ingen loads it first
        self.assertEqual((d["action"], d["mac"]), ("try", "local"))
        d = mr.plan(SMALL, [busy_mac("local"), mac("sorna", ["other"]), mac("nublar", ["other"])], 100)
        self.assertEqual((d["action"], d["mac"]), ("try", "sorna"))     # Ingen busy: a Studio loads it now, no wait
        book = {}
        mr.note_refusal(book, "local", SMALL, 100, CAP)
        d = mr.plan(SMALL, [mac("local"), mac("sorna", ["other"])], 110, refusals=book)
        self.assertEqual((d["action"], d["mac"]), ("try", "sorna"))     # Ingen's 429: the next Mac at once
        d = mr.plan(SMALL, [busy_mac("local"), busy_mac("sorna", loaded=[SMALL]), mac("nublar", ["other"])], 100)
        self.assertEqual((d["action"], d["mac"]), ("try", "nublar"))    # loaded but busy loses to an idle Mac
        d = mr.plan(SMALL, [mac("local", budget=10), mac("sorna", ["other"])], 100)
        self.assertEqual((d["action"], d["mac"]), ("try", "sorna"))     # Ingen can never hold it

    def test_reserve_pick_order_is_loaded_then_ingen(self):
        self.assertEqual(mr.reserve_pick(SMALL, MACS(sorna=[SMALL]), 100), "sorna")
        self.assertEqual(mr.reserve_pick(SMALL, MACS(), 100), "local")
        self.assertEqual(mr.reserve_pick(SMALL, MACS(local=[SMALL], sorna=[SMALL]), 100), "local")
        self.assertEqual(mr.reserve_pick(SMALL, MACS(), 100, taken={"local"}), "sorna")    # Ingen taken: no wait
        self.assertEqual(mr.reserve_pick(BIG, MACS(sorna=[BIG]), 100), "sorna")

    # item 4: budgets, learned needs, fail
    def test_budget_from_probe_ram_minus_headroom_with_overrides(self):
        self.assertEqual(mr.budget_gb("sorna", {}, ram_gb=96), 88.0)
        self.assertEqual(mr.budget_gb("sorna", {"MAC_ROUTER_HEADROOM_GB": "16"}, ram_gb=96), 80.0)
        self.assertEqual(mr.budget_gb("sorna", {}, ram_gb=96, peer_gb=50), 50.0)
        self.assertEqual(mr.budget_gb("sorna", {"MAC_ROUTER_BUDGET_GB": '{"sorna": 40}'}, ram_gb=96, peer_gb=50), 40.0)
        self.assertIsNone(mr.budget_gb("sorna", {}))                      # unknown RAM: no size filter, not a made-up 40
        self.assertEqual(mr.budget_gb("local", {}, ram_gb=36), 28.0)
        self.assertEqual(mr.budget_gb("local", {}), mr.BUDGET_LOCAL_GB)

    def test_model_over_40gb_is_tried_on_a_96gb_studio(self):
        macs = [mac("local", budget=28), mac("sorna", budget=mr.budget_gb("sorna", {}, ram_gb=96))]
        d = mr.plan("huge-model", macs, 100, env={"MAC_ROUTER_MODEL_GB": '{"huge-model": 46}'})
        self.assertEqual((d["action"], d["mac"]), ("try", "sorna"))

    def test_learned_need_expires_and_is_per_mac(self):
        needs = {("sorna", "m1"): {"gb": 45.0, "at": 0}}
        macs = [mac("sorna", budget=40), mac("nublar", budget=40)]
        d = mr.plan("m1", macs, 100, needs=needs)
        self.assertEqual((d["action"], d["mac"]), ("try", "nublar"))           # sorna's answer binds sorna only
        self.assertIn("never fits", d["skipped"]["sorna"])
        d = mr.plan("m1", macs, mr.NEED_TTL_S + 10, needs=needs)
        self.assertEqual((d["action"], d["mac"]), ("try", "sorna"))            # the old answer is forgotten

    def test_no_mac_can_ever_fit_fails_with_a_reason(self):
        d = mr.plan("m1", [mac("local", budget=28), mac("sorna", budget=40)], 100, needs={("sorna", "m1"): {"gb": 90.0, "at": 99}},
                    env={"MAC_ROUTER_MODEL_GB": '{"m1": 90}'})
        self.assertEqual(d["action"], "fail")
        self.assertIn("no Mac can ever hold", d["reason"])
        self.assertIn("never fits", d["reason"])

    def test_a_wait_always_has_next_try_at(self):
        book = {}
        mr.note_refusal(book, "sorna", SMALL, 100, CAP)
        cases = [
            mr.plan(SMALL, [mac("sorna", fresh=False)], 100),                                     # no fresh probe
            mr.plan(SMALL, MACS(), 100, tries={("local", SMALL): {"state": "loading", "at": 99}}),  # a try in progress
            mr.plan(SMALL, [mac("sorna")], 110, refusals=book),                                   # backoff
            mr.plan(SMALL, [mac("sorna", private=False)], 100, private=True),
            mr.plan(SMALL, [], 100),
        ]
        for d in cases:
            self.assertEqual(d["action"], "wait", d)
            self.assertIsNotNone(d["next_try_at"], d)

    # item 7
    def test_a_lost_loading_try_expires(self):
        t = {("local", SMALL): {"state": "loading", "at": 100}}
        self.assertEqual(mr.plan(SMALL, MACS(), 100 + 60, tries=t)["action"], "wait")
        d = mr.plan(SMALL, MACS(), 100 + mr.TRY_TIMEOUT_S + mr.LOADING_MARGIN_S + 5, tries=t)
        self.assertEqual((d["action"], d["mac"]), ("try", "local"))
        d = mr.plan(SMALL, MACS(), 100 + 70, tries=t, env={"MAC_ROUTER_TRY_TIMEOUT_S": "5"})
        self.assertEqual(d["action"], "try")


class Fix1Lanes(unittest.TestCase):
    def test_parse_probe_reads_ram_and_the_script_asks_for_it(self):
        o = ql.parse_probe("@@local\n{}\n@@ram\n103079215104\n@@status\n", lambda t: {})
        self.assertEqual(o["ram_gb"], 96.0)
        self.assertNotIn("ram_gb", ql.parse_probe("@@ram\nnonsense\n", lambda t: {}))
        self.assertIn("@@ram", ql.PROBE_SCRIPT)
        self.assertIn("hw.memsize", ql.PROBE_SCRIPT)

    def test_no_warm_override_keeps_the_unfinished_and_cooldown_checks(self):
        obs = {"status": {"daemon_running": True, "warm": [], "unfinished": 2}}
        self.assertIn("unfinished", ql.remote_paid_wait(obs, 5, False, 100, 0, allow_cold=True)[0])
        self.assertIn("no warm model", ql.remote_paid_wait(obs, 5, False, 100, 0)[0])        # default unchanged
        obs["status"]["unfinished"] = 0
        self.assertIsNone(ql.remote_paid_wait(obs, 5, False, 100, 0, allow_cold=True)[0])
        self.assertIn("yielding", ql.remote_paid_wait(obs, 5, False, 100, 95, allow_cold=True)[0])


class Manifest(unittest.TestCase):
    def listed(self):
        out = set()
        for line in Path(HERE, "queue-image", "MANIFEST").read_text().splitlines():
            line = line.split("#")[0].strip()
            if line:
                out.add(line)
        return out

    def test_router_files_are_listed(self):
        L = self.listed()
        self.assertIn("queue_mac_router.py", L)
        self.assertIn("queue-peer-probe.sh", L)

    def test_every_local_module_and_script_the_queue_loads_is_listed(self):
        """The image copies only what MANIFEST lists: a local module imported (even lazily) or a script file read at
        runtime by ollama-queue.py / queue_lanes.py that is not listed is missing in the container."""
        import ast
        import re
        L, miss = self.listed(), []
        for f in ("ollama-queue.py", "queue_lanes.py", "queue_mac_router.py"):
            tree = ast.parse(Path(HERE, f).read_text())
            names = set()
            for n in ast.walk(tree):
                if isinstance(n, ast.Import):
                    names |= {a.name.split(".")[0] + ".py" for a in n.names}
                elif isinstance(n, ast.ImportFrom) and n.module and not n.level:
                    names.add(n.module.split(".")[0] + ".py")
                elif isinstance(n, ast.Constant) and isinstance(n.value, str) and re.fullmatch(r"[\w.-]+\.(py|sh)", n.value):
                    names.add(n.value)
            miss += ["%s: %s" % (f, x) for x in sorted(names) if os.path.exists(os.path.join(HERE, x)) and x not in L]
        self.assertEqual(miss, [])


class Fix1Wiring(Wiring):
    """Same fixtures as Wiring (its own tests run again here: harmless and fast)."""
    # item 1
    def test_missing_router_module_is_logged_once_at_warning(self):
        import contextlib
        import io
        getattr(m, "_MR_WARNED", set()).clear()
        saved = sys.modules.get("queue_mac_router")
        sys.modules["queue_mac_router"] = None            # makes `import queue_mac_router` raise ImportError
        buf = io.StringIO()
        try:
            with contextlib.redirect_stderr(buf):
                self.assertFalse(m._mr_enabled())
                self.assertFalse(m._mr_enabled())
        finally:
            sys.modules["queue_mac_router"] = saved
        self.assertEqual(buf.getvalue().count("WARNING: MAC_ROUTER=1"), 1)
        os.environ["MAC_ROUTER"] = "0"
        sys.modules["queue_mac_router"] = None
        getattr(m, "_MR_WARNED", set()).clear()
        buf = io.StringIO()
        try:
            with contextlib.redirect_stderr(buf):
                m._mr_enabled()
        finally:
            sys.modules["queue_mac_router"] = saved
        self.assertEqual(buf.getvalue(), "")             # flag off: nothing to be loud about

    # item 2 end to end
    def test_a_waiting_row_does_not_report_a_change_every_poll(self):
        m._MR["refused"][("alpha", BIG)] = {"next_try_at": self.now + 500, "fails": 1, "why": "x"}
        m._MR["refused"][("beta", BIG)] = {"next_try_at": self.now + 500, "fails": 1, "why": "x"}
        self.step()
        chs = [self.step(now=self.now + t)[2] for t in range(1, 20)]
        self.assertEqual(chs, [False] * 19)

    # item 3 with real facts
    def test_pin_local_with_the_model_on_a_studio_goes_local(self):
        job = dict(self.job, model=SMALL, host_pref=m.DARKBLOOM_LANE)
        m._XL["obs"]["alpha"]["loaded"] = [SMALL]
        lanes, note, _ = self.step(job=job)
        self.assertEqual(m._MR["tries"].get(("local", SMALL), {}).get("state"), "ok")    # tried on Ingen, not sent to alpha
        self.assertEqual(self.posts[0][0], LOCAL_URL + "/v1/chat/completions")

    def test_loaded_on_a_busy_studio_goes_to_an_idle_one(self):
        job = dict(self.job, model=SMALL, host_pref="studio-db")
        m._XL["obs"]["local"]["at"] = 0                                   # Ingen: no fresh probe
        m._XL["obs"]["alpha"]["loaded"] = [SMALL]
        m._XL["obs"]["alpha"]["status"]["unfinished"] = 3                 # paid work is running there
        job = dict(job, host_pref="auto")
        lanes, note, _ = self.step(job=job)
        self.assertEqual(self.posts[0][1], "Bearer k-beta")               # beta is tried; alpha is loaded but busy
        m._XL["obs"]["alpha"]["status"]["unfinished"] = 0
        m._MR["tries"].clear()
        self.posts.clear()
        lanes, note, _ = self.step(job=job, now=self.now + 1)
        self.assertEqual((lanes, self.posts), (["http://127.0.0.1:18100"], []))   # now idle: loaded wins

    def test_own_running_job_and_paid_work_make_a_mac_busy(self):
        busy = m._mr_busy("alpha", "studio-db-alpha", m._XL["obs"]["alpha"],
                          {"jobs": [{"id": "x", "status": "running", "lane": "studio-db-alpha"}]}, self.now)
        self.assertIn("own job", busy)
        self.assertIsNone(m._mr_busy("alpha", "studio-db-alpha", m._XL["obs"]["alpha"], {"jobs": []}, self.now))
        m._XL["paid_at"]["alpha"] = self.now - 5
        self.assertIn("paid work", m._mr_busy("alpha", "studio-db-alpha", m._XL["obs"]["alpha"], {"jobs": []}, self.now))

    def test_paid_requests_never_make_ingen_busy_but_do_make_a_peer_busy(self):
        o = dict(m._XL["obs"]["local"], status={"unfinished": 2})      # fleet (paid) requests in flight
        self.assertIsNone(m._mr_busy("local", "studio-db", o, {"jobs": []}, self.now))
        self.assertIn("2 unfinished", m._mr_busy("alpha", "studio-db-alpha", o, {"jobs": []}, self.now))
        run = {"jobs": [{"id": "x", "status": "running", "lane": "studio-db"}]}
        self.assertIn("own job", m._mr_busy("local", "studio-db", o, run, self.now))      # our own job still counts

    def test_a_stalled_or_unreachable_lane_is_not_fresh_a_no_model_lane_still_is(self):
        def fresh():
            return {x["name"]: x["fresh"] for x in m._mr_macs({}, self.now)}
        for kind, want in (("stalled", False), ("unreachable", False), ("no-model", True)):
            m._XL["health"] = {"studio-db-alpha": {"down": True, "kind": kind, "reason": "x"}}
            self.assertEqual(fresh()["alpha"], want, kind)
        m._XL["health"] = {"studio-db": {"down": True, "kind": "stalled", "reason": "x"}}
        self.assertEqual((fresh()["local"], fresh()["alpha"]), (False, True))

    def test_busy_resident_macs_come_back_as_alternatives_in_order(self):
        macs = [busy_mac("local", loaded=[SMALL]), busy_mac("sorna", loaded=[SMALL]), busy_mac("nublar", loaded=[SMALL])]
        d = mr.plan(SMALL, macs, 100)
        self.assertEqual((d["action"], d["mac"], d["alts"]), ("go", "local", ["sorna", "nublar"]))

    def test_alternatives_are_router_approved_only_while_the_primary_is(self):
        job = {"id": "j9"}
        m._MR["go"]["j9"] = "local"
        m._MR["go_alts"]["j9"] = ("sorna",)
        self.assertEqual([m._mr_approved(job, x) for x in ("local", "sorna", "nublar")], [True, True, False])
        m._MR["go"].pop("j9")
        self.assertFalse(m._mr_approved(job, "sorna"))

    def test_a_resident_mac_in_cooldown_is_not_picked_again(self):
        book = {}
        mr.note_cooldown(book, "local", BIG, 100, "left after its requests failed there")
        d = mr.plan(BIG, MACS(local=[BIG], sorna=[BIG]), 101, refusals=book)
        self.assertEqual((d["action"], d["mac"]), ("go", "sorna"))
        d = mr.plan(BIG, [mac("local", [BIG], budget=100)], 101, refusals=book)
        self.assertEqual(d["action"], "wait")

    # item 4 with real facts
    def test_budget_comes_from_the_probe_ram_and_a_big_model_is_tried_on_a_big_studio(self):
        os.environ["MAC_ROUTER_MODEL_GB"] = '{"huge-model": 46}'
        try:
            job = dict(self.job, model="huge-model")
            m._XL["obs"]["alpha"]["ram_gb"] = 96.0
            m._XL["obs"]["beta"]["ram_gb"] = 36.0
            self.step(job=job)
            self.assertEqual(self.posts[0][1], "Bearer k-alpha")
        finally:
            del os.environ["MAC_ROUTER_MODEL_GB"]

    def test_a_model_no_mac_can_hold_is_failed_not_left_waiting(self):
        os.environ["MAC_ROUTER_MODEL_GB"] = '{"huge-model": 300}'
        try:
            for n in ("alpha", "beta"):
                m._XL["obs"][n]["ram_gb"] = 96.0
            job = dict(self.job, model="huge-model")
            lanes, note, ch = self.step(job=job)
            self.assertEqual((job["status"], ch, note), ("failed", True, None))
            self.assertIn("no Mac can ever hold", job["error"])
            self.assertEqual(self.posts, [])
        finally:
            del os.environ["MAC_ROUTER_MODEL_GB"]

    def test_wait_note_carries_a_next_try_at(self):
        m._MR["tries"][("local", SMALL)] = {"state": "loading", "at": self.now}
        job = dict(self.job, model=SMALL, host_pref="auto")
        lanes, note, _ = self.step(job=job)
        self.assertIsNotNone(job["mac_router"]["next_try_at"])

    # item 5
    def test_no_warm_override_still_waits_for_unfinished_requests(self):
        m._XL["obs"]["alpha"]["status"] = {"unfinished": 2, "daemon_running": True, "warm": []}
        m._MR["go"]["j1"] = "alpha"
        self.assertIn("unfinished", m.extra_lane_launch_wait("http://127.0.0.1:18100", self.now + 1, self.job))
        m._XL["obs"]["alpha"]["status"]["unfinished"] = 0
        self.assertIsNone(m.extra_lane_launch_wait("http://127.0.0.1:18100", self.now + 1, self.job))   # cold is allowed
        self.assertIn("no model loaded", m.extra_lane_launch_wait("http://127.0.0.1:18100", self.now + 1, dict(self.job, id="zz")))

    def test_launch_wait_without_a_loaded_model_needs_the_router_approval(self):
        for k in ("loaded",):
            m._XL["obs"]["alpha"][k] = []
        m._XL["obs"]["alpha"]["status"] = {"unfinished": 0, "daemon_running": True, "warm": []}
        url = "http://127.0.0.1:18100"
        self.assertIn("no model loaded", m.extra_lane_launch_wait(url, self.now + 1, self.job))
        m._MR["go"]["j1"] = "alpha"
        self.assertIsNone(m.extra_lane_launch_wait(url, self.now + 1, self.job))

    # item 6
    def test_a_wait_keeps_no_mac_lane(self):
        m._MR["refused"][("alpha", BIG)] = {"next_try_at": self.now + 500, "fails": 1, "why": "x"}
        m._MR["refused"][("beta", BIG)] = {"next_try_at": self.now + 500, "fails": 1, "why": "x"}
        lanes, note, _ = self.step(lanes=[LOCAL_URL, "http://127.0.0.1:18100", "http://127.0.0.1:18101"])
        self.assertIsNotNone(note)                         # no peer lane left to run on: the row waits
        lanes, note, _ = self.step(lanes=[LOCAL_URL, "http://127.0.0.1:18100", "http://unraid:11434"])
        self.assertEqual(lanes, [])                        # and no non-Mac lane either: it waits for a Mac
        self.assertIsNotNone(note)

    def test_fallback_lanes_are_not_added_back_when_the_router_decided(self):
        saved = m.fallback_extra_lanes
        m.fallback_extra_lanes = lambda job: [("l", "http://127.0.0.1:18100")]
        try:
            self.assertEqual(m._mr_fallback_lanes(self.job, True), [])
            self.assertEqual(m._mr_fallback_lanes(self.job, False), [("l", "http://127.0.0.1:18100")])
        finally:
            m.fallback_extra_lanes = saved
        self.assertFalse(m._mr_router_active(self.job))
        m._MR["go"]["j1"] = "alpha"
        self.assertTrue(m._mr_router_active(self.job))
        m._MR["go"].clear()
        self.job["mac_router"] = {"reason": "waiting"}
        self.assertTrue(m._mr_router_active(self.job))
        src = Path(HERE, "ollama-queue.py").read_text()
        self.assertIn("in _mr_fallback_lanes(job, _mr_active):", src)

    # item 7
    def test_a_stale_go_entry_is_popped_on_a_wait(self):
        m._MR["go"]["j1"] = "alpha"
        m._MR["refused"][("alpha", BIG)] = {"next_try_at": self.now + 500, "fails": 1, "why": "x"}
        m._MR["refused"][("beta", BIG)] = {"next_try_at": self.now + 500, "fails": 1, "why": "x"}
        job = dict(self.job, status="pending")
        m._mac_router_step(job, {"jobs": [job]}, [LOCAL_URL], self.now, self.post_ok, threaded=False)     # still pending: not pruned
        self.assertNotIn("j1", m._MR["go"])

    def test_go_entries_of_jobs_that_are_not_pending_are_pruned(self):
        m._MR["go"].update({"gone": "alpha", "run": "alpha", "wait": "beta"})
        m._mr_prune_go({"jobs": [{"id": "run", "status": "running"}, {"id": "wait", "status": "pending"}]})
        self.assertEqual(m._MR["go"], {"wait": "beta"})          # launched, finished and vanished rows lose their approval
        src = Path(HERE, "ollama-queue.py").read_text()
        self.assertIn('_MR["go"].pop(job["id"], None)         # the Mac router\'s approval is spent', src)

    def test_the_exception_path_drops_the_approval(self):
        m._MR["go"]["j1"] = "alpha"
        saved = m._mr_macs
        m._mr_macs = lambda *a, **k: 1 / 0
        job = dict(self.job, status="pending")
        try:
            self.assertEqual(m._mac_router_step(job, {"jobs": [job]}, [LOCAL_URL, "http://unraid:11434"], self.now,
                                                self.post_ok, threaded=False),
                             ([LOCAL_URL], None, False))          # its Mac lanes only: an error is no spillover either
        finally:
            m._mr_macs = saved
        self.assertNotIn("j1", m._MR["go"])

    def test_a_try_already_loading_is_not_started_twice_and_a_lost_one_is_retried(self):
        calls = []
        post = lambda *a: calls.append(a) or (200, "{}")     # noqa: E731
        m._MR["tries"][("alpha", BIG)] = {"state": "loading", "at": self.now}
        self.assertFalse(m._mr_start_try("alpha", BIG, self.now + 1, post, threaded=False))
        self.assertEqual(calls, [])
        self.assertTrue(m._mr_start_try("alpha", BIG, self.now + 1000, post, threaded=False))     # older than timeout + margin
        self.assertEqual(len(calls), 1)

    def test_the_loading_mark_never_outlives_a_dying_try_thread(self):
        class Died(BaseException):            # not an Exception: escapes the try's own error handling, as a killed thread would
            pass

        def post(*a):
            raise Died()
        with self.assertRaises(Died):
            m._mr_start_try("alpha", BIG, self.now, post, threaded=False)
        self.assertNotIn(("alpha", BIG), m._MR["tries"])

    # item 8
    def test_a_successful_try_resets_the_backoff(self):
        m._MR["refused"][("alpha", BIG)] = {"next_try_at": self.now - 1, "fails": 3, "why": "x", "at": self.now - 500}
        m._mr_start_try("alpha", BIG, self.now, self.post_ok, threaded=False)
        self.assertNotIn(("alpha", BIG), m._MR["refused"])
        self.assertEqual(m._MR["tries"][("alpha", BIG)]["state"], "ok")

    def test_the_threaded_try_path(self):
        import threading
        gate, started = threading.Event(), threading.Event()

        def post(url, h, body, t):
            started.set()
            gate.wait(10)
            return 200, "{}"
        lanes, note, _ = m._mac_router_step(self.job, {"jobs": []}, [LOCAL_URL], self.now, post, threaded=True)
        try:
            self.assertTrue(started.wait(10))
            self.assertIsNotNone(note)                                         # returned at once, the try still runs
            self.assertEqual(m._MR["tries"][("alpha", BIG)]["state"], "loading")
            lanes2, note2, _ = m._mac_router_step(self.job, {"jobs": []}, [LOCAL_URL], self.now + 1, post, threaded=True)
            self.assertIsNotNone(note2)                                        # a second pass starts no second try
            self.assertEqual(len(self.posts), 0)
        finally:
            gate.set()
        end = time.time() + 10
        while time.time() < end and m._MR["tries"].get(("alpha", BIG), {}).get("state") != "ok":
            time.sleep(0.02)
        self.assertEqual(m._MR["tries"][("alpha", BIG)]["state"], "ok")
        lanes3, note3, _ = m._mac_router_step(self.job, {"jobs": []}, [LOCAL_URL], time.time(), post, threaded=True)
        self.assertEqual((lanes3, note3), (["http://127.0.0.1:18100"], None))

    def test_the_router_branch_of_approve_model_refuses_a_private_row_on_a_peer_without_private_ok(self):
        job = dict(self.job, runner="docsum_run.py", model="small-model")
        m._MR["go"]["j1"] = "beta"
        self.assertIsNone(m._xl_approve_model(job, "http://127.0.0.1:18101"))
        m._MR["go"]["j1"] = "alpha"
        self.assertEqual(m._xl_approve_model(job, "http://127.0.0.1:18100"), "small-model")


class Fix1DirectForward(Env):
    def test_direct_mode_starts_no_ssh_forward(self):
        reset()
        from unittest import mock
        cfg = ql.load_peers()["alpha"]
        m._XL["direct"]["alpha"] = "http://192.0.2.10:8001"
        with mock.patch.object(m.subprocess, "Popen") as popen:
            m._xl_forward("alpha", 0, cfg, "192.0.2.10", 8001)
            self.assertEqual(popen.call_count, 0)
            m._XL["direct"].pop("alpha")
            m._xl_forward("alpha", 0, cfg, "192.0.2.10", 8001)
            self.assertEqual(popen.call_count, 1)
        m._XL["procs"].pop("alpha", None)


class Item6Wrapper(unittest.TestCase):
    """queue-peer-probe.sh as a forced command: only the probe, `autopilot pin <selected model>` and `autopilot unpin
    <selected or pinned model>`. Run with the PATH bash here; Item6WrapperSystemBash runs it all again under /bin/bash
    (macOS bash 3.2, what sshd runs on a Studio)."""
    SHELL = "bash"

    def setUp(self):
        import subprocess
        self.sp = subprocess
        self.home = tempfile.mkdtemp(prefix="wrap-home-", dir=TMP)
        d = Path(self.home) / ".darkbloom"
        (d / "bin").mkdir(parents=True)
        (d / "local.json").write_text(json.dumps({"port": 1}))      # the real file has no "live" key
        self.status = {"configured": {"pinned_models": ["cfg-pin"]},
                       "live": {"pinned_models": ["live-pin"], "selected_models": ["good-model", "m2"]}}
        (d / "status.json").write_text(json.dumps(self.status))
        fake = d / "bin" / "darkbloom"
        fake.write_text('#!/bin/bash\necho "ran $*" >> "$HOME/.darkbloom/calls"\n'
                        'if [ "$1 $2 $3" = "autopilot status --json" ]; then cat "$HOME/.darkbloom/status.json" || exit 1; exit 0; fi\n'
                        'echo status-ok\n')
        fake.chmod(0o755)
        self.d = d

    def run_cmd(self, cmd):
        env = {"HOME": self.home, "PATH": os.environ["PATH"]}
        if cmd is not None:
            env["SSH_ORIGINAL_COMMAND"] = cmd
        return self.sp.run([self.SHELL, str(Path(HERE) / "queue-peer-probe.sh")], env=env, capture_output=True, text=True,
                           stdin=self.sp.DEVNULL, timeout=30)

    def calls(self):
        f = self.d / "calls"
        return [c for c in f.read_text().splitlines() if c != "ran autopilot status --json"] if f.exists() else []

    def test_probe_still_works(self):
        for c in (None, "bash -s"):
            r = self.run_cmd(c)
            self.assertEqual(r.returncode, 0)
            self.assertIn("@@status", r.stdout)
            self.assertIn("status-ok", r.stdout)
        self.assertEqual(self.calls(), ["ran status", "ran status"])
        self.assertIn("ran autopilot status --json", (self.d / "calls").read_text())

    def test_pin_and_unpin_a_selected_model(self):
        self.assertEqual(self.run_cmd("autopilot pin good-model").returncode, 0)
        self.assertEqual(self.run_cmd("autopilot unpin m2").returncode, 0)
        self.assertEqual(self.calls(), ["ran autopilot pin good-model", "ran autopilot unpin m2"])

    def test_everything_else_is_refused_and_logged(self):
        bad = ["autopilot pin other-model", "autopilot pin", "autopilot pin good-model extra", "autopilot pin  good-model",
               "autopilot pin good-model; id", "autopilot pin $(id)", "autopilot pin -good-model", "autopilot stop good-model",
               "autopilot pin good-model\nid", "darkbloom status", "ls", "bash -c id", "autopilot unpin ../good-model"]
        for c in bad:
            r = self.run_cmd(c)
            self.assertEqual(r.returncode, 2, c)
            self.assertNotIn("@@", r.stdout)
        self.assertEqual(self.calls(), [])
        self.assertEqual(len((self.d / "queue-peer-refused.log").read_text().splitlines()), len(bad))

    def test_probe_includes_autopilot_pins(self):
        r = self.run_cmd(None)
        self.assertIn("@@autopilot", r.stdout)
        o = ql.parse_probe(r.stdout, lambda t: {})
        self.assertEqual(sorted(o["pinned"]), ["cfg-pin", "live-pin"])

    def test_pin_allowed_for_a_selected_model_only(self):
        self.assertEqual(self.run_cmd("autopilot pin good-model").returncode, 0)
        self.assertEqual(self.run_cmd("autopilot pin live-pin").returncode, 2)      # pinned but not selected
        self.assertEqual(self.run_cmd("autopilot pin good").returncode, 2)          # no substring match

    def test_unpin_allowed_for_a_pinned_model_that_left_the_selection(self):
        self.assertEqual(self.run_cmd("autopilot unpin live-pin").returncode, 0)      # live.pinned_models
        self.assertEqual(self.run_cmd("autopilot unpin cfg-pin").returncode, 0)       # configured.pinned_models
        for c in ("autopilot pin live-pin", "autopilot pin cfg-pin", "autopilot unpin other-model", "autopilot unpin live",
                  "autopilot unpin cfg-pin extra", "autopilot unpin cfg-pin;id"):
            self.assertEqual(self.run_cmd(c).returncode, 2, c)
        self.assertEqual(self.calls(), ["ran autopilot unpin live-pin", "ran autopilot unpin cfg-pin"])
        self.assertEqual(len((self.d / "queue-peer-refused.log").read_text().splitlines()), 6)

    def test_a_listed_entry_with_a_newline_allows_nothing(self):
        self.status["live"]["selected_models"] = ["x\ngood-two", "good-model"]
        self.status["live"]["pinned_models"] = ["y\rthree"]
        (self.d / "status.json").write_text(json.dumps(self.status))
        for c in ("autopilot pin good-two", "autopilot pin x", "autopilot unpin three", "autopilot unpin y"):
            self.assertEqual(self.run_cmd(c).returncode, 2, c)
        self.assertEqual(self.run_cmd("autopilot pin good-model").returncode, 0)
        self.assertEqual(self.calls(), ["ran autopilot pin good-model"])

    def test_status_failing_or_not_json_refuses(self):
        (self.d / "status.json").unlink()
        self.assertEqual(self.run_cmd("autopilot pin good-model").returncode, 2)
        (self.d / "status.json").write_text("not json")
        self.assertEqual(self.run_cmd("autopilot pin good-model").returncode, 2)
        (self.d / "status.json").write_text("{}")
        self.assertEqual(self.run_cmd("autopilot unpin good-model").returncode, 2)
        self.assertEqual(self.calls(), [])

    def test_syntax_check(self):
        r = self.sp.run([self.SHELL, "-n", str(Path(HERE) / "queue-peer-probe.sh")], capture_output=True, text=True, timeout=30)
        self.assertEqual((r.returncode, r.stderr), (0, ""))


@unittest.skipUnless(os.path.exists("/bin/bash"), "no /bin/bash")
class Item6WrapperSystemBash(Item6Wrapper):
    SHELL = "/bin/bash"

    def test_it_is_the_old_bash(self):
        r = self.sp.run([self.SHELL, "-c", "echo $BASH_VERSION"], capture_output=True, text=True, timeout=30)
        self.assertTrue(r.stdout.strip(), r.stderr)       # (3.2 on macOS; the same tests must pass whatever it is)


class Item6Pins(Env):
    MODEL = "m-pin-1"

    def setUp(self):
        super().setUp()
        reset()
        self.now = time.time()
        self.path = Path(TMP) / ("pins-%d.json" % time.monotonic_ns())
        m._MR_PINS.update(book=None, last_busy={}, inflight=set(), fail={})
        self.sh = (m._darkbloom_model, m._xl_enabled)
        m._darkbloom_model = lambda x: x
        self.cmds = []
        m._XL["obs"]["alpha"] = {"at": self.now, "ok": True, "loaded": [self.MODEL], "status": {}, "pinned": []}
        m._XL["obs"]["beta"] = {"at": self.now, "ok": True, "loaded": [], "status": {}, "pinned": []}

    def tearDown(self):
        m._darkbloom_model, m._xl_enabled = self.sh
        m._MR_PINS.update(book=None, last_busy={}, inflight=set(), fail={})
        super().tearDown()

    def run_(self, argv):
        self.cmds.append(argv[-1])
        return R("", 0)

    def run_fail(self, argv):
        self.cmds.append(argv[-1])
        return R("", 1)

    def fresh(self, at, pinned=None):
        """A later probe of both Studios started at `at` (pinned: what alpha's status lists)."""
        for n in ("alpha", "beta"):
            m._XL["obs"][n]["at"] = at
        if pinned is not None:
            m._XL["obs"]["alpha"]["pinned"] = list(pinned)

    def tick(self, jobs, now=None):
        return m.mr_pin_tick({"jobs": jobs}, now or self.now, run=self.run_, threaded=False, path=self.path)

    def pend(self, mac="alpha"):
        m._MR["go"]["j1"] = mac
        return [{"id": "j1", "status": "pending", "model": self.MODEL}]

    def test_pin_after_the_model_is_resident(self):
        m._XL["obs"]["alpha"]["loaded"] = []                       # first job still loading it: no pin yet
        self.assertEqual(self.tick(self.pend()), [])
        m._XL["obs"]["alpha"]["loaded"] = [self.MODEL]
        self.assertEqual(self.tick(self.pend()), [("pin", "alpha", self.MODEL)])
        self.assertEqual(self.cmds, ["autopilot pin " + self.MODEL])
        self.assertIn(self.MODEL, json.loads(self.path.read_text())["alpha"])
        m._XL["obs"]["alpha"]["pinned"] = [self.MODEL]             # the next probe shows our pin
        self.assertEqual(self.tick(self.pend()), [])               # already ours: not pinned twice
        self.assertEqual(len(self.cmds), 1)

    def test_an_excluded_model_is_never_pinned_there(self):
        m._XL["obs"]["alpha"]["excluded"] = [self.MODEL.upper()]
        self.assertEqual(self.tick(self.pend()), [])
        self.assertEqual(self.cmds, [])
        m._XL["obs"]["alpha"]["excluded"] = []
        self.assertEqual(self.tick(self.pend()), [("pin", "alpha", self.MODEL)])

    def test_local_mac_is_never_pinned(self):
        m._XL["obs"]["local"] = {"at": self.now, "ok": True, "loaded": [self.MODEL], "status": {}, "pinned": []}
        self.assertEqual(self.tick(self.pend("local")), [])

    def test_unpin_after_ten_idle_minutes(self):
        self.tick(self.pend())
        self.assertEqual(self.tick([], self.now + 599), [])
        self.fresh(self.now + 590, pinned=[self.MODEL])     # a probe taken after the pin (not one from the future) shows it
        self.assertEqual(self.tick([], self.now + 601), [("unpin", "alpha", self.MODEL)])
        self.assertEqual(self.cmds[-1], "autopilot unpin " + self.MODEL)
        self.assertEqual(json.loads(self.path.read_text()), {"alpha": {}})

    def test_a_job_there_keeps_the_pin(self):
        self.tick(self.pend())
        self.tick(self.pend(), self.now + 500)
        self.assertEqual(self.tick([], self.now + 1000), [])        # idle only 500 s since the last job

    def test_never_unpins_a_foreign_pin(self):
        m._XL["obs"]["alpha"]["pinned"] = [self.MODEL]   # someone else pinned it (live or configured)
        self.assertEqual(self.tick(self.pend()), [])                  # not claimed
        self.assertEqual(self.tick([], self.now + 5000), [])          # and so never released
        self.assertEqual(self.cmds, [])
        # even a hand-made unpin action for a model that is not in our book is skipped
        m._MR_PINS["book"].clear()
        self.assertEqual([a for a in m._mr_mod().pin_step({}, {}, {}, {}, {}, 1e9)], [])

    def test_foreign_pin_later_removed_lets_the_queue_pin_it(self):
        m._XL["obs"]["alpha"]["pinned"] = [self.MODEL]
        self.assertEqual(self.tick(self.pend()), [])
        self.assertEqual(self.tick([], self.now + 5000), [])
        self.assertEqual(self.cmds, [])
        self.assertNotIn(self.MODEL, m._MR_PINS["book"].get("alpha", {}))
        m._XL["obs"]["alpha"]["pinned"] = []                          # the foreign pin is gone
        self.assertEqual(self.tick(self.pend()), [("pin", "alpha", self.MODEL)])
        self.assertEqual(self.cmds, ["autopilot pin " + self.MODEL])

    def test_unknown_pins_pin_nothing(self):
        m._XL["obs"]["alpha"]["pinned"] = None
        self.assertEqual(self.tick(self.pend()), [])

    # ---- round 5: leftover pins are released when the flag is off or a Mac leaves the lanes ---------------------------
    def book(self, d):
        m._MR_PINS["book"] = d
        self.path.write_text(json.dumps(d))

    def test_flag_off_releases_every_pin_in_the_book_and_only_those(self):
        os.environ["MAC_ROUTER"] = "0"
        self.book({"alpha": {self.MODEL: {"at": 1}}, "beta": {"m-pin-2": {"at": 1}}})
        m._XL["obs"]["alpha"]["pinned"] = [self.MODEL, "someone-elses"]      # a foreign pin sits beside ours
        got = self.tick([])
        self.assertEqual(sorted(got), [("unpin", "alpha", self.MODEL), ("unpin", "beta", "m-pin-2")])
        self.assertEqual(sorted(self.cmds), ["autopilot unpin " + self.MODEL, "autopilot unpin m-pin-2"])
        self.assertEqual(json.loads(self.path.read_text()), {"alpha": {}, "beta": {}})
        self.assertEqual(self.tick([], self.now + 1), [])
        self.assertEqual(len(self.cmds), 2)                                  # nothing left, nothing more sent

    def test_flag_off_with_an_empty_book_sends_nothing(self):
        os.environ["MAC_ROUTER"] = "0"
        self.assertEqual(self.tick(self.pend()), [])
        self.assertEqual(self.cmds, [])

    def test_a_failed_release_keeps_the_entry_backs_off_and_gives_up_in_the_end(self):
        os.environ["MAC_ROUTER"] = "0"
        self.book({"alpha": {self.MODEL: {"at": 1}}})
        run = lambda jobs, t: m.mr_pin_tick({"jobs": jobs}, t, run=self.run_fail, threaded=False, path=self.path)  # noqa: E731
        t = self.now
        self.assertEqual(run([], t), [("unpin", "alpha", self.MODEL)])
        self.assertIn(self.MODEL, m._MR_PINS["book"]["alpha"])               # not dropped: the unpin failed
        self.assertEqual(run([], t + 10), [])                                # backing off
        self.assertEqual(len(self.cmds), 1)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            for _ in range(mr.PIN_GIVE_UP_FAILS + 2):
                t += mr.PIN_FAIL_CAP_S + 1
                run([], t)
                if not m._MR_PINS["book"].get("alpha"):          # the very tick that gave up: its save is not a later one's
                    self.assertEqual(json.loads(self.path.read_text()).get("alpha", {}), {})
                    break
        self.assertEqual(len(self.cmds), mr.PIN_GIVE_UP_FAILS)               # gave up after that many failures
        self.assertEqual(m._MR_PINS["book"].get("alpha", {}), {})
        self.assertIn("gave up releasing", buf.getvalue())
        self.assertNotIn(("alpha", mr.model_key(self.MODEL), "unpin"), m._MR_PINS["fail"])      # its fail entry went too
        self.assertEqual(json.loads(self.path.read_text()).get("alpha", {}), {})                # and the book was saved

    def test_a_mac_that_left_the_lanes_gets_its_pins_released_not_forgotten(self):
        self.book({"alpha": {self.MODEL: {"at": 1}}, "beta": {"m-pin-2": {"at": 1}}})
        m._xl_enabled = lambda: ["alpha"]                                    # beta was taken out of the lanes
        m._XL["obs"]["alpha"]["pinned"] = [self.MODEL]
        got = self.tick([])
        self.assertEqual(got, [("unpin", "beta", "m-pin-2")])
        self.assertEqual(self.cmds, ["autopilot unpin m-pin-2"])
        self.assertEqual(m._MR_PINS["book"]["beta"], {})
        self.assertIn(self.MODEL, m._MR_PINS["book"]["alpha"])
        self.book({"beta": {"m-pin-3": {"at": 1}}})
        m.mr_pin_tick({"jobs": []}, self.now + 5000, run=self.run_fail, threaded=False, path=self.path)
        self.assertEqual(list(m._MR_PINS["book"]["beta"]), ["m-pin-3"])      # a failed release keeps the entry

    def test_reconcile_on_start_reads_the_state_file_and_drops_gone_pins(self):
        self.path.write_text(json.dumps({"alpha": {self.MODEL: {"at": 1}, "gone": {"at": 1}}, "zed": {"x": {"at": 1}}}))
        m._XL["obs"]["alpha"]["pinned"] = [self.MODEL]
        self.assertEqual(self.tick([]), [("unpin", "zed", "x")])      # fresh idle window after a restart; zed's pin is released (and fails: no such peer)
        b = m._MR_PINS["book"]
        self.assertEqual(sorted(b), ["alpha", "zed"])
        self.assertEqual(list(b["alpha"]), [self.MODEL])             # "gone" is no longer pinned
        self.assertEqual(list(b["zed"]), ["x"])                      # "zed" left the lanes: its pin stays until released
        self.assertEqual(self.tick([], self.now + 601), [("unpin", "alpha", self.MODEL), ("unpin", "zed", "x")])

    def test_429_is_a_five_minute_cooldown_and_the_other_studio_gets_the_job(self):
        saved = (m._darkbloom_url, m._darkbloom_record)
        m._darkbloom_url, m._darkbloom_record = (lambda: LOCAL_URL), (lambda: {"api_key": "lk"})
        m._XL["obs"]["local"] = {"at": self.now, "ok": True, "loaded": [], "status": {}}
        for n in ("alpha", "beta"):
            m._XL["obs"][n] = {"at": self.now, "ok": True, "loaded": [], "status": {"unfinished": 0, "daemon_running": True,
                                                                                   "warm": ["o"]}, "api_key": "k-" + n}
        seen = []

        def post(url, headers, body, timeout):
            seen.append(url)
            return (429, CAP) if "18100" in url else (200, "{}")
        job = {"id": "j7", "label": "x", "model": BIG, "host_pref": "studio-db"}
        try:
            step = lambda t: m._mac_router_step(job, {"jobs": []}, [LOCAL_URL], self.now + t, post, threaded=False)  # noqa: E731
            step(0)                                                   # tries alpha: 429
            ent = m._MR["refused"][("alpha", BIG)]
            self.assertAlmostEqual(ent["next_try_at"] - ent["at"], 300, delta=1)
            step(1)                                                   # next pass: beta (other Studio) is tried
            self.assertTrue(any("18101" in u for u in seen))
            self.assertNotEqual(job.get("status"), "failed")
            step(2)
            self.assertEqual(job["mac_router_last"]["mac"], "beta")
            self.assertNotEqual(job.get("status"), "failed")
        finally:
            m._darkbloom_url, m._darkbloom_record = saved

    # ---- review round 4: stale probes, backoff, lock ----------------------------------------------------------------
    def test_a_probe_from_before_the_pin_neither_forgets_it_nor_calls_it_foreign(self):
        """The leak: the pin is made while a short job runs and the job ends before the next probe."""
        self.fresh(self.now - 20)                                    # the last probe started before the pin
        run = [{"id": "j1", "status": "running", "model": self.MODEL, "lane": ql.lane_for_peer("alpha"),
                "mac_router_last": {"mac": "alpha"}}]
        self.assertEqual(self.tick(run), [("pin", "alpha", self.MODEL)])
        self.assertEqual(self.tick(self.pend(), self.now + 10), [])   # that probe cannot show it: no second pin over ssh
        self.assertEqual(self.tick([], self.now + 15), [])            # job done, same old probe: nothing forgotten
        self.assertIn(self.MODEL, m._MR_PINS["book"]["alpha"])
        self.assertEqual(self.cmds, ["autopilot pin " + self.MODEL])
        self.fresh(self.now + 30, pinned=[self.MODEL])                # the next probe shows the pin: ours, not foreign
        self.assertEqual(self.tick([], self.now + 31), [])
        self.assertIn(self.MODEL, m._MR_PINS["book"]["alpha"])
        self.fresh(self.now + 600, pinned=[self.MODEL])
        self.assertEqual(self.tick([], self.now + 611), [("unpin", "alpha", self.MODEL)])     # idle 10 min after the job
        self.assertEqual(self.cmds[-1], "autopilot unpin " + self.MODEL)

    def test_a_pin_missing_from_a_later_probe_is_forgotten_and_re_pinned_with_backoff(self):
        self.assertEqual(self.tick(self.pend()), [("pin", "alpha", self.MODEL)])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.fresh(self.now + 30)                                 # taken after the pin, and it does not list it
            self.assertEqual(self.tick(self.pend(), self.now + 31), [])
            self.assertNotIn(self.MODEL, m._MR_PINS["book"].get("alpha", {}))
            self.fresh(self.now + 300)
            self.assertEqual(self.tick(self.pend(), self.now + 330), [])                     # 5 min backoff
            self.assertEqual(self.tick(self.pend(), self.now + 332), [("pin", "alpha", self.MODEL)])
            self.fresh(self.now + 340)                                # it vanished again
            self.assertEqual(self.tick(self.pend(), self.now + 341), [])
            self.fresh(self.now + 900)
            self.assertEqual(self.tick(self.pend(), self.now + 940), [])                     # now 10 min
            self.assertEqual(self.tick(self.pend(), self.now + 942), [("pin", "alpha", self.MODEL)])
        out = buf.getvalue()
        self.assertEqual(out.count("is gone"), 1, out)               # logged once, not every probe
        self.assertEqual(out.count("next try in"), 1, out)
        self.assertEqual(self.cmds, ["autopilot pin " + self.MODEL] * 3)

    def test_a_failed_pin_backs_off_and_logs_once(self):
        self.run_ = self.run_fail
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(self.tick(self.pend()), [("pin", "alpha", self.MODEL)])
            for t in (15, 30, 299):                                   # not every 15 s tick
                self.assertEqual(self.tick(self.pend(), self.now + t), [], t)
            self.fresh(self.now + 290)
            self.assertEqual(self.tick(self.pend(), self.now + 301), [("pin", "alpha", self.MODEL)])
            self.fresh(self.now + 800)
            self.assertEqual(self.tick(self.pend(), self.now + 900), [])                     # 10 min after the 2nd
            self.fresh(self.now + 890)
            self.assertEqual(self.tick(self.pend(), self.now + 902), [("pin", "alpha", self.MODEL)])
        self.assertEqual(len(self.cmds), 3)
        lines = [x for x in buf.getvalue().splitlines() if "pin %s on alpha" % self.MODEL in x]
        self.assertEqual(len(lines), 1, buf.getvalue())
        self.assertNotIn(self.MODEL, m._MR_PINS["book"].get("alpha", {}))                  # a failed pin is not ours
        self.assertEqual(m._MR_PINS["fail"][("alpha", self.MODEL, "pin")]["n"], 3)
        self.assertEqual([mr.pin_fail_backoff(n) for n in (1, 2, 3, 4, 5, 6, 40)], [300, 600, 1200, 2400, 3600, 3600, 3600])

    def test_a_pin_that_works_after_failing_clears_its_backoff_once_a_probe_shows_it(self):
        self.run_ = self.run_fail
        self.tick(self.pend())
        self.run_ = Item6Pins.run_.__get__(self)
        self.fresh(self.now + 290)
        self.assertEqual(self.tick(self.pend(), self.now + 301), [("pin", "alpha", self.MODEL)])
        key = ("alpha", self.MODEL, "pin")
        self.assertIn(key, m._MR_PINS["fail"])                        # kept until a probe shows the pin stuck
        self.fresh(self.now + 330, pinned=[self.MODEL])
        self.assertEqual(self.tick(self.pend(), self.now + 331), [])
        self.assertNotIn(key, m._MR_PINS["fail"])

    def test_a_failed_unpin_backs_off_on_its_own_and_keeps_the_pin_ours(self):
        self.tick(self.pend())
        m._MR_PINS["fail"][("alpha", self.MODEL, "pin")] = {"n": 5, "until": self.now + 99999}
        self.run_ = self.run_fail
        self.fresh(self.now + 590, pinned=[self.MODEL])
        self.assertEqual(self.tick([], self.now + 601), [("unpin", "alpha", self.MODEL)])    # a pin backoff does not hold it
        self.fresh(self.now + 700, pinned=[self.MODEL])
        self.assertEqual(self.tick([], self.now + 701), [])                                 # the failed unpin waits 5 min
        self.fresh(self.now + 890, pinned=[self.MODEL])
        self.assertEqual(self.tick([], self.now + 902), [("unpin", "alpha", self.MODEL)])
        self.assertIn(self.MODEL, m._MR_PINS["book"]["alpha"])                             # still ours to release
        self.assertEqual(self.cmds, ["autopilot pin " + self.MODEL] + ["autopilot unpin " + self.MODEL] * 2)

    def test_pins_save_never_raises(self):
        blocker = Path(TMP) / ("blocker-%d" % time.monotonic_ns())
        blocker.write_text("a file where the state dir should be")
        m._MR_PINS["book"] = {"alpha": {self.MODEL: {"at": 1}}}
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            m._mr_pins_save(blocker / "pins.json")
            m._MR_PINS["book"] = {"alpha": {self.MODEL: {"at": object()}}}       # not JSON
            m._mr_pins_save(self.path)
        self.assertEqual(err.getvalue().count("not written"), 2)

    def test_the_pins_record_is_written_under_a_lock(self):
        import threading
        m._MR_PINS["book"] = {}
        held, release, done = threading.Event(), threading.Event(), threading.Event()

        def hold():
            with m._MR_PINS_LOCK:
                held.set()
                release.wait(5)
        t1 = threading.Thread(target=hold)
        t1.start()
        self.assertTrue(held.wait(5))
        t2 = threading.Thread(target=lambda: (m._mr_pins_save(self.path), done.set()))
        t2.start()
        try:
            self.assertFalse(done.wait(0.3))                          # the save waits for the lock
        finally:
            release.set()
            t1.join(5)
        self.assertTrue(done.wait(5))
        t2.join(5)


class Round4Pure(unittest.TestCase):
    """queue_mac_router rules added in review round 4: forced load, reservation, alert flag, pin backoff."""
    def test_force_due_at_ten_minutes_or_five_rows(self):
        self.assertIsNone(mr.force_due(1, 599, 0))
        self.assertIn("10 min", mr.force_due(1, 600, 0))
        self.assertIsNone(mr.force_due(4, 0, 0))
        self.assertIn("5 jobs", mr.force_due(5, 0, 0))
        self.assertIsNone(mr.force_due(0, 9999, 0))                  # no row waits
        self.assertIsNone(mr.force_due(5, None, 0))                  # an M job runs on a Mac / a load try is in flight
        self.assertIsNone(mr.force_due(5, 9999, 100, rest_until=101))   # resting after a capped reservation
        self.assertIsNotNone(mr.force_due(5, 9999, 101, rest_until=101))

    def test_reserve_pick_order(self):
        macs = MACS()
        self.assertEqual(mr.reserve_pick(BIG, macs, 0), "sorna")            # Ingen (28 GB budget) can never hold it
        self.assertEqual(mr.reserve_pick(SMALL, macs, 0), "local")          # Ingen first
        self.assertEqual(mr.reserve_pick(BIG, MACS(nublar=[BIG]), 0), "nublar")     # already loaded wins
        self.assertEqual(mr.reserve_pick(BIG, macs, 0, taken={"sorna"}), "nublar")  # one model per Mac
        self.assertEqual(mr.reserve_pick(BIG, macs, 0, forced_ref={("sorna", BIG): 10}), "nublar")
        self.assertEqual(mr.reserve_pick(BIG, macs, 10, forced_ref={("sorna", BIG): 10}), "sorna")
        self.assertEqual(mr.reserve_pick(BIG, macs, 0, refusals={("sorna", BIG): {"next_try_at": 50}}), "nublar")
        self.assertEqual(mr.reserve_pick(BIG, macs, 0, refusals={("sorna", BIG): {"next_try_at": 50},
                                                               ("nublar", BIG): {"next_try_at": 50}}), "sorna")
        self.assertIsNone(mr.reserve_pick(BIG, [mac("local"), mac("sorna", fresh=False)], 0))
        priv = [mac("local", [], budget=10), mac("sorna", private=False), mac("nublar", private=True)]
        self.assertEqual(mr.reserve_pick(BIG, priv, 0, private=True), "nublar")
        self.assertEqual(mr.reserve_pick(BIG, priv, 0, prefer_private=True), "nublar")
        self.assertEqual(mr.reserve_pick(BIG, priv, 0), "sorna")

    def test_reserve_end(self):
        r = {"at": 1000}
        self.assertEqual(mr.reserve_end(r, 1001, 1, False, False, False, False)[0], "stale")
        self.assertEqual(mr.reserve_end(r, 1001, 0, False, False, False, True)[0], "done")
        self.assertIsNone(mr.reserve_end(r, 1001, 0, True, False, True, True))         # its last job still runs there
        self.assertEqual(mr.reserve_end(r, 1000 + mr.RESERVE_CAP_S, 3, True, False, True, True)[0], "cap")
        self.assertIsNone(mr.reserve_end(r, 999 + mr.RESERVE_CAP_S, 3, True, False, True, True))
        self.assertEqual(mr.reserve_end(r, 1001, 3, False, True, False, True)[0], "elsewhere")
        self.assertIsNone(mr.reserve_end(r, 1001, 3, False, True, True, True))         # loaded here as well: kept
        self.assertIsNone(mr.reserve_end(r, 1001, 3, False, False, False, True))       # still draining / loading

    def test_forced_try_due(self):
        self.assertTrue(mr.forced_try_due({}, 0, True, False, False))
        self.assertFalse(mr.forced_try_due({}, 0, False, False, False))     # not drained
        self.assertFalse(mr.forced_try_due({}, 0, True, True, False))       # M is there already
        self.assertFalse(mr.forced_try_due({}, 0, True, False, True))       # a try is in flight
        self.assertFalse(mr.forced_try_due({"fired_at": 100}, 399, True, False, False))
        self.assertTrue(mr.forced_try_due({"fired_at": 100}, 400, True, False, False))

    def test_pin_fail_backoff(self):
        self.assertEqual([mr.pin_fail_backoff(n) for n in (1, 2, 3, 4, 5, 99)], [300, 600, 1200, 2400, 3600, 3600])
        self.assertEqual(mr.pin_fail_backoff("x"), 300)

    def test_plan_keeps_other_models_off_a_reserved_mac(self):
        d = mr.plan(SMALL, MACS(), 0, reserved={"local": BIG})
        self.assertEqual((d["action"], d["mac"]), ("try", "sorna"))
        self.assertIn("reserved for the %s batch" % BIG, d["skipped"]["local"])
        d = mr.plan(SMALL, MACS(sorna=[SMALL]), 0, pin="sorna", reserved={"sorna": BIG})
        self.assertNotEqual(d["mac"], "sorna")                       # even pinned there, even with it loaded there
        self.assertIn("reserved", d["pin_overridden"])

    def test_plan_sends_the_batch_to_its_reserved_mac(self):
        d = mr.plan(BIG, MACS(sorna=[BIG], nublar=[BIG]), 0, reserved={"nublar": BIG})
        self.assertEqual((d["action"], d["mac"], d["tier"]), ("go", "nublar", "reserved"))
        d = mr.plan(BIG, MACS(), 5, tries={("nublar", BIG): {"state": "ok", "at": 0}}, reserved={"nublar": BIG})
        self.assertEqual((d["action"], d["mac"], d["tier"]), ("go", "nublar", "reserved"))     # the forced load worked

    def test_a_row_whose_only_able_mac_is_reserved_waits_not_fails(self):
        d = mr.plan(BIG, [mac("local"), mac("sorna")], 0, reserved={"sorna": "other"})
        self.assertEqual(d["action"], "wait")
        self.assertEqual(mr.plan(BIG, [mac("local")], 0)["action"], "fail")

    def test_pin_step_on_a_reserved_mac(self):
        pins = {"sorna": {"other": {"at": 0}}}
        self.assertEqual(mr.pin_step(pins, {}, {"sorna": {"other"}}, {"sorna": set()}, {}, 10, reserved={"sorna": BIG}),
                         [("unpin", "sorna", "other")])                 # released at once, not after 10 idle min
        self.assertEqual(mr.pin_step(pins, {}, {"sorna": {"other"}}, {"sorna": set()}, {}, 10), [])
        self.assertEqual(mr.pin_step(pins, {("sorna", "other"): "other"}, {"sorna": {"other"}}, {}, {}, 10,
                                     reserved={"sorna": BIG}), [])     # a job of it still there: kept, never re-pinned
        self.assertEqual(mr.pin_step({}, {("sorna", BIG): BIG}, {"sorna": {BIG}}, {"sorna": set()}, {}, 10,
                                     reserved={"sorna": BIG}), [("pin", "sorna", BIG)])

    def test_wait_record_keeps_the_alerted_flag(self):
        d = {"action": "wait", "reason": "r", "next_try_at": 5, "skipped": {}}
        rec, _ = mr.wait_record({"since": 5, "alerted": True, "reason": "r"}, d, 10)
        self.assertTrue(rec["alerted"])
        self.assertNotIn("alerted", mr.wait_record({"since": 5}, d, 10)[0])
        self.assertEqual(mr.wait_record(rec, {"action": "go"}, 11), (None, True))


class Item1Reserve(WiringBase):
    """Jobs never sit for days: the forced load (10 min / 5 rows), the reservation and its end, the 1 h alert."""
    def setUp(self):
        super().setUp()
        self.alerts, self.calls = [], []
        self.pins_path = Path(TMP) / ("resv-pins-%d.json" % time.monotonic_ns())
        m._MR_PINS.update(book={}, last_busy={}, inflight=set(), fail={})
        for n in ("alpha", "beta"):          # both Studios answer 429 for BIG (their loaded models are busy)
            m._MR["refused"][(n, BIG)] = {"at": self.now, "next_try_at": self.now + 86400, "fails": 1,
                                         "why": "Provider capacity is temporarily unavailable"}

    def tearDown(self):
        m._MR_PINS.update(book=None, last_busy={}, inflight=set(), fail={})
        super().tearDown()

    def post(self, url, headers, body, timeout):
        self.calls.append(url)
        return 200, "{}"

    def row(self, jid, waited, model=BIG):
        return {"id": jid, "label": jid, "model": model, "host_pref": "studio-db", "status": "pending",
                "mac_router": {"since": self.now - waited, "reason": "earlier"}}

    def busy_on(self, peer, model=SMALL, jid="x1"):
        return {"id": jid, "status": "running", "model": model, "lane": ql.lane_for_peer(peer)}

    def look(self, jobs, now=None):
        """The launch loop's pass over the pending rows (Unraid's ollama lane among their lanes)."""
        st = {"jobs": jobs}
        return [m._mac_router_step(j, st, [LOCAL_URL, "http://unraid:11434"], now or self.now, self.post, threaded=False)
                for j in jobs if j.get("status") == "pending"]

    def rtick(self, jobs, now=None, post=None):
        return m.mr_reserve_tick({"jobs": jobs}, now or self.now, post or self.post, threaded=False,
                                 alert=lambda *a, **k: self.alerts.append((a, k)), path=self.pins_path)

    def refresh(self, at):
        for n in ("local", "alpha", "beta"):
            m._XL["obs"][n]["at"] = at

    def test_rows_wait_with_no_lane_while_every_mac_refuses(self):
        jobs = [self.row("r1", 60)]
        (lanes, note, _), = self.look(jobs)
        self.assertEqual(lanes, [])
        self.assertIn("refused", jobs[0]["mac_router"]["reason"])
        self.rtick(jobs)
        self.assertEqual((m._MR["resv"], self.calls), ({}, []))      # 1 min: nothing forced yet

    def test_a_ten_minute_wait_reserves_one_mac_and_loads_the_model_there(self):
        jobs = [self.row("r1", 600)]
        self.look(jobs)
        self.rtick(jobs)
        self.assertEqual(m._MR["resv"]["alpha"]["mk"], BIG)          # Ingen cannot hold it; alpha is the first Studio
        self.assertEqual(self.calls, ["http://127.0.0.1:18100/v1/chat/completions"])     # drained: the load is asked at once
        m._MR["tries"][("alpha", BIG)]["at"] = self.now
        (lanes, note, _), = self.look(jobs, self.now + 1)
        self.assertEqual((lanes, note), (["http://127.0.0.1:18100"], None))
        self.assertEqual(jobs[0]["mac_router_last"]["tier"], "reserved")
        self.rtick(jobs, self.now + 2)
        self.assertEqual(len(self.calls), 1)                         # loaded: not asked again

    def test_599_seconds_and_four_rows_force_nothing_five_rows_do(self):
        jobs = [self.row("r%d" % i, 599) for i in range(4)]
        self.look(jobs)
        self.rtick(jobs)
        self.assertEqual((m._MR["resv"], self.calls), ({}, []))
        jobs.append(self.row("r4", 0))
        self.look(jobs)
        self.rtick(jobs)
        self.assertEqual(m._MR["resv"]["alpha"]["mk"], BIG)
        self.assertIn("5 jobs", m._MR["resv"]["alpha"]["why"])
        self.assertEqual(len(self.calls), 1)

    def test_the_load_waits_for_the_reserved_mac_to_drain(self):
        jobs = [self.row("r1", 600), self.busy_on("alpha")]
        m._MR_PINS["book"] = {"alpha": {"pinned-other": {"at": 1}}}
        self.look(jobs)
        self.rtick(jobs)
        self.assertIn("alpha", m._MR["resv"])
        self.assertEqual(self.calls, [])                             # our job still runs there
        jobs[1]["status"] = "done"
        self.rtick(jobs, self.now + 1)
        self.assertEqual(self.calls, [])                             # and our pin of another model is still there
        acts = m.mr_pin_tick({"jobs": jobs}, self.now + 1, run=lambda a: R("", 0), threaded=False, path=self.pins_path)
        self.assertEqual(acts, [("unpin", "alpha", "pinned-other")])  # released at once on a reserved Mac
        self.rtick(jobs, self.now + 2)
        self.assertEqual(self.calls, ["http://127.0.0.1:18100/v1/chat/completions"])

    def test_a_reserved_mac_gets_no_other_models_job(self):
        jobs = [self.row("r1", 600), self.busy_on("alpha")]
        self.look(jobs)
        self.rtick(jobs)
        self.assertIn("alpha", m._MR["resv"])
        other = {"id": "o1", "label": "o1", "model": "other-model", "host_pref": ql.lane_for_peer("alpha"),
                 "status": "pending"}
        jobs[1]["status"] = "done"
        m._XL["obs"]["local"]["at"] = 0                              # Ingen has no fresh probe: only the Studios
        (lanes, note, _), = self.look(jobs[:1] + [other], self.now + 1)[1:]
        self.assertNotIn("http://127.0.0.1:18100", lanes)
        self.assertNotIn("18100", " ".join(self.calls))
        self.assertIn("http://127.0.0.1:18101/v1/chat/completions", self.calls)     # beta took the other model's load
        self.assertIn("reserved for the %s batch" % BIG, other["mac_router"]["skipped"]["alpha"])
        self.assertTrue(other["mac_router_pin_logged"])

    def test_the_reservation_ends_when_the_batch_drains(self):
        jobs = [self.row("r1", 600)]
        self.look(jobs)
        self.rtick(jobs)
        self.assertIn("alpha", m._MR["resv"])
        jobs[0]["status"] = "done"
        self.rtick(jobs, self.now + 5)
        self.assertEqual(m._MR["resv"], {})

    def test_the_reservation_is_capped_and_the_model_then_rests(self):
        jobs = [self.row("r1", 600), self.busy_on("alpha")]
        self.look(jobs)
        self.rtick(jobs)
        self.assertIn("alpha", m._MR["resv"])
        m._MR["resv"]["alpha"]["at"] = self.now - mr.RESERVE_CAP_S
        self.rtick(jobs)
        self.assertEqual(m._MR["resv"], {})                          # no other Mac either: BIG rests
        self.assertEqual(m._MR["rest"][BIG], self.now + mr.RESERVE_REST_S)
        later = self.now + mr.RESERVE_REST_S + 1
        self.refresh(later)
        self.look(jobs, later)
        self.rtick(jobs, later)
        self.assertEqual(m._MR["resv"]["alpha"]["mk"], BIG)          # rested: reserved again

    def test_a_refused_forced_load_moves_the_reservation_to_the_other_mac(self):
        def post(url, h, body, t):
            self.calls.append(url)
            return (429, CAP) if "18100" in url else (200, "{}")
        jobs = [self.row("r1", 600)]
        self.look(jobs)
        self.rtick(jobs, post=post)
        self.assertNotIn("alpha", m._MR["resv"])
        self.assertIn(("alpha", BIG), m._MR["forced_ref"])
        ent = m._MR["refused"][("alpha", BIG)]
        self.assertEqual(ent["next_try_at"] - ent["at"], mr.COOLDOWN_S)
        self.rtick(jobs, post=post)
        self.assertEqual(m._MR["resv"]["beta"]["mk"], BIG)
        self.assertEqual(self.calls, ["http://127.0.0.1:18100/v1/chat/completions",
                                      "http://127.0.0.1:18101/v1/chat/completions"])
        self.assertEqual(jobs[0]["status"], "pending")               # never failed for it

    def test_the_one_hour_alert_fires_once_with_the_reason(self):
        jobs = [self.row("r1", 3600), self.busy_on("alpha")]
        self.look(jobs)
        self.assertTrue(self.rtick(jobs))
        self.assertEqual(len(self.alerts), 1)
        (key, msg), kw = self.alerts[0]
        self.assertEqual(key, "mac-router-wait-" + BIG)
        self.assertIn("waited over 1 h", msg)
        self.assertIn("Provider capacity is temporarily unavailable", msg)       # the wait reason
        self.assertIn("alpha is reserved for the batch but has not loaded it", msg)
        self.assertEqual(kw["tag"], m.INFRA_ALERT_TAG)
        self.assertTrue(jobs[0]["mac_router"]["alerted"])
        self.rtick(jobs, self.now + 15)
        m._MR["alerted"].clear()                                     # a restart: the row flag holds it
        self.look(jobs, self.now + 20)
        self.assertTrue(jobs[0]["mac_router"]["alerted"])
        self.rtick(jobs, self.now + 20)
        self.assertEqual(len(self.alerts), 1)
        # an M job runs on a Mac: re-armed, and a new hour-long wait alerts again
        self.rtick(jobs + [self.busy_on("beta", BIG, "r9")], self.now + 30)
        self.assertNotIn(BIG, m._MR["alerted"])
        self.assertNotIn("alerted", jobs[0]["mac_router"])
        self.assertEqual(len(self.alerts), 1)
        later = self.now + 30 + mr.ALERT_WAIT_S
        self.refresh(later)
        self.look(jobs, later)
        self.rtick(jobs, later)
        self.assertEqual(len(self.alerts), 2)

    # ---- round 5: state kept across a restart, alert key for the janitor, rest doubling -------------------------------
    def restart(self):
        """What a process restart loses: everything in memory (the rows and the probes stay)."""
        for k in ("progress", "resv", "rest", "rest_n", "alerted", "seen", "go"):
            m._MR[k].clear()
        m._MR["restored"] = False

    def rt(self, state, now, alerts=None):
        return m.mr_reserve_tick(state, now, self.post, threaded=False,
                                 alert=lambda *a, **k: (alerts if alerts is not None else self.alerts).append((a, k)),
                                 path=self.pins_path)

    def test_progress_survives_a_restart_so_no_false_reservation_or_alert(self):
        jobs = [self.row("r1", 4000), self.busy_on("alpha", model=BIG, jid="x2")]
        state = {"jobs": jobs}
        self.look(jobs)
        self.rt(state, self.now)
        self.assertEqual(self.alerts, [])                                    # a BIG job runs: no alert, progress noted
        state = json.loads(json.dumps(state))
        jobs = state["jobs"]
        jobs[1]["status"] = "done"
        self.restart()
        self.look(jobs, self.now + 30)
        self.rt(state, self.now + 30)
        self.assertEqual((m._MR["resv"], self.alerts, self.calls), ({}, [], []))     # 30 s since progress, not 4000 s

    def test_without_the_saved_progress_the_old_since_would_force_it(self):
        jobs = [self.row("r1", 4000)]
        state = {"jobs": jobs}
        self.look(jobs)
        self.rt(state, self.now)
        self.assertEqual(len(self.alerts), 1)                                # a real 4000 s wait does alert

    def test_a_reservation_and_a_capped_rest_survive_a_restart(self):
        jobs = [self.row("r1", 600), self.busy_on("alpha")]
        state = {"jobs": jobs}
        self.look(jobs)
        self.rt(state, self.now)
        self.assertEqual(m._MR["resv"]["alpha"]["mk"], BIG)
        state = json.loads(json.dumps(state))
        self.restart()
        m._XL["obs"].clear()                         # a real restart: no probe yet and no row looked at before the first tick
        self.rt(state, self.now + 1)
        self.assertEqual(m._MR["resv"]["alpha"]["mk"], BIG)                  # the same reservation, not a new one
        self.assertEqual(m._MR["resv"]["alpha"]["at"], self.now)
        m._MR["resv"]["alpha"]["at"] = self.now - mr.RESERVE_CAP_S
        self.rt(state, self.now + 2)
        self.assertEqual(m._MR["resv"], {})                                  # the cap still applies during the grace
        rest = m._MR["rest"][BIG]
        state = json.loads(json.dumps(state))
        self.restart()
        self.assertEqual(m._MR["rest"], {})
        self.look(state["jobs"], self.now + 100)
        self.rt(state, self.now + 100)
        self.assertEqual(m._MR["rest"][BIG], rest)                           # the rest came back
        self.assertEqual(m._MR["resv"], {})                                  # and holds: no reservation while it rests

    def test_a_restored_reservation_ends_as_stale_or_done_once_the_grace_has_passed(self):
        jobs = [self.row("r1", 600), self.busy_on("alpha")]
        state = {"jobs": jobs}
        self.look(jobs)
        self.rt(state, self.now)
        state = json.loads(json.dumps(state))
        self.restart()
        m._XL["obs"].clear()
        self.rt(state, self.now + 1)
        self.assertIn("alpha", m._MR["resv"])
        self.assertNotIn("grace_until", state["_mr_state"]["resv"]["alpha"])     # the grace is never saved
        self.rt(state, self.now + 1 + m.MR_SEEN_FRESH_S + 1)
        self.assertEqual(m._MR["resv"], {})

    def test_the_alerted_flag_is_rebuilt_from_the_rows_after_a_restart_or_a_gap(self):
        row = self.row("r1", 4000)
        row["mac_router"]["alerted"] = True
        jobs = [row]
        state = {"jobs": jobs}
        self.restart()                                                       # nothing looked at yet: no demand
        self.rt(state, self.now)
        self.assertIn(BIG, m._MR["alerted"])
        self.assertEqual(state["_mr_alerted"], [m._mr_alert_key(BIG)])       # so the janitor keeps the row open
        self.assertEqual(self.alerts, [])                                    # and the held row does not alert again
        self.look(jobs, self.now + 1)
        m._MR["alerted"].clear()
        self.rt(state, self.now + 400)                                       # a gap of 2+ min: the row was not looked at
        self.assertEqual(state["_mr_alerted"], [m._mr_alert_key(BIG)])
        self.assertEqual(self.alerts, [])

    def test_a_corrupt_saved_progress_is_skipped_per_entry_and_logged_once(self):
        m._MR.pop("corrupt_logged", None)
        m._MR["progress"].update({BIG: self.now - 5, "other-model": self.now - 9})
        state = {"jobs": [], "_mr_state": {"progress": {BIG: "garbage", "other-model": self.now - 500}}}
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertTrue(m._mr_persist(state, self.now))
            state["_mr_state"]["progress"][BIG] = "garbage"
            m._mr_persist(state, self.now + 1)
        self.assertEqual(state["_mr_state"]["progress"][BIG], self.now - 5)
        self.assertEqual(state["_mr_state"]["progress"]["other-model"], self.now - 9)
        self.assertEqual(err.getvalue().count("corrupt progress"), 1)
        self.assertNotIn("ValueError", err.getvalue())
        # a corrupt value in the saved state does not stop the rest of the restore either
        self.restart()
        state = {"jobs": [], "_mr_state": {"progress": {BIG: "garbage", "o2": self.now - 7}, "rest_n": {"x": "bad", "y": 2}}}
        self.rt(state, self.now)
        self.assertEqual((m._MR["progress"].get("o2"), m._MR["rest_n"].get("y")), (self.now - 7, 2))

    def test_a_restored_rest_is_capped(self):
        self.restart()
        state = {"jobs": [], "_mr_state": {"rest": {BIG: self.now + 10 * 86400, "short": self.now + 60}}}
        self.rt(state, self.now)
        self.assertEqual(m._MR["rest"][BIG], self.now + mr.RESERVE_REST_CAP_S)
        self.assertEqual(m._MR["rest"]["short"], self.now + 60)

    def test_the_alert_key_is_kept_in_the_state_for_the_janitor_and_dropped_when_cleared(self):
        jobs = [self.row("r1", 4000)]
        state = {"jobs": jobs}
        self.look(jobs)
        self.rt(state, self.now)
        key = m._mr_alert_key(BIG)
        self.assertEqual(state["_mr_alerted"], [key])
        jobs.append(self.busy_on("alpha", model=BIG, jid="x2"))              # a BIG job ran: re-armed
        self.look(jobs[:1], self.now + 1)
        self.rt(state, self.now + 1)
        self.assertNotIn("_mr_alerted", state)

    def test_the_janitor_closes_the_wait_row_and_the_same_alert_can_be_raised_again(self):
        import escalation_index_janitor as J
        idx = Path(TMP) / ("esc-%d.md" % time.monotonic_ns())
        qs = Path(TMP) / ("qs-%d.json" % time.monotonic_ns())
        key = m._mr_alert_key(BIG)
        msg = "Mac router: 1 job(s) for %s have waited over 1 h" % BIG
        self.assertTrue(m._control_alert(key, msg, now=self.now, idx=idx, tag=m.INFRA_ALERT_TAG))
        self.assertFalse(m._control_alert(key, msg, now=self.now + 5, idx=idx, tag=m.INFRA_ALERT_TAG))   # open: suppressed
        facts = lambda: J.Facts(runs_dir=TMP, plans_dir=TMP, queue_state=qs)  # noqa: E731
        qs.write_text(json.dumps({"jobs": [], "_mr_alerted": [key]}))
        J.run([idx], facts=facts(), apply=True, log_path=Path(TMP) / "jl.jsonl", out=lambda *_: None)
        self.assertTrue(idx.read_text().startswith("- [ ]"))                 # still waiting: stays open
        qs.write_text(json.dumps({"jobs": []}))
        J.run([idx], facts=facts(), apply=True, log_path=Path(TMP) / "jl.jsonl", out=lambda *_: None)
        self.assertTrue(idx.read_text().startswith("- [x]"))
        self.assertTrue(m._control_alert(key, msg, now=self.now + 9, idx=idx, tag=m.INFRA_ALERT_TAG))    # alerts again
        self.assertEqual(idx.read_text().count("- [ ]"), 1)

    def cap_once(self, jobs, t, run_big=False):
        """Reserve BIG at t (the Studios are fresh), optionally let a BIG job run, then let the cap pass; -> the rest it got."""
        state = self.__dict__.setdefault("cst", {})
        state["jobs"] = jobs
        self.refresh(t)
        self.look(jobs, t)
        self.rt(state, t)
        self.assertEqual(m._MR["resv"]["alpha"]["mk"], BIG)
        if run_big:
            jobs.append(self.busy_on("alpha", model=BIG, jid="x9"))
            self.rt(state, t + 1)
            jobs.pop()
        tc = t + mr.RESERVE_CAP_S + 2
        self.refresh(tc)
        self.look(jobs, tc)
        self.rt(state, tc)
        self.assertEqual(m._MR["resv"], {})
        return m._MR["rest"][BIG] - tc

    def test_a_reservation_with_no_progress_doubles_the_rest_until_a_job_runs(self):
        jobs = [self.row("r1", 600), self.busy_on("alpha")]
        t, rests = self.now, []
        for i in range(7):
            rests.append(self.cap_once(jobs, t))
            t += mr.RESERVE_CAP_S + 2 + rests[-1] + 5
            if i == 2:                                  # a restart: rest_n is saved and restored, the doubling goes on
                self.cst = json.loads(json.dumps(self.cst))
                self.restart()
        self.assertEqual(rests, [600, 1200, 2400, 4800, 7200, 7200, 7200])
        self.assertEqual(self.cap_once(jobs, t, run_big=True), 600)            # a BIG job ran: back to the base rest
        self.assertEqual(m._MR["rest_n"], {})
        t += mr.RESERVE_CAP_S + 2 + 600 + 5
        self.assertEqual(self.cap_once(jobs, t), 600)                          # no progress again: 10, then 20
        t += mr.RESERVE_CAP_S + 2 + 600 + 5
        self.assertEqual(self.cap_once(jobs, t), 1200)

    def test_the_alert_goes_through_the_queues_escalation_path(self):
        import inspect
        self.assertIsNone(inspect.signature(m.mr_reserve_tick).parameters["alert"].default)
        src = Path(HERE, "ollama-queue.py").read_text()
        body = src[src.index("def mr_reserve_tick("):src.index("def _mr_prune_go(")]
        self.assertIn("alert = alert or _control_alert", body)
        tick = src[src.index("if mr_reserve_tick(state):"):]
        self.assertLess(0, tick.index("mr_pin_tick(state)"))         # reservations first, then the pins

    def test_flag_off_reserves_nothing_and_drops_reservations(self):
        m._MR["resv"]["alpha"] = {"model": BIG, "mk": BIG, "at": self.now, "fired_at": None}
        os.environ["MAC_ROUTER"] = "0"
        self.assertFalse(self.rtick([self.row("r1", 7200)]))
        self.assertEqual((m._MR["resv"], self.alerts, self.calls), ({}, [], []))


class Item1IngenCooldown(WiringBase):
    def test_an_ingen_refusal_is_a_fixed_five_minutes(self):
        post = lambda url, h, b, t: (429, CAP)       # noqa: E731
        for _ in range(3):
            m._mr_start_try("local", SMALL, self.now, post, threaded=False)
        e = m._MR["refused"][("local", SMALL)]
        self.assertEqual(e["fails"], 3)
        self.assertEqual(e["next_try_at"] - e["at"], mr.COOLDOWN_S)

    def test_the_router_tries_ingen_first_and_a_429_there_moves_on(self):
        job = dict(self.job, model=SMALL)
        calls = []

        def post(url, h, b, t):
            calls.append(url)
            return (429, CAP) if url.startswith(LOCAL_URL) else (200, "{}")
        self.step(job=job, post=post)
        self.step(job=job, post=post, now=self.now + 1)
        self.assertEqual(calls, [LOCAL_URL + "/v1/chat/completions", "http://127.0.0.1:18100/v1/chat/completions"])
        e = m._MR["refused"][("local", SMALL)]
        self.assertEqual(e["next_try_at"] - e["at"], mr.COOLDOWN_S)


class Item4IngenRam(WiringBase):
    """In the Unraid container (QUEUE_AGENT_URL set) Ingen's RAM comes from the Mac status agent, never the host's."""
    def setUp(self):
        super().setUp()
        self.saved_ram = dict(m._LOCAL_RAM)
        m._LOCAL_RAM.update(gb=None, tried=None)
        self.asked = []
        self.doc = {"memory": {"total_gb": 38.65, "used_gb": 20.1}}     # a 36 GiB Mac
        self.patches = [mock.patch.object(m.queue_config, "agent_url", lambda: "http://agent.invalid:9"),
                        mock.patch.object(m.queue_config, "agent_get", self.fake_get),
                        mock.patch.object(m.os, "sysconf", lambda k: 1 << 40)]   # the container host: huge, never used
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        m._LOCAL_RAM.clear()
        m._LOCAL_RAM.update(self.saved_ram)
        super().tearDown()

    def fake_get(self, path, timeout=3.0, text=False):
        self.asked.append(path)
        return self.doc

    def local_tick(self):
        with mock.patch.object(m, "darkbloom_status", lambda *a, **k: {}), \
                mock.patch.object(m, "_darkbloom_loaded_ids", lambda *a, **k: []), \
                mock.patch.object(m, "_local_reach_tick", lambda *a, **k: None):
            m.local_lane_tick(self.now)

    def test_ingen_budget_comes_from_the_agent(self):
        self.local_tick()
        self.assertEqual(m._XL["obs"]["local"]["ram_gb"], 36.0)
        self.assertEqual(self.asked, ["/v1/mac"])
        self.assertEqual(m._mr_macs(None, self.now)[0]["budget_gb"], 28.0)
        self.step()                                                  # BIG (29.8 GB): never tried on Ingen
        self.assertEqual([u for u, _k in self.posts], ["http://127.0.0.1:18100/v1/chat/completions"])
        self.posts.clear()
        self.step(job=dict(self.job, id="j-small", model=SMALL), now=self.now + 1)
        self.assertEqual([u for u, _k in self.posts], [LOCAL_URL + "/v1/chat/completions"])     # SMALL: Ingen first

    def test_loaded_export_publishes_the_per_mac_view(self):
        import json, tempfile, pathlib
        p = pathlib.Path(tempfile.mkdtemp()) / "mr.json"
        macs = [{"name": "local", "fresh": True, "loaded": {"b", "a"}, "budget_gb": 28.0},
                {"name": "sorna", "fresh": False, "loaded": None, "budget_gb": None}]
        self.assertTrue(m.mr_loaded_export(self.now, path=p, macs=macs))
        d = json.loads(p.read_text())
        self.assertEqual(d["macs"], {"local": {"fresh": True, "loaded": ["a", "b"], "budget_gb": 28.0},
                                     "sorna": {"fresh": False, "loaded": [], "budget_gb": None}})
        self.assertEqual(m.load_wait_state(p)["written_at"], self.now)

    def test_export_adds_the_allowed_list_only_when_bloomgauge_gave_one(self):
        import json, tempfile, pathlib
        p = pathlib.Path(tempfile.mkdtemp()) / "mr.json"
        macs = [{"name": "local", "fresh": True, "loaded": {"a"}, "budget_gb": 28.0, "allowed": {"a", "b"}, "lane": "local",
                 "switch": "on", "list_seen": True},
                {"name": "sorna", "fresh": True, "loaded": {"a"}, "budget_gb": 70.0}]
        self.assertTrue(m.mr_loaded_export(self.now, path=p, macs=macs))
        d = json.loads(p.read_text())["macs"]
        self.assertEqual((d["local"]["allowed"], d["local"]["switch"]), (["a", "b"], "on"))
        self.assertNotIn("allowed", d["sorna"])
        macs[0].update(allowed=None, switch=None)                    # the list went stale: unknown, not "nothing allowed"
        self.assertTrue(m.mr_loaded_export(self.now, path=p, macs=macs))
        d = json.loads(p.read_text())["macs"]
        self.assertEqual((d["local"]["allowed"], d["local"]["switch"]), (None, "unknown"))

    def test_export_names_why_a_lane_is_down(self):
        import json, tempfile, pathlib
        p = pathlib.Path(tempfile.mkdtemp()) / "mr.json"
        saved = m._XL["health"]
        m._XL["health"] = {"studio-db-sorna": {"down": True, "kind": "stalled", "reason": "job j1 has made no progress"}}
        try:
            m.mr_loaded_export(self.now, path=p, macs=[
                {"name": "local", "lane": "studio-db", "fresh": True, "loaded": set(), "budget_gb": 28.0},
                {"name": "sorna", "lane": "studio-db-sorna", "fresh": False, "loaded": None, "budget_gb": None}])
        finally:
            m._XL["health"] = saved
        d = json.loads(p.read_text())["macs"]
        self.assertEqual(d["sorna"]["down"], "job j1 has made no progress")
        self.assertNotIn("down", d["local"])

    def test_a_big_ingen_is_not_skipped_for_the_big_model(self):
        self.doc = {"memory": {"total_gb": 137.44}}                  # 128 GiB
        self.local_tick()
        self.assertEqual(m._XL["obs"]["local"]["ram_gb"], 128.0)
        self.step()
        self.assertEqual([u for u, _k in self.posts], [LOCAL_URL + "/v1/chat/completions"])

    def test_no_agent_answer_means_the_default_budget_never_the_host_ram(self):
        self.doc = None
        self.local_tick()
        self.assertIsNone(m._XL["obs"]["local"]["ram_gb"])
        self.assertEqual(m._mr_macs(None, self.now)[0]["budget_gb"], mr.BUDGET_LOCAL_GB)
        for bad in ({}, {"memory": None}, {"memory": {"total_gb": None}}, {"memory": {"total_gb": "36"}},
                    {"memory": {"total_gb": True}}, {"memory": {"total_gb": -1}}):
            m._LOCAL_RAM.update(gb=None, tried=None)
            self.doc = bad
            self.assertIsNone(m._local_ram_gb(1000.0), bad)

    def test_asked_outside_the_state_lock_and_not_every_tick(self):
        saved = m._STATE_LOCK_DEPTH
        m._STATE_LOCK_DEPTH = 1
        try:
            self.assertIsNone(m._local_ram_gb(1000.0))
            self.assertEqual(self.asked, [])                         # never a network call under the state lock
        finally:
            m._STATE_LOCK_DEPTH = saved
        self.doc = None
        self.assertIsNone(m._local_ram_gb(1000.0))
        self.doc = {"memory": {"total_gb": 38.65}}
        self.assertIsNone(m._local_ram_gb(1299.0))                   # a failed ask is repeated after 5 min
        self.assertEqual(len(self.asked), 1)
        self.assertEqual(m._local_ram_gb(1300.0), 36.0)
        self.assertEqual(m._local_ram_gb(1300.0 + 3599), 36.0)       # a good answer is kept an hour
        self.assertEqual(len(self.asked), 2)

    def test_on_ingen_itself_this_machines_ram(self):
        with mock.patch.object(m.queue_config, "agent_url", lambda: None):
            self.assertEqual(m._local_ram_gb(), round((1 << 80) / float(1 << 30), 1))
        self.assertEqual(self.asked, [])


class Item6FlagOff(DirectLanBase):
    """MAC_ROUTER=0: nothing the router added is in effect (direct LAN mode, Ingen's RAM, reservations, pins, lanes)."""
    def setUp(self):
        super().setUp()
        os.environ["MAC_ROUTER"] = "0"

    def test_a_lan_base_url_keeps_the_ssh_forward(self):
        cfg = ql.load_peers()["alpha"]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            for u in ("http://192.0.2.10:8001/v1", "http://evil.example:8001/v1"):
                m._xl_probe("alpha", 0, cfg, time.time(), run=lambda argv, script, u=u: R(probe_out(u)))
        self.assertEqual(len(self.fwd), 2)
        self.assertEqual(m._XL["direct"], {})
        self.assertEqual(m._xl_base("alpha", 0), "http://127.0.0.1:18100")
        self.assertIsNone(m._extra_lane_route("http://192.0.2.10:8001"))
        self.assertNotIn("direct", buf.getvalue())

    def test_a_direct_base_left_from_a_router_run_is_ignored(self):
        m._XL["direct"]["alpha"] = "http://192.0.2.10:8001"
        self.assertEqual(m._xl_base("alpha", 0), "http://127.0.0.1:18100")
        with mock.patch.object(m.subprocess, "Popen") as popen:
            self._f("alpha", 0, ql.load_peers()["alpha"], "192.0.2.10", 8001)       # the real _xl_forward
            self.assertEqual(popen.call_count, 1)
        m._XL["procs"].pop("alpha", None)

    def test_ingen_observation_has_no_ram(self):
        with mock.patch.object(m, "darkbloom_status", lambda *a, **k: {}), \
                mock.patch.object(m, "_darkbloom_loaded_ids", lambda *a, **k: []), \
                mock.patch.object(m, "_local_reach_tick", lambda *a, **k: None), \
                mock.patch.object(m, "_local_ram_gb", lambda *a, **k: self.fail("asked for RAM")):
            m.local_lane_tick(time.time())
        self.assertNotIn("ram_gb", m._XL["obs"]["local"])

    def test_no_reservation_pin_alert_or_lane_change(self):
        job = {"id": "j1", "label": "x", "status": "pending", "model": BIG, "host_pref": "studio-db",
               "mac_router": {"since": 0}}
        state = {"jobs": [job]}
        m._MR["resv"]["alpha"] = {"model": BIG, "mk": BIG, "at": 0}
        alerts, ssh, posts = [], [], []
        self.assertFalse(m.mr_reserve_tick(state, time.time(), post=lambda *a: posts.append(a), threaded=False,
                                           alert=lambda *a, **k: alerts.append(a)))
        self.assertEqual(m.mr_pin_tick(state, time.time(), run=lambda a: ssh.append(a), threaded=False), [])
        lanes = [LOCAL_URL, "http://unraid:11434"]
        self.assertEqual(m._mac_router_step(job, state, lanes, time.time(), post=lambda *a: posts.append(a),
                                            threaded=False), (lanes, None, False))
        self.assertEqual((m._MR["resv"], alerts, ssh, posts), ({}, [], [], []))
        with mock.patch.object(m, "fallback_extra_lanes", lambda j: [("l", "http://127.0.0.1:18100")]):
            self.assertEqual(m._mr_fallback_lanes(job, False), [("l", "http://127.0.0.1:18100")])

    def test_the_launch_loop_only_changes_lanes_with_the_flag_on(self):
        src = Path(HERE, "ollama-queue.py").read_text()
        i = src.index("_mac_router_step(job, state, _lanes_try,")
        blk = src[src.rindex("_mr_active = False", 0, i):src.index("_plex_why = None", i)]
        self.assertIn("if _mr_enabled():", blk)
        self.assertIn("_mr_active = _mr_router_active(job) or _mr_eligible(job)", blk)
        self.assertIn("(not _mr_active and _commit_key is not None and is_bundle_gate_job(job)", blk)
        self.assertIn("_mr_fallback_lanes(job, _mr_active)", blk)


class Item6FlagOffMatchesPreRouter(Env):
    """MAC_ROUTER=0 against the queue as it was before the Mac router (f0170ab): the same probes give the same peer lane
    base, ssh forward argv, lane route and observation. Both copies use this tree's queue_lanes, so this compares
    ollama-queue.py (the file the router changed) and nothing else. The f0170ab functions live in
    mac-router-fixtures/pre_router_f0170ab.py, so this runs without a git checkout."""
    PRE = "f0170ab"
    FIXTURE = Path(HERE, "mac-router-fixtures", "pre_router_f0170ab.py")     # the f0170ab code compared against (no git needed)

    @classmethod
    def setUpClass(cls):
        text = cls.FIXTURE.read_text()
        assert "def _xl_probe" in text, "the pre-router fixture lost _xl_probe"
        d = Path(tempfile.mkdtemp(prefix="pre-router-", dir=TMP))
        p = d / "oq_pre_router.py"
        p.write_text(text)
        spec = importlib.util.spec_from_file_location("oq_pre_router", str(p))
        cls.old = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.old)
        cls.old._QL_MOD[0] = ql                  # never let it import from its temp dir

    def setUp(self):
        super().setUp()
        os.environ["MAC_ROUTER"] = "0"
        reset()

    def scenario(self, mod, base_url, name="alpha", idx=0):
        for k in ("obs", "host", "served", "paid_at", "ours"):
            mod._XL[k].clear()
        mod._XL["probing"].clear()
        mod._XL["procs"].pop(name, None)
        cfg = ql.load_peers()[name]
        with mock.patch.object(mod.subprocess, "Popen") as popen:
            mod._xl_probe(name, idx, cfg, 1000.0, run=lambda argv, script: R(probe_out(base_url, loaded=("m1",))))
            argv = [c.args[0] for c in popen.call_args_list]
        mod._XL["procs"].pop(name, None)
        base = mod._xl_base(name, idx)
        route = mod._extra_lane_route(base) or {}
        return argv, base, route.get("lane"), route.get("api_key"), route.get("model"), dict(mod._XL["obs"][name])

    def test_probes_forwards_and_lanes_match_the_pre_router_queue(self):
        cases = ["http://192.0.2.10:8001/v1", "http://127.0.0.1:8001/v1", "http://evil.example:8001/v1",
                 "http://u:p@192.0.2.10:8001/v1"]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            for u in cases:
                for name, idx in (("alpha", 0), ("beta", 1)):
                    self.assertEqual(self.scenario(m, u, name, idx), self.scenario(self.old, u, name, idx), (u, name))
            os.environ["EXTRA_LANE_URL_ALPHA"] = "http://198.51.100.9:7000/"
            try:
                self.assertEqual(self.scenario(m, cases[0]), self.scenario(self.old, cases[0]))
            finally:
                del os.environ["EXTRA_LANE_URL_ALPHA"]
        self.assertEqual(self.scenario(m, cases[0])[0][0][-1], self.scenario(self.old, cases[0])[0][0][-1])

    def test_the_ingen_observation_matches(self):
        obs = []
        for mod in (m, self.old):
            with mock.patch.object(mod, "darkbloom_status", lambda *a, **k: {"daemon_running": True}), \
                    mock.patch.object(mod, "_darkbloom_loaded_ids", lambda *a, **k: ["m1"]), \
                    mock.patch.object(mod, "_local_reach_tick", lambda *a, **k: None):
                mod.local_lane_tick(1000.0)
            obs.append(dict(mod._XL["obs"]["local"]))
        self.assertEqual(obs[0], obs[1])

    def test_the_router_step_hands_back_the_lanes_untouched(self):
        job = {"id": "j1", "label": "x", "status": "pending", "model": BIG, "host_pref": "studio-db"}
        lanes = [LOCAL_URL, "http://unraid:11434", "http://127.0.0.1:18100"]
        out = m._mac_router_step(job, {"jobs": [job]}, list(lanes), 1000.0, post=lambda *a: 1 / 0, threaded=False)
        self.assertEqual(out, (lanes, None, False))
        self.assertNotIn("mac_router", job)



@mock.patch.dict(os.environ, {"QUEUE_BENCH_OFF_INGEN": "1"})      # off by default now: these pin the switch-on rules
class BenchOffIngen(WiringBase):
    """12-10: bench rows (label bakeoff-*) never route to Ingen, so its Darkbloom "you first" mode is not held off the
    network by a bench stream; real work still goes to Ingen first."""
    def setUp(self):
        super().setUp()
        m._XL["obs"]["local"]["loaded"] = [BIG]
        m._XL["obs"]["alpha"]["loaded"] = [BIG]
        self.bench = {"id": "b1", "label": "bakeoff-prr-bench-s1-x-r1", "model": BIG, "host_pref": "studio-db"}
        m._OWN_ADDRS.update(at=0.0, set=frozenset())
        self.addCleanup(m._OWN_ADDRS.update, at=0.0, set=frozenset())

    def test_real_work_still_goes_to_ingen_first(self):
        job = {"id": "r1", "label": "prr-1", "model": BIG, "host_pref": "studio-db"}
        self.assertEqual(self.step(job=job)[0], [LOCAL_URL])

    def test_bench_row_skips_ingen_even_when_resident_there(self):
        lanes, note, _ = self.step(job=self.bench)
        self.assertEqual((lanes, note), (["http://127.0.0.1:18100"], None))
        self.assertEqual(self.bench["mac_router_last"]["mac"], "alpha")

    def test_bench_row_the_router_does_not_take_still_never_gets_ingen(self):
        job = dict(self.bench, host_pref=None)          # not router-eligible: the launch loop's strip is the guard
        lanes = [LOCAL_URL, "http://127.0.0.1:18100"]
        self.assertEqual(self.step(job=job, lanes=list(lanes))[0], lanes)       # the router leaves the lanes alone ...
        got = self.step(job=job, lanes=m._mr_bench_strip_local(job, lanes))[0]  # ... so only the strip keeps Ingen out
        self.assertEqual(got, ["http://127.0.0.1:18100"])
        with mock.patch.dict(os.environ, {"QUEUE_BENCH_OFF_INGEN": "0"}):
            self.assertEqual(self.step(job=job, lanes=m._mr_bench_strip_local(job, lanes))[0], lanes)

    def test_bench_row_waits_rather_than_use_ingen_when_no_studio_has_room(self):
        def post(url, h, body, t):
            return 429, CAP
        m._XL["obs"]["alpha"]["loaded"] = []
        m._XL["obs"]["local"]["loaded"] = []
        with mock.patch.dict(os.environ, {"MAC_ROUTER_BUDGET_GB": '{"local": 40}'}):    # Ingen could hold BIG
            for i in range(3):
                lanes, note, _ = self.step(job=self.bench, post=post, now=self.now + i)
            self.assertEqual(lanes, [])
            self.assertEqual(note["code"], m.BENCH_PEER_WAIT_CODE)
            self.assertEqual(note["waiting_on"]["kind"], "infra")
            self.assertNotEqual(self.bench.get("status"), "failed")
            self.assertTrue(all("19999" not in u for u, _a in self.posts))

    def test_bo_prefix_is_a_bench_row_too(self):
        self.assertTrue(m._mr_bench_off_local({"label": "bo-fire-1"}))
        self.assertFalse(m._mr_bench_off_local({"label": "robo-1"}))

    def test_size_wait_fail_splits_only_for_the_prompt_cap_case(self):
        job = {"id": "a1", "label": "prr-a1", "model": BIG, "est_prompt_tokens": 99999,
               "avoid_lanes": [x["lane"] for x in m._mr_macs({}, self.now, {})]}
        mr = m._mr_mod()
        with mock.patch.dict(os.environ, {"MAC_ROUTER_BUDGET_GB": '{"local": 10, "alpha": 10, "beta": 10}'}):
            self.assertFalse(m._mr_size_wait_ended(job, {}, BIG, self.now, mr))     # the model fits no Mac: no_mac_fits, not a split
        with mock.patch.dict(os.environ, {"MAC_ROUTER_BUDGET_GB": '{"local": 90, "alpha": 90, "beta": 90}'}):
            self.assertTrue(m._mr_size_wait_ended(job, {}, BIG, self.now, mr))      # fits, only the prompt cap is too small

    def test_model_that_fits_only_ingen_fails_a_bench_row_with_a_clear_reason(self):
        m._XL["obs"]["local"]["loaded"] = [BIG]
        m._XL["obs"]["alpha"]["loaded"] = []
        env = {"MAC_ROUTER_BUDGET_GB": '{"local": 40, "alpha": 20, "beta": 20}'}
        with mock.patch.dict(os.environ, env):
            lanes, note, ch = self.step(job=self.bench)
            self.assertEqual((lanes, note, ch), ([], None, True))
            self.assertEqual(self.bench["status"], "failed")           # never an endless wait
            self.assertEqual(self.bench["terminal_reason"], "bench_no_peer")
            self.assertIn("bench: no peer Mac can run this model", self.bench["error"])
            real = {"id": "r1", "label": "prr-1", "model": BIG, "host_pref": "studio-db"}
            self.assertEqual(self.step(job=real)[0], [LOCAL_URL])      # a real row is unaffected
            self.assertNotEqual(real.get("status"), "failed")
        bench2 = dict(self.bench, id="b9", status="pending", terminal_reason=None)
        with mock.patch.dict(os.environ, dict(env, QUEUE_BENCH_OFF_INGEN="0")):      # off: the old behaviour
            self.assertEqual(self.step(job=bench2)[0], [LOCAL_URL])
        # a model no Mac can hold still fails a bench row
        bench3 = dict(self.bench, id="b8", status="pending", terminal_reason=None)
        with mock.patch.dict(os.environ, {"MAC_ROUTER_BUDGET_GB": '{"local": 10, "alpha": 20, "beta": 20}'}):
            self.step(job=bench3)
            self.assertEqual(bench3["status"], "failed")
            self.assertEqual(bench3["terminal_reason"], "no_mac_fits")

    def test_explicit_host_pref_url_variants_of_ingen_are_stripped(self):
        other = "http://127.0.0.1:18100"
        variants = [LOCAL_URL, LOCAL_URL + "/", LOCAL_URL + "/v1", "http://127.0.0.1:19999/v1/",
                    m._darkbloom_default_base()]
        got = m._mr_bench_strip_local(self.bench, variants + [other])
        self.assertEqual(got, [other])
        self.assertEqual(m._mr_bench_strip_local({"id": "r", "label": "prr-1"}, variants + [other]), variants + [other])
        with mock.patch.dict(os.environ, {"QUEUE_BENCH_OFF_INGEN": "0"}):
            self.assertEqual(m._mr_bench_strip_local(self.bench, variants + [other]), variants + [other])

    def test_bench_row_is_not_bloom_lane_work_nor_lane_head(self):
        bench = {"id": "b1", "label": "bakeoff-x", "model": BIG, "status": "pending"}
        run_b = {"id": "b2", "label": "bo-y", "model": BIG, "status": "running", "lane": m.DARKBLOOM_LANE}
        real = {"id": "r1", "label": "prr-1", "model": "other-model", "status": "pending"}
        self.assertEqual(m.bloom_lane_work([bench]), [])
        self.assertIsNone(m.bloom_lane_head([bench]))
        self.assertEqual([w[0] for w in m.bloom_lane_work([bench, real])], ["r1"])
        self.assertEqual(m.bloom_lane_head([bench, real])["id"], "r1")
        self.assertTrue(m._off_lane(bench))
        self.assertFalse(m._off_lane(real))
        with mock.patch.dict(os.environ, {"QUEUE_BENCH_OFF_INGEN": "0"}):
            self.assertEqual(len(m.bloom_lane_work([bench, run_b, real])), 3)
            self.assertFalse(m._off_lane(bench))

    def test_item6_bench_row_running_on_ingen_still_counts_as_ingen_work(self):
        run_b = {"id": "b2", "label": "bo-y", "model": BIG, "status": "running", "lane": m.DARKBLOOM_LANE}
        self.assertEqual([w[0] for w in m.bloom_lane_work([run_b])], ["b2"])
        self.assertFalse(m._off_lane(run_b))
        self.assertTrue(m._off_lane(dict(run_b, status="pending")))

    def test_item7_scope_scored_arm_auto_author_bo_and_gates_of_bench_arms(self):
        self.assertTrue(m._mr_bench_off_local({"id": "s", "label": "prr-9", "scored_arm": True}))
        self.assertTrue(m._mr_bench_off_local({"id": "a", "label": "auto-author-bo-O-x"}))
        arm = {"id": "arm1", "label": "bakeoff-x", "status": "done"}
        plain = {"id": "p1", "label": "prr-1", "status": "done"}
        g1 = {"id": "g1", "label": "gate-arm1", "model": BIG, "status": "pending"}
        g2 = {"id": "g2", "label": "regate-p1", "model": BIG, "status": "pending"}
        got = [w[0] for w in m.bloom_lane_work([arm, plain, g1, g2])]
        self.assertEqual(got, ["g2"])               # the gate of the bench arm is bench work; the other is real

    def test_switch_off_restores_ingen_for_bench(self):
        with mock.patch.dict(os.environ, {"QUEUE_BENCH_OFF_INGEN": "0"}):
            self.assertEqual(self.step(job=self.bench)[0], [LOCAL_URL])

    def test_strip_local_lane_for_router_off_and_error_paths(self):
        lanes = [LOCAL_URL, "http://127.0.0.1:18100", "http://unraid:11434"]
        self.assertEqual(m._mr_bench_strip_local(self.bench, lanes), lanes[1:])
        self.assertEqual(m._mr_bench_strip_local({"id": "r", "label": "prr-1"}, lanes), lanes)
        with mock.patch.dict(os.environ, {"QUEUE_BENCH_OFF_INGEN": "off"}):
            self.assertEqual(m._mr_bench_strip_local(self.bench, lanes), lanes)
        self.assertEqual(m._mr_bench_strip_local(None, lanes), lanes)

    def test_router_error_path_never_returns_ingen_for_bench(self):
        lanes = m._mr_bench_strip_local(self.bench, [LOCAL_URL, "http://127.0.0.1:18100"])
        with mock.patch.object(m, "_mr_macs", side_effect=RuntimeError("boom")):
            got, note, _ = m._mac_router_step(self.bench, {"jobs": []}, lanes, self.now, self.post_ok, threaded=False)
        self.assertEqual((got, note), (["http://127.0.0.1:18100"], None))

    def test_reservation_leaves_ingen_out_only_for_bench_only_demand(self):
        macs = [{"name": "local"}, {"name": "alpha"}, {"name": "beta"}]
        real = {"id": "r", "label": "prr-1"}
        self.assertEqual([x["name"] for x in m._mr_reserve_macs(macs, [self.bench, dict(self.bench, id="b2")])],
                         ["alpha", "beta"])
        self.assertEqual([x["name"] for x in m._mr_reserve_macs(macs, [self.bench, real])], ["local", "alpha", "beta"])
        self.assertEqual(m._mr_reserve_macs(macs, []), macs)


    def test_item3_local_url_variants_are_ingen_for_strip_and_candidate_lanes(self):
        peer = "http://127.0.0.1:18100"
        own = "192.0.2.7"
        with mock.patch.object(m.socket, "gethostname", return_value="ingen-mac"), \
                mock.patch.object(m.socket, "getfqdn", return_value="ingen-mac.example"), \
                mock.patch.object(m.socket, "gethostbyname_ex", return_value=("ingen-mac", [], [own])):
            for u in ("http://localhost:19999/v1", "http://[::1]:19999", "http://%s:19999/" % own,
                      "http://ingen-mac:19999/v1/", "127.0.0.1:19999"):
                self.assertTrue(m._is_local_bloom_url(u), u)
                self.assertEqual(m._mr_bench_strip_local(self.bench, [u, peer]), [peer], u)
            self.assertFalse(m._is_local_bloom_url(peer))
            self.assertFalse(m._is_local_bloom_url("http://198.51.100.4:19999"))
            job = dict(self.bench, host_pref="http://localhost:19999/v1")
            self.assertEqual(m._candidate_lanes(job, {}), [])

    def test_item4_bench_row_pinned_to_ingen_url_is_unpinned_and_routed_to_another_mac(self):
        job = dict(self.bench, host_pref=LOCAL_URL + "/v1")
        self.assertTrue(m._mr_bench_unpin_local(job))
        self.assertEqual(job["host_pref"], "auto")
        self.assertEqual(self.step(job=job, lanes=[])[0], ["http://127.0.0.1:18100"])
        real = {"id": "r", "label": "prr-1", "host_pref": LOCAL_URL}
        self.assertFalse(m._mr_bench_unpin_local(real))
        self.assertEqual(real["host_pref"], LOCAL_URL)

    def _refused_wait_note(self, job):
        def post(url, h, body, t):
            return 429, CAP
        m._XL["obs"]["alpha"]["loaded"] = []
        m._XL["obs"]["local"]["loaded"] = []
        with mock.patch.dict(os.environ, {"MAC_ROUTER_BUDGET_GB": '{"local": 10}'}):   # Ingen never fits, peers refuse
            for i in range(3):
                lanes, note, _ = self.step(job=job, post=post, now=self.now + i)
        self.assertEqual(lanes, [])
        return note

    def test_item5_bench_wait_is_an_infra_wait_so_the_bundle_releases_the_lanes(self):
        note = self._refused_wait_note(self.bench)
        self.assertEqual((note["code"], note["waiting_on"]["kind"]), (m.BENCH_PEER_WAIT_CODE, "infra"))
        rows = [dict(self.bench, bundle="B", status="pending")]
        pk = lambda j: j.get("bundle")
        m._INFRA_SEEN.clear()
        m.infra_seen_update(m._INFRA_SEEN, {"b1": note}, rows)
        st = m.bundle_commit_status("B", rows, pk, now=self.now, infra_wait=m._infra_wait_live)
        self.assertEqual((st[0], st[2]), ("waiting", False))     # holds no lane, lease not renewed
        m._MR["go"]["b1"] = "alpha"                              # a Mac was approved: the wait is over
        st = m.bundle_commit_status("B", rows, pk, now=self.now, infra_wait=m._infra_wait_live)
        self.assertEqual((st[0], st[2]), ("working", True))
        m._MR["go"].clear()
        with mock.patch.dict(os.environ, {"QUEUE_BENCH_OFF_INGEN": "0"}):
            st = m.bundle_commit_status("B", rows, pk, now=self.now, infra_wait=m._infra_wait_live)
            self.assertEqual((st[0], st[2]), ("working", True))   # switch off: the wait cleared
        m._INFRA_SEEN.clear()

    def test_real_row_router_wait_keeps_its_code(self):
        note = self._refused_wait_note({"id": "r1", "label": "prr-1", "model": BIG, "host_pref": "studio-db"})
        self.assertEqual((note["code"], note["waiting_on"]["kind"]), ("mac-router-wait", "mac-router"))


class Cmd(Exception):
    """Raised by the patched sleep to end cmd_run after one tick."""


class BenchCmdRunBase(WiringBase):
    """Drives one real tick of cmd_run (the daemon loop) with the lane lookups stubbed."""
    def setUp(self):
        super().setUp()
        self.tmpd = Path(tempfile.mkdtemp(prefix="benchrun-", dir=TMP))
        for k, v in (("STATE_PATH", self.tmpd / "s.json"), ("LOCK_PATH", self.tmpd / "s.lock"),
                     ("DAEMON_LOCK_PATH", self.tmpd / "d.lock"), ("LOG_DIR", self.tmpd / "logs"),
                     ("MR_LOADED_PATH", self.tmpd / "mr-loaded.json")):
            p = mock.patch.object(m, k, v)
            p.start()
            self.addCleanup(p.stop)
        m._INFRA_SEEN.clear()
        self.addCleanup(m._INFRA_SEEN.clear)

    def tick(self, jobs, lanes_for=None, extra=()):
        m.STATE_PATH.write_text(json.dumps({"jobs": jobs}))
        def boom(*a, **k):
            raise Cmd()
        patches = [mock.patch.object(m.time, "sleep", boom), mock.patch.object(m, "worker", lambda: object()),
                   mock.patch.object(m, "_candidate_lanes", lanes_for or (lambda j, w: [LOCAL_URL])), *extra]
        for p in patches:
            p.start()
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                try:
                    m.cmd_run(mock.Mock(poll_interval=0))
                except Cmd:
                    pass
        finally:
            for p in reversed(patches):
                p.stop()
        return {j["id"]: j for j in json.loads(m.STATE_PATH.read_text())["jobs"]}

    def bench_row(self, **kw):
        return dict(self.bench_base, **kw)

    bench_base = {"id": "b1", "label": "bakeoff-x", "model": BIG, "host_pref": "studio-db", "status": "pending",
                  "created_at": "2026-01-01T00:00:00+00:00", "attempts": 0}


@mock.patch.dict(os.environ, {"QUEUE_BENCH_OFF_INGEN": "1"})      # off by default now: these pin the switch-on rules
class BenchCmdRun(BenchCmdRunBase):
    def test_cmd_run_unpins_a_bench_row_pinned_to_ingens_url(self):
        job = self.bench_row(host_pref=LOCAL_URL + "/v1")
        real = dict(self.bench_base, id="r1", label="prr-1", host_pref=LOCAL_URL)
        with mock.patch.dict(os.environ, {"MAC_ROUTER": "0"}):
            out = self.tick([job, real])
        self.assertEqual(out["b1"]["host_pref"], "auto")
        self.assertEqual(out["r1"]["host_pref"], LOCAL_URL)

    def test_cmd_run_bench_row_with_no_lane_left_is_an_infra_wait(self):
        job = self.bench_row()
        with mock.patch.dict(os.environ, {"MAC_ROUTER": "0"}):
            out = self.tick([job])                          # router off: only Ingen's lane, stripped -> none left
        note = m._INFRA_SEEN.get("b1")
        self.assertEqual(out["b1"]["status"], "pending")
        self.assertEqual(note and note["code"], m.BENCH_PEER_WAIT_CODE)
        self.assertIsInstance(note["waiting_on"]["at"], float)                         # stamped for the recheck
        self.assertEqual(m.infra_wait_recheck(out["b1"], note), note)                  # fresh: still waiting

    def test_recheck_no_lane_note_makes_no_lane_or_host_lookup_and_ages_out(self):
        job = self.bench_row()
        t = 1000.0
        mk = lambda at: m.wait_note(m.BENCH_PEER_WAIT_CODE, "s", "s", {"kind": "infra", "detail": "d", "no_lane": True, "at": at})
        def boom(*a, **k):
            raise AssertionError("network/host lookup under the state lock")
        with mock.patch.object(m, "_candidate_lanes", boom), mock.patch.object(m, "worker", boom), \
                mock.patch.object(m, "_model_size_cached", boom, create=True):
            fresh = mk(t - 5)
            self.assertEqual(m.infra_wait_recheck(job, fresh, now=t), fresh)
            self.assertIsNone(m.infra_wait_recheck(job, mk(t - m.BENCH_NOLANE_FRESH_S - 1), now=t))   # stale: live work
            self.assertIsNone(m.infra_wait_recheck(job, m.wait_note(m.BENCH_PEER_WAIT_CODE, "s", "s",
                              {"kind": "infra", "detail": "d", "no_lane": True}), now=t))              # unstamped: live work

        real = dict(self.bench_base, id="r1", label="prr-1", host_pref="auto")
        m._INFRA_SEEN.clear()
        with mock.patch.dict(os.environ, {"MAC_ROUTER": "0"}):
            self.tick([real], lanes_for=lambda j, w: [])
        self.assertNotIn("r1", m._INFRA_SEEN)               # a real row keeps host-unavailable (not an infra wait)

    def test_no_lane_stamp_does_not_churn_persisted_wait_state(self):
        job = dict(self.bench_row(), status="pending")
        mk = lambda at: m.wait_note(m.BENCH_PEER_WAIT_CODE, "s", "s", {"kind": "infra", "detail": "d", "no_lane": True, "at": at})
        with mock.patch.object(m, "wait_job_lanes", lambda j, db_only=False: list(m.WAIT_LANES)):
            s1 = m.build_wait_state([job], {job["id"]: mk(1000.0)}, [job["id"]], {}, None, 1000.0)
            s2 = m.build_wait_state([job], {job["id"]: mk(1005.0)}, [job["id"]], {}, s1, 1005.0)
        lane = next(iter(m.WAIT_LANES))
        r1, r2 = s1["lanes"][lane]["reason"], s2["lanes"][lane]["reason"]
        self.assertNotIn("at", r2["waiting_on"])                       # the per-tick stamp is not persisted
        self.assertEqual(r1["sig"], r2["sig"])
        self.assertEqual(r2["since"], 1000.0)                          # "waiting since" survives the next tick
        self.assertFalse(m.wait_state_changed(s1, s2, 1005.0))         # no rewrite every tick

    def test_cmd_run_bench_row_only_ingens_prompt_cap_fits_fails_clearly(self):
        calls = []
        def size(job, lanes, state):
            calls.append(list(lanes))
            return (list(lanes) if LOCAL_URL in lanes and len(lanes) == 1 else [], "prompt too big for the lanes")
        job = self.bench_row(est_prompt_tokens=999999)
        real = dict(self.bench_base, id="r1", label="prr-1", est_prompt_tokens=999999)
        with mock.patch.dict(os.environ, {"MAC_ROUTER": "0"}):
            kw = dict(lanes_for=lambda j, w: [LOCAL_URL, "http://127.0.0.1:18100"],
                      extra=[mock.patch.object(m, "size_admit_launch", size),
                             mock.patch.object(m, "_bench_peers_all_too_small", lambda j, st: True)])
            out = self.tick([job], **kw)
            real_out = self.tick([real], **kw)
        self.assertEqual(out["b1"]["status"], "failed")
        self.assertEqual(out["b1"]["terminal_reason"], "bench_no_peer")
        self.assertIn("bench: no peer Mac can run this model", out["b1"]["error"])
        self.assertEqual(real_out["r1"]["terminal_reason"], "too_big")          # a real row: the old needs-split path

    def test_cmd_run_bench_row_waits_when_a_peer_cap_is_unknown(self):
        def size(job, lanes, state):
            return (list(lanes) if LOCAL_URL in lanes and len(lanes) == 1 else [], "prompt too big for the lanes")
        job = self.bench_row(est_prompt_tokens=999999)
        env = {"MAC_ROUTER": "0", "EXTRA_DARKBLOOM_LANES": "alpha"}
        with mock.patch.dict(os.environ, env):
            out = self.tick([job], lanes_for=lambda j, w: [LOCAL_URL, "http://127.0.0.1:18100"],
                            extra=[mock.patch.object(m, "size_admit_launch", size),
                                   mock.patch.object(m, "size_lane_cap", lambda st, lane, now=None: 0)])
        self.assertEqual(out["b1"]["status"], "pending")                        # unknown cap: wait, never fail
        self.assertEqual(m._INFRA_SEEN["b1"]["code"], m.BENCH_PEER_WAIT_CODE)

    def test_bench_peers_all_too_small_real_function(self):
        job = {"id": "b1", "label": "bakeoff-x", "est_prompt_tokens": 5000}
        caps = {"studio-db-alpha": 1000, "studio-db-beta": 2000}
        fake = lambda st, lane, now=None: caps.get(lane, 0)
        with mock.patch.object(m, "size_lane_cap", fake), mock.patch.dict(os.environ, {"EXTRA_DARKBLOOM_LANES": "alpha,beta"}):
            self.assertTrue(m._bench_peers_all_too_small(job, {}))              # all known and too small: fail
            caps["studio-db-beta"] = 9000
            self.assertFalse(m._bench_peers_all_too_small(job, {}))             # a bigger peer exists: wait
            caps["studio-db-beta"] = 0
            self.assertFalse(m._bench_peers_all_too_small(job, {}))             # unknown cap: wait
        with mock.patch.dict(os.environ, {"EXTRA_DARKBLOOM_LANES": ""}):
            self.assertFalse(m._bench_peers_all_too_small(job, {}))             # no peers: wait
        with mock.patch.object(m, "size_lane_cap", fake), mock.patch.dict(os.environ, {"EXTRA_DARKBLOOM_LANES": "alpha,beta"}), \
                mock.patch.object(m._ql(), "is_private_row", lambda j: True):
            self.assertTrue(m._bench_peers_all_too_small(job, {}))              # a private row: peers without private_ok never take it


@mock.patch.dict(os.environ, {"QUEUE_BENCH_OFF_INGEN": "1"})      # off by default now: these pin the switch-on rules
class BenchPromote(BenchCmdRunBase):
    def promote(self, jid):
        kills = []
        with mock.patch.object(m.os, "kill", lambda pid, sig: kills.append(pid)), \
                mock.patch.object(m, "worker", lambda: object()), \
                mock.patch.object(m, "_candidate_lanes", lambda j, w: [LOCAL_URL]), \
                mock.patch.object(m, "PROMOTE_REAP_WAIT_S", 0), contextlib.redirect_stdout(io.StringIO()):
            try:
                m.promote_job(jid, preempt=True, force=True)
            except m.QueueActionError:
                pass
        return kills, {j["id"]: j for j in json.loads(m.STATE_PATH.read_text())["jobs"]}

    def test_promote_of_a_bench_row_never_pauses_the_job_running_on_ingen(self):
        running = {"id": "r1", "label": "prr-1", "model": BIG, "status": "running", "lane": m.DARKBLOOM_LANE,
                   "pid": 424242, "host_pref": "studio-db", "launched_at": "2026-01-01T00:00:00+00:00"}
        bench = self.bench_row()
        real = dict(self.bench_base, id="r2", label="prr-2")
        m.STATE_PATH.write_text(json.dumps({"jobs": [running, bench, real]}))
        kills, out = self.promote("b1")
        self.assertEqual(kills, [])
        self.assertEqual(out["r1"]["status"], "running")
        kills, out = self.promote("r2")                    # control: a real row does pause it
        self.assertEqual(kills, [424242])


@mock.patch.dict(os.environ, {"QUEUE_BENCH_OFF_INGEN": "1"})      # off by default now: these pin the switch-on rules
class BenchRound3(WiringBase):
    def setUp(self):
        super().setUp()
        m._OWN_ADDRS.update(at=0.0, set=frozenset())
        self.addCleanup(m._OWN_ADDRS.update, at=0.0, set=frozenset())

    def test_running_bench_row_on_a_peer_mac_is_off_lane_but_on_ingen_is_not(self):
        peer = {"id": "b3", "label": "bo-y", "model": BIG, "status": "running", "lane": "xl-alpha"}
        ingen = dict(peer, id="b4", lane=m.DARKBLOOM_LANE)
        with mock.patch.object(m, "worker", lambda: mock.Mock(KNOWN_OLLAMA_HOSTS={})):
            self.assertTrue(m._off_lane(peer))
            self.assertFalse(m._off_lane(ingen))

    def test_own_addresses_are_looked_up_once_per_five_minutes(self):
        with mock.patch.object(m.socket, "gethostname", return_value="ingen-mac"), \
                mock.patch.object(m.socket, "getfqdn", return_value="ingen-mac.example"), \
                mock.patch.object(m.socket, "gethostbyname_ex", return_value=("ingen-mac", [], ["192.0.2.7"])) as g:
            for _ in range(5):
                self.assertTrue(m._is_local_bloom_url("http://192.0.2.7:19999"))
                self.assertFalse(m._is_local_bloom_url("http://198.51.100.4:19999"))
            self.assertEqual(g.call_count, 1)
            m._own_addr_set(time.time() + 301)
            self.assertEqual(g.call_count, 2)


@mock.patch.dict(os.environ, {"QUEUE_BENCH_OFF_INGEN": "1"})      # off by default now: these pin the switch-on rules
class BenchOffIngenReserve(WiringBase):
    """The reservation tick with bench rows (label bakeoff-*): Ingen is never picked for bench-only demand, and a
    reservation of Ingen ends when only bench rows are left."""
    def setUp(self):
        super().setUp()
        self.calls, self.alerts = [], []
        self.pins_path = Path(TMP) / ("bench-resv-%d.json" % time.monotonic_ns())
        m._MR_PINS.update(book={}, last_busy={}, inflight=set(), fail={})
        m._XL["obs"]["local"]["loaded"] = [BIG]
        patcher = mock.patch.dict(os.environ, {"MAC_ROUTER_BUDGET_GB": '{"local": 40}'})   # Ingen can hold BIG
        patcher.start()
        self.addCleanup(patcher.stop)
        for n in ("alpha", "beta"):
            m._MR["refused"][(n, BIG)] = {"at": self.now, "next_try_at": self.now + 86400, "fails": 1, "why": "capacity"}

    def tearDown(self):
        m._MR_PINS.update(book=None, last_busy={}, inflight=set(), fail={})
        super().tearDown()

    def post(self, url, headers, body, timeout):
        self.calls.append(url)
        return 200, "{}"

    def row(self, jid, label, waited):
        j = {"id": jid, "label": label, "model": BIG, "host_pref": "studio-db", "status": "pending",
             "mac_router": {"since": self.now - waited}}
        m._mr_note_seen(j, BIG, {"reason": "waiting"}, self.now)
        return j

    def rtick(self, jobs, now=None):
        return m.mr_reserve_tick({"jobs": jobs}, now or self.now, self.post, threaded=False,
                                 alert=lambda *a, **k: self.alerts.append((a, k)), path=self.pins_path)

    def test_bench_only_demand_never_reserves_ingen_though_it_has_the_model(self):
        jobs = [self.row("b%d" % i, "bakeoff-x-%d" % i, 700) for i in range(3)]
        self.rtick(jobs)
        self.assertNotIn("local", m._MR["resv"])
        self.assertNotIn(LOCAL_URL + "/v1/chat/completions", self.calls)

    def test_switch_off_bench_only_demand_reserves_ingen_again(self):
        with mock.patch.dict(os.environ, {"QUEUE_BENCH_OFF_INGEN": "0"}):
            jobs = [self.row("b%d" % i, "bakeoff-x-%d" % i, 700) for i in range(3)]
            self.rtick(jobs)
            self.assertIn("local", m._MR["resv"])

    def test_mixed_demand_reservation_of_ingen_ends_when_only_bench_rows_remain(self):
        real = self.row("r1", "prr-1", 700)
        jobs = [real] + [self.row("b%d" % i, "bakeoff-x-%d" % i, 700) for i in range(2)]
        self.rtick(jobs)
        self.assertIn("local", m._MR["resv"])                 # real work is why Ingen is reserved
        m._MR["seen"].pop("r1", None)
        jobs = jobs[1:]                                       # the real row ran and is done
        for j in jobs:
            m._mr_note_seen(j, BIG, {"reason": "waiting"}, self.now + 5)
        self.rtick(jobs, self.now + 5)
        self.assertNotIn("local", m._MR["resv"])

    def test_bench_rows_do_not_count_toward_forcing_an_ingen_reservation(self):
        jobs = [self.row("r1", "prr-1", 0)] + [self.row("b%d" % i, "bakeoff-x-%d" % i, 0) for i in range(4)]
        self.rtick(jobs)                                      # 5 rows, but one is real work
        self.assertNotIn("local", m._MR["resv"])


    def test_item1_reservation_ages_from_oldest_non_bench_row(self):
        with mock.patch.dict(os.environ, {"MAC_ROUTER_BUDGET_GB": '{"local": 40, "alpha": 40, "beta": 40}'}):
            self.rtick([self.row("r1", "prr-1", 0), self.row("b1", "bakeoff-x-1", 700)])
        self.assertNotIn("local", m._MR["resv"])              # one fresh real row: Ingen is not reserved on the bench age

    def test_item2_pick_failing_the_bench_guard_falls_through_to_the_next_mac(self):
        jobs = [self.row("r1", "prr-1", 0)] + [self.row("b%d" % i, "bakeoff-x-%d" % i, 0) for i in range(4)]
        with mock.patch.dict(os.environ, {"MAC_ROUTER_BUDGET_GB": '{"local": 40, "alpha": 40, "beta": 40}'}):
            self.rtick(jobs)
        self.assertNotIn("local", m._MR["resv"])
        self.assertTrue({"alpha", "beta"} & set(m._MR["resv"]))   # 5 rows force a batch: the next Mac gets it


class MoveOnOutageTest(unittest.TestCase):
    """A job whose Mac stays unavailable is handed back to the router and that Mac is cooled down for the model."""

    def setUp(self):
        self.env = mock.patch.dict(os.environ, ENV)
        self.env.start()
        self.sh = m._xl_enabled
        m._xl_enabled = lambda: ["alpha", "beta"]
        reset()
        self.row = {"id": "mv1", "label": "mv", "status": "paused", "pause_reason": "chat_request_failed", "model": BIG,
                    "host_pref": "auto", "lane": ql.lane_for_peer("alpha"), "lane_fail_resume_count": 99,
                    "pause_meta": {"lane_cause": m.CAPACITY_WAIT_CAUSE + ": A1: the provider stayed unavailable"}}

    def tearDown(self):
        m._xl_enabled = self.sh
        self.env.stop()
        reset()

    def test_peer_lane_row_is_owned_and_moved_without_health(self):
        self.assertTrue(m._lane_failure_owns(self.row))
        self.assertEqual(m._lane_failure_decide(self.row, 100.0, False, move=True)[0], "resume")
        self.assertEqual(m._lane_failure_decide(self.row, 100.0, False)[0], "skip")     # no move: waits for /health as before

    def test_apply_clears_lane_and_cools_down_the_mac(self):
        saved = {"jobs": [self.row]}
        lock = mock.MagicMock()
        lock.load.return_value = saved
        cm = mock.MagicMock()
        cm.__enter__.return_value = lock
        with mock.patch.object(m, "_Locked", return_value=cm), mock.patch.object(m, "_pause_idle_s", return_value=999.0), \
                mock.patch.object(m, "_darkbloom_model", side_effect=lambda x: x), \
                mock.patch.object(m, "LANE_FAIL_RESUME_LOG", Path(TMP) / "r.log"):
            m._lane_failure_watchdog(now=1000.0, health=lambda: False)
        self.assertEqual((self.row["status"], self.row["lane"], self.row["lane_fail_resume_count"]), ("pending", None, 99))
        self.assertGreater(m._MR["refused"][("alpha", mr.model_key(BIG))]["next_try_at"], 1000.0)

    def test_router_off_keeps_today(self):
        with mock.patch.dict(os.environ, {"MAC_ROUTER": "0"}):
            self.assertFalse(m._lane_failure_owns(self.row))                           # peer lane not a Darkbloom pref
            self.assertFalse(m._mr_move_on())


if __name__ == "__main__":
    unittest.main()
