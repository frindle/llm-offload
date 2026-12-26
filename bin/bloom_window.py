"""Shared by the exo window (exo-window, mlx-dist) and the queue's BloomGauge control on Ingen.

window_open(): is an exo window opening, open or closing? Read from the window's own state files in the dispatch
dir (mlx-dist-state.json with mode "exo", exo-window-ingen.json), never from a flag the window must remember to
clear. While it is, bloomgauge_tick and bloomgauge_lease_guard change nothing on Ingen: the window holds the Manager
and Darkbloom there, and a model pick or reload by the queue would start Darkbloom under exo. Bounded: a state file
counts until its deadline + MARGIN_S (no deadline: MAX_S after it was last written), so one left by a crashed
window frees Ingen's control again. An mlx-dist-only window (Studios) leaves Ingen alone, so it does not count there.
studios=True asks for a Studio: then an mlx-dist window of any mode counts, and so does a pair of the Studios that is up,
switching or broken (bloom-pair.json; its own guard ends it).

ledger_change(): a window's own Manager change on a Mac, written to the queue's control ledger for it like the queue's own
write (attempt row, call, result row). bloomgauge_policy then matches the activity-log rows BloomGauge makes for it
to this attempt; unmatched, an agent's change reads as the owner's manual one and the queue yields for yield_s."""
import json
import os
import time
from pathlib import Path

MARGIN_S = 900.0     # the watcher's down can run this long past the deadline (restore polls, 2 tries per step)
MAX_S = 7800.0       # exo-window up --max-min default (130 min): bound for a state file with no usable deadline
STATE_FILES = (("mlx-dist-state.json", True), ("exo-window-ingen.json", False))   # (name, only when mode == "exo")


def window_open(now=None, home=None, studios=False):
    now = time.time() if now is None else now
    d = Path(home or os.environ.get("OLLAMA_DISPATCH_DIR") or Path.home() / ".ollama-dispatch")
    for name, exo_only in STATE_FILES:
        try:
            st = json.loads((d / name).read_text())
            mtime = (d / name).stat().st_mtime
        except (OSError, ValueError):
            continue
        if not isinstance(st, dict) or (exo_only and not studios and st.get("mode") != "exo"):
            continue
        try:
            end = float(st["deadline"])
        except (KeyError, TypeError, ValueError):
            end = mtime + MAX_S
        if now < end + MARGIN_S:
            return True
    if studios:
        try:
            pair = json.loads((d / "bloom-pair.json").read_text())
            return isinstance(pair, dict) and pair.get("phase") not in (None, "solo")
        except FileNotFoundError:
            return False
        except (OSError, ValueError):
            return True          # unreadable: a pair may be up, so leave the Studios alone
    return False


def ledger_change(want, call, mac=None):
    """Run call() (-> dict with ok, one Manager change on THIS Mac, or on the Mac named mac; want 'on' | 'off') between the
    queue's ledger rows for it. -> call()'s answer."""
    import bloomgauge_control as ctl
    lp = (ctl.studio_config(mac) if mac else ctl.config())["ledger_path"]
    act = "mgr_on" if want == "on" else "mgr_off"
    row = {"ts": time.time(), "phase": "attempt", "action": act, "model": None, "mode": "on", "cause": "exo-window",
           "reason": "exo window: Manager " + want}
    ctl._ledger_append(lp, row)
    r = call()
    ok = bool(r.get("ok"))
    ctl._ledger_append(lp, dict(row, phase="result", result="ok" if ok else "failed",
                                err=None if ok else str(r.get("refused") or "failed")[:120],
                                **({"op_id": r["op_id"]} if ok and want == "on" and r.get("op_id") else {})))
    return r
