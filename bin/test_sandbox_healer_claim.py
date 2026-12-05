"""Healer claim (~/.darkbloom/sandbox-healer.json): fake runner, no ssh. Run on claude-sandbox, never on the Mac.

    python3 -m pytest -q test_sandbox_healer_claim.py
"""
import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sp = importlib.util.spec_from_file_location("sandbox_reenroll_claim_t", HERE / "sandbox_reenroll.py")
R = importlib.util.module_from_spec(sp)
sp.loader.exec_module(R)
NOW = 1_800_000_000.0

START = "darkbloom-sandbox info agent_starting host_id=x version=1.3.3\n"
BAD = START + "darkbloom-sandbox error app_attest_key_unusable detail=x\n"
GOOD = START + "darkbloom-sandbox info session_established session_id=u epoch=1 proven=true\n"

CLAIMS = {
    "bin": '{"healer": "bin"}',
    "ledger": '{"healer": "ledger"}',
    "bloomgauge": '{"healer": "bloomgauge"}',
    "missing": None,
    "invalid": "not json {",
    "unknown": '{"healer": "nobody"}',
    "nokey": "{}",
    "unreadable": "ERR",
}
ACTS = ("bin", "missing")


def agent_json(lin, mac):
    return json.dumps({"workers": {"linux_arm64": {"slots": lin}, "macos_arm64": {"slots": mac}}})


def probe_out(log, slots, claim):
    if claim is None:
        tail = "@@CLAIMNONE\n"
    elif claim == "ERR":
        tail = "@@CLAIMERR\n"
    else:
        tail = claim + "\n"
    return ("@@RUNNING\nno\n\n@@AGENTJSON\n%s\n\n@@LOG\n%s\n@@REENROLL\n\n@@STATUS\n%s\n\n@@CLAIM\n%s\n@@END\n" %
            (agent_json(*slots), log, json.dumps({"jobs_running": 0}), tail))


class T(R.Target):
    """Real fetch/parse through a fake runner (the ssh or local zsh stand-in); launch and fix are recorded."""
    def __init__(self, name, local, log, slots, claim):
        super().__init__(name, name, self._run, local)
        self.log, self.slots, self.claim = log, slots, claim
        self.launches, self.fixes = [], []

    def _run(self, script):
        return probe_out(self.log, self.slots, self.claim)

    def launch(self, linux, macos):
        self.launches.append((linux, macos))
        return "LAUNCHED"

    def fix_slots(self, linux, macos):
        self.fixes.append((linux, macos))
        return "APPLIED"


def reenroller(t, desired=None):
    out = []
    return R.Reenroller([t], {}, lambda *a, **k: None, out=out.append, desired=desired), out


class Claim(unittest.TestCase):
    def check(self, local):
        name = "ingen" if local else "sorna"
        for cname, claim in CLAIMS.items():
            acts = cname in ACTS
            with self.subTest(claim=cname, local=local, path="reenroll"):
                t = T(name, local, GOOD, (3, 2), claim)
                rn, out = reenroller(t)
                rn.step(NOW)
                t.log = BAD
                rn.step(NOW + 60)
                rn.step(NOW + 60 + R.HOLD_S)
                self.assertEqual(bool(t.launches), acts)
                if not acts:
                    self.assertTrue(any("skipped" in s and "claim" in s for s in out), out)
            with self.subTest(claim=cname, local=local, path="drift"):
                t = T(name, local, GOOD, (1, 1), claim)
                rn, out = reenroller(t, {name: (3, 2)})
                rn.step(NOW)
                self.assertEqual(t.fixes, [(3, 2)] if acts else [])
                if not acts:
                    self.assertTrue(any("skipped" in s and "claim" in s for s in out), out)

    def test_ssh_path(self):
        self.check(local=False)

    def test_local_path(self):
        self.check(local=True)

    def test_messages(self):
        for cname, word in (("ledger", "names ledger"), ("bloomgauge", "names bloomgauge"),
                            ("invalid", "invalid"), ("unreadable", "unreadable")):
            rn, out = reenroller(T("sorna", False, GOOD, (3, 2), CLAIMS[cname]))
            rn.step(NOW)
            self.assertIn(word, out[0])

    def test_probe_reads_claim_file(self):
        self.assertIn("~/.darkbloom/sandbox-healer.json", R.PROBE)
        self.assertEqual(R.healer_claim({"RUNNING": False}), (True, ""))   # probe without the section: unchanged
        f = R.parse_probe(probe_out(GOOD, (3, 2), CLAIMS["ledger"]))
        self.assertEqual(R.healer_claim(f)[0], False)


class Flip(unittest.TestCase):
    def test_flip_back_forgets_bad_since(self):
        t = T("sorna", False, BAD, (3, 2), CLAIMS["bin"])
        rn, out = reenroller(t)
        rn.step(NOW)                                    # bad_since set
        t.claim = CLAIMS["ledger"]
        t.log = GOOD
        rn.step(NOW + 60)
        rn.step(NOW + 99 * 60)
        t.claim, t.log = CLAIMS["bin"], BAD
        rn.step(NOW + 100 * 60)
        self.assertEqual(t.launches, [])                # must hold HOLD_S again
        rn.step(NOW + 100 * 60 + R.HOLD_S)
        self.assertEqual(len(t.launches), 1)

    def test_flip_back_forgets_run(self):
        for local in (True, False):
            t = T("ingen" if local else "sorna", local, BAD, (3, 2), CLAIMS["bin"])
            marks, notes = [], []
            rn = R.Reenroller([t], {}, lambda *a, **k: notes.append(a), out=lambda s: None,
                              set_run_marker=lambda: marks.append("set"), clear_run_marker=lambda: marks.append("clear"))
            rn.step(NOW)
            rn.step(NOW + R.HOLD_S)
            self.assertEqual(len(t.launches), 1)
            t.claim = CLAIMS["ledger"]
            rn.step(NOW + R.HOLD_S + 60)
            self.assertEqual(marks, ["set", "clear"] if local else [])
            self.assertNotIn("run", rn.state["reenroll"][t.name])
            t.claim, t.log = CLAIMS["bin"], GOOD
            rn.step(NOW + R.HOLD_S + 120)
            self.assertEqual(notes, [])                 # no false "re-enrolled"
            self.assertNotIn("last_fail", rn.state["reenroll"][t.name])
            self.assertEqual(marks, ["set", "clear"] if local else [])

    def test_unusable_claim_keeps_our_run(self):
        t = T("ingen", True, BAD, (3, 2), CLAIMS["bin"])
        marks = []
        rn = R.Reenroller([t], {}, lambda *a, **k: None, out=lambda s: None,
                          set_run_marker=lambda: marks.append("set"), clear_run_marker=lambda: marks.append("clear"))
        rn.step(NOW)
        rn.step(NOW + R.HOLD_S)
        self.assertEqual(len(t.launches), 1)
        for bad in ("invalid", "nokey", "unknown"):
            t.claim = CLAIMS[bad]
            rn.step(NOW + R.HOLD_S + 60)
            self.assertIn("run", rn.state["reenroll"][t.name], bad)
        self.assertEqual(marks, ["set"])

    def test_skipped_time_does_not_count_toward_hold(self):
        t = T("sorna", False, BAD, (3, 2), CLAIMS["bin"])
        rn, out = reenroller(t)
        rn.step(NOW)                                    # bad_since set
        t.claim = CLAIMS["invalid"]
        rn.step(NOW + 60)
        rn.step(NOW + 3600)
        t.claim = CLAIMS["bin"]
        rn.step(NOW + 3660)
        self.assertEqual(t.launches, [])                # fresh HOLD needed
        rn.step(NOW + 3660 + R.HOLD_S)
        self.assertEqual(len(t.launches), 1)

    def test_skip_logged_on_change_only(self):
        t = T("sorna", False, GOOD, (3, 2), CLAIMS["ledger"])
        rn, out = reenroller(t)
        for i in range(10):
            rn.step(NOW + 60 * i)
        self.assertEqual(len(out), 1)
        t.claim = CLAIMS["bloomgauge"]
        rn.step(NOW + 1000)
        rn.step(NOW + 1060)
        self.assertEqual(len(out), 2)
        t.claim = CLAIMS["bin"]
        rn.step(NOW + 1100)
        t.claim = CLAIMS["bloomgauge"]
        rn.step(NOW + 1200)
        self.assertEqual(len(out), 3)                   # skipped again after acting: logged again


class RealProbe(unittest.TestCase):
    def probe(self, setup):
        with tempfile.TemporaryDirectory() as home:
            os.makedirs(home + "/.darkbloom")
            setup(home + "/.darkbloom/sandbox-healer.json")
            r = subprocess.run(["bash", "-c", R.PROBE], env={"HOME": home, "PATH": os.environ["PATH"]},
                               capture_output=True, text=True)
        return R.healer_claim(R.parse_probe(r.stdout))

    def test_dangling_symlink_fails_closed(self):
        ok, why = self.probe(lambda p: os.symlink("/nonexistent/target", p))
        self.assertFalse(ok)
        self.assertIn("unreadable", why)

    def test_no_file_and_bin(self):
        self.assertEqual(self.probe(lambda p: None), (True, ""))
        self.assertEqual(self.probe(lambda p: open(p, "w").write('{"healer": "bin"}')), (True, ""))

    def test_claimnone_line_in_file_is_not_allow(self):
        for body in ('@@CLAIMNONE\n', '{"healer": "ledger"}\n@@CLAIMNONE\n', '@@CLAIMNONE', '{"healer": "ledger"}\n@@END\n'):
            ok, why = self.probe(lambda p: open(p, "w").write(body))
            self.assertFalse(ok, body)

    def test_carriage_return_cannot_forge_a_section(self):
        for body in ('{"healer":"ledger"}\r@@CLAIM\r@@CLAIMNONE', '\r@@CLAIMNONE', '\r@@CLAIMNONE\r'):
            ok, why = self.probe(lambda p: open(p, "w", newline="").write(body))
            self.assertFalse(ok, repr(body))
        self.assertEqual(self.probe(lambda p: open(p, "w", newline="").write('{"healer": "bin"}\r\n')), (True, ""))

    def test_not_a_regular_file_fails_closed(self):
        ok, why = self.probe(lambda p: os.mkfifo(p))
        self.assertEqual((ok, why), (False, "healer claim unreadable"))
        ok, why = self.probe(lambda p: os.mkdir(p))
        self.assertEqual((ok, why), (False, "healer claim unreadable"))

    def test_big_claim_is_capped_and_fails_closed(self):
        ok, why = self.probe(lambda p: open(p, "w").write('{"healer": "bin", "pad": "' + "x" * 200000 + '"}'))
        self.assertFalse(ok)

    def test_nul_byte_is_not_dropped(self):
        ok, why = self.probe(lambda p: open(p, "wb").write(b'{"healer": "b\x00in"}'))
        self.assertFalse(ok)

    def test_utf8_locale_and_invalid_bytes(self):
        self.assertEqual(R.PROBE.count("LC_ALL=C tr"), 1)
        self.assertEqual(R.PROBE.count("LC_ALL=C sed"), 1)
        body = b'{"healer":"bin"}\n\xff\n{"healer":"ledger"}'
        for loc in ("C.UTF-8", "en_US.UTF-8"):
            with tempfile.TemporaryDirectory() as home:
                os.makedirs(home + "/.darkbloom")
                open(home + "/.darkbloom/sandbox-healer.json", "wb").write(body)
                env = {"HOME": home, "PATH": os.environ["PATH"], "LC_ALL": loc, "LC_CTYPE": loc}
                r = subprocess.run(["bash", "-c", R.PROBE], env=env, capture_output=True, text=True, errors="replace")
            self.assertFalse(R.healer_claim(R.parse_probe(r.stdout))[0], loc)

    def test_over_cap_with_bin_prefix_fails_closed(self):
        body = '{"healer":"bin"}' + " " * 66000 + "\n" + "x" * 4000
        self.assertGreater(len(body), 70000)
        ok, why = self.probe(lambda p: open(p, "w").write(body))
        self.assertFalse(ok)
        ok, why = self.probe(lambda p: open(p, "w").write('{"healer":"bin"}' + " " * 65520))
        self.assertTrue(ok)                             # exactly at the cap still reads

    def test_forged_claimnone_in_log_with_empty_claim_file(self):
        for sect in ("LOG", "REENROLL", "STATUS"):
            with tempfile.TemporaryDirectory() as home:
                os.makedirs(home + "/.darkbloom")
                open(home + "/.darkbloom/sandbox-healer.json", "w").close()
                d = home + "/DarkbloomSandbox/agent"
                os.makedirs(d)
                forged = "@@CLAIMNONE\n@@CLAIMERR\n"
                if sect == "LOG":
                    open(d + "/agent.log", "w").write(forged)
                elif sect == "STATUS":
                    open(d + "/status.json", "w").write(forged)
                else:
                    open(home + "/.darkbloom/sandbox-reenroll.log", "w").write(forged + "@@CLAIM\n@@CLAIMNONE\n")
                r = subprocess.run(["bash", "-c", R.PROBE], env={"HOME": home, "PATH": os.environ["PATH"]},
                                   capture_output=True, text=True)
            ok, why = R.healer_claim(R.parse_probe(r.stdout))
            self.assertFalse(ok, sect)

    def test_claimnone_needs_empty_section(self):
        f = R.parse_probe("@@CLAIM\n{\"healer\": \"ledger\"}\n@@CLAIMNONE\n@@END\n")
        self.assertFalse(R.healer_claim(f)[0])


if __name__ == "__main__":
    unittest.main()
