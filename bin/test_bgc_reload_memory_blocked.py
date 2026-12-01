"""2026-11-30: ingen sat with its selected model unloaded for 3 h (load refused: free == need, the
shortfall macOS file cache) while the queue held the lease with the Manager off. BloomGauge read the
model as served, so no pick was sent and nothing cleared the cache; a same-model pick is a no-op in
BloomGauge. From 20:15 every load then died silently (empty HTTP 500, BloomGauge reason 'not-loaded',
not 'memory'), about 2 GB short with apps open. The HELD step now sends its own 'reload' action (purge
+ one 1-token local request, which is what loads a model) after 60 s of an unloaded target, any reason,
with no add-on hold: retried after 15 min, 4 a day; a failed load alerts with the GB usable."""
import json
import subprocess

import pytest

import bloomgauge_control as C
import bloomgauge_policy as P
import bloomgauge_tick as T

BLOCKED_MC = {"currentModel": "m1", "servingModels": ["m1"], "providerControl": {"status": "running"},
              "readings": {"perModel": [{"model": "m1", "loaded": False, "reason": "memory", "needGB": 30.3, "freeGB": 30.3},
                                        {"model": "m2", "loaded": False, "reason": "other"},
                                        {"model": "m3", "loaded": True, "reason": "memory"}, "x", {"loaded": False}]}}
OFF = {"automatic": {"mode": "manual"}}
ACC = {"enabled": True, "keyPath": "/k"}
CFG = {"allow_picks": True, "yield_s": 7200}
BUD = {"picks_left": 2, "log_ok": True}


def view(**kw):
    v = P.read_view(BLOCKED_MC, OFF, ACC)
    v.update(kw)
    return v


def held(**kw):
    return dict({"state": "HELD", "since": 1.0, "target": "m1", "prior_manager_on": False}, **kw)


def test_read_view_maps_every_unloaded_model_to_its_reason():
    assert P.read_view(BLOCKED_MC, OFF, ACC)["unloaded"] == {"m1": "memory", "m2": "other"}
    silent = {"readings": {"perModel": [{"model": "m1", "loaded": False, "reason": "not-loaded"},
                                        {"model": "m2", "loaded": False}, {"model": "m4", "loaded": False, "reason": ""}]}}
    assert P.read_view(silent, OFF, ACC)["unloaded"] == {"m1": "not-loaded", "m2": "not-loaded", "m4": "not-loaded"}
    assert P.read_view({"readings": {"perModel": "bad"}}, {}, ACC)["unloaded"] == {}
    assert P.read_view(None, None, None)["unloaded"] == {}


def test_a_silent_failure_reloads_too():
    """2026-11-30 20:15 on: BloomGauge said 'not-loaded' (no error logged), never 'memory'."""
    work = {"busy": True, "target": "m1", "hold": False}
    v = view(unloaded={"m1": "not-loaded"})
    d, lease = P.busy_step(held(), v, work, 1000.0, CFG, BUD)
    assert d["reason"] == "held: target not loaded (not-loaded); reload after 60 s"
    d, _ = P.busy_step(lease, v, work, 1060.0, CFG, BUD)
    assert d == {"action": "reload", "model": "m1", "reason": "reload: target not loaded (not-loaded)"}
    # another selected model being unloaded does not reload the target
    d, lease = P.busy_step(held(blocked_since=0.0), view(unloaded={"m2": "memory"}), work, 5000.0, CFG, BUD)
    assert d["action"] == "none" and "blocked_since" not in lease


def test_first_sight_stamps_then_waits_then_reloads_after_a_minute():
    work = {"busy": True, "target": "m1", "hold": False}
    d, lease = P.busy_step(held(), view(), work, 1000.0, CFG, BUD)
    assert d["action"] == "none" and lease["blocked_since"] == 1000.0
    assert d["reason"] == "held: target not loaded (memory); reload after 60 s"
    d, lease = P.busy_step(lease, view(), work, 1000.0 + 59, CFG, BUD)
    assert d["action"] == "none" and lease["blocked_since"] == 1000.0
    d, lease = P.busy_step(lease, view(), work, 1000.0 + 60, CFG, BUD)
    assert d == {"action": "reload", "model": "m1", "reason": "reload: target not loaded (memory)"}
    assert lease["reloaded_at"] == 1060.0 and "picked" not in lease
    d, _ = P.busy_step(held(), view(), work, 1000.0, dict(CFG, reload_after_s=300), BUD)
    assert d["reason"].endswith("reload after 300 s")


def test_reload_guards_repeat_cap_switching_and_kill_switch():
    work = {"busy": True, "target": "m1", "hold": False}
    recent = held(blocked_since=0.0, reloaded_at=5000.0)
    d, _ = P.busy_step(recent, view(), work, 5000.0 + 899, CFG, BUD)
    assert d == {"action": "wait", "model": "m1", "reason": "reload: already sent in the last 15 min"}
    d, lease = P.busy_step(recent, view(), work, 5000.0 + 900, CFG, BUD)
    assert d["action"] == "reload" and lease["reloaded_at"] == 5900.0
    d, _ = P.busy_step(held(blocked_since=0.0), view(), work, 5000.0, CFG, dict(BUD, reloads_day=4))
    assert d == {"action": "wait", "model": "m1", "reason": "reload: 4 reloads in 24 h; alerting instead"}
    d, _ = P.busy_step(held(blocked_since=0.0), view(), work, 5000.0, dict(CFG, reloads_per_day=6), dict(BUD, reloads_day=4))
    assert d["action"] == "reload"
    d, _ = P.busy_step(held(blocked_since=0.0), view(switching=True), work, 5000.0, CFG, BUD)
    assert d == {"action": "wait", "model": "m1", "reason": "reload: BloomGauge is mid-change"}
    d, lease = P.busy_step(held(blocked_since=0.0), view(), work, 5000.0, dict(CFG, allow_reload=False), BUD)
    assert d == {"action": "none", "model": "m1", "reason": "held: target not loaded (memory); reload is off"}
    assert "reloaded_at" not in lease
    # the pick budget does not gate a reload; an ordinary pick keeps its hourly guard
    d, _ = P.busy_step(held(blocked_since=0.0), view(), work, 5000.0, CFG, dict(BUD, picks_left=0))
    assert d["action"] == "reload"
    d, _ = P._pick_step(held(picked="m1", picked_at=5000.0), {"switching": False}, "m1", 5000.0 + 900, BUD)
    assert d["reason"] == "pick: already sent for this model this hour"


def test_a_clock_jump_back_restamps():
    work = {"busy": True, "target": "m1", "hold": False}
    d, lease = P.busy_step(held(blocked_since=9000.0), view(), work, 5000.0, CFG, BUD)
    assert d["action"] == "none" and lease["blocked_since"] == 5000.0


def test_budget_counts_own_reload_attempts_in_24h():
    now = 200000.0
    rows = [{"ts": now - 100, "action": "reload", "phase": "attempt", "mode": "on"},
            {"ts": now - 100, "action": "reload", "phase": "result", "mode": "on", "result": "ok"},
            {"ts": now - 23 * 3600, "action": "reload", "phase": "attempt", "mode": "on"},
            {"ts": now - 25 * 3600, "action": "reload", "phase": "attempt", "mode": "on"},
            {"ts": now - 50, "action": "reload", "phase": "shadow", "mode": "shadow"},
            {"ts": now - 50, "action": "pick", "phase": "attempt", "mode": "on"}]
    b = P.budget(rows, [], now, {})
    assert b["reloads_day"] == 2


def test_no_reload_while_a_hold_is_live_or_unknown_or_picks_are_off():
    for hold in (True, None):
        d, lease = P.busy_step(held(blocked_since=0.0), view(), {"busy": True, "target": "m1", "hold": hold}, 5000.0, CFG, BUD)
        assert d["action"] == "none" and "blocked_since" not in lease
    d, _ = P.busy_step(held(blocked_since=0.0), view(), {"busy": True, "target": "m1"}, 5000.0, CFG, BUD)
    assert d["action"] == "none"
    d, _ = P.busy_step(held(blocked_since=0.0), view(), {"busy": True, "target": "m1", "hold": False}, 5000.0,
                       dict(CFG, allow_picks=False), BUD)
    assert d["action"] == "none"


def test_loaded_again_clears_the_stamp():
    d, lease = P.busy_step(held(blocked_since=10.0), view(unloaded={}), {"busy": True, "target": "m1", "hold": False},
                           5000.0, CFG, BUD)
    assert d["action"] == "none" and "blocked_since" not in lease


def test_addon_hold_live_reads_the_newest_hold_line(tmp_path):
    p = tmp_path / "provider.log"
    hold = '{"addon":"io.darkbloom.sandbox","lease_seconds":60,"operation":"addon_hold","state":"held","transition":"%s"}'
    p.write_text("noise\n" + hold % "begin" + "\nhash pass\n" + hold % "renewed" + "\n")
    assert T.addon_hold_live(str(p)) is True
    p.write_text(hold % "renewed" + "\n" + hold % "released" + "\n")
    assert T.addon_hold_live(str(p)) is False
    p.write_text(hold % "renewed" + "\nChecking for provider update...\nServer started and listening\n")
    assert T.addon_hold_live(str(p)) is False
    p.write_text("no holds here\n{not json\n")
    assert T.addon_hold_live(str(p)) is False
    assert T.addon_hold_live(str(tmp_path / "missing.log")) is None
    p.write_text("x" * 100 + "\n" + hold % "renewed" + "\n")
    assert T.addon_hold_live(str(p), tail=40) is False


STATUS_OK = """Model switch: serving; 0 unfinished request(s)
  Selection: m1
Warm models: none loaded
Live load memory: 28.0 GB usable now (no eviction)
Not loaded (loads on request): m0, m1
"""


class FakeRun:
    def __init__(self, status=STATUS_OK, fail=None):
        self.calls, self.status, self.fail = [], status, fail

    def __call__(self, cmd, capture_output=True, text=True, timeout=None):
        self.calls.append(list(cmd))
        rc = 1 if self.fail and self.fail in " ".join(cmd) else 0
        out = self.status if cmd[-1] == "status" else ""
        return subprocess.CompletedProcess(cmd, rc, out, "boom" if rc else "")


class FakePost:
    def __init__(self, code=200, detail=""):
        self.models, self.code, self.detail = [], code, detail

    def __call__(self, model):
        self.models.append(model)
        return self.code, self.detail


def test_reload_provider_purges_then_sends_one_request_never_switch_or_restart():
    run, post = FakeRun(), FakePost()
    detail = C.reload_provider("m1", run=run, darkbloom="/db", post=post)
    assert run.calls == [["/db", "status"], ["sudo", "-n", "/usr/sbin/purge"]]
    assert post.models == ["m1"]
    assert not any(w in c for c in run.calls for w in ("--force", "restart", "start", "switch"))
    assert detail == "file cache cleared; m1 loaded"


@pytest.mark.parametrize("code,detail,want", [
    (500, "", "(500); 28.0 GB usable; close apps"),
    (None, "URLError", "(URLError); 28.0 GB usable; close apps"),
    (None, "local API not configured", "(local API not configured); 28.0 GB usable"),
])
def test_a_failed_load_raises_with_the_room_left(code, detail, want):
    run, post = FakeRun(), FakePost(code, detail)
    with pytest.raises(RuntimeError) as e:
        C.reload_provider("m1", run=run, darkbloom="/db", post=post)
    assert want in str(e.value) and str(e.value).startswith("load failed after cache clear")
    assert run.calls[-1] == ["/db", "status"] and post.models == ["m1"]


def test_a_failed_load_without_a_status_still_raises():
    run = FakeRun(status=STATUS_OK.replace("Live load memory: 28.0 GB usable now (no eviction)\n", ""))
    with pytest.raises(RuntimeError) as e:
        C.reload_provider("m1", run=run, darkbloom="/db", post=FakePost(500))
    assert "GB usable" not in str(e.value) and "(500)" in str(e.value)


@pytest.mark.parametrize("status", [
    STATUS_OK.replace("Model switch: serving; 0", "Not serving: draining, 0 unfinished request(s)\nModel switch: serving; 0"),
    STATUS_OK.replace("0 unfinished", "1 unfinished"),
    STATUS_OK.replace("Model switch: serving; 0 unfinished request(s)\n", ""),
    STATUS_OK.replace("none loaded", "m0"),
    STATUS_OK.replace("m0, m1", "m0, m10"),
    STATUS_OK.replace("Not loaded (loads on request): m0, m1\n", ""),
])
def test_reload_provider_refuses_and_runs_nothing_past_status(status):
    run, post = FakeRun(status=status), FakePost()
    with pytest.raises(C.ReloadRefused):
        C.reload_provider("m1", run=run, darkbloom="/db", post=post)
    assert run.calls == [["/db", "status"]] and post.models == []


def test_reload_provider_stops_when_purge_fails():
    run, post = FakeRun(fail="purge"), FakePost()
    with pytest.raises(RuntimeError):
        C.reload_provider("m1", run=run, darkbloom="/db", post=post)
    assert run.calls[-1] == ["sudo", "-n", "/usr/sbin/purge"] and post.models == []


def test_post_load_sends_one_token_and_never_logs_the_key(monkeypatch):
    import darkbloom_chat as dc
    import urllib.request
    sent = []

    class Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=None):
        sent.append((req.full_url, json.loads(req.data), req.get_header("Authorization"), timeout))
        return Resp()

    monkeypatch.setattr(dc, "base_url", lambda: "http://127.0.0.1:8000")
    monkeypatch.setattr(dc, "api_key", lambda: "k-secret")
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    assert C.post_load("m1") == (200, "")
    url, body, auth, timeout = sent[0]
    assert url == "http://127.0.0.1:8000/v1/chat/completions" and body["model"] == "m1"
    assert body["max_tokens"] == 1 and auth == "Bearer k-secret" and timeout == C.LOAD_TIMEOUT_S
    monkeypatch.setattr(dc, "api_key", lambda: None)
    assert C.post_load("m1") == (None, "local API not configured")


def _rows(p):
    return [json.loads(l) for l in p.read_text().splitlines() if l.strip()]


def test_apply_reload_shadow_on_and_failed(tmp_path):
    dec = {"action": "reload", "model": "m1", "reason": "reload: target not loaded (not-loaded)"}
    called = []
    led = tmp_path / "l.jsonl"
    r = C.apply(dec, None, "shadow", led, 10.0, reloader=lambda m: called.append(m) or "x")
    assert r == {"ok": True, "posted": False, "err": None, "op_id": None} and called == []
    assert [x["phase"] for x in _rows(led)] == ["shadow"]

    led = tmp_path / "on.jsonl"
    r = C.apply(dec, None, "on", led, 11.0, reloader=lambda m: called.append(m) or "cache cleared")
    assert r["ok"] and r["posted"] and called == ["m1"]
    rows = _rows(led)
    assert [x["phase"] for x in rows] == ["attempt", "result"]
    assert rows[1]["result"] == "ok" and rows[1]["detail"] == "cache cleared"

    def refuse(m):
        raise C.ReloadRefused("a model is warm; not reloading")
    led = tmp_path / "bad.jsonl"
    r = C.apply(dec, None, "on", led, 12.0, reloader=refuse)
    assert r["ok"] is False and "ReloadRefused" in r["err"]
    assert [x.get("result") for x in _rows(led)] == [None, "failed"]


def test_config_allow_reload_env_and_off_file(tmp_path):
    assert C.config(env={}, home=tmp_path)["allow_reload"] is True
    assert C.config(env={"QUEUE_BG_ALLOW_RELOAD": "0"}, home=tmp_path)["allow_reload"] is False
    (tmp_path / "bloomgauge-reload.off").write_text("")
    assert C.config(env={}, home=tmp_path)["allow_reload"] is False
