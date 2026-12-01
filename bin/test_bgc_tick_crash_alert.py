"""Reload alerts name a Metal shared-event crash loop instead of blaming memory (bloomgauge_tick.metal_crashes /
reload_alert)."""
from datetime import datetime

import bloomgauge_tick as T

FATAL = "MLX/ErrorHandler.swift:345: Fatal error: [Event::Event] Failed to create Metal shared event. at mlx-swift"


def _ts(s):
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S%z").timestamp()


def _log(tmp_path, lines):
    p = tmp_path / "provider.log"
    p.write_text("\n".join(lines) + "\n")
    return str(p)


def test_counts_each_fatal_at_the_last_timestamp_before_it(tmp_path):
    path = _log(tmp_path, [
        "2026-12-01T00:10:00-0800 INFO Server started",
        FATAL,
        "2026-12-01T00:30:00-0800 INFO Server started",
        "2026-12-01T00:30:05-0800 INFO loading model",
        FATAL,
        "2026-12-01T01:00:00-0800 INFO Server started",
    ])
    assert T.metal_crashes(path, now=_ts("2026-12-01T01:05:00-0800")) == 2


def test_old_crashes_and_untimed_ones_do_not_count(tmp_path):
    path = _log(tmp_path, [
        FATAL,                                        # no timestamp before it in the tail
        "2026-11-30T12:00:00-0800 INFO Server started",
        FATAL,                                        # 13 h before now
        "2026-12-01T00:30:00-0800 INFO Server started",
        FATAL,
    ])
    assert T.metal_crashes(path, now=_ts("2026-12-01T01:05:00-0800")) == 1


def test_unreadable_log_counts_nothing(tmp_path):
    assert T.metal_crashes(str(tmp_path / "missing.log"), now=0) == 0


def test_only_the_tail_is_read(tmp_path):
    old = ["2026-12-01T00:10:00-0800 INFO Server started", FATAL]
    pad = ["2026-12-01T00:20:00-0800 INFO " + "x" * 200] * 50
    path = _log(tmp_path, old + pad + ["2026-12-01T00:40:00-0800 INFO Server started", FATAL])
    assert T.metal_crashes(path, now=_ts("2026-12-01T01:00:00-0800"), tail=2000) == 1
    assert T.metal_crashes(path, now=_ts("2026-12-01T01:00:00-0800")) == 2


def test_a_crash_loop_says_reboot_not_memory():
    cap = T.reload_alert("cap", "qwen3.6", 3)
    failed = T.reload_alert("failed", "qwen3.6", 2, err="HTTP 500")
    for msg in (cap, failed):
        assert "crashed" in msg and "reboot this Mac" in msg and "Memory is not the cause" in msg
        assert "memory-hungry" not in msg
    assert "3 times" in cap and "HTTP 500" in failed


def test_without_a_crash_loop_the_texts_are_unchanged():
    assert T.reload_alert("cap", "m", 1) == (
        "m is still not loaded on this Mac after the daily reloads. "
        "Close memory-hungry apps on it, then check `darkbloom status`")
    assert T.reload_alert("failed", "m", 0, err="e", per_day=4) == (
        "the queue could not reload m on this Mac (e). It retries after 15 min, at most 4 times a day")
