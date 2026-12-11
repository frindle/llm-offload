"""Per-row wall cap (job["max_wall_s"]) through the existing force-stop path. Fake rows; no process is signalled."""
import importlib.machinery
import importlib.util
import os
from datetime import datetime, timezone
from pathlib import Path

os.environ["DISPATCH_VERIFY_SANDBOX"] = "1"
os.environ["OLLAMA_QUEUE_NO_NOTIFY"] = "1"
_ld = importlib.machinery.SourceFileLoader("oq_wallcap", str(Path(__file__).parent / "ollama-queue.py"))
q = importlib.util.module_from_spec(importlib.util.spec_from_loader("oq_wallcap", _ld))
_ld.exec_module(q)

T0 = 1_800_000_000.0
LAUNCHED = datetime.fromtimestamp(T0, timezone.utc).isoformat()


def row(label="plain-x", **kw):
    return dict({"id": "j", "label": label, "status": "running", "pid": 4242, "launched_at": LAUNCHED}, **kw)


def tick(jobs, now, monkeypatch):
    sent = []
    monkeypatch.setattr(q, "_sigterm_for_stop", lambda j, pid: sent.append(pid))
    changed = q.bench_wall_cap_tick({"jobs": jobs}, now=now)
    return changed, sent


def test_over_cap_row_is_stopped_with_the_wall_cap_reason(monkeypatch):
    j = row(max_wall_s=600)
    changed, sent = tick([j], T0 + 601, monkeypatch)
    assert changed and sent == [4242] and j["force_stop"] and j["wall_cap"]
    assert q.force_stop_terminal_reason(j) == q.BENCH_WALL_CAP_REASON


def test_under_cap_row_is_untouched(monkeypatch):
    j = row(max_wall_s=600)
    changed, sent = tick([j], T0 + 599, monkeypatch)
    assert not changed and sent == [] and "force_stop" not in j


def test_row_with_no_cap_is_never_stopped(monkeypatch):
    plain, bench_nocap = row(), row(label="bakeoff-x")
    for j in (plain, bench_nocap, row(max_wall_s=0), row(max_wall_s=None), row(max_wall_s=True)):
        changed, sent = tick([j], T0 + 10 ** 7, monkeypatch)
        assert not changed and sent == [], j


def test_bakeoff_launch_time_cap_still_works(monkeypatch):
    j = row(label="bakeoff-x", bench_wall_cap_s=1200)
    assert tick([j], T0 + 1201, monkeypatch)[0]


def test_a_cap_never_fires_on_a_row_that_is_not_running(monkeypatch):
    j = row(max_wall_s=1, status="pending")
    assert not tick([j], T0 + 999, monkeypatch)[0]
