#!/usr/bin/env python3
"""Synthetic: Claude API runs through the queue (admission, progress, log, job rows, read-only actions, providers
tables). No network, fake names only. Run: python3 tests/test-api-calls-jobs.py   (or pytest)"""
import importlib.util, json, os, sys, tempfile, threading, time
from importlib.machinery import SourceFileLoader
from pathlib import Path

SRC = Path(os.environ.get("DASHBOARD_SRC") or Path(__file__).resolve().parent.parent / "src")
sys.path.insert(0, str(SRC))
import providers  # noqa: E402

REAL_HOME = os.environ["HOME"]
T = time.mktime((2026, 12, 15, 12, 0, 0, 0, 0, -1))       # local noon, mid-month
SECRET = "SECRET-TEXT-DO-NOT-KEEP"
_M = []


def api():
    """The queue API module, loaded once under a throwaway HOME."""
    if not _M:
        home = tempfile.mkdtemp(prefix="api-jobs-")
        os.environ["HOME"] = home
        os.symlink(os.environ.get("OLLAMA_PIPELINE_BIN", str(Path(REAL_HOME) / "bin")), os.path.join(home, "bin"))
        ld = SourceFileLoader("qapi_apijobs", str(SRC / "ollama-queue-api.py"))
        m = importlib.util.module_from_spec(importlib.util.spec_from_loader("qapi_apijobs", ld))
        ld.exec_module(m)
        _M.append(m)
    return _M[0]


def cid(i):
    return "ca-2026121512%04d-1" % i


def tmp_path():
    return Path(tempfile.mkdtemp(prefix="api-jobs-ev-")) / "api-calls.jsonl"


def lines_of(path):
    return path.read_text().splitlines() if path.exists() else []


def seed(path, evs):
    path.write_text("".join(json.dumps(e) + "\n" for e in evs))


def start(i, t=T - 60, **kw):
    return dict({"id": cid(i), "state": "running", "t": t, "name": "run-a", "model": "model-x"}, **kw)


def admit(m, path, i, **kw):
    body = dict({"event": "admit", "id": cid(i), "name": "run-a", "model": "model-x", "budget_usd": 2,
                 "cap_usd": 200, "month_spent_usd": 0}, **kw)
    ans, why = m._api_calls_admit(body, now=T, path=path, max_running=kw.pop("max_running", 2))
    assert why is None, why
    return ans


# ----------------------------------------------------------------------------------------------- admission
def test_admit_wait_refuse_rules():
    m = api()
    p = tmp_path()
    a = admit(m, p, 1)
    assert a["decision"] == "admit" and a["running"] == 0 and a["max_running"] == 2 and a["why"]
    fold = m._api_calls_fold(lines_of(p), T)
    assert fold[cid(1)]["state"] == "running" and fold[cid(1)]["name"] == "run-a"      # the start event is in
    assert admit(m, p, 2)["decision"] == "admit"
    w = admit(m, p, 3)
    assert w["decision"] == "wait" and w["running"] == 2
    assert cid(3) not in m._api_calls_fold(lines_of(p), T)                              # a wait records nothing
    seed(p, [start(4, t=T - 5 * 3600), start(5, t=T - 5 * 3600)])                       # stale: the fold calls them lost
    assert admit(m, p, 6)["decision"] == "admit"
    seed(p, [start(7), dict(start(8), state="done", t=T - 30, cost_usd=1)])             # a finished run frees its slot
    assert admit(m, p, 9)["running"] == 1


def test_refuse_uses_larger_spend():
    m = api()
    p = tmp_path()
    r = admit(m, p, 1, month_spent_usd=199, budget_usd=2)                               # the Mac ledger says 199
    assert r["decision"] == "refuse" and "cap" in r["why"]
    assert m._api_calls_fold(lines_of(p), T)[cid(1)]["state"] == "refused"
    assert admit(m, p, 2, month_spent_usd=100, budget_usd=2)["decision"] == "admit"
    seed(p, [dict(start(3), state="done", cost_usd=150, t=T - 100)])                    # the queue's own fold says 150
    assert admit(m, p, 4, month_spent_usd=0, budget_usd=60)["decision"] == "refuse"
    assert admit(m, p, 5, month_spent_usd=0, budget_usd=50)["decision"] == "admit"      # exactly at the cap is fine
    full = tmp_path()
    seed(full, [start(1), start(2)])
    assert admit(m, full, 3, month_spent_usd=199, budget_usd=5)["decision"] == "refuse"  # refuse beats wait


def test_slot_race_last_slot():
    m = api()
    for n in range(15):
        p = tmp_path()
        seed(p, [start(1)])
        out, gate = [], threading.Barrier(2)

        def go(i):
            gate.wait()
            out.append(m._api_calls_admit({"event": "admit", "id": cid(i), "budget_usd": 1, "cap_usd": 100},
                                          now=T, path=p, max_running=2)[0]["decision"])
        ts = [threading.Thread(target=go, args=(i,)) for i in (10, 11)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        assert sorted(out) == ["admit", "wait"], out
        assert sum(1 for c in m._api_calls_fold(lines_of(p), T).values() if c["state"] == "running") == 2


def test_admit_bad_body():
    m = api()
    assert m._api_calls_admit({"event": "admit", "id": "x"}, now=T, path=tmp_path())[0] is None
    assert m._api_calls_admit([], now=T, path=tmp_path())[0] is None


def test_max_running_env():
    m = api()
    old = os.environ.get("CLAUDE_API_MAX_RUNNING")
    try:
        os.environ.pop("CLAUDE_API_MAX_RUNNING", None)
        assert m._api_max_running() == 3
        os.environ["CLAUDE_API_MAX_RUNNING"] = "5"
        assert m._api_max_running() == 5
        os.environ["CLAUDE_API_MAX_RUNNING"] = "junk"
        assert m._api_max_running() == 3
    finally:
        os.environ.pop("CLAUDE_API_MAX_RUNNING", None)
        if old is not None:
            os.environ["CLAUDE_API_MAX_RUNNING"] = old


# ------------------------------------------------------------------------------------------------ progress
def test_progress_drops_unknown_and_text_keys():
    m = api()
    ev, why = m._api_call_event({"id": cid(1), "event": "progress", "turns": 3, "tokens": 900, "tool_uses": 2,
                                 "elapsed_s": 45, "name": SECRET, "text": SECRET, "result": SECRET, "message": SECRET,
                                 "cost_usd": 5, "model": SECRET, "input": {"x": SECRET}, "state": "done"}, now=T)
    assert ev == {"id": cid(1), "state": "running", "event": "progress", "t": T, "turns": 3, "tokens": 900,
                  "tool_uses": 2, "elapsed_s": 45}, ev
    ev, _ = m._api_call_event({"id": cid(1), "event": "progress", "turns": SECRET, "tokens": -1, "tool_uses": True}, now=T)
    assert ev == {"id": cid(1), "state": "running", "event": "progress", "t": T}


def test_progress_folds_latest_and_never_opens_a_run():
    m = api()
    prog = lambda i, t, **kw: dict({"id": cid(i), "state": "running", "event": "progress", "t": t}, **kw)
    ev = [prog(9, T - 100, turns=1), start(1), prog(1, T - 50, turns=2, tokens=100, tool_uses=1, elapsed_s=10),
          prog(1, T - 20, turns=5, tokens=700, tool_uses=3, elapsed_s=40)]
    fold = m._api_calls_fold([json.dumps(e) for e in ev], T)
    assert cid(9) not in fold
    c = fold[cid(1)]
    assert (c["turns"], c["tokens"], c["tool_uses"], c["elapsed_s"], c["state"]) == (5, 700, 3, 40, "running")
    done = ev + [dict(start(1), state="done", t=T - 10, cost_usd=1.5, turns=6)]
    assert m._api_calls_fold([json.dumps(e) for e in done], T)[cid(1)]["state"] == "done"


# ------------------------------------------------------------------------------------------------------ log
def log_events():
    return [json.dumps(e) for e in [
        {"id": cid(1), "state": "running", "event": "admit", "decision": "admit", "why": "slot free", "t": T - 100,
         "name": "run-a", "model": "model-x", "budget_usd": 2},
        start(1, t=T - 99, source="claude-api", budget_usd=2),
        {"id": cid(1), "state": "running", "event": "progress", "t": T - 60, "turns": 2, "tokens": 500, "tool_uses": 1,
         "elapsed_s": 30},
        {"id": cid(1), "state": "failed", "t": T - 10, "cost_usd": 0.4, "turns": 4, "input_tokens": 100,
         "output_tokens": 50, "cache_read_tokens": 10, "exit_code": 1, "error": SECRET, "name": "run-a"},
        {"id": cid(2), "state": "running", "t": T}]]


def test_log_text_only_listed_fields():
    m = api()
    text = m._api_call_log_text(log_events(), cid(1))
    rows = text.splitlines()
    assert [r.split()[1] for r in rows] == ["admit", "start", "progress", "end"], rows
    allowed = {"decision", "why", "turns", "tokens", "tool_uses", "elapsed_s", "cost", "exit"}
    for r in rows:
        parts = r.split()
        assert len(parts[0]) == 20 and parts[0].endswith("Z") and parts[0][10] == "T"
        keys = {x.split("=")[0] for x in parts[2:] if "=" in x}
        assert keys <= allowed, keys
    assert "decision=admit why=slot free" in rows[0]
    assert "turns=2 tool_uses=1 elapsed_s=30 tokens=500" in rows[2]
    assert "cost=0.4" in rows[3] and "exit=1" in rows[3] and "tokens=160" in rows[3]
    for bad in (SECRET, "run-a", "model-x", "claude-api"):
        assert bad not in text, bad
    assert m._api_call_log_text(log_events(), cid(77)) is None


class Stub:
    """A Handler with no socket: records answers; any queue-state write raises."""
    def __new__(cls, m, path="/", body=None):
        def inv(self):
            raise AssertionError("queue state touched")
        h = type("H", (m.Handler,), {
            "__init__": lambda self: None, "_standby_gate": lambda self: False, "_drain_gate": lambda self: False,
            "_require_write_auth": lambda self: True, "_invalidate_for_write": inv,
            "_json": lambda self, o, st=200: self.out.append((st, o)),
            "_text": lambda self, t, st=400: self.out.append((st, t)),
            "_read_json_body": lambda self: body})()
        h.out, h.path, h.headers = [], path, {"Content-Length": "10"}
        return h


def test_log_route_404_and_ok():
    m = api()
    p = tmp_path()
    seed(p, [json.loads(x) for x in log_events()])
    real = m._api_calls_path
    m._api_calls_path = lambda: p
    try:
        h = Stub(m)
        h._api_call_log(cid(1))
        assert h.out[0][0] == 200 and "admit" in h.out[0][1]
        for bad in (cid(5), "run-a", "ca-1-2", "..%2f..%2fetc", "ca-20261215120000-1x", "CA-20261215120000-1"):
            h = Stub(m)
            h._api_call_log(bad)
            assert h.out[0][0] == 404, bad
    finally:
        m._api_calls_path = real
    t = (SRC / "ollama-queue-api.py").read_text()
    assert 'r"^/api/api-calls/[^/?]+/log$"' in t and "def _api_call_log" in t


def test_post_routes_admit_and_progress():
    m = api()
    p = tmp_path()
    real = m._api_calls_path
    m._api_calls_path = lambda: p
    try:
        h = Stub(m, body={"event": "admit", "id": cid(1), "name": "run-a", "model": "model-x", "budget_usd": 1,
                          "cap_usd": 100, "month_spent_usd": 3})
        h._api_call_post()
        st, ans = h.out[0]
        assert st == 200 and set(ans) == {"decision", "why", "running", "max_running"} and ans["decision"] == "admit"
        h = Stub(m, body={"event": "progress", "id": cid(1), "turns": 2, "text": SECRET})
        h._api_call_post()
        assert h.out[0][0] == 200 and SECRET not in p.read_text()
        h = Stub(m, body={"event": "admit", "id": "x"})
        h._api_call_post()
        assert h.out[0][0] == 400
    finally:
        m._api_calls_path = real


# -------------------------------------------------------------------------------------------------- job rows
def test_job_rows_merged():
    m = api()
    evs = [start(i, t=T - 300 + i, name="run-%d" % i) for i in range(60)]
    evs.append(dict(start(60, t=T - 5, name="run-ok"), state="done", cost_usd=1.5, input_tokens=100, output_tokens=50,
                    turns=3))
    evs.append({"id": cid(61), "state": "refused", "t": T - 2, "name": "run-no", "model": "model-x"})
    evs.append(dict(start(62, t=T - 3 * 86400 * 30), name="old"))                      # not this month
    rows = m._api_job_rows([json.dumps(e) for e in evs], T)
    assert len(rows) == 50
    assert [r["started"] for r in rows] == sorted((r["started"] for r in rows), reverse=True)
    top = rows[0]
    assert top["id"] == "api:" + cid(61) and top["status"] == "refused" and top["source"] == "claude-api"
    ok = next(r for r in rows if r["id"] == "api:" + cid(60))
    assert (ok["label"], ok["lane"], ok["host"], ok["model"], ok["status"], ok["cost_usd"], ok["tokens"], ok["turns"]) == \
        ("run-ok", "claude-api", "mac", "model-x", "done", 1.5, 150, 3)
    assert ok["finished"] == T - 5 and ok["log_url"] == "/api/api-calls/%s/log" % cid(60)
    assert not any(r["label"] == "old" for r in rows)
    run = next(r for r in rows if r["id"] == "api:" + cid(59))
    assert run["status"] == "running" and run["finished"] is None
    t = (SRC / "ollama-queue-api.py").read_text()
    assert "_rows = list(_rows) + _api_job_rows_view()" in t


def test_page_hides_actions_and_opens_log_url():
    t = (SRC / "ollama-queue-api.py").read_text()
    assert "j.source === 'claude-api'" in t and "items.length = 0; primary = ''; actions = '';" in t
    assert "openLivelog(j.id, j.label, j.log_url)" in t and "loadLivelog(id, url)" in t
    assert "j.source !== 'claude-api'" in t                       # "clear finished" never targets these rows


# ------------------------------------------------------------------------------------------------ 409 actions
def test_actions_on_api_ids_refused_409():
    m = api()
    for method, path in (("POST", "/api/jobs/api:%s/kill" % cid(1)), ("POST", "/api/jobs/api:%s/stop" % cid(1)),
                         ("POST", "/api/jobs/api:%s/hold" % cid(1)), ("POST", "/api/jobs/api:%s/resume" % cid(1)),
                         ("POST", "/api/jobs/api:%s/promote" % cid(1)), ("POST", "/api/jobs/api:%s/run-now" % cid(1)),
                         ("POST", "/api/jobs/api:%s/resolve" % cid(1)), ("POST", "/api/jobs/api%%3A%s/kill" % cid(1)),
                         ("POST", "/api/runs/api:%s/clear" % cid(1)),
                         ("DELETE", "/api/jobs/api:%s" % cid(1)), ("DELETE", "/api/jobs/api:%s?force=1" % cid(1))):
        h = Stub(m, path)
        getattr(h, "do_" + method)()
        st, o = h.out[0]
        assert st == 409 and "not a queue job you can change" in o["error"], (path, st)
    for path, body in (("/api/jobs/move", {"id": "api:" + cid(1), "before_id": None}),
                       ("/api/jobs/move", {"id": "real1", "before_id": "api:" + cid(1)}),
                       ("/api/jobs/move-group", {"id": "api:" + cid(1)})):
        h = Stub(m, path, body)
        h._invalidate_for_write = lambda: None
        h.do_POST()
        assert h.out[0][0] == 409, (path, body)


# --------------------------------------------------------------------------------------------------- providers
LEDGER = "\n".join([
    "2026-12-01T10:00:00Z\tjob-1\tapp-a\t100\t50\t0.010000\tmodel-x\tprimary",
    "garbage line",
    "2026-12-01T10:01:00Z\tjob-2\tapp-a\t100\t50\tnot-a-number\tmodel-x\tprimary",
    "2026-12-01T10:02:00Z\tjob-3\tapp-b\t200\t70\t0.020000\tmodel-y\tshadow\tR",
    "not-a-time\tjob-4\tapp-a\t1\t1\t0.1\tm\tprimary",
    "2026-12-01T10:03:00Z\tjob-5\tapp-a\t1\t1",
    "2026-12-01T10:04:00Z\tjob-6\tapp-a\t-5\t1\t0.1\tm\tprimary",
    "2026-12-01T10:05:00Z\tjob-7\tapp-a\t1\t2\t0.030000"])


def test_paid_recent_skips_malformed():
    rows = providers.paid_recent(LEDGER)
    assert [r["job"] for r in rows] == ["job-7", "job-3", "job-1"]                    # newest first
    r3 = rows[1]
    assert (r3["time"], r3["app"], r3["in_tokens"], r3["out_tokens"], r3["cost_usd"], r3["model"], r3["role"],
            r3["reserved"]) == ("2026-12-01T10:02:00Z", "app-b", 200, 70, 0.02, "model-y", "shadow", True)
    assert rows[0]["model"] == "" and rows[0]["reserved"] is False
    many = "".join("2026-12-01T10:%02d:00Z\tj%d\ta\t1\t1\t0.1\tm\tprimary\n" % (i, i) for i in range(40))
    got = providers.paid_recent(many)
    assert len(got) == 15 and got[0]["job"] == "j39" and got[-1]["job"] == "j25"
    assert providers.paid_recent(None) == [] and providers.paid_recent("\x00\xff\n\t\t\n") == []


def test_paid_card_recent_table():
    paid = {"code_present": True, "key_present": True, "apps": ["app-a"], "model": "model-x", "shadow": "",
            "caps": [1.0, 10.0], "burn": {}, "recent": providers.paid_recent(LEDGER) + ["junk", None]}
    s = {"hosts": lambda: {"hosts": []}, "darkbloom": lambda: {}, "paid": lambda: paid, "api_calls": lambda: {}}
    card = next(p for p in providers.build(s, 1.0)["providers"] if p["id"] == "anthropic")
    rec = card["detail"]["recent"]
    assert [r["name"] for r in rec] == ["job-7", "job-3", "job-1"]
    assert [r["from"] for r in rec] == ["app-a", "app-b", "app-a"]
    assert rec[0]["log_url"] == "/api/jobs/job-7/livelog"
    assert card["status"] == "ready" and card["detail"]["fallback"]["key_present"] is True


def test_api_calls_card_recent_runs():
    runs = [{"id": cid(i), "state": "done", "name": "run-%d" % i, "model": "model-x", "started": T + i, "cost_usd": 0.5,
             "input_tokens": 10, "output_tokens": 20, "cache_read_tokens": 30} for i in range(20)]
    runs.append({"id": "odd-id-1", "state": "running", "name": "run-odd", "started": T + 100})
    src = {"month": {"calls": 21}, "today": {}, "running": [runs[-1]], "recent": runs[:-1]}
    s = {"hosts": lambda: {"hosts": []}, "darkbloom": lambda: {}, "paid": lambda: {}, "api_calls": lambda: src}
    card = next(p for p in providers.build(s, 1.0)["providers"] if p["id"] == "anthropic")
    rec = card["detail"]["recent"]
    assert len(rec) == 15 and rec[0]["name"] == "run-odd" and rec[0]["log_url"] is None
    assert rec[1]["name"] == "run-19" and rec[1]["from"] == "mac" and rec[1]["log_url"] == "/api/api-calls/%s/log" % cid(19)
    assert set(rec[1]) == {"started", "from", "name", "model", "status", "cost_usd", "log_url"}


def test_providers_page_uses_textcontent_only():
    h = providers.PAGE_HTML
    assert "recent calls" in h and "by caller" in h and "recent paid calls" not in h
    assert "innerHTML" not in h and "insertAdjacentHTML" not in h and "outerHTML" not in h


def test_paid_source_reads_ledger_tail():
    t = (SRC / "ollama-queue-api.py").read_text()
    assert "providers.paid_recent(" in t and '"recent": recent' in t


# ------------------------------------------------------------------------------------------ review fixes (round 1)
def test_month_spend_never_goes_backwards_on_progress():
    m = api()
    ev = [start(1, t=T - 900, month_spent_usd=10.0),
          start(2, t=T - 600, month_spent_usd=10.0),
          dict(start(1), state="done", t=T - 300, cost_usd=5, month_spent_usd=15.0),     # run 1 ends, ledger says 15
          {"id": cid(2), "state": "running", "event": "progress", "t": T - 10, "turns": 3}]
    s = m._api_calls_summary([json.dumps(e) for e in ev], now=T)
    assert s["month"]["spent_usd"] == 15.0, s["month"]                                  # run 2's older figure (10) loses
    f = m._api_calls_fold([json.dumps(e) for e in ev], T)
    assert f[cid(2)]["last_t"] == T - 600 and f[cid(2)]["seen_t"] == T - 10             # progress moves only seen_t


def test_stale_by_last_seen_with_heartbeat_and_resume():
    m = api()
    old = T - 4 * 3600
    beat = {"id": cid(1), "state": "running", "event": "progress", "turns": 2}
    ev = [start(1, t=old), dict(beat, t=T - 30),                                         # 4 h old but heard from 30 s ago
          start(2, t=T - 3000), dict(beat, id=cid(2), t=T - 2000),                       # silent for 33 min: lost
          start(3, t=T - 3000), dict(beat, id=cid(3), t=T - 2000), dict(beat, id=cid(3), t=T - 20)]   # resumed
    f = m._api_calls_fold([json.dumps(e) for e in ev], T)
    assert (f[cid(1)]["state"], f[cid(2)]["state"], f[cid(3)]["state"]) == ("running", "lost", "running")
    p = tmp_path()
    seed(p, ev[2:4])
    assert admit(m, p, 9, max_running=1)["decision"] == "admit"                           # the lost run holds no slot
    assert m._API_CALL_STALE_S == 600


def test_cap_counts_budgets_of_running_runs():
    m = api()
    p = tmp_path()
    seed(p, [start(1, budget_usd=60), start(2, budget_usd=60)])                           # 120 committed, none spent
    r = admit(m, p, 3, budget_usd=60, month_spent_usd=30, cap_usd=200, max_running=5)
    assert r["decision"] == "refuse" and "running budgets" in r["why"]                    # 30 + 120 + 60 > 200
    assert admit(m, p, 4, budget_usd=50, month_spent_usd=30, cap_usd=200, max_running=5)["decision"] == "admit"
    q = tmp_path()                                                                        # a lost run's budget is not held
    seed(q, [start(1, t=T - 5 * 3600, budget_usd=190)])
    assert admit(m, q, 2, budget_usd=5, month_spent_usd=0, cap_usd=200, max_running=5)["decision"] == "admit"


def test_page_main_table_only_recent_api_rows_never_attention():
    t = (SRC / "ollama-queue-api.py").read_text()
    assert "API_ROW_KEEP_S = 15 * 60" in t
    assert "j.status === 'running' || (j.finished != null && Date.now() / 1000 - j.finished <= API_ROW_KEEP_S)" in t
    assert "const kind = c.source === 'claude-api' ? null : jobAttentionKind(c);" in t
    assert "else if (kind) attnStats[kind]++; else if (c.source !== 'claude-api') activeJobs++;" in t


def test_every_api_row_log_open_passes_log_url():
    t = (SRC / "ollama-queue-api.py").read_text()
    assert t.count("openLivelog(j.id, j.label, j.log_url)") == 2                          # row click and the menu button
    assert "openLivelog(j.id, j.label);" not in t


if __name__ == "__main__":
    fails = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("ok  ", name)
            except Exception as e:  # noqa: BLE001
                fails += 1
                print("FAIL", name, type(e).__name__, e)
    sys.exit(1 if fails else 0)
