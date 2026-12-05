"""Darkbloom Autopilot guard: enrollment check, queue-lease pause/resume, and the skip in every tool that changes
what Darkbloom serves or loads. Fake data only; never runs darkbloom."""
import importlib.util
import json
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

import bloomgauge_control as C
import bloomgauge_lease_guard as G
import bloomgauge_tick as T
import darkbloom_autopilot as AP
from bgc_fake_client import FakeClient

HERE = Path(__file__).resolve().parent
NOW = 50000.0
ON = "[backend.model_autopilot]\nenabled = true\nselected_models = ['m1']\n"


def files(tmp_path, toml=None, state=None):
    t, s = tmp_path / "provider.toml", tmp_path / "daemon-state.json"
    if toml is not None:
        t.write_text(toml)
    if state is not None:
        s.write_text(state if isinstance(state, str) else json.dumps(state))
    return t, s


class FakeAP:
    """Stands in for darkbloom_autopilot in the lease code: scripted enrollment/phase, records CLI calls.
    ok sets both CLI results; pause_ok / resume_ok override one; pause_effect: the pause takes hold even when the CLI
    reports failure (a timeout)."""
    def __init__(self, enr=True, phase="active", ok=True, pause_ok=None, resume_ok=None, pause_effect=None):
        self.enr, self.ph, self.calls = enr, phase, []
        self.pause_ok = ok if pause_ok is None else pause_ok
        self.resume_ok = ok if resume_ok is None else resume_ok
        self.pause_effect = self.pause_ok if pause_effect is None else pause_effect
        self.on_pause = None

    def enrolled(self, *a, **k):
        if isinstance(self.enr, Exception):
            raise self.enr
        return self.enr

    def phase(self, *a, **k):
        return self.ph

    def pause(self, **k):
        self.calls.append("pause")
        if self.on_pause:
            self.on_pause()
        if self.pause_effect:
            self.ph = "paused"
        return self.pause_ok, "ok" if self.pause_ok else "exit 1"

    def resume(self, **k):
        self.calls.append("resume")
        if self.resume_ok:
            self.ph = "active"
        return self.resume_ok, "ok" if self.resume_ok else "exit 1"


# ---------------------------------------------------------------- enrolled()
def test_enrolled_toml_true_false_private_only(tmp_path):
    t, s = files(tmp_path, ON)
    assert AP.enrolled(t, s, NOW) is True
    t, s = files(tmp_path, ON + "private_only = true\n")
    assert AP.enrolled(t, s, NOW) is False
    t, s = files(tmp_path, "[backend.model_autopilot]\nselected_models = ['m1']\n")
    assert AP.enrolled(t, s, NOW) is False
    t, s = files(tmp_path, "[backend]\nmax_model_slots = 2\n")
    assert AP.enrolled(t, s, NOW) is False


def test_enrolled_state_phase_and_enabled(tmp_path):
    t, s = files(tmp_path, "[backend]\nx = 1\n", {"autopilot_state": {"enabled": True}, "autopilot_phase": "shadow"})
    assert AP.enrolled(t, s, NOW) is True
    for ph in ("waiting", "active", "transitioning", "recovering", "paused"):
        t, s = files(tmp_path, "[backend]\nx = 1\n", {"autopilot_state": {"enabled": False}, "autopilot_phase": ph})
        assert AP.enrolled(t, s, NOW) is True, ph
    t, s = files(tmp_path, "[backend]\nx = 1\n", {"autopilot_state": {"enabled": False}, "autopilot_phase": "off"})
    assert AP.enrolled(t, s, NOW) is False
    assert AP.phase(s) == "off"


def test_enrolled_unknown_cases(tmp_path):
    t, s = files(tmp_path, "[backend\nbroken")                      # unparseable toml: unknown
    assert AP.enrolled(t, s, NOW) is None
    t, s = files(tmp_path, "[backend]\nx = 1\n", "{not json")        # unreadable state: unknown
    assert AP.enrolled(t, s, NOW) is None
    t, s = files(tmp_path, "[backend.model_autopilot]\nenabled = 'yes'\n")   # wrong type: unknown
    assert AP.enrolled(t, s, NOW) is None
    t, s = files(tmp_path, "[backend]\nx = 1\n", {"autopilot_state": {}, "autopilot_phase": "weird"})
    assert AP.enrolled(t, s, NOW) is None
    assert AP.blocks_model_changes(t, s, NOW) is True


def test_enrolled_no_config_at_all_is_not_enrolled(tmp_path):
    assert AP.enrolled(tmp_path / "none.toml", tmp_path / "none.json", NOW) is False


def test_enrolled_fallback_parser_matches_tomllib(tmp_path, monkeypatch):
    monkeypatch.setattr(AP, "_tomllib", None)
    cases = [(ON, True), (ON + "private_only = true\n", False), ("[backend]\nmax_model_slots = 2\n", False),
             ("[backend.model_autopilot]  # c\nenabled = true # x\n", True),
             ("[backend]\nmodel_autopilot = { enabled = true }\n", True),
             ("[backend.model_autopilot]\nenabled = false\n", False)]
    for text, want in cases:
        t, s = files(tmp_path, text)
        assert AP.enrolled(t, s, NOW) is want, text


def test_stale_state_cannot_say_not_enrolled(tmp_path):
    t, s = files(tmp_path, "[backend]\nx = 1\n", {"autopilot_state": {"enabled": False}, "autopilot_phase": "off"})
    os.utime(s, (1, 1))
    assert AP.enrolled(t, s, NOW) is False          # the toml decides; a stale "off" is no evidence
    t, s = files(tmp_path, "[backend]\nx = 1\n", {"autopilot_state": {"enabled": True}, "autopilot_phase": "active"})
    os.utime(s, (1, 1))
    assert AP.enrolled(t, s, NOW) is True


def test_pause_resume_are_argv_lists_without_force():
    seen = []

    def run(argv, **k):
        seen.append((argv, k))
        return types.SimpleNamespace(returncode=0, stdout="ok", stderr="")
    assert AP.pause(run=run, darkbloom="/x/darkbloom")[0] is True
    assert AP.resume(run=run, darkbloom="/x/darkbloom")[0] is True
    assert [a for a, _ in seen] == [["/x/darkbloom", "autopilot", "pause"], ["/x/darkbloom", "autopilot", "resume"]]
    assert all(k.get("timeout") for _, k in seen) and not any("--force" in a for a, _ in seen)

    def bad(argv, **k):
        return types.SimpleNamespace(returncode=64, stdout="", stderr="refused")
    assert AP.pause(run=bad)[0] is False


# ---------------------------------------------------------------- BloomGauge control: pick / reload skipped
def ledger(c):
    return [json.loads(x) for x in open(c["ledger_path"]).read().splitlines()]


@pytest.mark.parametrize("enr", [True, None])
def test_pick_and_reload_skipped_while_enrolled_or_unknown(tmp_path, enr):
    c = C.config({"QUEUE_BLOOMGAUGE_CONTROL": "on"}, tmp_path)
    cl, fake, reloads = FakeClient(), FakeAP(enr), []
    r = C.apply({"action": "pick", "model": "m1", "reason": "hold: pick"}, cl, "on", c["ledger_path"], NOW, ap=fake)
    assert r["ok"] and not r["posted"] and r["skipped"] == "autopilot" and cl.writes == []
    r = C.apply({"action": "reload", "model": "m1", "reason": "reload"}, cl, "on", c["ledger_path"], NOW,
                reloader=lambda m: reloads.append(m), ap=fake)
    assert r["skipped"] == "autopilot" and reloads == []
    rows = ledger(c)
    assert [(x["action"], x["phase"], x["reason"]) for x in rows] == [("pick", "skip", "autopilot"), ("reload", "skip", "autopilot")]


def test_pick_and_reload_still_run_when_not_enrolled(tmp_path):
    c = C.config({}, tmp_path)
    cl, fake, reloads = FakeClient(), FakeAP(False), []
    C.apply({"action": "pick", "model": "m1", "reason": "p"}, cl, "on", c["ledger_path"], NOW, ap=fake)
    C.apply({"action": "reload", "model": "m1", "reason": "r"}, cl, "on", c["ledger_path"], NOW,
            reloader=lambda m: reloads.append(m) or "ok", ap=fake)
    assert cl.writes == [("pick_model", {"model": "m1"})] and reloads == ["m1"]


def test_manager_calls_still_made_while_enrolled(tmp_path):
    c = C.config({}, tmp_path)
    cl = FakeClient()
    C.apply({"action": "mgr_off", "model": None, "reason": "acquire"}, cl, "on", c["ledger_path"], NOW, ap=FakeAP(True))
    assert cl.writes == [("set_manager", {"on": False})]


def test_default_check_reads_the_real_default_paths_as_not_enrolled_here(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("DARKBLOOM_TOML", raising=False)
    monkeypatch.delenv("DARKBLOOM_DAEMON_JSON", raising=False)
    assert C.model_change_blocked() is False
    p = tmp_path / ".config" / "darkbloom"
    p.mkdir(parents=True)
    (p / "provider.toml").write_text(ON)
    assert C.model_change_blocked() is True


# ---------------------------------------------------------------- pause / resume (the queue's own GPU work)
def lp_of(tmp_path):
    return str(tmp_path / "bloomgauge-control.jsonl")


def rec_of(lp):
    return C._ap_read(lp)


def rows_of(lp):
    try:
        return [json.loads(x) for x in open(lp)]
    except OSError:
        return []


def test_hold_pauses_only_when_enrolled_known_phase_and_not_paused(tmp_path):
    lp = lp_of(tmp_path)
    for kw, want in (({"enr": False}, "skip: not enrolled"), ({"enr": None}, "skip: enrollment unknown"),
                     ({"enr": True, "phase": None}, "skip: phase unknown"),
                     ({"enr": True, "phase": "off"}, "skip: phase off"),                 # nothing to pause
                     ({"enr": True, "phase": "weird"}, "skip: phase weird"),
                     ({"enr": True, "phase": "paused"}, "skip: already paused"),          # the owner's pause: not ours
                     ({"enr": RuntimeError("x")}, "skip: unreadable")):
        f = FakeAP(**kw)
        assert C.autopilot_hold(lp, NOW, ap=f) == want and f.calls == [], kw
        assert C.autopilot_release(lp, NOW, ap=f) == "skip: not ours" and f.calls == [] and rec_of(lp) == {}
    for ph in ("waiting", "shadow", "active", "transitioning", "recovering"):
        f = FakeAP(True, ph)
        assert C.autopilot_hold(lp, NOW, ap=f) == "paused" and f.calls == ["pause"], ph
        C._ap_write(lp, None)


def test_hold_is_idempotent_and_release_resumes_once(tmp_path):
    lp = lp_of(tmp_path)
    f = FakeAP(True, "active")
    assert C.autopilot_hold(lp, NOW, ap=f, pid=77) == "paused"
    assert rec_of(lp)["ours"] is True and rec_of(lp)["pid"] == 77
    assert C.autopilot_hold(lp, NOW + 30, ap=f) == "skip: already ours" and f.calls == ["pause"]
    assert C.autopilot_release(lp, NOW + 60, ap=f) == "resumed" and f.calls == ["pause", "resume"]
    assert rec_of(lp) == {}
    assert C.autopilot_release(lp, NOW + 90, ap=f) == "skip: not ours" and f.calls == ["pause", "resume"]


def test_a_pause_that_is_not_ours_is_never_resumed(tmp_path):
    lp = lp_of(tmp_path)
    f = FakeAP(True, "paused")                          # the owner paused it before the queue got busy
    for i in range(3):
        C.autopilot_hold(lp, NOW + i, ap=f)
        assert C.autopilot_release(lp, NOW + i, ap=f) == "skip: not ours"
    assert f.calls == []
    f2 = FakeAP(True, "active")                         # a failed pause note is not a pause of ours either
    f2.pause_ok = f2.pause_effect = False
    assert C.autopilot_hold(lp, NOW, ap=f2) == "failed"
    assert C.autopilot_release(lp, NOW + 1, ap=f2) == "skip: not ours" and f2.calls == ["pause"]


def test_the_record_is_pending_before_the_cli_runs(tmp_path):
    lp = lp_of(tmp_path)
    f = FakeAP(True, "active")
    seen = []
    f.on_pause = lambda: seen.append(rec_of(lp).get("ours"))
    assert C.autopilot_hold(lp, NOW, ap=f) == "paused"
    assert seen == ["pending"] and rec_of(lp)["ours"] is True


@pytest.mark.parametrize("ok", [False])
def test_a_pause_that_timed_out_or_failed_but_took_hold_is_ours(tmp_path, ok):
    lp = lp_of(tmp_path)
    f = FakeAP(True, "active", pause_ok=False, pause_effect=True)        # CLI says failed, phase reads paused
    assert C.autopilot_hold(lp, NOW, ap=f) == "paused"
    assert rec_of(lp)["ours"] is True and rec_of(lp)["err"] == "exit 1"
    assert C.autopilot_release(lp, NOW + 5, ap=f) == "resumed" and f.calls == ["pause", "resume"]


def test_a_failed_pause_that_did_nothing_is_a_note_retried_later(tmp_path):
    lp = lp_of(tmp_path)
    f = FakeAP(True, "active", pause_ok=False, pause_effect=False)
    assert C.autopilot_hold(lp, NOW, ap=f) == "failed" and rec_of(lp)["ours"] is False
    assert C.autopilot_hold(lp, NOW + 10, ap=f) == "skip: retry later" and f.calls == ["pause"]
    f.pause_ok = f.pause_effect = True
    assert C.autopilot_hold(lp, NOW + C.AP_RETRY_S + 1, ap=f) == "paused"


class Crash(BaseException):
    pass


def test_a_crash_between_the_pause_and_the_record_leaves_a_pending_record_we_settle_by_the_phase(tmp_path):
    for phase_after, want, owned in (("paused", "skip: already ours", True),
                                     ("active", "skip: pending pause not in effect", False),
                                     (None, "skip: pending, phase unknown", None)):
        d = tmp_path / str(phase_after)
        d.mkdir()
        lp = lp_of(d)
        f = FakeAP(True, "active")

        def boom():
            f.ph = "paused"
            raise Crash()
        f.on_pause = boom
        with pytest.raises(Crash):
            C.autopilot_hold(lp, NOW, ap=f)
        assert rec_of(lp)["ours"] == "pending"
        f.on_pause, f.ph = None, phase_after
        if phase_after == "active":                                # one non-paused read keeps the record (two-read rule)
            assert C.autopilot_hold(lp, NOW + 15, ap=f).startswith("skip: pending pause not paused yet")
            assert rec_of(lp)["ours"] == "pending"
        assert C.autopilot_hold(lp, NOW + 30, ap=f) == want
        if owned is True:
            assert rec_of(lp)["ours"] is True
        elif owned is False:
            assert rec_of(lp).get("ours") is False
        else:
            assert rec_of(lp)["ours"] == "pending"               # kept: release will try the resume
            assert C.autopilot_release(lp, NOW + 60, ap=f) == "resumed" and "resume" in f.calls


def test_a_pause_that_raises_in_the_cli_is_a_failure_note(tmp_path):
    lp = lp_of(tmp_path)
    f = FakeAP(True, "active")

    def boom(**k):
        raise ValueError("boom")
    f.pause = boom
    assert C.autopilot_hold(lp, NOW, ap=f) == "failed" and rec_of(lp)["ours"] is False


def test_failed_resume_is_retried_each_call_and_alerts_once_after_three(tmp_path):
    lp = lp_of(tmp_path)
    f = FakeAP(True, "active")
    C.autopilot_hold(lp, NOW, ap=f)
    f.resume_ok = False
    f.ph = "paused"
    alerts = []
    dl = lambda k, m: alerts.append((k, m))
    outs = []
    for i in range(5):
        outs.append(C.autopilot_release(lp, NOW + 100 + i, ap=f, deliver=dl))
        assert f.calls.count("resume") == i + 1                  # one CLI call per call, never more
        assert rec_of(lp)["ours"] is True                          # the record stays: retried
    assert outs == ["failed"] * 5
    assert [k for k, _ in alerts] == [C.AP_KEY_RESUME]            # exactly one, on the third failure
    assert "3 times" in alerts[0][1] and "exit 1" in alerts[0][1]
    f.resume_ok = True
    assert C.autopilot_release(lp, NOW + 200, ap=f, deliver=dl) == "resumed" and rec_of(lp) == {}
    assert len(alerts) == 1


def test_no_alert_before_the_third_failure(tmp_path):
    lp = lp_of(tmp_path)
    f = FakeAP(True, "active")
    C.autopilot_hold(lp, NOW, ap=f)
    f.resume_ok, f.ph = False, "paused"
    alerts = []
    for i in range(2):
        C.autopilot_release(lp, NOW + i, ap=f, deliver=lambda k, m: alerts.append(k))
    assert alerts == []


def test_a_pause_the_owner_undid_is_dropped_not_resumed_and_not_repaused_until_idle(tmp_path):
    lp = lp_of(tmp_path)
    f = FakeAP(True, "active")
    C.autopilot_hold(lp, NOW, ap=f)
    f.ph = "active"                                     # the owner resumed it
    C.autopilot_hold(lp, NOW + 30, ap=f)                # the first odd read is only counted
    assert C.autopilot_hold(lp, NOW + 60, ap=f) == "dropped: owner resumed"
    assert f.calls == ["pause"] and rec_of(lp).get("ours") is False
    assert C.autopilot_hold(lp, NOW + 90, ap=f) == "skip: held off until the queue is idle" and f.calls == ["pause"]
    assert C.autopilot_release(lp, NOW + 120, ap=f) == "skip: not ours" and rec_of(lp) == {}     # idle: a fresh start
    assert C.autopilot_hold(lp, NOW + 150, ap=f) == "paused"


def test_release_runs_no_resume_when_the_phase_is_not_paused(tmp_path):
    lp = lp_of(tmp_path)
    f = FakeAP(True, "active")
    C.autopilot_hold(lp, NOW, ap=f)
    f.ph = "active"
    assert C.autopilot_release(lp, NOW + 5, ap=f).startswith("skip: phase not paused") and rec_of(lp).get("ours") is True
    assert C.autopilot_release(lp, NOW + 6, ap=f) == "skip: not paused" and f.calls == ["pause"] and rec_of(lp) == {}


def test_a_pause_older_than_the_maximum_is_resumed_and_alerted_once(tmp_path):
    lp = lp_of(tmp_path)
    f = FakeAP(True, "active")
    C.autopilot_hold(lp, NOW, ap=f)
    alerts = []
    dl = lambda k, m: alerts.append(k)
    assert C.autopilot_hold(lp, NOW + C.AP_MAX_PAUSE_S - 1, ap=f, deliver=dl) == "skip: already ours" and alerts == []
    assert C.autopilot_hold(lp, NOW + C.AP_MAX_PAUSE_S, ap=f, deliver=dl) == "resumed: max age"
    assert f.calls == ["pause", "resume"] and alerts == [C.AP_KEY_MAXAGE]
    # still busy: it is not re-paused until the queue has been idle once
    assert C.autopilot_hold(lp, NOW + C.AP_MAX_PAUSE_S + 30, ap=f, deliver=dl) == "skip: held off until the queue is idle"
    C.autopilot_release(lp, NOW + C.AP_MAX_PAUSE_S + 60, ap=f)
    assert C.autopilot_hold(lp, NOW + C.AP_MAX_PAUSE_S + 90, ap=f, deliver=dl) == "paused"


def test_a_failing_max_age_resume_keeps_the_record_and_alerts_the_age_once(tmp_path):
    lp = lp_of(tmp_path)
    f = FakeAP(True, "active")
    C.autopilot_hold(lp, NOW, ap=f)
    f.resume_ok, f.ph = False, "paused"
    alerts = []
    dl = lambda k, m: alerts.append(k)
    for i in range(4):
        C.autopilot_hold(lp, NOW + C.AP_MAX_PAUSE_S + i, ap=f, deliver=dl)
    assert f.calls.count("resume") == 4 and rec_of(lp)["ours"] is True
    assert alerts.count(C.AP_KEY_MAXAGE) == 1 and alerts.count(C.AP_KEY_RESUME) == 1


def test_pausing_can_be_switched_off_but_our_resume_still_runs(tmp_path, monkeypatch):
    lp = lp_of(tmp_path)
    f = FakeAP(True, "active")
    monkeypatch.setenv("QUEUE_AUTOPILOT_PAUSE", "off")
    assert C.autopilot_hold(lp, NOW, ap=f) == "skip: pause disabled" and f.calls == []
    monkeypatch.delenv("QUEUE_AUTOPILOT_PAUSE")
    C.autopilot_hold(lp, NOW, ap=f)
    monkeypatch.setenv("QUEUE_AUTOPILOT_PAUSE", "off")
    assert C.autopilot_release(lp, NOW + 1, ap=f) == "resumed"


# ---- the stored error text is a code, never CLI or OS text
def test_a_failed_pause_stores_a_code_not_the_os_error_text(tmp_path):
    lp = lp_of(tmp_path)
    os_text = "/Users/someone/.darkbloom/bin/darkbloom"

    def run(argv, **k):
        raise OSError(2, "No such file or directory: " + os_text)
    real = types.SimpleNamespace(enrolled=lambda: True, phase=lambda: "active",
                                 pause=lambda **k: AP.pause(run=run), resume=lambda **k: AP.resume(run=run))
    assert C.autopilot_hold(lp, NOW, ap=real) == "failed"
    assert rec_of(lp)["err"] == "oserror"
    C._ap_write(lp, {"ours": True, "ts": NOW, "hb": NOW})
    real.phase = lambda: "paused"
    C.autopilot_release(lp, NOW + 1, ap=real)
    blob = open(lp).read() + open(C.ap_state_path(lp)).read()
    assert "someone" not in blob and "darkbloom/bin" not in blob and "oserror" in blob


@pytest.mark.parametrize("rc,out", [(1, "x"), (64, "refused"), (2, "")])
def test_a_nonzero_cli_exit_is_a_failure_with_a_fixed_code(rc, out):
    def run(argv, **k):
        return types.SimpleNamespace(returncode=rc, stdout=out, stderr="/Users/someone/x")
    ok, code = AP.pause(run=run)
    assert ok is False and code == "exit %d" % rc and "someone" not in code
    assert AP.resume(run=run) == (False, "exit %d" % rc)


def test_a_timeout_and_a_crash_in_the_cli_are_codes_too():
    def slow(argv, **k):
        raise subprocess.TimeoutExpired(argv, 1)

    def odd(argv, **k):
        raise RuntimeError("/Users/someone/secret")
    assert AP.pause(run=slow) == (False, "timeout") and AP.resume(run=odd) == (False, "error")
    assert AP.scrub("exit 7") == "exit 7" and AP.scrub("exit 7: /Users/someone") == "error" and AP.scrub(None) == "error"


# ---- the tick step: driven by the queue's own work, BloomGauge off and never called
@pytest.fixture
def ap_cfg(tmp_path, monkeypatch):
    monkeypatch.delenv("QUEUE_BLOOMGAUGE_CONTROL", raising=False)
    monkeypatch.delenv("QUEUE_AUTOPILOT_PAUSE", raising=False)
    (tmp_path / "bloomgauge-control.off").write_text("")         # the control is forced off, as on every Mac now
    monkeypatch.setitem(T._STATE, "ap_idle_since", None)
    monkeypatch.setitem(T._STATE, "deliver", None)
    monkeypatch.setitem(T._STATE, "alert", None)
    monkeypatch.setattr(C, "load_client", lambda *a, **k: (_ for _ in ()).throw(AssertionError("BloomGauge called")))
    c = C.config({}, tmp_path)
    assert c["mode"] == "off"
    return c


BUSY = {"busy": True, "why": "jobs", "target": "m1"}
IDLE = {"busy": False, "why": "idle", "target": None}


def test_local_gpu_work_pauses_then_the_idle_window_resumes_with_bloomgauge_off(ap_cfg):
    c, f = ap_cfg, FakeAP(True, "active")
    assert T.autopilot_step(BUSY, NOW, c, ap=f) == "paused" and f.calls == ["pause"]
    assert T.autopilot_step(BUSY, NOW + 30, c, ap=f) == "skip: already ours" and f.calls == ["pause"]
    assert T.autopilot_step(IDLE, NOW + 60, c, ap=f) is None                     # idle, inside the window: held
    assert T.autopilot_step(IDLE, NOW + 60 + c["idle_s"] - 1, c, ap=f) is None and f.calls == ["pause"]
    assert T.autopilot_step(IDLE, NOW + 60 + c["idle_s"], c, ap=f) == "resumed" and f.calls == ["pause", "resume"]
    assert T.autopilot_step(IDLE, NOW + 99999, c, ap=f) == "skip: not ours" and f.calls == ["pause", "resume"]


def test_busy_again_inside_the_idle_window_restarts_it(ap_cfg):
    c, f = ap_cfg, FakeAP(True, "active")
    T.autopilot_step(BUSY, NOW, c, ap=f)
    T.autopilot_step(IDLE, NOW + 10, c, ap=f)
    T.autopilot_step(BUSY, NOW + 20, c, ap=f)
    assert T.autopilot_step(IDLE, NOW + 30 + c["idle_s"] - 20, c, ap=f) is None    # the window began again at +30
    assert f.calls == ["pause"]


def test_not_enrolled_or_unknown_never_pauses(ap_cfg):
    for enr in (False, None):
        f = FakeAP(enr, "active")
        T.autopilot_step(BUSY, NOW, ap_cfg, ap=f)
        assert f.calls == []


def test_a_leftover_lease_file_never_pauses_and_never_stops_a_resume(ap_cfg):
    c = ap_cfg
    C.lease_save(c["lease_path"], {"state": "HELD", "since": 1.0, "heartbeat": NOW, "daemon_pid": 1, "prior_manager_on": True})
    f = FakeAP(True, "active")
    assert T.autopilot_step(IDLE, NOW, c, ap=f) is None and f.calls == []          # idle + lease: no pause
    C.lease_save(c["lease_path"], {"state": "HANDBACK", "since": 1.0, "heartbeat": NOW})
    T.autopilot_step(BUSY, NOW, c, ap=f)
    assert f.calls == ["pause"]                                                    # busy work, not the lease state
    os.unlink(c["lease_path"])
    T.autopilot_step(IDLE, NOW + 1, c, ap=f)
    assert T.autopilot_step(IDLE, NOW + 2 + c["idle_s"], c, ap=f) == "resumed"      # no lease needed to resume


def test_failed_resume_is_retried_on_every_idle_tick_and_alerts_after_three(ap_cfg, monkeypatch):
    c, f = ap_cfg, FakeAP(True, "active")
    got = []
    monkeypatch.setitem(T._STATE, "deliver", lambda k, m: got.append((k, m)))
    T.autopilot_step(BUSY, NOW, c, ap=f)
    f.resume_ok, f.ph = False, "paused"
    t0 = NOW + 10
    T.autopilot_step(IDLE, t0, c, ap=f)
    for i in range(5):
        assert T.autopilot_step(IDLE, t0 + c["idle_s"] + i * 30, c, ap=f) == "failed"
        assert f.calls.count("resume") == i + 1                                    # one CLI call per tick
    assert [k for k, _ in got] == [C.AP_KEY_RESUME]
    f.resume_ok = True
    assert T.autopilot_step(IDLE, t0 + c["idle_s"] + 400, c, ap=f) == "resumed"


def test_the_step_never_raises(ap_cfg, capsys):
    f = FakeAP(True, "active")
    f.phase = lambda: 1 / 0
    assert T.autopilot_step(BUSY, NOW, ap_cfg, ap=f) == "skip: unreadable"
    assert T.autopilot_step(BUSY, NOW, {"no": "ledger"}, ap=f) is None
    assert "autopilot pause/resume" in capsys.readouterr().err


def test_wanted_is_true_for_an_enrolled_mac_or_a_record_even_with_the_control_off(ap_cfg, tmp_path, monkeypatch):
    c = ap_cfg
    assert T.autopilot_wanted(c, C, ap=FakeAP(False)) is False
    assert T.autopilot_wanted(c, C, ap=FakeAP(None)) is False                     # unknown never pauses
    assert T.autopilot_wanted(c, C, ap=FakeAP(True)) is True
    monkeypatch.setenv("QUEUE_AUTOPILOT_PAUSE", "off")
    assert T.autopilot_wanted(c, C, ap=FakeAP(True)) is False
    C._ap_write(c["ledger_path"], {"ours": True, "ts": NOW})
    assert T.autopilot_wanted(c, C, ap=FakeAP(False)) is True                     # a record: resume it
    C._ap_write(c["ledger_path"], None)
    t, s = files(tmp_path, ON)
    monkeypatch.delenv("QUEUE_AUTOPILOT_PAUSE")
    monkeypatch.setenv("DARKBLOOM_TOML", str(t))
    monkeypatch.setenv("DARKBLOOM_DAEMON_JSON", str(s))
    assert T.wanted(c, C) is True                                                  # the real default check, control off
    t.write_text("[backend]\nx = 1\n")
    assert T.wanted(c, C) is False


def test_run_async_carries_the_autopilot_step_only_with_the_real_control_step(ap_cfg, monkeypatch):
    seen = []
    monkeypatch.setattr(T, "autopilot_step", lambda work, now, cfg: seen.append(("ap", now)))
    monkeypatch.setattr(T, "tick", lambda work, now=None, cfg=None, **k: seen.append(("tick", now)))
    monkeypatch.setitem(T._STATE, "thread", None)
    monkeypatch.setitem(T._STATE, "last", 0.0)
    assert T.run_async(BUSY, NOW, dict(ap_cfg, tick_s=0)) is True
    T._STATE["thread"].join(5)
    assert seen == [("tick", NOW), ("ap", NOW)]
    seen.clear()
    assert T.run_async(BUSY, NOW + 100, dict(ap_cfg, tick_s=0), fn=lambda w, n, c: seen.append(("custom", n))) is True
    T._STATE["thread"].join(5)
    assert seen == [("custom", NOW + 100)]


def test_the_control_tick_itself_never_pauses(tmp_path):
    c = C.config({"QUEUE_BLOOMGAUGE_CONTROL": "on"}, tmp_path)
    f, cl = FakeAP(True, "active"), FakeClient(manager_on=True)
    d = T.tick(BUSY, NOW, c, cl, ap=f)
    assert d["action"] == "mgr_off" and f.calls == []                              # a lease taken: still no pause
    T.tick(BUSY, NOW + 30, c, cl, ap=f)
    c2 = dict(c, idle_s=0, quiet_s=0)
    for i in range(1, 6):
        T.tick(IDLE, NOW + 100 * i, c2, cl, ap=f)
    assert f.calls == [] and cl.manager_on is True


def test_a_manager_on_never_resumes_a_pause(tmp_path):
    lp = lp_of(tmp_path)
    f = FakeAP(True, "active")
    C.autopilot_hold(lp, NOW, ap=f)
    C.apply({"action": "mgr_on", "model": None, "reason": "handback"}, FakeClient(manager_on=False), "on", lp, NOW + 5, ap=f)
    assert f.calls == ["pause"]


# ---- the dead-man guard: with or without a lease, with the control off
def test_guard_resumes_our_pause_with_no_lease_when_its_holder_is_gone(tmp_path):
    c = C.config({}, tmp_path)
    f = FakeAP(True, "active")
    C.autopilot_hold(c["ledger_path"], NOW - 700, ap=f, pid=4242)
    assert not os.path.exists(c["lease_path"])
    assert G.guard(NOW - 101, c, FakeClient(), alive=lambda p: False, ap=f) is None     # heartbeat fresh enough
    assert f.calls == ["pause"]
    assert G.guard(NOW, c, FakeClient(), alive=lambda p: True, ap=f) is None            # holder alive: leave it
    assert f.calls == ["pause"]
    assert G.guard(NOW, c, FakeClient(), alive=lambda p: False, ap=f) is None
    assert f.calls == ["pause", "resume"] and C._ap_read(c["ledger_path"]) == {}


def test_guard_goes_by_the_heartbeat_alone_for_a_remote_queue(tmp_path):
    c = C.config({}, tmp_path)
    f = FakeAP(True, "active")
    C.autopilot_hold(c["ledger_path"], NOW - 700, ap=f, pid=None)
    G.guard(NOW, c, FakeClient(), alive=lambda p: True, ap=f)
    assert f.calls == ["pause", "resume"]


def test_guard_never_resumes_a_pause_that_is_not_ours(tmp_path):
    c = C.config({}, tmp_path)
    f = FakeAP(True, "paused")
    C.autopilot_hold(c["ledger_path"], NOW - 700, ap=f)
    G.guard(NOW, c, FakeClient(), alive=lambda p: False, ap=f)
    assert f.calls == []


def test_guard_retries_a_failed_resume_each_run_and_alerts_once(tmp_path):
    c = C.config({}, tmp_path)
    f = FakeAP(True, "active")
    C.autopilot_hold(c["ledger_path"], NOW - 700, ap=f)
    f.resume_ok, f.ph = False, "paused"
    got = []
    for i in range(5):
        G.guard(NOW + i * 300, c, FakeClient(), alive=lambda p: False, ap=f, alert=lambda k, m: got.append(k))
    assert f.calls.count("resume") == 5 and got == [C.AP_KEY_RESUME]


def test_guard_still_hands_back_a_stale_lease_without_touching_a_pause(tmp_path):
    base = {"state": "HELD", "since": 1.0, "heartbeat": NOW - 700, "daemon_pid": 4242, "prior_manager_on": True}
    c = C.config({"QUEUE_BLOOMGAUGE_CONTROL": "on"}, tmp_path)
    C.lease_save(c["lease_path"], base)
    f = FakeAP(True, "active")
    d = G.guard(NOW, c, FakeClient(manager_on=False), alive=lambda p: False, ap=f)
    assert d["action"] == "mgr_on" and d["cause"] == "deadman" and f.calls == []



# ---------------------------------------------------------------- bloom_control
def bc_cfg(tmp_path, toml_text, dry=False):
    import bloom_control as bc
    os.environ["BLOOMCTL_HOME"] = str(tmp_path)
    cfg = bc.load_cfg()
    t, s = files(tmp_path, toml_text)
    cfg.update(toml=t, daemon_json=s, dry_run=dry, bin="/nonexistent/darkbloom")
    return bc, cfg


def test_bloom_control_skips_cli_toml_and_loads_while_enrolled(tmp_path):
    bc, cfg = bc_cfg(tmp_path, ON)
    assert bc.run_cli(cfg, ["start", "--model", "m1"], 5) == (64, "skipped: autopilot")
    assert bc.run_cli(cfg, ["switch", "--model", "m1"], 5) == (64, "skipped: autopilot")
    assert bc._switch_cli(cfg, ["m1"], "t") == (64, "skipped: autopilot")
    assert bc._write_toml(cfg, "x = 1\n", ["c"]) is False and cfg["toml"].read_text() == ON
    assert bc._warm_one(cfg, "m1") == ("unknown", "autopilot")
    assert "autopilot" in cfg["log"].read_text()


def test_bloom_control_unknown_fails_closed_and_reads_still_run(tmp_path):
    bc, cfg = bc_cfg(tmp_path, "[backend\nbroken")
    assert bc.run_cli(cfg, ["start"], 5)[0] == 64
    assert bc._warm_one(cfg, "m1") == ("unknown", "autopilot")
    # status / autoupdate are not model changes: they reach the (nonexistent) binary instead of being skipped
    assert bc.run_cli(cfg, ["status"], 5)[0] == 127
    assert bc.run_cli(cfg, ["autoupdate", "enable"], 5)[0] == 127
    assert bc.run_cli(cfg, ["models", "list"], 5)[0] == 127


def test_bloom_control_not_enrolled_still_acts(tmp_path):
    bc, cfg = bc_cfg(tmp_path, "[backend]\nmax_model_slots = 2\n")
    assert bc.run_cli(cfg, ["start"], 5)[0] == 127            # reached the binary
    assert bc._write_toml(cfg, "[backend]\nmax_model_slots = 3\n", ["c"]) is True


# ---------------------------------------------------------------- keepwarm
def load_script(name, path):
    spec = importlib.util.spec_from_file_location(name, str(HERE / path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_keepwarm_sends_nothing_while_enrolled(tmp_path, monkeypatch):
    t, s = files(tmp_path, ON)
    for k, v in (("KEEPWARM_HOME", tmp_path), ("KEEPWARM_TOML", t), ("KEEPWARM_DAEMON_JSON", s),
                 ("KEEPWARM_QUEUE_STATE", tmp_path / "q.json"), ("KEEPWARM_LOCAL_JSON", tmp_path / "l.json"),
                 ("KEEPWARM_LOADED_JSON", tmp_path / "ld.json")):
        monkeypatch.setenv(k, str(v))
    kw = load_script("kw_ap", "darkbloom-keepwarm.py")
    cfg = kw.load_cfg()
    cfg["enabled"].write_text("")
    sent = []
    monkeypatch.setattr(kw, "ping", lambda c, m: sent.append(m) or (True, "ok"))
    monkeypatch.setattr(kw, "residency", lambda c: sent.append("residency") or (True, set()))
    assert kw.tick(cfg) == 0 and sent == []
    assert "autopilot" in cfg["log"].read_text()
    s.write_text("{bad")                                    # unknown: also nothing
    assert kw.tick(cfg) == 0 and sent == []


# ---------------------------------------------------------------- scripts
def run_script(args, env, tmp_path):
    e = dict(os.environ, HOME=str(tmp_path), **env)
    return subprocess.run(args, capture_output=True, text=True, timeout=60, env=e, cwd=str(tmp_path))


def test_apply_wide_models_refuses_while_enrolled(tmp_path):
    t, s = files(tmp_path, ON)
    p = run_script([str(HERE / "darkbloom-apply-wide-models.sh"), "--apply", "--models", "x"],
                   {"DBAPPLY_BIN": "/nonexistent/db", "DBAPPLY_TOML": str(t), "DBAPPLY_DAEMON_JSON": str(s)}, tmp_path)
    assert p.returncode == 3 and "autopilot" in p.stdout
    p = run_script([str(HERE / "darkbloom-apply-wide-models.sh"), "--rollback"],
                   {"DBAPPLY_BIN": "/nonexistent/db", "DBAPPLY_TOML": str(t), "DBAPPLY_DAEMON_JSON": str(s)}, tmp_path)
    assert p.returncode == 3
    p = run_script([str(HERE / "darkbloom-apply-wide-models.sh"), "--models", "x"],     # dry run still allowed
                   {"DBAPPLY_BIN": "/nonexistent/db", "DBAPPLY_TOML": str(t), "DBAPPLY_DAEMON_JSON": str(s)}, tmp_path)
    assert p.returncode == 0 and "DRY RUN" in p.stdout


def test_widen_now_refuses_while_enrolled(tmp_path):
    cfgdir = tmp_path / ".config" / "darkbloom"
    cfgdir.mkdir(parents=True)
    (cfgdir / "provider.toml").write_text(ON)
    p = run_script(["bash", str(HERE / "darkbloom-widen-now.sh")], {"DARKBLOOM_BY_OWNER": "1"}, tmp_path)
    assert p.returncode == 3 and "autopilot" in p.stderr


def test_catalog_watch_apply_becomes_a_dry_run_while_enrolled(tmp_path, monkeypatch):
    t, s = files(tmp_path, ON)
    monkeypatch.setenv("DBWATCH_TOML", str(t))
    monkeypatch.setenv("DBWATCH_DAEMON_JSON", str(s))
    monkeypatch.setenv("DBWATCH_LOCK", str(tmp_path / "lock"))
    monkeypatch.setenv("DBWATCH_MANIFEST", str(tmp_path / "man.json"))
    cw = load_script("cw_ap", "darkbloom-catalog-watch.py")
    seen = {}
    monkeypatch.setattr(cw, "observe", lambda: (_ for _ in ()).throw(cw.Abort("stop here")))
    monkeypatch.setattr(cw, "say", lambda m: seen.setdefault("lines", []).append(m))
    cw.main(["--apply"])
    assert any("autopilot" in x for x in seen["lines"]) and any("DRY-RUN" in x for x in seen["lines"])


# ---------------------------------------------------------------- bloom_pair / cluster_lease
def fake_ssh(tmp_path, answer):
    p = tmp_path / "fakessh"
    p.write_text("#!/bin/bash\ncat >/dev/null\necho %s\n" % answer)
    p.chmod(0o755)
    return str(p)


@pytest.mark.parametrize("answer,expect", [("AUTOPILOT=1", True), ("AUTOPILOT=0", False), ("AUTOPILOT=?", None), ("garbage", None)])
def test_pair_probe_reads_the_macs_own_answer(tmp_path, monkeypatch, answer, expect):
    monkeypatch.setenv("BPAIR_HOME", str(tmp_path))
    monkeypatch.setenv("BPAIR_SSH", fake_ssh(tmp_path, answer))
    import bloom_pair as bp
    assert bp.autopilot_enrolled({"name": "sorna"}) is expect
    why = bp.autopilot_refusal([{"name": "sorna"}])
    assert (why is None) == (expect is False)


def test_probe_script_really_runs_the_enrollment_check(tmp_path, monkeypatch):
    """The script bloom_pair sends is run for real here (bash -s as 'the Mac') against a fake HOME."""
    monkeypatch.setenv("BPAIR_HOME", str(tmp_path))
    fake = tmp_path / "fakessh"
    fake.write_text("#!/bin/bash\nexec bash -s\n")
    fake.chmod(0o755)
    monkeypatch.setenv("BPAIR_SSH", str(fake))
    monkeypatch.setenv("HOME", str(tmp_path))
    import bloom_pair as bp
    assert bp.autopilot_enrolled({"name": "sorna"}) is False
    d = tmp_path / ".config" / "darkbloom"
    d.mkdir(parents=True)
    (d / "provider.toml").write_text(ON)
    assert bp.autopilot_enrolled({"name": "sorna"}) is True


def test_do_big_refuses_before_changing_anything_and_the_hook_backs_off(tmp_path, monkeypatch):
    monkeypatch.setenv("BPAIR_HOME", str(tmp_path))
    monkeypatch.setenv("BPAIR_CONFIG", str(tmp_path / "none.json"))
    monkeypatch.setenv("BPAIR_SSH", fake_ssh(tmp_path, "AUTOPILOT=1"))
    import bloom_pair as bp
    import cluster_lease as cl
    cfg = bp.load_config()
    cfg.update(leader="sorna", follower="nublar", macs={"sorna": {"name": "sorna"}, "nublar": {"name": "nublar"}})
    calls = []
    monkeypatch.setattr(bp, "managers_off", lambda *a, **k: calls.append("managers_off") or (True, "", ""))
    monkeypatch.setattr(bp, "mac", lambda c, role: {"name": c[role]})
    r = bp.do_big(cfg, "bigmodel", True)
    assert r["ok"] is False and r["failed_step"] == "preflight" and "autopilot" in r["detail"] and calls == []
    assert bp.autopilot_refused_recent() and cl.autopilot_block()
    spawned = []
    jobs = [{"status": "pending", "model": "bigmodel", "enqueued_at": "2026-01-01T00:00:00+00:00"}] * 3
    d = cl.hook(jobs, now=bp.now(), mode="on", cfg=dict(cfg, lease=dict(cfg["lease"], min_jobs=1, cooldown_s=0)),
                spawn=lambda argv: spawned.append(argv), ids={"bigmodel"}, pid=1)
    assert spawned == [] and d["action"] is None and "autopilot" in d["reason"]


def test_every_new_module_imports_on_python39():
    """Syntax only: darkbloom_autopilot must stay 3.9-safe (the sandbox's python3.9, when present)."""
    import shutil
    py = shutil.which("python3.9") or str(Path.home() / ".local" / "bin" / "python3.9")
    if not os.path.exists(py):
        pytest.skip("no python3.9 here")
    r = subprocess.run([py, "-I", "-c", "import sys; sys.path.insert(0, %r); import darkbloom_autopilot as a; "
                        "print(a.enrolled('/nonexistent/x', '/nonexistent/y'))" % str(HERE)],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and r.stdout.strip() == "False", r.stderr


# ================================================================ round 1: parser, evidence, gating, queue
UNKNOWN_TOMLS = {
    "truncated header": "[backend.model_autopilot\nenabled = true\n",
    "corrupt": "[backend\nbroken",
    "string true": '[backend.model_autopilot]\nenabled = "true"\n',
    "int enabled": "[backend.model_autopilot]\nenabled = 1\n",
    "duplicate key": "[backend.model_autopilot]\nenabled = false\nenabled = true\n",
    "duplicate table": "[backend.model_autopilot]\nenabled = false\n[backend.model_autopilot]\nenabled = true\n",
    "unclosed array": "[backend]\nx = [\n 1,\n",
    "garbage line": "[backend]\nthis is not toml\n",
    "inline weird": "[backend]\nmodel_autopilot = { enabled = maybe }\n",
    "array of tables": "[[backend]]\nx = 1\n[backend.model_autopilot]\nenabled = false\n",
    "unclosed string": "[backend]\nx = 'abc\n[backend.model_autopilot]\nenabled = false\n",
    "cut off mid double-quoted string": "[backend.model_autopilot]\nenabled = false\nselected = \"abc",
    "cut off mid single-quoted string": "[backend.model_autopilot]\nenabled = false\nselected = 'abc",
    "double-quoted string with trailing junk": "[backend.model_autopilot]\nenabled = false\nselected = \"abc\" junk\n",
    "single-quoted string with trailing junk": "[backend.model_autopilot]\nenabled = false\nselected = 'abc' junk\n",
}


@pytest.mark.parametrize("name", sorted(UNKNOWN_TOMLS))
def test_fallback_parser_returns_unknown_never_false_for_anything_uncertain(tmp_path, monkeypatch, name):
    monkeypatch.setattr(AP, "_tomllib", None)                  # the python 3.9 path, explicitly
    t, s = files(tmp_path, UNKNOWN_TOMLS[name])
    assert AP._toml_enrolled(t) is None, name
    assert AP.enrolled(t, s, NOW) is None, name                # no state file: still unknown, not False
    assert AP.blocks_model_changes(t, s, NOW) is True


def test_fallback_parser_still_answers_certain_cases(tmp_path, monkeypatch):
    monkeypatch.setattr(AP, "_tomllib", None)
    for text, want in ((ON, True), ("[backend]\nmax_model_slots = 2\n", False), ("", False),
                       ("[backend.model_autopilot]\nenabled = false\n", False),
                       (ON + "private_only = true\n", False),
                       ("[backend]\nx = [1,\n 2]\n[backend.model_autopilot]\nenabled = true\n", True)):
        t, s = files(tmp_path, text)
        assert AP._toml_enrolled(t) is want, text


def test_state_enabled_one_or_an_empty_state_is_never_a_certain_not_enrolled(tmp_path):
    for toml in (None, "[backend]\nx = 1\n"):
        for st in ({"autopilot_state": {"enabled": 1}, "autopilot_phase": "off"},
                   {"autopilot_state": {"enabled": "maybe"}}, {"autopilot_state": []}):
            d = tmp_path / ("c%d" % len(list(tmp_path.iterdir())))
            d.mkdir()
            t, s = files(d, toml, st)
            assert AP.enrolled(t, s, NOW) is None, (toml, st)
    tmp_path = tmp_path / "fresh"
    tmp_path.mkdir()
    t, s = files(tmp_path, None, {"autopilot_state": {}})              # no toml, empty state: no evidence either way
    assert AP.enrolled(t, s, NOW) is None
    (tmp_path / "e").mkdir()
    t, s = files(tmp_path / "e", None, {})
    assert AP.enrolled(t, s, NOW) is None
    (tmp_path / "t").mkdir()
    t, s = files(tmp_path / "t", "[backend]\nx = 1\n", {"autopilot_state": {}})   # the toml says not enrolled: it decides
    assert AP.enrolled(t, s, NOW) is False


def test_a_stale_off_state_is_not_trusted_but_a_fresh_one_is(tmp_path):
    off = {"autopilot_state": {"enabled": False}, "autopilot_phase": "off"}
    t, s = files(tmp_path, None, off)
    assert AP.enrolled(t, s, NOW) is False                                   # fresh "off", no toml
    os.utime(s, (1, 1))
    late = NOW + 2 * AP.STATE_STALE_S
    assert AP.enrolled(t, s, late) is None                                   # stale "off", no toml: unknown
    t2, s2 = files(tmp_path, "[backend]\nx = 1\n", off)
    os.utime(s2, (1, 1))
    assert AP.enrolled(t2, s2, late) is False                                # stale, but the toml answers
    assert AP._state_enrolled(s2, late, AP.STATE_STALE_S) is AP._NOEVID
    assert AP._state_enrolled(tmp_path / "missing.json", NOW, 60) is AP._MISSING


def test_a_phase_off_is_never_paused_even_when_the_toml_says_enrolled(tmp_path):
    f = FakeAP(True, "off")
    assert C.autopilot_hold(lp_of(tmp_path), NOW, ap=f) == "skip: phase off" and f.calls == []


# ---- model_change_blocked
def test_model_change_blocked_fails_closed_on_every_exception():
    class Boom:
        def enrolled(self, *a, **k):
            raise RuntimeError("x")
    assert C.model_change_blocked(Boom()) is True
    assert C.model_change_blocked(FakeAP(False)) is False
    assert C.model_change_blocked(FakeAP(None)) is True and C.model_change_blocked(FakeAP(True)) is True


# ---- bloom_control: every model-changing command is gated, reads are not
@pytest.mark.parametrize("cmd", [["start"], ["switch", "--model", "m1"], ["restart"], ["stop"], ["cluster", "stop"],
                                 ["idle"], ["models", "set", "m1"], ["models", "remove", "m1"]])
@pytest.mark.parametrize("toml", [ON, "[backend\nbroken"])
def test_bloom_control_gates_every_model_changing_command_when_enrolled_or_unknown(tmp_path, cmd, toml):
    bc, cfg = bc_cfg(tmp_path, toml)
    assert bc.run_cli(cfg, cmd, 5) == (64, "skipped: autopilot"), cmd


@pytest.mark.parametrize("cmd", [["status"], ["models", "list"], ["models", "catalog"], ["models", "download", "m1"],
                                 ["autoupdate", "enable"], ["version"]])
def test_bloom_control_leaves_reads_alone_while_enrolled(tmp_path, cmd):
    bc, cfg = bc_cfg(tmp_path, ON)
    assert bc.run_cli(cfg, cmd, 5)[0] == 127, cmd


def test_bloom_control_a_failing_enrollment_check_fails_closed(tmp_path):
    bc, cfg = bc_cfg(tmp_path, "[backend]\nx = 1\n")
    cfg["autopilot_enrolled"] = lambda: (_ for _ in ()).throw(RuntimeError("x"))
    assert bc.run_cli(cfg, ["restart"], 5) == (64, "skipped: autopilot")
    cfg["autopilot_enrolled"] = lambda: False
    assert bc.run_cli(cfg, ["restart"], 5)[0] == 127


# ---- keepwarm / catalog-watch / widen-now / apply-wide: unknown enrollment fails closed
BAD_STATE = "{not json"


def test_keepwarm_unknown_enrollment_sends_nothing_and_not_enrolled_still_works(tmp_path, monkeypatch):
    t, s = files(tmp_path, BAD_STATE and "[backend]\nx = 1\n", BAD_STATE)
    for k, v in (("KEEPWARM_HOME", tmp_path), ("KEEPWARM_TOML", t), ("KEEPWARM_DAEMON_JSON", s),
                 ("KEEPWARM_QUEUE_STATE", tmp_path / "q.json"), ("KEEPWARM_LOCAL_JSON", tmp_path / "l.json"),
                 ("KEEPWARM_LOADED_JSON", tmp_path / "ld.json")):
        monkeypatch.setenv(k, str(v))
    kw = load_script("kw_ap2", "darkbloom-keepwarm.py")
    cfg = kw.load_cfg()
    cfg["enabled"].write_text("")
    seen = []
    monkeypatch.setattr(kw, "ping", lambda c, m: seen.append(m) or (True, "ok"))
    monkeypatch.setattr(kw, "residency", lambda c: seen.append("residency") or (True, set()))
    assert kw.tick(cfg) == 0 and seen == []
    assert "enrollment unknown" in cfg["log"].read_text()
    s.write_text(json.dumps({"autopilot_state": {"enabled": False}, "autopilot_phase": "off"}))   # fresh, certain: not enrolled
    kw.tick(cfg)
    assert seen != []                                       # it acts again once enrollment is a certain False


def test_catalog_watch_unknown_enrollment_stays_a_dry_run(tmp_path, monkeypatch):
    t, s = files(tmp_path, "[backend\nbroken")
    monkeypatch.setenv("DBWATCH_TOML", str(t))
    monkeypatch.setenv("DBWATCH_DAEMON_JSON", str(s))
    monkeypatch.setenv("DBWATCH_LOCK", str(tmp_path / "lock"))
    monkeypatch.setenv("DBWATCH_MANIFEST", str(tmp_path / "man.json"))
    cw = load_script("cw_ap2", "darkbloom-catalog-watch.py")
    seen = []
    monkeypatch.setattr(cw, "observe", lambda: (_ for _ in ()).throw(cw.Abort("stop here")))
    monkeypatch.setattr(cw, "say", lambda m: seen.append(m))
    cw.main(["--apply"])
    assert any("DRY-RUN" in x for x in seen) and any("possibly" in x or "unknown" in x or "autopilot" in x for x in seen)


def test_catalog_watch_not_enrolled_applies(tmp_path, monkeypatch):
    t, s = files(tmp_path, "[backend]\nx = 1\n")
    monkeypatch.setenv("DBWATCH_TOML", str(t))
    monkeypatch.setenv("DBWATCH_DAEMON_JSON", str(s))
    monkeypatch.setenv("DBWATCH_LOCK", str(tmp_path / "lock"))
    monkeypatch.setenv("DBWATCH_MANIFEST", str(tmp_path / "man.json"))
    cw = load_script("cw_ap3", "darkbloom-catalog-watch.py")
    seen = []
    monkeypatch.setattr(cw, "observe", lambda: (_ for _ in ()).throw(cw.Abort("stop here")))
    monkeypatch.setattr(cw, "say", lambda m: seen.append(m))
    cw.main(["--apply"])
    assert not any("DRY-RUN" in x for x in seen)


def test_apply_wide_models_unknown_enrollment_refuses(tmp_path):
    t, s = files(tmp_path, "[backend\nbroken")
    p = run_script([str(HERE / "darkbloom-apply-wide-models.sh"), "--apply", "--models", "x"],
                   {"DBAPPLY_BIN": "/nonexistent/db", "DBAPPLY_TOML": str(t), "DBAPPLY_DAEMON_JSON": str(s)}, tmp_path)
    assert p.returncode == 3 and "possibly enrolled" in p.stdout


def test_widen_now_unknown_enrollment_refuses(tmp_path):
    cfgdir = tmp_path / ".config" / "darkbloom"
    cfgdir.mkdir(parents=True)
    (cfgdir / "provider.toml").write_text("[backend\nbroken")
    p = run_script(["bash", str(HERE / "darkbloom-widen-now.sh")], {"DARKBLOOM_BY_OWNER": "1"}, tmp_path)
    assert p.returncode == 3 and "autopilot" in p.stderr


# ---- bloom_pair: do_huge and do_solo
def _pair(tmp_path, monkeypatch, answer):
    monkeypatch.setenv("BPAIR_HOME", str(tmp_path))
    monkeypatch.setenv("BPAIR_CONFIG", str(tmp_path / "none.json"))
    monkeypatch.setenv("BPAIR_SSH", fake_ssh(tmp_path, answer))
    import bloom_pair as bp
    cfg = bp.load_config()
    cfg.update(leader="sorna", follower="nublar", macs={"sorna": {"name": "sorna"}, "nublar": {"name": "nublar"}})
    monkeypatch.setattr(bp, "mac", lambda c, role: {"name": c[role]})
    return bp, cfg


def test_do_huge_refuses_while_enrolled_or_unknown_before_staging_anything(tmp_path, monkeypatch):
    for ans in ("AUTOPILOT=1", "AUTOPILOT=?"):
        bp, cfg = _pair(tmp_path, monkeypatch, ans)
        calls = []
        monkeypatch.setattr(bp, "huge_ready", lambda c: (True, "", [{"name": "sorna"}, {"name": "nublar"}]))
        monkeypatch.setattr(bp, "macof", lambda c, n: {"name": n})
        monkeypatch.setattr(bp, "stage_model", lambda *a, **k: calls.append("stage") or {"ok": True})
        monkeypatch.setattr(bp, "managers_off", lambda *a, **k: calls.append("managers_off") or (True, "", ""))
        r = bp.do_huge(cfg, "bigmodel", True)
        assert r["ok"] is False and r["failed_step"] == "preflight" and "autopilot" in r["detail"], ans
        assert r["nothing_changed"] is True and calls == []


def test_do_solo_skips_cluster_stop_while_enrolled_but_still_hands_the_managers_back(tmp_path, monkeypatch):
    bp, cfg = _pair(tmp_path, monkeypatch, "AUTOPILOT=1")
    ran = []
    monkeypatch.setattr(bp, "autopilot_enrolled", lambda m: True)
    monkeypatch.setattr(bp, "run_on", lambda m, cmd, t: ran.append(cmd) or (0, "", ""))
    monkeypatch.setattr(bp, "managers_on", lambda c, s: [("manager on", True, "")])
    monkeypatch.setattr(bp, "api_clear", lambda: None)
    monkeypatch.setattr(bp, "DOWN_HOOKS", {})
    res = bp.solo_steps(cfg, {"kind": "big"}, "solo")
    assert not any("cluster stop" in c for c in ran)
    assert ("cluster stop (skipped)", True) == res[0][:2] and "autopilot" in res[0][2]
    assert ("manager on", True, "") in res


def test_do_solo_still_stops_the_cluster_when_not_enrolled(tmp_path, monkeypatch):
    bp, cfg = _pair(tmp_path, monkeypatch, "AUTOPILOT=0")
    ran = []
    monkeypatch.setattr(bp, "autopilot_enrolled", lambda m: False)
    monkeypatch.setattr(bp, "run_on", lambda m, cmd, t: ran.append(cmd) or (0, "", ""))
    monkeypatch.setattr(bp, "cluster_status", lambda m: {})
    monkeypatch.setattr(bp, "needs_local_stop", lambda st: False)
    monkeypatch.setattr(bp, "managers_on", lambda c, s: [])
    monkeypatch.setattr(bp, "api_clear", lambda: None)
    monkeypatch.setattr(bp, "DOWN_HOOKS", {})
    res = bp.solo_steps(cfg, {"kind": "big"}, "solo")
    assert any(" cluster stop" in c for c in ran) and res[0][0] == "cluster stop (leader)"


def test_the_huge_down_path_needs_no_probe_and_never_stops_a_cluster(tmp_path, monkeypatch):
    bp, cfg = _pair(tmp_path, monkeypatch, "AUTOPILOT=1")
    ran = []
    monkeypatch.setattr(bp, "autopilot_enrolled", lambda m: True)
    monkeypatch.setattr(bp, "run_on", lambda m, cmd, t: ran.append(cmd) or (0, "", ""))
    monkeypatch.setattr(bp, "managers_on", lambda c, s: [])
    monkeypatch.setattr(bp, "api_clear", lambda: None)
    monkeypatch.setattr(bp, "DOWN_HOOKS", {})
    res = bp.solo_steps(cfg, {"kind": "huge"}, "solo")
    assert ran == [] and not any("skipped" in r[0] for r in res)


# ---- the CLI wrapper: only exit 0 is success
def test_a_cli_exit_code_of_one_is_a_failure():
    for rc in (1, 2, 126, -9):
        def run(argv, **k):
            return types.SimpleNamespace(returncode=rc, stdout="", stderr="")
        assert AP.pause(run=run)[0] is False and AP.resume(run=run)[0] is False, rc

    def ok(argv, **k):
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")
    assert AP.pause(run=ok) == (True, "ok")


# ---- the lease no longer drives the pause: a hand-back never re-pauses, a missing lease never blocks a resume
def test_a_handback_lease_state_never_re_pauses_and_a_held_lease_alone_never_pauses(tmp_path):
    c = C.config({"QUEUE_BLOOMGAUGE_CONTROL": "on"}, tmp_path)
    f = FakeAP(True, "active")
    cl = FakeClient(manager_on=False)
    C.lease_save(c["lease_path"], {"state": "HANDBACK", "since": 1.0, "heartbeat": NOW, "daemon_pid": 1, "prior_manager_on": True})
    T.tick(IDLE, NOW, c, cl, ap=f)
    T.tick(IDLE, NOW + 1, c, cl, ap=f)
    C.lease_save(c["lease_path"], {"state": "HELD", "since": 1.0, "heartbeat": NOW, "daemon_pid": 1, "prior_manager_on": True})
    T.tick(IDLE, NOW + 2, c, cl, ap=f)
    assert f.calls == []


def test_guard_with_a_handback_lease_does_not_touch_autopilot_and_no_record_means_no_call(tmp_path):
    c = C.config({"QUEUE_BLOOMGAUGE_CONTROL": "on"}, tmp_path)
    f = FakeAP(True, "paused")
    C.lease_save(c["lease_path"], {"state": "HANDBACK", "since": 1.0, "heartbeat": NOW - 5000, "daemon_pid": 1})
    G.guard(NOW, c, FakeClient(), alive=lambda p: False, ap=f)
    G.guard(NOW, C.config({}, tmp_path / "nolease"), FakeClient(), alive=lambda p: False, ap=f)
    assert f.calls == []


def test_the_guard_does_not_call_bloomgauge_when_the_control_is_off(tmp_path, monkeypatch):
    c = C.config({}, tmp_path)
    f = FakeAP(True, "active")
    C.autopilot_hold(c["ledger_path"], NOW - 700, ap=f)
    cl = FakeClient()
    G.guard(NOW, c, cl, alive=lambda p: False, ap=f)
    assert f.calls == ["pause", "resume"] and cl.writes == []


# ---- the queue: honest hold, one alert, no cold load while enrolled
@pytest.fixture(scope="module")
def oq():
    return load_script("oq_ap_guard", "ollama-queue.py")


def test_listed_but_evicted_is_not_held_for_a_rewarm_that_never_comes_while_enrolled(oq, tmp_path, monkeypatch):
    st = tmp_path / "kw.json"
    st.write_text(json.dumps({"heartbeat": NOW, "hold": [], "missing": []}))
    ld = tmp_path / "loaded.json"
    ld.write_text(json.dumps({"models": ["other"]}))
    monkeypatch.setenv("DARKBLOOM_LOADED_JSON", str(ld))
    for enr, want in ((True, None), (None, None)):
        monkeypatch.setattr(oq, "_autopilot_enrolled", lambda e=enr: e)
        assert oq.darkbloom_warm_hold("M1", now=NOW, state_path=str(st)) is want
    monkeypatch.setattr(oq, "_autopilot_enrolled", lambda: False)
    assert "will re-warm it" in oq.darkbloom_warm_hold("M1", now=NOW, state_path=str(st))
    st.write_text(json.dumps({"heartbeat": NOW, "hold": ["m1"], "missing": []}))     # an explicit hold is still honoured
    monkeypatch.setattr(oq, "_autopilot_enrolled", lambda: True)
    assert "re-warming" in oq.darkbloom_warm_hold("M1", now=NOW, state_path=str(st))


def test_enrolled_unloaded_model_waits_with_an_honest_reason_and_one_alert(oq, monkeypatch):
    monkeypatch.setitem(oq._AP_WAIT_ALERT, "at", None)
    alerts = []
    al = lambda key, msg, **k: alerts.append((key, msg, k))
    n = oq.darkbloom_autopilot_wait("M1", NOW, enr=True, loaded={"other"}, alert=al)
    assert n is not None and n["code"] == "infra-darkbloom" or n is not None
    text = json.dumps(n)
    assert "Autopilot" in text and "re-warm" not in text and "keepwarm" not in text.lower()
    assert len(alerts) == 1 and alerts[0][0] == "darkbloom-autopilot-hold"
    oq.darkbloom_autopilot_wait("M1", NOW + 60, enr=True, loaded={"other"}, alert=al)
    assert len(alerts) == 1                                                            # one per window
    oq.darkbloom_autopilot_wait("M1", NOW + oq.AP_WAIT_ALERT_EVERY_S + 1, enr=True, loaded=set(), alert=al)
    assert len(alerts) == 2


def test_unknown_enrollment_also_waits_and_a_loaded_or_not_enrolled_model_goes(oq, monkeypatch):
    monkeypatch.setitem(oq._AP_WAIT_ALERT, "at", None)
    quiet = lambda *a, **k: None
    assert oq.darkbloom_autopilot_wait("M1", NOW, enr=None, loaded={"x"}, alert=quiet) is not None
    assert oq.darkbloom_autopilot_wait("M1", NOW, enr=None, loaded=None, alert=quiet) is not None      # unreadable list
    assert oq.darkbloom_autopilot_wait("M1", NOW, enr=True, loaded={"m1"}, alert=quiet) is None         # loaded: no cold load
    assert oq.darkbloom_autopilot_wait("M1", NOW, enr=False, loaded={"x"}, alert=quiet) is None


def test_the_launch_gate_applies_the_autopilot_wait_for_a_listed_model_only_while_ready(oq, monkeypatch):
    seen = []
    monkeypatch.setattr(oq, "darkbloom_hold_wait", lambda m, n: None)
    monkeypatch.setattr(oq, "darkbloom_crash_wait", lambda m, n: None)
    monkeypatch.setattr(oq, "darkbloom_cold_gate", lambda m, n: None)
    monkeypatch.setattr(oq, "darkbloom_autopilot_wait", lambda m, n: seen.append(m) or {"code": "ap"})
    assert oq.darkbloom_launch_wait("M1", NOW, ready=True) == {"code": "ap"} and seen == ["M1"]


def test_drift_alert_and_fix_hint_say_autopilot_picks_and_bloomgauge_is_off(oq):
    for enr in (True, None):
        h = oq.darkbloom_fix_hint({"m1"}, mode="off", enr=enr)
        a = oq.darkbloom_drift_alert(["m1"], {}, NOW, mode="off", enr=enr)
        for txt in (h, a):
            assert "Autopilot" in txt and "BloomGauge is off" in txt and "in BloomGauge" not in txt
    assert "pick" not in oq.darkbloom_fix_hint({"m1"}, mode="off", enr=False).replace("picking", "")


# ================================================================ round 2
# ---- 1: the queue's own pause must not starve a job that only waits for Autopilot to load its model
def _row(jid, status="pending", model="m1", pref="auto"):
    return {"id": jid, "status": status, "model": model, "host_pref": pref, "label": jid}


@pytest.fixture
def ap_queue(oq, monkeypatch):
    monkeypatch.setattr(oq, "_darkbloom_url", lambda: "http://198.51.100.7:8000")
    monkeypatch.setattr(oq, "_darkbloom_model", lambda m: m)
    monkeypatch.setattr(oq, "_is_darkbloom_only_model", lambda m, served=None: ":" not in str(m))
    monkeypatch.setitem(oq._AP_WAIT_ALERT, "at", NOW)            # no alert from the check itself
    monkeypatch.setattr(oq, "darkbloom_loaded_models", lambda path=None: {"other"})
    monkeypatch.setattr(oq, "_autopilot_enrolled", lambda: True)
    return oq


def test_a_pending_job_for_a_listed_not_loaded_model_is_not_gpu_work_while_enrolled(ap_queue):
    oq = ap_queue
    st = {"jobs": [_row("a1")]}
    w = oq._bloomgauge_work(st, lambda j: j.get("id"), NOW)
    assert w["busy"] is True and w["gpu_busy"] is False          # BloomGauge-era "busy" is unchanged; the pause is not


def test_loaded_running_or_not_enrolled_work_still_counts_as_gpu_work(ap_queue, monkeypatch):
    oq = ap_queue
    pk = lambda j: j.get("id")
    assert oq._bloomgauge_work({"jobs": [_row("a1", model="other")]}, pk, NOW)["gpu_busy"] is True     # loaded: it will run
    assert oq._bloomgauge_work({"jobs": [_row("a1", "running")]}, pk, NOW)["gpu_busy"] is True        # running
    assert oq._bloomgauge_work({"jobs": [_row("a1"), _row("a2", model="other")]}, pk, NOW)["gpu_busy"] is True
    monkeypatch.setattr(oq, "_autopilot_enrolled", lambda: False)
    assert oq._bloomgauge_work({"jobs": [_row("a1")]}, pk, NOW)["gpu_busy"] is True                   # not enrolled: no wait


def test_no_work_is_no_gpu_work_and_a_gpu_busy_check_that_fails_says_busy(ap_queue, monkeypatch):
    oq = ap_queue
    assert oq._gpu_busy({"jobs": []}, False, NOW) is False
    monkeypatch.setattr(oq, "bloom_lane_work", lambda jobs: (_ for _ in ()).throw(RuntimeError("x")))
    assert oq._gpu_busy({"jobs": [_row("a1")]}, True, NOW) is True


def test_the_pause_step_follows_gpu_busy_not_busy(ap_cfg):
    c, f = ap_cfg, FakeAP(True, "active")
    waiting = {"busy": True, "why": "1 lane row(s)", "target": "m1", "gpu_busy": False}
    assert T.autopilot_step(waiting, NOW, c, ap=f) is None and f.calls == []         # nothing to pause for
    assert T.autopilot_step(dict(waiting, gpu_busy=True), NOW + 30, c, ap=f) == "paused"


def test_a_sender_without_gpu_busy_is_judged_by_busy(ap_cfg):
    c, f = ap_cfg, FakeAP(True, "active")
    assert T.autopilot_step(BUSY, NOW, c, ap=f) == "paused" and f.calls == ["pause"]


def test_a_pause_of_ours_is_resumed_once_the_only_work_left_is_waiting_for_autopilot(ap_cfg):
    c, f = ap_cfg, FakeAP(True, "active")
    assert T.autopilot_step(BUSY, NOW, c, ap=f) == "paused"
    waiting = {"busy": True, "why": "w", "target": None, "gpu_busy": False}
    T.autopilot_step(waiting, NOW + 30, c, ap=f)
    assert T.autopilot_step(waiting, NOW + 30 + c["idle_s"], c, ap=f) == "resumed"    # Autopilot is free to load it


@pytest.fixture
def hosts(ap_queue, monkeypatch):
    """A worker with an 11 GB Unraid-like host (small) and no other Ollama host; sizes unknown unless a test sets one."""
    oq = ap_queue
    box = {"size": None, "table": {"unraid": {"url": "http://203.0.113.9:11434", "usable_bytes": 11 * 10**9}}}
    monkeypatch.setattr(oq, "_hosts_table", lambda w: box["table"])
    monkeypatch.setattr(oq, "_big_host_name", lambda w: "studio")
    monkeypatch.setattr(oq, "_small_host_name", lambda w: "unraid")
    monkeypatch.setattr(oq, "_model_size_cached", lambda w, m: box["size"])
    monkeypatch.setattr(oq, "_lane_name", lambda u: "unraid" if u == "http://203.0.113.9:11434" else u)
    monkeypatch.setattr(oq, "_cluster_held", lambda m: False)
    monkeypatch.setattr(oq, "_cluster_route", lambda m: None)
    return box


def test_an_auto_row_waiting_on_an_autopilot_only_model_tries_a_lane_it_fits(hosts, ap_queue, monkeypatch):
    oq, unraid = ap_queue, "http://203.0.113.9:11434"
    small = _row("t1", model="m1:7b")                            # not Darkbloom-only, small: another lane can run it
    only = _row("d1", model="m1")                                # Darkbloom-only: keeps waiting, with the honest reason
    assert oq._auto_row_leaves_autopilot_wait(small, "auto", {}) == [unraid]
    assert oq._auto_row_leaves_autopilot_wait(only, "auto", {}) == []
    assert oq._auto_row_leaves_autopilot_wait(small, "studio-db", {}) == []              # a pinned pref never leaves
    monkeypatch.setattr(oq, "darkbloom_loaded_models", lambda path=None: {"m1:7b"})
    assert oq._auto_row_leaves_autopilot_wait(small, "auto", {}) == []                   # loaded: it runs here
    monkeypatch.setattr(oq, "darkbloom_loaded_models", lambda path=None: {"other"})
    monkeypatch.setattr(oq, "_autopilot_enrolled", lambda: False)
    assert oq._auto_row_leaves_autopilot_wait(small, "auto", {}) == []                   # not enrolled: no wait at all


def test_a_too_big_auto_row_never_leaves_the_autopilot_wait_for_the_small_host(hosts, ap_queue):
    oq = ap_queue
    big = _row("t1", model="qwen3.8:27b")                        # 17 GB against an 11 GB budget (the 2026-10-13 bug)
    assert oq._auto_row_leaves_autopilot_wait(big, "auto", {}) == []
    hosts["size"] = 17 * 10**9
    assert oq._auto_row_leaves_autopilot_wait(big, "auto", {}) == []                     # a known size says the same
    assert oq._candidate_lanes(dict(big, num_ctx=4096), {}) == ["http://198.51.100.7:8000"]   # it keeps waiting
    hosts["size"] = 4 * 10**9
    assert oq._auto_row_leaves_autopilot_wait(_row("t2", model="m1:7b"), "auto", {}) == ["http://203.0.113.9:11434"]
    hosts["size"] = None
    assert oq._auto_row_leaves_autopilot_wait(_row("t3", model="tagnosize:latest"), "auto", {}) == []   # no proof of fit
    hosts["table"] = {"unraid": {"url": "http://203.0.113.9:11434", "usable_bytes": None}}
    assert oq._auto_row_leaves_autopilot_wait(_row("t4", model="m1:7b"), "auto", {}) == []          # unmeasured budget


def test_the_leave_check_needs_proof_of_fit_and_never_picks_the_darkbloom_box_or_a_darkbloom_only_model(hosts, ap_queue,
                                                                                                    monkeypatch):
    oq = ap_queue
    big = {"url": "http://203.0.113.20:11434", "usable_bytes": 44 * 10**9}
    hosts["table"] = {"studio": big}
    # a big-budget host accepts an unparseable name by the pure rule; here that is no proof, so the row keeps waiting
    assert oq._auto_row_leaves_autopilot_wait(_row("t1", model="tagnosize:latest"), "auto", {}) == []
    # a host named like the big one is this Mac's GPU even when its URL is neither loopback nor the Studio URL
    assert oq._auto_row_leaves_autopilot_wait(_row("t2", model="m1:7b"), "auto", {}) == []
    hosts["table"] = {"other": big}
    assert oq._auto_row_leaves_autopilot_wait(_row("t2", model="m1:7b"), "auto", {}) == [big["url"]]   # any other name is fine
    hosts["table"] = {"studio": big}
    monkeypatch.setattr(oq, "_lane_name", lambda u: "studio-db")                       # that host IS this Mac's GPU
    assert oq._auto_row_leaves_autopilot_wait(_row("t3", model="m1:7b"), "auto", {}) == []
    monkeypatch.setattr(oq, "_lane_name", lambda u: u)
    assert oq._auto_row_leaves_autopilot_wait(_row("d1", model="tiny-3b"), "auto", {}) == []   # Darkbloom-only: no colon


def test_candidate_lanes_for_a_waiting_auto_row_is_not_the_darkbloom_lane(hosts, ap_queue, monkeypatch):
    oq = ap_queue
    lanes = oq._candidate_lanes(dict(_row("t1", model="m1:7b"), num_ctx=4096), {})
    assert lanes == ["http://203.0.113.9:11434"]
    monkeypatch.setattr(oq, "_autopilot_enrolled", lambda: False)
    assert oq._candidate_lanes(dict(_row("t1", model="m1:7b"), num_ctx=4096), {}) == ["http://198.51.100.7:8000"]


def test_busy_work_that_is_not_lane_rows_is_still_gpu_work(ap_queue):
    oq = ap_queue
    assert oq._gpu_busy({"jobs": []}, True, NOW) is True                              # busy for another reason: say busy


def test_the_waiting_row_check_never_raises_an_alert(ap_queue, monkeypatch):
    oq, got = ap_queue, []
    monkeypatch.setitem(oq._AP_WAIT_ALERT, "at", None)                                # an alert would be due
    monkeypatch.setattr(oq, "_control_alert", lambda *a, **k: got.append(a))
    assert oq._job_waits_on_autopilot(_row("a1")) is True
    assert got == [] and oq._AP_WAIT_ALERT["at"] is None


# ---- 2 (round 3): a row running on another lane is not work on this Mac's GPU
def test_a_running_row_on_another_lane_is_not_gpu_work_and_does_not_starve_a_pinned_row(ap_queue, monkeypatch):
    oq = ap_queue
    monkeypatch.setattr(oq, "_lane_name", lambda u: {"unraid": "unraid", "studio-db": "studio-db"}.get(u, u))
    pk = lambda j: j.get("id")
    on_unraid = dict(_row("r1", "running", model="m1:7b"), lane="unraid")
    waiting = _row("w1", model="m1", pref="studio-db")
    st = {"jobs": [on_unraid, waiting]}
    assert [i for i, _ in oq.bloom_lane_work(st["jobs"])] == ["w1"]
    assert oq._bloomgauge_work(st, pk, NOW)["gpu_busy"] is False
    on_mac = dict(on_unraid, lane="studio-db")
    assert oq._bloomgauge_work({"jobs": [on_mac, waiting]}, pk, NOW)["gpu_busy"] is True
    nolane = dict(on_unraid)
    nolane.pop("lane")
    assert oq._bloomgauge_work({"jobs": [nolane]}, pk, NOW)["gpu_busy"] is True       # just launched: lane not recorded yet


def test_the_wait_alert_says_the_queue_does_not_pause_autopilot_for_it(oq, monkeypatch):
    monkeypatch.setitem(oq._AP_WAIT_ALERT, "at", None)
    got = []
    oq.darkbloom_autopilot_wait("M1", NOW, enr=True, loaded=set(), alert=lambda k, m, **kw: got.append(m))
    assert got and "does not pause Autopilot" in got[0]
    got.clear()
    monkeypatch.setitem(oq._AP_WAIT_ALERT, "at", None)                                # an alert would be due
    assert oq.darkbloom_autopilot_wait("M1", NOW, enr=True, loaded=set(), alert=lambda k, m, **kw: got.append(m),
                                       quiet=True) is not None
    assert got == [] and oq._AP_WAIT_ALERT["at"] is None


# ---- 2: the queue in the container reads the Mac's enrollment facts, never its own (missing) files
@pytest.fixture
def remote(oq, monkeypatch, tmp_path):
    monkeypatch.setattr(oq.queue_config, "agent_url", lambda: "http://192.0.2.50:8765")
    monkeypatch.setenv("DARKBLOOM_LOADED_JSON", str(tmp_path / "absent.json"))      # the container has no such file
    box = {"facts": None}
    monkeypatch.setattr(oq, "_agent_lane_facts", lambda refresh=True: box["facts"])
    return box


@pytest.mark.parametrize("facts,want", [
    ({"autopilot": {"enrolled": True}}, True), ({"autopilot": {"enrolled": False}}, False),
    ({"autopilot": {"enrolled": None}}, None), ({"autopilot": {}}, None), ({}, None), (None, None),
    ({"autopilot": {"enrolled": "false"}}, None), ({"autopilot": {"enrolled": 0}}, None), ({"autopilot": "no"}, None)])
def test_container_enrollment_is_the_macs_fact_and_anything_else_is_unknown(oq, remote, facts, want):
    remote["facts"] = facts
    assert oq._autopilot_enrolled() is want


def test_container_loaded_models_come_from_the_macs_facts(oq, remote):
    remote["facts"] = {"loaded_models": {"models": ["M1", "m2"]}}
    assert oq.darkbloom_loaded_models() == {"m1", "m2"}
    remote["facts"] = {}
    assert oq.darkbloom_loaded_models() is None


def test_container_cold_load_goes_past_nothing_when_the_mac_says_enrolled_or_cannot_say(oq, remote, monkeypatch):
    monkeypatch.setitem(oq._AP_WAIT_ALERT, "at", NOW)
    q = lambda *a, **k: None
    remote["facts"] = {"autopilot": {"enrolled": True}, "loaded_models": {"models": ["other"]}}
    assert oq.darkbloom_autopilot_wait("M1", NOW, alert=q) is not None            # waits: no cold load past Autopilot
    remote["facts"] = {"loaded_models": {"models": ["other"]}}                       # an old service: no fact = unknown
    assert oq.darkbloom_autopilot_wait("M1", NOW, alert=q) is not None
    remote["facts"] = None                                                          # the Mac does not answer
    assert oq.darkbloom_autopilot_wait("M1", NOW, alert=q) is not None
    remote["facts"] = {"autopilot": {"enrolled": False}, "loaded_models": {"models": ["other"]}}
    assert oq.darkbloom_autopilot_wait("M1", NOW, alert=q) is None                  # the Mac says: not enrolled
    remote["facts"] = {"autopilot": {"enrolled": True}, "loaded_models": {"models": ["m1"]}}
    assert oq.darkbloom_autopilot_wait("M1", NOW, alert=q) is None                  # loaded: goes


def test_container_fix_hint_does_not_claim_not_enrolled_when_the_mac_is_enrolled_or_silent(oq, remote):
    for facts in ({"autopilot": {"enrolled": True}}, None):
        remote["facts"] = facts
        h = oq.darkbloom_fix_hint({"m1"}, mode="off")
        assert "Autopilot" in h and "not enrolled" not in h.lower()


@pytest.fixture(scope="module")
def qa():
    return load_script("qa_ap_guard", "queue-agent.py")


def test_the_status_service_reports_the_enrollment_fact_fail_closed(qa, tmp_path):
    t, s = files(tmp_path, ON)
    assert qa.autopilot_enrolled(t, s) is True
    t, s = files(tmp_path, "[backend]\nx = 1\n")
    assert qa.autopilot_enrolled(t, tmp_path / "none.json") is False
    t, s = files(tmp_path, "[backend\nbroken")
    assert qa.autopilot_enrolled(t, s) is None                                      # unreadable: unknown, never False
    assert qa.autopilot_enrolled(tmp_path / "x.toml", tmp_path / "x.json") is False


def test_the_lane_plan_facts_carry_the_enrollment_and_the_work_carries_gpu_busy(qa, tmp_path, monkeypatch):
    lp = qa.lane_plan_mod()
    t, s = files(tmp_path, ON)
    import dataclasses
    src = dataclasses.replace(lp.Sources(), provider_toml=t, daemon_state=s)
    doc = qa.lane_plan_payload(NOW, sources=src, pid_alive=lambda p: False)
    assert doc["facts"]["autopilot"] == {"enrolled": True}
    w, _a, _e, bad = qa.validate_bg_work({"busy": True, "why": "x", "target": None, "gpu_busy": False})
    assert bad is None and w["gpu_busy"] is False
    w, *_ = qa.validate_bg_work({"busy": True, "why": "x", "target": None})
    assert "gpu_busy" not in w
    assert qa.validate_bg_work({"busy": True, "why": "x", "gpu_busy": "no"})[3]


# ---- 3: an unreadable enrollment never reports a skipped cluster stop as done
def test_unknown_enrollment_makes_the_cluster_stop_a_failed_retryable_step(tmp_path, monkeypatch):
    bp, cfg = _pair(tmp_path, monkeypatch, "AUTOPILOT=?")
    cleared, ran = [], []
    monkeypatch.setattr(bp, "autopilot_enrolled", lambda m: None)
    monkeypatch.setattr(bp, "run_on", lambda m, cmd, t: ran.append(cmd) or (0, "", ""))
    monkeypatch.setattr(bp, "managers_on", lambda c, s: [("manager on", True, "")])
    monkeypatch.setattr(bp, "api_clear", lambda: cleared.append(1))
    monkeypatch.setattr(bp, "DOWN_HOOKS", {})
    res = bp.solo_steps(cfg, {"kind": "big"}, "solo")
    step = [r for r in res if r[0] == bp.RETRY_STEP]
    assert step and step[0][1] is False and "unknown" in step[0][2]
    assert not any("cluster stop" in c for c in ran) and cleared == []              # not stopped, record not forgotten


def test_do_solo_with_unknown_enrollment_leaves_the_state_alone_and_a_later_run_stops_it(tmp_path, monkeypatch):
    bp, cfg = _pair(tmp_path, monkeypatch, "AUTOPILOT=?")
    before = {"phase": "big", "kind": "big", "model": "bigmodel", "since": 1.0}
    bp.state_save(before)
    answer, cleared, ran = {"v": None}, [], []
    monkeypatch.setattr(bp, "autopilot_enrolled", lambda m: answer["v"])
    monkeypatch.setattr(bp, "run_on", lambda m, cmd, t: ran.append(cmd) or (0, "", ""))
    monkeypatch.setattr(bp, "cluster_status", lambda m: {})
    monkeypatch.setattr(bp, "needs_local_stop", lambda st: False)
    monkeypatch.setattr(bp, "managers_on", lambda c, s: [])
    monkeypatch.setattr(bp, "api_clear", lambda: cleared.append(1))
    monkeypatch.setattr(bp, "DOWN_HOOKS", {})
    r = bp.do_solo(cfg, True)
    assert r["ok"] is False and r.get("retry") is True
    assert bp.state_load() == before and cleared == []
    answer["v"] = False                                                              # the next attempt can read it
    r = bp.do_solo(cfg, True)
    assert r["ok"] is True and bp.state_load()["phase"] == "solo" and cleared == [1]
    assert any("cluster stop" in c for c in ran)


# ---- 4: one odd phase read never costs us the pause
def test_a_single_non_paused_read_keeps_ownership_and_two_in_a_row_drop_it(tmp_path):
    lp = lp_of(tmp_path)
    f = FakeAP(True, "active")
    assert C.autopilot_hold(lp, NOW, ap=f) == "paused"
    f.ph = "active"                                                                  # one flicker
    assert C.autopilot_hold(lp, NOW + 30, ap=f).startswith("skip: phase not paused")
    assert C.autopilot_owned(lp) is True
    f.ph = "paused"
    assert C.autopilot_hold(lp, NOW + 60, ap=f) == "skip: already ours"              # back: the count starts over
    assert "np" not in rec_of(lp)
    f.ph = "active"
    C.autopilot_hold(lp, NOW + 90, ap=f)
    assert C.autopilot_owned(lp) is True                                             # still only one in a row
    assert C.autopilot_hold(lp, NOW + 120, ap=f) == "dropped: owner resumed"
    assert C.autopilot_owned(lp) is False
    assert C.autopilot_hold(lp, NOW + 150, ap=f).startswith("skip: held off") and f.calls == ["pause"]


# ---- 5: a clock that goes back freezes nothing
def test_run_async_throttle_survives_a_backward_clock_jump(monkeypatch):
    seen = []
    monkeypatch.setitem(T._STATE, "thread", None)
    monkeypatch.setitem(T._STATE, "last", 100000.0)
    assert T.run_async(BUSY, 100010.0, {"tick_s": 30}, fn=lambda w, n, c: seen.append(n)) is False   # inside the window
    assert T.run_async(BUSY, 500.0, {"tick_s": 30}, fn=lambda w, n, c: seen.append(n)) is True       # the clock went back
    T._STATE["thread"].join(5)
    assert seen == [500.0]
    assert T.run_async(BUSY, 510.0, {"tick_s": 30}, fn=lambda w, n, c: seen.append(n)) is False      # throttled again from there


def test_the_idle_window_survives_a_backward_clock_jump(ap_cfg, monkeypatch):
    c, f = ap_cfg, FakeAP(True, "active")
    assert T.autopilot_step(BUSY, NOW, c, ap=f) == "paused"
    monkeypatch.setitem(T._STATE, "ap_idle_since", NOW + 100000.0)                  # recorded before the clock went back
    assert T.autopilot_step(IDLE, NOW + 60, c, ap=f) is None
    assert T.autopilot_step(IDLE, NOW + 60 + c["idle_s"], c, ap=f) == "resumed"


def test_a_heartbeat_from_the_future_is_stale_for_the_deadman_and_the_lease_guard(tmp_path):
    c = C.config({}, tmp_path)
    f = FakeAP(True, "active")
    C.autopilot_hold(c["ledger_path"], NOW + 99999, ap=f, pid=4242)                  # beat written by a clock that ran ahead
    assert G.guard(NOW, c, FakeClient(), alive=lambda p: True, ap=f) is None and f.calls == ["pause"]   # holder alive: leave it
    G.guard(NOW, c, FakeClient(), alive=lambda p: False, ap=f)
    assert f.calls == ["pause"]                      # a future AP heartbeat is age unknown: re-stamped, not resumed (round 4)
    c2 = C.config({"QUEUE_BLOOMGAUGE_CONTROL": "on"}, tmp_path)
    C.lease_save(c2["lease_path"], {"state": "HELD", "since": 1.0, "heartbeat": NOW + 99999, "daemon_pid": 4242,
                                    "prior_manager_on": True})
    d = G.guard(NOW, c2, FakeClient(manager_on=False), alive=lambda p: False, ap=FakeAP(True, "active"))
    assert d is not None and d["cause"] == "deadman"
    C.lease_save(c2["lease_path"], {"state": "HELD", "since": 1.0, "heartbeat": NOW + 30, "daemon_pid": 4242,
                                    "prior_manager_on": True})                       # a small skew is still fresh
    assert G.guard(NOW, c2, FakeClient(manager_on=False), alive=lambda p: False, ap=FakeAP(True, "active")) is None


def test_a_pause_stamped_in_the_future_is_age_unknown_not_six_hours_old(tmp_path):
    lp = lp_of(tmp_path)
    f = FakeAP(True, "active")
    C._ap_write(lp, {"ours": True, "ts": NOW + 99999, "hb": NOW, "pid": 1})      # the clock went back after the pause
    f.ph = "paused"
    alerts = []
    assert C.autopilot_hold(lp, NOW, ap=f, deliver=lambda k, m: alerts.append(k)) == "skip: already ours"
    assert f.calls == [] and alerts == [] and rec_of(lp)["ts"] == NOW                # re-stamped to now
    assert C.autopilot_hold(lp, NOW + C.AP_MAX_PAUSE_S + 1, ap=f) == "resumed: max age"   # and it ages out from there
    C._ap_write(lp, {"ours": False, "last_try": NOW + 99999, "err": "exit 1"})
    f.ph = "active"
    assert C.autopilot_hold(lp, NOW, ap=f) == "paused"


# ---- 3, 4 (round 3)
def test_release_drops_ownership_only_after_two_non_paused_reads_in_a_row(tmp_path):
    lp = lp_of(tmp_path)
    f = FakeAP(True, "active")
    C.autopilot_hold(lp, NOW, ap=f)
    f.ph = "active"                                                # one flicker
    assert C.autopilot_release(lp, NOW + 5, ap=f).startswith("skip: phase not paused") and C.autopilot_owned(lp)
    f.ph = "paused"                                                # it was a flicker: the count restarts
    assert C.autopilot_release(lp, NOW + 6, ap=f) == "resumed" and f.calls == ["pause", "resume"]
    C.autopilot_hold(lp, NOW + 100, ap=f)
    f.ph = "active"
    C.autopilot_release(lp, NOW + 105, ap=f)
    f.ph = "paused"
    f.resume_ok = False
    C.autopilot_release(lp, NOW + 106, ap=f)                       # a failed resume keeps the record, np cleared
    assert C.autopilot_owned(lp) and not rec_of(lp).get("np")
    f.ph = "active"
    assert C.autopilot_release(lp, NOW + 107, ap=f).startswith("skip: phase not paused") and C.autopilot_owned(lp)


# ---- round 4
def test_a_single_bundle_row_running_on_another_lane_is_not_gpu_work(ap_queue, monkeypatch):
    oq = ap_queue
    monkeypatch.setattr(oq, "_lane_name", lambda u: {"unraid": "unraid", "studio-db": "studio-db"}.get(u, u))
    pk = lambda j: "B1"
    on_unraid = dict(_row("r1", "running", model="m1:7b"), lane="unraid")
    w = oq._bloomgauge_work({"jobs": [on_unraid]}, pk, NOW)
    assert w["busy"] is True and "bundle B1" in w["why"] and w["gpu_busy"] is False      # busy for BloomGauge, not the GPU
    assert oq._bloomgauge_work({"jobs": [dict(on_unraid, lane="studio-db")]}, pk, NOW)["gpu_busy"] is True
    nolane = dict(on_unraid)
    nolane.pop("lane")
    assert oq._gpu_busy({"jobs": [nolane]}, True, NOW) is True                          # M01: no lane = on this GPU
    # a pending row pinned to the Unraid host is not GPU work on this Mac either (the _off_lane rule)
    other = dict(_row("p1", "pending", model="m1:7b", pref="unraid"))
    assert oq._bloomgauge_work({"jobs": [on_unraid, other]}, pk, NOW)["gpu_busy"] is False
    auto = dict(_row("p2", "pending", model="m1:7b", pref="auto"))
    # M4: a user-held row is left out of the live rows (it is not work), so it neither keeps nor breaks the verdict
    held = dict(auto, user_hold=True)
    assert oq._gpu_busy({"jobs": [on_unraid, held]}, True, NOW) is False
    assert oq._gpu_busy({"jobs": [held]}, True, NOW) is True        # nothing live at all: fails toward busy


def test_a_pending_prompt_row_and_a_fit_rerouted_row_still_count_as_gpu_work(ap_queue, monkeypatch):
    oq = ap_queue
    monkeypatch.setattr(oq, "_lane_name", lambda u: {"unraid": "unraid", "studio-db": "studio-db"}.get(u, u))
    on_unraid = dict(_row("r1", "running", model="m1:7b"), lane="unraid")
    assert oq._gpu_busy({"jobs": [on_unraid]}, True, NOW) is False
    # a prompt row tries this Mac's Darkbloom lane first, whatever its pref says
    prompt = dict(_row("pr", "pending", model="m1:7b", pref="prompt"), runner="/x/prompt-json-runner.py")
    assert oq._is_prompt_job(prompt)
    assert oq._gpu_busy({"jobs": [on_unraid, prompt]}, True, NOW) is True
    # a row fit-rerouted OFF auto may come back (the _off_lane rule, shared with the bundle hold)
    away = dict(_row("fr", "pending", model="m1:7b", pref="unraid"), fit_rerouted_from="auto")
    assert oq._gpu_busy({"jobs": [on_unraid, away]}, True, NOW) is True
    pinned = dict(away, fit_rerouted_from="unraid")
    assert oq._gpu_busy({"jobs": [on_unraid, pinned]}, True, NOW) is False
    assert oq._gpu_busy({"jobs": [on_unraid, dict(pinned, fit_rerouted_from=None)]}, True, NOW) is True


def test_held_rows_are_left_out_of_the_live_rows_of_gpu_busy(ap_queue, monkeypatch):
    oq = ap_queue
    monkeypatch.setattr(oq, "_lane_name", lambda u: {"unraid": "unraid", "studio-db": "studio-db"}.get(u, u))
    on_unraid = dict(_row("r1", "running", model="m1:7b"), lane="unraid")
    away = dict(_row("fr", "pending", model="m1:7b", pref="unraid"), fit_rerouted_from="auto")   # may come back: GPU work
    assert oq._gpu_busy({"jobs": [on_unraid, away]}, True, NOW) is True
    for flag in ("user_hold", "fit_hold"):                    # a held row (by the user, or by the fit router) is not work
        held = dict(away, **{flag: True})
        assert oq._gpu_busy({"jobs": [on_unraid, held]}, True, NOW) is False, flag
        assert oq._gpu_busy({"jobs": [held]}, True, NOW) is True, flag       # nothing live at all: fails toward busy
    paused = dict(away, status="paused", user_hold=True)
    assert oq._gpu_busy({"jobs": [on_unraid, paused]}, True, NOW) is False


def test_gpu_busy_and_the_bundle_hold_share_one_off_lane_rule(ap_queue):
    oq = ap_queue
    assert oq._off_lane({"host_pref": "unraid"}) is True and oq._off_lane({"host_pref": "auto"}) is False
    assert oq._off_lane({"host_pref": "unraid", "fit_rerouted_from": "auto"}) is False
    assert oq._off_lane({"host_pref": ""}) is False and oq._off_lane({}) is False


@pytest.mark.parametrize("lane", ["studio", "studio-db", "darkbloom"])
def test_a_row_on_one_of_this_macs_lane_names_counts_as_on_this_gpu(ap_queue, monkeypatch, lane):
    oq = ap_queue                                                                       # M02: "studio" must stay on-GPU
    monkeypatch.setattr(oq, "_lane_name", lambda u: u)
    monkeypatch.setattr(oq, "DARKBLOOM_LANE", "studio-db")
    monkeypatch.setattr(oq, "DARKBLOOM_HOST_NAME", "darkbloom")
    assert oq._running_off_this_gpu({"lane": lane}) is False
    assert oq._running_off_this_gpu({"lane": "unraid"}) is True
    assert oq._running_off_this_gpu({}) is False and oq._running_off_this_gpu({"lane": ""}) is False


def test_an_unreadable_lane_fails_closed_as_on_this_gpu(ap_queue, monkeypatch):
    oq = ap_queue

    def boom(u):
        raise RuntimeError("x")
    monkeypatch.setattr(oq, "_lane_name", boom)                                         # M03
    assert oq._running_off_this_gpu({"lane": "unraid"}) is False
    assert oq._gpu_busy({"jobs": [dict(_row("r1", "running"), lane="unraid")]}, True, NOW) is True


def test_the_moe_list_is_proof_of_fit_for_the_small_host_with_no_size_or_param_count(hosts, ap_queue, monkeypatch):
    oq = ap_queue                                                                       # M12
    monkeypatch.setattr(oq, "_UNRAID_MOE_FIT", {"moe-model"})
    monkeypatch.setattr(oq, "_is_darkbloom_only_model", lambda m, served=None: False)
    hosts["size"] = None
    assert oq._auto_row_leaves_autopilot_wait(_row("t1", model="moe-model"), "auto", {}) == ["http://203.0.113.9:11434"]
    assert oq._auto_row_leaves_autopilot_wait(_row("t2", model="other-model"), "auto", {}) == []


def test_a_future_heartbeat_with_no_pid_is_age_unknown_for_the_deadman(tmp_path):
    lp = lp_of(tmp_path)
    f = FakeAP(True, "active")
    C._ap_write(lp, {"ours": True, "ts": NOW, "hb": NOW + 99999, "pid": None})          # a remote queue: no pid to check
    f.ph = "paused"
    assert C.autopilot_deadman(lp, NOW, ap=f) is None and f.calls == []
    assert rec_of(lp)["hb"] == NOW and rec_of(lp)["ours"] is True                       # re-stamped, still ours
    assert C.autopilot_deadman(lp, NOW + 100, ap=f) is None                             # fresh
    assert C.autopilot_deadman(lp, NOW + 100000, ap=f) == "resumed" and f.calls == ["resume"]   # a real stale beat still resumes


def test_a_pending_record_survives_one_non_paused_read_and_drops_on_the_second(tmp_path):
    lp = lp_of(tmp_path)
    f = FakeAP(True, "active")
    C._ap_write(lp, {"ours": "pending", "ts": NOW, "hb": NOW, "pid": 1})
    assert C.autopilot_hold(lp, NOW + 1, ap=f).startswith("skip: pending pause not paused yet")
    assert rec_of(lp)["ours"] == "pending" and rec_of(lp)["np"] == 1
    f.ph = "paused"                                                                     # it was a flicker: the count restarts
    assert C.autopilot_hold(lp, NOW + 2, ap=f) == "skip: already ours" and "np" not in rec_of(lp)
    C._ap_write(lp, {"ours": "pending", "ts": NOW, "hb": NOW, "pid": 1})
    f.ph = "active"
    C.autopilot_hold(lp, NOW + 3, ap=f)
    assert C.autopilot_hold(lp, NOW + 4, ap=f) == "skip: pending pause not in effect"
    assert rec_of(lp).get("ours") is False
