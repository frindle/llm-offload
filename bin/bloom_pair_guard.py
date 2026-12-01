#!/usr/bin/env python3
"""Deadman guard for the Studio pair (modeled on bloomgauge_lease_guard.py).

If the queue took the pair (lease file ~/.ollama-dispatch/cluster-lease.json) and then died or stalled, the two
Studios would stay paired with BloomGauge's Manager off. This runs every few minutes (LaunchAgent
com.example.bloom-pair-guard, NOT loaded by default) and takes the pair down the same way `bloom-mode solo` does when:
  * the lease heartbeat is older than lease_ttl_s AND its daemon_pid is not alive, or
  * the pair has been up longer than max_window_s (the lease's own, else the config's), or
  * bloom-mode left the Macs 'broken' (a failed hand-back): the hand-back is retried.
A pair started by hand (`bloom-mode big --apply`, no lease) is left alone unless "manual_max_window_s" is set in
cluster.json. Mode file cluster-control.mode: off = does nothing; shadow = logs what it would do; on = acts.
Nothing runs on this Mac but ssh to the Studios (through bloom_pair). Run: python3 bloom_pair_guard.py -> prints the decision as JSON."""
import json
import sys
import time
from pathlib import Path

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
import bloom_pair as bp  # noqa: E402
from bloomgauge_lease_guard import pid_alive  # noqa: E402


def decide(cfg, s, lease, now, alive=pid_alive):
    """PURE. -> (action, reason): ('solo', why) or (None, why-not)."""
    L = cfg["lease"]
    phase = s.get("phase")
    if phase == "broken":
        return "solo", "broken: retry the hand-back"
    if phase not in bp.PAIRED_PHASES:
        return None, "not paired (%s)" % phase
    since = float(s.get("since") or now)
    if lease:
        hb = float(lease.get("heartbeat") or lease.get("since") or 0)
        win = float(lease.get("max_window_s") or L["max_window_s"])
        if now - since > win:
            return "solo", "deadman: paired %.0f s, over the %.0f s window" % (now - since, win)
        if now - hb > float(L["lease_ttl_s"]) and not alive(lease.get("daemon_pid")):
            return "solo", "deadman: heartbeat %.0f s old and the queue daemon is gone" % (now - hb)
        return None, "lease healthy"
    mw = float(cfg.get("manual_max_window_s") or 0)
    if mw and now - since > mw:
        return "solo", "deadman: manual pair over %.0f s" % mw
    return None, "manual pair, no lease"


def guard(now=None, cfg=None, mode=None, alive=pid_alive, solo=None):
    now = bp.now() if now is None else now
    cfg = cfg or bp.load_config()
    mode = mode or bp.control_mode()
    if mode == "off":
        return {"mode": mode, "action": None, "reason": "mode off"}
    s, lease = bp.state_load(), bp.lease_load()
    action, why = decide(cfg, s, lease, now, alive)
    d = {"mode": mode, "action": action, "reason": why, "cause": "deadman" if action else None}
    if action is None:
        return d
    if mode == "shadow":
        bp.log("SHADOW guard: would go solo", reason=why)
        return d
    if bp.lock_busy():
        d["action"], d["reason"] = None, "a bloom-mode run holds the lock; waiting"
        return d
    bp.log("guard: going solo", reason=why, cause="deadman")
    r = (solo or bp.do_solo)(cfg, True, "guard: " + why)
    if r.get("ok"):
        bp.lease_clear()
    d["result"] = {"ok": r.get("ok"), "error": r.get("error")}
    return d


if __name__ == "__main__":
    print(json.dumps(guard(), sort_keys=True))
