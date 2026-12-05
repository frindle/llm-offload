"""Tests for bloom_pair_guard.py (pure decisions plus the guard with a fake solo). Run in claude-sandbox."""
import json, os, sys, tempfile
from pathlib import Path
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
home = tempfile.mkdtemp(prefix="bpg-")
os.environ["BPAIR_HOME"] = home
os.environ["BPAIR_CONFIG"] = home + "/none.json"
import bloom_pair as bp
import bloom_pair_guard as g
fails = []
def check(n, c, x=""):
    print(("ok   " if c else "FAIL ") + n + ("" if c else " " + str(x)))
    if not c: fails.append(n)

cfg = bp.load_config()
T = 100000.0
big = {"phase": "big", "since": T - 100}
dead = lambda pid: False
live = lambda pid: True
check("not paired: nothing", g.decide(cfg, {"phase": "solo"}, None, T)[0] is None)
check("healthy lease: nothing", g.decide(cfg, big, {"heartbeat": T - 10, "daemon_pid": 1}, T, dead)[0] is None)
check("stale heartbeat + dead pid: solo", g.decide(cfg, big, {"heartbeat": T - 700, "daemon_pid": 1}, T, dead)[0] == "solo")
check("stale heartbeat + live pid: wait", g.decide(cfg, big, {"heartbeat": T - 700, "daemon_pid": 1}, T, live)[0] is None)
check("over the window: solo even if alive", g.decide(cfg, {"phase": "big", "since": T - 8000}, {"heartbeat": T, "daemon_pid": 1}, T, live)[0] == "solo")
check("manual pair left alone", g.decide(cfg, {"phase": "big", "since": T - 99999}, None, T)[0] is None)
cfg2 = dict(cfg, manual_max_window_s=3600)
check("manual pair with a window: solo", g.decide(cfg2, {"phase": "big", "since": T - 5000}, None, T)[0] == "solo")
check("broken: retry hand-back", g.decide(cfg, {"phase": "broken"}, None, T)[0] == "solo")

calls = []
def fake_solo(c, apply, why):
    calls.append((apply, why)); return {"ok": True}
bp.state_save({"phase": "big", "since": T - 100})
bp.lease_save({"heartbeat": T - 900, "daemon_pid": 99999999})
r = g.guard(now=T, cfg=cfg, mode="off", solo=fake_solo)
check("mode off: no action", r["action"] is None and not calls)
r = g.guard(now=T, cfg=cfg, mode="shadow", solo=fake_solo)
check("shadow: logs, no action", r["action"] == "solo" and not calls and "SHADOW" in Path(home, "bloom-pair.log").read_text())
r = g.guard(now=T, cfg=cfg, mode="on", solo=fake_solo)
check("on: goes solo with cause deadman and clears the lease", calls and calls[0][0] is True and r["cause"] == "deadman" and bp.lease_load() is None, r)
os.environ["QUEUE_CLUSTER_CONTROL"] = "on"
check("mode env", bp.control_mode() == "on")
Path(home, "cluster-control.off").write_text("")
check("kill file wins", bp.control_mode() == "off")
Path(home, "cluster-control.off").unlink(); del os.environ["QUEUE_CLUSTER_CONTROL"]
check("default off", bp.control_mode() == "off")
Path(home, "cluster-control.mode").write_text("shadow # note\n")
check("mode file", bp.control_mode() == "shadow")

# ---- cluster_status exit-code map and solo_steps (fake ssh; never real ssh or darkbloom)
fake = Path(home, "fakessh.sh")
fake.write_text("#!/bin/bash\ncat > \"$BPAIR_HOME/last-script.$$\"\nmac=\"$1\"\n"
                "cat \"$BPAIR_HOME/last-script.$$\" >> \"$BPAIR_HOME/ssh-scripts.log\"; rm -f \"$BPAIR_HOME/last-script.$$\"\n"
                "echo \"$FAKE_STATUS_OUT\"\necho \"__rc=${FAKE_STATUS_RC:-0}\"\n")
fake.chmod(0o755)
os.environ["BPAIR_SSH"] = str(fake)
mc = {"name": "sorna", "local": False}
for rc, want in [(0, "serving"), (3, "not_serving"), (4, "stopped"), (5, "other_mac_away"), (6, "not_paired"), (7, "pairing_unreadable")]:
    os.environ["FAKE_STATUS_RC"] = str(rc); os.environ["FAKE_STATUS_OUT"] = "plain text, not json"
    check("rc %d without JSON -> %s" % (rc, want), bp.cluster_status(mc)["state"] == want, bp.cluster_status(mc))
os.environ["FAKE_STATUS_RC"] = "1"
check("rc 1 without JSON stays unknown", bp.cluster_status(mc)["state"] == "unknown")
os.environ["FAKE_STATUS_RC"] = "3"; os.environ["FAKE_STATUS_OUT"] = json.dumps({"state": "loading"})
check("JSON state wins over the exit code", bp.cluster_status(mc)["state"] == "loading")
check("7 counts as paired", "pairing_unreadable" in bp.PAIRED_STATES and "not_paired" not in bp.PAIRED_STATES)
check("may_be_paired: unreachable is unknown (None)", bp.may_be_paired({"state": "unreachable"}) is None)
check("may_be_paired: unreadable status is unknown (None)", bp.may_be_paired({"state": "unknown", "_rc": 1}) is None)
check("may_be_paired: not_paired is False", bp.may_be_paired({"state": "not_paired", "_rc": 6}) is False)
check("may_be_paired: JSON unknown with exit 3 (reloading) is True", bp.may_be_paired({"state": "unknown", "_rc": 3}) is True)
check("may_be_paired: 7 is True", bp.may_be_paired({"state": "pairing_unreadable", "_rc": 7}) is True)
os.environ["FAKE_STATUS_RC"] = "3"; os.environ["FAKE_STATUS_OUT"] = "plain text, not json"
check("wait: exit 3 without JSON does not fail fast", not bp.wait_fails_fast(bp.cluster_status(mc)))
os.environ["FAKE_STATUS_OUT"] = json.dumps({"state": "not_serving"})
check("wait: JSON not_serving still fails fast", bp.wait_fails_fast(bp.cluster_status(mc)))
os.environ["FAKE_STATUS_RC"] = "4"; os.environ["FAKE_STATUS_OUT"] = "plain text, not json"
check("wait: exit 4 without JSON (stopped) fails fast", bp.wait_fails_fast(bp.cluster_status(mc)))

import subprocess as _sp
ssh_log = Path(home, "ssh-scripts.log")
def solo_local_stops(state_rc, state_out="not json", kind="big", enrolled=False):
    ssh_log.write_text("")
    os.environ["FAKE_STATUS_RC"] = str(state_rc); os.environ["FAKE_STATUS_OUT"] = state_out
    scfg = dict(cfg)
    orig = (bp.managers_on, bp.api_clear, bp.autopilot_enrolled)
    bp.autopilot_enrolled = lambda m: enrolled            # the fake ssh answers every call with the status
    hooks = dict(bp.DOWN_HOOKS); bp.DOWN_HOOKS.clear()   # the exo hook would run a real script
    bp.managers_on = lambda c, st: []
    bp.api_clear = lambda: None
    try:
        bp.solo_steps(scfg, {"kind": kind, "phase": "big"}, "test")
    finally:
        bp.managers_on, bp.api_clear, bp.autopilot_enrolled = orig; bp.DOWN_HOOKS.update(hooks)
    return ssh_log.read_text().count("cluster stop --local-only")
for rc, state, expect in [(0, "serving", True), (3, "not_serving", True), (5, "other_mac_away", True), (7, "pairing_unreadable", True),
                          (4, "stopped", False), (6, "not_paired", False)]:
    n = solo_local_stops(rc)
    check("solo_steps: %s -> --local-only %s" % (state, "runs" if expect else "skipped"), (n > 0) == expect, n)
check("solo_steps: JSON loading still runs --local-only", solo_local_stops(3, json.dumps({"state": "loading"})) > 0)
check("solo_steps: JSON unknown with exit 3 (reloading) runs --local-only", solo_local_stops(3, json.dumps({"state": "unknown"})) > 0)
check("solo_steps: JSON unknown with exit 1 skips --local-only", solo_local_stops(1, json.dumps({"state": "unknown"})) == 0)
check("solo_steps: huge pairing never runs cluster stop", solo_local_stops(7, kind="huge") == 0)
for _enr in (True, None):
    ssh_log.write_text("")
    check("solo_steps: enrolled/unknown Autopilot (%s) runs no cluster stop at all" % _enr,
          solo_local_stops(0, enrolled=_enr) == 0 and "cluster stop" not in ssh_log.read_text())
for k in ("FAKE_STATUS_RC", "FAKE_STATUS_OUT"): os.environ.pop(k, None)
print("FAILED: %s" % fails if fails else "all passed"); sys.exit(1 if fails else 0)
