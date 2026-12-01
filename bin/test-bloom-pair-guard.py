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
print("FAILED: %s" % fails if fails else "all passed"); sys.exit(1 if fails else 0)
