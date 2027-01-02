"""Darkbloom crash-loop hold (2026-12-01): bloomgauge_tick.crash_loop_state + ollama-queue darkbloom_crash_wait.
Frozen log text, injected now / boot time; no Darkbloom, no network. Run on claude-sandbox:
    python3 -m pytest -q test_darkbloom_crash_hold.py"""
import importlib.util
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import bloomgauge_tick as T  # noqa: E402

os.environ["OLLAMA_QUEUE_NO_NOTIFY"] = "1"
_home = tempfile.mkdtemp(prefix="crashhold-home-")
os.environ["HOME"] = _home
os.makedirs(os.path.join(_home, ".darkbloom"))
_sp = importlib.util.spec_from_file_location("q_crashhold", HERE / "ollama-queue.py")
q = importlib.util.module_from_spec(_sp)
sys.modules["q_crashhold"] = q
_sp.loader.exec_module(q)

M = "qwen3.6-35b-a3b-vl-mtp-mxfp8"
FATAL = "MLX/ErrorHandler.swift:345: Fatal error: [Event::Event] Failed to create Metal shared event. at mlx-swift"


def ts(s):
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S%z").timestamp()


def up(t):
    return f"{t} info darkbloom-provider: [HummingbirdCore] Server started and listening on 127.0.0.1:8000"


def line(t):
    return f"{t} info darkbloom-provider: loading model"


NOW = ts("2026-12-01T03:00:00+0000")
BOOT = ts("2026-12-01T00:00:00+0000")
TWO = [up("2026-12-01T02:00:00+0000"), FATAL, line("2026-12-01T02:07:00+0000"), FATAL]   # 2 crashes, 02:07 newest


def log(tmp_path, lines):
    p = tmp_path / "provider.log"
    p.write_text("\n".join(lines) + "\n")
    return str(p)


def state(tmp_path, lines, now=NOW, boot=BOOT):
    return T.crash_loop_state(log(tmp_path, lines), now=now, boot=boot)


def view(**kw):
    v = {"cause": None, "hold": False, "at": NOW, "crash_loop": True, "crashes": 2, "last_crash": ts("2026-12-01T02:07:00+0000")}
    v.update(kw)
    return v


def test_off_by_default_even_when_looping(monkeypatch):
    assert q.DB_CRASH_HOLD is False
    assert q.darkbloom_crash_wait(M, NOW, view()) is None
    q._DB_VIEW.clear()
    q._DB_VIEW.update(view())
    assert q.darkbloom_launch_wait(M, NOW, ready=True) is None
    q._DB_VIEW.clear()


def test_one_crash_not_held(tmp_path):
    s = state(tmp_path, [up("2026-12-01T02:00:00+0000"), FATAL])
    assert s["crashes"] == 1 and s["crash_loop"] is False


def test_a_start_line_with_its_text_hidden_still_ends_the_loop(tmp_path):
    hidden = "2026-12-01T02:10:00+0000 info darkbloom-provider: [HummingbirdCore] darkbloom-provider: detail withheld (HummingbirdCore/Server.swift:247)"
    s = state(tmp_path, TWO + [hidden])                              # up 50 min since the last crash
    assert s["up_s"] == 50 * 60 and s["crash_loop"] is False


def test_two_crashes_held_and_note(tmp_path, monkeypatch):
    s = state(tmp_path, TWO)
    assert s["crashes"] == 2 and s["crash_loop"] is True and s["up_s"] is None
    monkeypatch.setattr(q, "DB_CRASH_HOLD", True)
    n = q.darkbloom_crash_wait(M, NOW, dict(view(), **s, at=NOW))
    assert n["code"] == "darkbloom-crash-loop" and n["waiting_on"]["kind"] == "infra"
    assert n["sentence"].startswith("INFRA WAIT: Darkbloom on this Mac is crash-looping (2 Metal crashes in 6 h, last ")
    assert f"jobs for {M} wait until it stays up 20 min or the Mac is rebooted; reboot this Mac" in n["sentence"]
    assert "darkbloom start" not in n["sentence"]
    assert q.darkbloom_crash_wait(M, NOW, view(at=NOW - q.DB_VIEW_FRESH_S - 1)) is None, "stale view"
    assert q.darkbloom_crash_wait(M, NOW, view(crash_loop=False)) is None
    q._DB_VIEW.clear()
    q._DB_VIEW.update(view())
    assert q.darkbloom_launch_wait(M, NOW, ready=True)["code"] == "darkbloom-crash-loop"
    q._DB_VIEW.clear()


def test_relaunch_still_inside_20_min_is_held(tmp_path):
    s = state(tmp_path, TWO + [up("2026-12-01T02:50:00+0000")])
    assert s["crash_loop"] is True and s["up_s"] == 600


def test_reboot_after_crashes_releases(tmp_path):
    s = state(tmp_path, TWO, boot=ts("2026-12-01T02:30:00+0000"))
    assert s["crashes"] == 2 and s["crash_loop"] is False


def test_20_min_stable_uptime_releases(tmp_path):
    s = state(tmp_path, TWO + [up("2026-12-01T02:39:00+0000")])
    assert s["up_s"] == 21 * 60 and s["crash_loop"] is False


def test_unreadable_log_and_unreadable_boot_fail_open(tmp_path, monkeypatch):
    s = T.crash_loop_state(str(tmp_path / "missing.log"), now=NOW, boot=BOOT)
    assert s["crash_loop"] is False and s["crashes"] == 0
    monkeypatch.setattr(T, "boot_time", lambda: None)
    assert T.crash_loop_state(log(tmp_path, TWO), now=NOW)["crash_loop"] is False
    monkeypatch.setattr(T, "_metal_scan", lambda *a, **k: 1 / 0)
    assert T.crash_loop_state(log(tmp_path, TWO), now=NOW, boot=BOOT)["crash_loop"] is False


def test_view_computed_where_the_log_is_and_travels_to_the_remote_queue(tmp_path, monkeypatch):
    monkeypatch.setattr(T, "boot_time", lambda: BOOT)
    v = q.darkbloom_view(NOW, log_path=log(tmp_path, TWO), slots_path=str(tmp_path / "none"))
    assert v["crash_loop"] is True and v["crashes"] == 2 and v["hold"] is False
    # the remote queue gets the agent's view dict as-is (only "at" is replaced by the receive time)
    monkeypatch.setattr(q.queue_config, "agent_get", lambda path, timeout=3: {"view": dict(v, at=1.0)})
    monkeypatch.setattr(q, "DB_CRASH_HOLD", True)
    rv = q._agent_darkbloom_view(NOW)
    assert rv["crash_loop"] is True and rv["crashes"] == 2 and rv["last_crash"] == v["last_crash"]
    assert q.darkbloom_crash_wait(M, NOW, rv)["code"] == "darkbloom-crash-loop"
    monkeypatch.setattr(q.queue_config, "agent_get", lambda path, timeout=3: None)
    assert q.darkbloom_crash_wait(M, NOW, q._agent_darkbloom_view(NOW)) is None, "agent down: fail-open"
