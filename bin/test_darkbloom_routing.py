"""Residency-first routing of Darkbloom jobs. Fake data only: no network, no inference, no real Mac names."""
import json
import time

import pytest

import darkbloom_routing as R

NOW = 1_000_000.0
M = "model-a"
L, M2, M3 = R.LOCAL_LANE, "mac2-db", "mac3-db"
OTHER = "model-z"          # a model this Mac selects, but not the job's: "not selected here" is a KNOWN selection


def mac(resident=(), selected=(), free=40.0, load=0, age=5.0, cold=None, need=None, private_ok=False):
    return {"resident": list(resident), "selected": list(selected), "free_gb": free, "need_gb": need, "load": load,
            "age_s": age, "cold_gate": cold, "private_ok": private_ok}


def job(model=M, pref="auto", waited=0.0, private=False):
    return {"model": model, "host_pref": pref, "waited_s": waited, "private": private}


def route(j, macs, **kw):
    return R.route_darkbloom(j, macs, NOW, **kw)


# ---- rule 1: resident
def test_resident_here_wins_even_when_a_remote_also_has_it():
    assert route(job(), {L: mac([M], [M]), M2: mac([M], [M])})[0] == L


def test_resident_here_wins_even_when_this_mac_is_busy():
    assert route(job(), {L: mac([M], [M], load=3), M2: mac([M], [M])})[0] == L


def test_resident_here_but_busy_past_the_bound_goes_to_an_idle_remote():
    macs = {L: mac([M], [M], load=1), M2: mac([], [M], load=0)}
    assert route(job(waited=R.BUSY_WAIT_S), macs)[0] == M2
    assert route(job(waited=R.BUSY_WAIT_S - 1), macs)[0] == L            # inside the bound it still waits here


def test_resident_here_busy_past_the_bound_with_no_other_mac_able_stays_here():
    assert route(job(waited=R.BUSY_WAIT_S), {L: mac([M], [M], load=1), M2: mac([], [OTHER])})[0] == L
    assert route(job(waited=R.BUSY_WAIT_S), {L: mac([M], [M], load=0), M2: mac([], [M])})[0] == L   # idle here: stays


def test_resident_on_one_remote_only():
    assert route(job(), {L: mac([], [M]), M2: mac([], []), M3: mac([M], [M])})[0] == M3


def test_resident_on_two_remotes_prefers_the_less_busy():
    macs = {L: mac(), M2: mac([M], load=2), M3: mac([M], load=0)}
    assert route(job(), macs)[0] == M3
    macs = {L: mac(), M2: mac([M], load=0), M3: mac([M], load=2)}
    assert route(job(), macs)[0] == M2


def test_resident_on_two_remotes_equally_busy_prefers_more_free_memory_then_mac2():
    assert route(job(), {L: mac(), M2: mac([M], free=10), M3: mac([M], free=30)})[0] == M3
    assert route(job(), {L: mac(), M2: mac([M], free=30), M3: mac([M], free=30)})[0] == M2


def test_resident_match_is_case_insensitive():
    assert route(job("Model-A"), {L: mac(["MODEL-a"])})[0] == L
    assert route(job("Model-A"), {L: mac(), M2: mac(["MODEL-a"])})[0] == M2


def test_resident_remote_beats_loading_here_even_when_selected_and_fitting_here():
    assert route(job(), {L: mac([], [M]), M2: mac([M], [M])})[0] == M2


# ---- rule 2: load here
def test_not_resident_anywhere_selected_here_and_fits_loads_here():
    lane, why = route(job(), {L: mac([], [M]), M2: mac([], [M], free=90)})
    assert lane == L and "on demand" in why


def test_selected_here_but_cold_gate_says_no_goes_to_a_remote_that_selects_it():
    assert route(job(), {L: mac([], [M], cold="needs 30 GB, have 25"), M2: mac([], [M])})[0] == M2


def test_not_selected_here_goes_to_a_remote_that_selects_it():
    assert route(job(), {L: mac([], [OTHER]), M3: mac([], [M])})[0] == M3


def test_busy_here_waits_here_within_the_bound():
    lane, why = route(job(waited=100), {L: mac([], [M], load=1), M2: mac([], [M])}, busy_wait_s=300)
    assert lane == L and "waiting" in why


def test_busy_here_past_the_bound_goes_to_a_remote():
    assert route(job(waited=300), {L: mac([], [M], load=1), M2: mac([], [M])}, busy_wait_s=300)[0] == M2
    assert route(job(waited=299.9), {L: mac([], [M], load=1), M2: mac([], [M])}, busy_wait_s=300)[0] == L


def test_waited_is_computed_from_the_enqueue_time_when_not_given():
    j = {"model": M, "host_pref": "auto", "enqueued_epoch": NOW - 1000}
    assert route(j, {L: mac([], [M], load=1), M2: mac([], [M])})[0] == M2


def test_busy_past_the_bound_with_no_remote_waits_here():
    lane, why = route(job(waited=999), {L: mac([], [M], load=1), M2: mac([], [])})
    assert lane == L and "waits on this Mac" in why


def test_cannot_load_here_and_no_remote_selects_it_waits_here_when_selected_here():
    lane, why = route(job(), {L: mac([], [M], cold="short"), M2: mac([], []), M3: mac([], [])})
    assert lane == L and "no other Mac" in why


# ---- rule 3: remote choice
def test_two_remotes_select_it_more_free_memory_wins():
    macs = {L: mac([], [OTHER]), M2: mac([], [M], free=20), M3: mac([], [M], free=60)}
    assert route(job(), macs)[0] == M3


def test_remote_free_memory_tie_prefers_the_less_busy_then_mac2():
    macs = {L: mac([], [OTHER]), M2: mac([], [M], free=20, load=1), M3: mac([], [M], free=20, load=0)}
    assert route(job(), macs)[0] == M3
    macs = {L: mac([], [OTHER]), M2: mac([], [M], free=20), M3: mac([], [M], free=20)}
    assert route(job(), macs)[0] == M2


def test_a_remote_where_the_known_need_exceeds_its_free_memory_is_skipped():
    macs = {L: mac([], [OTHER]), M2: mac([], [M], free=10, need={M: 30}), M3: mac([], [M], free=20, need={M: 30})}
    lane, why = route(job(), macs)
    assert lane is None and "needs more memory" in why and "mac2-db" in why
    macs[M3] = mac([], [M], free=50, need={M: 30})
    assert route(job(), macs)[0] == M3


def test_unknown_need_or_free_memory_does_not_exclude_a_remote():
    assert route(job(), {L: mac([], [OTHER]), M2: mac([], [M], free=None, need={M: 30})})[0] == M2
    assert route(job(), {L: mac([], [OTHER]), M2: mac([], [M], free=5, need=None)})[0] == M2


# ---- selected nowhere
def test_model_selected_nowhere_waits_with_an_honest_reason_and_no_lane():
    lane, why = route(job(), {L: mac([], [OTHER]), M2: mac([], [OTHER]), M3: mac([], [OTHER])})
    assert lane is None and "no Mac" in why and M in why


def test_selected_nowhere_known_but_a_remote_unknown_stays_here():
    lane, why = route(job(), {L: mac([], [OTHER]), M2: mac([], [], age=None), M3: mac([], [OTHER])})
    assert lane == L and "unknown" in why


# ---- stale or unknown data never routes off this Mac
@pytest.mark.parametrize("age", [None, 120.5, 9999, -1, "x", True])
def test_stale_or_unknown_facts_here_stay_here_even_if_a_remote_has_it_resident(age):
    lane, why = route(job(), {L: mac([], [], age=age), M2: mac([M], [M])})
    assert lane == L and "unknown or stale" in why


@pytest.mark.parametrize("age", [None, 120.5, 9999])
def test_stale_remote_is_never_a_target(age):
    assert route(job(), {L: mac([], [M]), M2: mac([M], [M], age=age)})[0] == L
    lane, _ = route(job(), {L: mac([], [M], cold="x"), M2: mac([M], [M], age=age)})
    assert lane == L


def test_the_freshness_bound_is_inclusive_and_configurable():
    assert route(job(), {L: mac(), M2: mac([M], age=120.0)})[0] == M2
    assert route(job(), {L: mac(), M2: mac([M], age=120.1)})[0] == L
    assert route(job(), {L: mac(), M2: mac([M], age=200.0)}, stale_s=300)[0] == M2


def test_missing_macs_are_unknown():
    assert route(job(), {})[0] == L
    assert route(job(), None)[0] == L
    assert route(job(), {L: mac([], [M])})[0] == L


# ---- jobs the rule does not cover
def test_bonsai_model_is_not_routed():
    assert route(job("bonsai-x"), {L: mac([], [OTHER]), M2: mac(["bonsai-x"])}, bonsai_model="bonsai-x")[0] is None


@pytest.mark.parametrize("pref", ["unraid", "http://192.0.2.5:11434", "bonsai", "other"])
def test_non_darkbloom_pref_is_not_routed(pref):
    assert route(job(pref=pref), {L: mac(), M2: mac([M])})[0] is None


@pytest.mark.parametrize("pref", ["auto", "studio", "studio-db", "darkbloom", None, "AUTO"])
def test_every_darkbloom_pref_is_routed(pref):
    assert route(job(pref=pref), {L: mac([M]), M2: mac()})[0] == L


def test_a_job_without_a_model_is_not_routed():
    assert route({"host_pref": "auto"}, {L: mac()})[0] is None


# ---- private rows
def test_private_rows_go_only_to_a_remote_marked_private_ok():
    macs = {L: mac(), M2: mac([M]), M3: mac([M], private_ok=True)}
    assert route(job(private=True), macs)[0] == M3
    macs = {L: mac(), M2: mac([M])}
    assert route(job(private=True), macs)[0] == L


# ---- the job's record
def test_record_route_stamps_and_logs_only_on_a_change():
    j = {}
    assert R.record_route(j, M2, "resident on mac2-db", True, 1.0) is True
    assert j["route_reason"].startswith("would route to mac2-db (resident)") and "ran on this Mac" in j["route_reason"]
    assert R.record_route(j, M2, "resident on mac2-db", True, 2.0) is False
    assert len(j["route_events"]) == 1
    assert R.record_route(j, L, "resident on this Mac", False, 3.0) is True
    assert j["route_reason"] == "resident on this Mac" and len(j["route_events"]) == 2


def test_record_route_caps_the_event_list():
    j = {}
    for i in range(R.EVENT_CAP + 15):
        R.record_route(j, L, f"r{i}", False, float(i))
    assert len(j["route_events"]) == R.EVENT_CAP and j["route_events"][-1]["text"] == f"r{R.EVENT_CAP + 14}"


def test_a_live_remote_lane_records_the_plain_reason():
    j = {}
    R.record_route(j, M2, "resident on mac2-db", False, 1.0)
    assert j["route_reason"] == "resident on mac2-db"


# ---- ledger document -> facts
def doc(**over):
    row = {"machine_id": "id-2", "age_s": 30, "stale": False,
           "status": {"darkbloom": {"state": "idle", "warm_models": [M], "serving": [M, "model-b"],
                                    "models": [{"model": M, "running": 2, "waiting": 0}]},
                      "memory": {"free_for_load_gb": 44.0},
                      "local_models": [{"model": "model-b", "need_gb": 20.0}]}}
    row.update(over)
    return {"machines": [row]}


def test_parse_ledger_reads_the_status_fields():
    f = R.parse_ledger(doc(), {M2: "id-2"}, NOW, NOW - 10)[M2]
    assert f["resident"] == [M] and f["selected"] == [M, "model-b"] and f["free_gb"] == 44.0
    assert f["load"] == 2 and f["need_gb"] == {"model-b": 20.0} and f["age_s"] == pytest.approx(40.0)


def test_parse_ledger_unknown_when_missing_stale_off_or_malformed():
    assert R.parse_ledger(doc(), {M3: "no-such"}, NOW, NOW)[M3]["age_s"] is None
    assert R.parse_ledger(doc(stale=True), {M2: "id-2"}, NOW, NOW)[M2]["age_s"] is None
    d = doc()
    d["machines"][0]["status"]["darkbloom"]["state"] = "off"
    assert R.parse_ledger(d, {M2: "id-2"}, NOW, NOW)[M2]["age_s"] is None
    assert R.parse_ledger(doc(age_s=None), {M2: "id-2"}, NOW, NOW)[M2]["age_s"] is None
    for bad in (None, [], "x", {"machines": "x"}, {"machines": [None, 3]}):
        assert R.parse_ledger(bad, {M2: "id-2"}, NOW, NOW)[M2]["age_s"] is None


def test_the_ledger_age_grows_with_the_time_since_the_fetch():
    f = R.parse_ledger(doc(), {M2: "id-2"}, NOW + 100, NOW)[M2]
    assert f["age_s"] == pytest.approx(130.0)
    assert route(job(), {L: mac(), M2: f})[0] == L       # too old by now: this Mac keeps it


# ---- cache: never blocks, failure = unknown
def test_cache_get_returns_at_once_and_fetches_in_the_background():
    calls, queued = [], []
    c = R.LedgerCache("http://198.51.100.9:8080", fetch=lambda: calls.append(1) or {"machines": []},
                      spawn=queued.append)
    assert c.get(NOW) == (None, None) and calls == [] and len(queued) == 1      # nothing fetched on the caller's thread
    c.get(NOW + 1)
    assert len(queued) == 1                                                      # one fetch in flight at a time
    queued[0]()
    assert calls == [1] and c.get(NOW + 2)[0] == {"machines": []} and c.get(NOW + 2)[1] == NOW


def test_cache_refetches_after_the_ttl_and_keeps_the_old_document_on_failure():
    queued, state = [], {"doc": {"machines": [1]}}

    def fetch():
        if state["doc"] is None:
            raise OSError("down")
        return state["doc"]
    c = R.LedgerCache("http://198.51.100.9:8080", ttl_s=15, fetch=fetch, spawn=queued.append)
    c.get(NOW)
    queued.pop()()
    state["doc"] = None
    c.get(NOW + 20)
    queued.pop()()
    assert c.get(NOW + 21) == ({"machines": [1]}, NOW) and c.fails == 1


def test_cache_without_a_url_never_fetches():
    queued = []
    c = R.LedgerCache("", spawn=queued.append)
    assert c.get(NOW) == (None, None) and queued == []


def test_a_non_object_reply_counts_as_a_failure():
    queued = []
    c = R.LedgerCache("http://198.51.100.9:8080", fetch=lambda: [1], spawn=queued.append)
    c.get(NOW)
    queued.pop()()
    assert c.doc is None and c.fails == 1


# ---- this Mac's own facts (the lane_plan snapshot; no vendor file is read here)
def snap(**over):
    d = {"written_at": NOW - 7, "warm_models": [M], "serving_selection": [M, "model-b"], "free_for_load_gb": 12.5}
    d.update(over)
    return d


def test_local_facts_from_the_snapshot():
    f = R.local_facts(NOW, snap=snap(), cold_gate="x", load=1)
    assert f["age_s"] == 7 and f["resident"] == [M] and f["selected"] == [M, "model-b"] and f["free_gb"] == 12.5
    assert f["cold_gate"] == "x" and f["load"] == 1
    assert R.local_facts(NOW, snap=snap(), loaded=["model-z"])["resident"] == ["model-z"]
    assert R.local_facts(NOW, snap=snap(serving_selection=[], advertised=["adv"]))["selected"] == ["adv"]


def test_local_facts_unknown_without_a_snapshot_or_a_write_time():
    assert R.local_facts(NOW)["age_s"] is None
    assert R.local_facts(NOW, snap="x")["age_s"] is None
    assert R.local_facts(NOW, snap=snap(written_at=None))["age_s"] is None
    assert R.local_facts(NOW, snap=snap(written_at=True))["age_s"] is None
    assert R.local_facts(NOW, snap=snap(written_at=0))["age_s"] is None
    assert R.local_facts(NOW, snap=snap(warm_models=None, free_for_load_gb="x"))["free_gb"] is None


def test_local_facts_never_reads_a_file(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".darkbloom").mkdir()
    (tmp_path / ".darkbloom" / "daemon-state.json").write_text(json.dumps({"written_at": NOW, "warm_models": [M]}))
    assert R.local_facts(NOW)["age_s"] is None and R.local_facts(NOW)["resident"] == []


def test_lane_plan_snapshot_carries_the_daemon_state_facts(tmp_path):
    import lane_plan as LP
    src = LP.Sources.under(tmp_path)
    (tmp_path / "local.json").write_text(json.dumps({"base_url": "http://127.0.0.1:8001", "api_key": "k-fake", "pid": 5}))
    src.daemon_state.write_text(json.dumps({
        "written_at": NOW - 3, "warm_models": [M, {"model_id": "model-b"}], "serving_selection": [M, {"model": "model-c"}],
        "capacity": {"free_for_load_gb": 21.5}, "process_identity": {"pid": 5, "start_time_micros": 1}}))
    d = LP.take_snapshot(None, now=1.0, sources=src, pid_alive=lambda p: True).public()["darkbloom"]
    assert d["state"] == "up" and d["written_at"] == NOW - 3 and d["warm_models"] == [M, "model-b"]
    assert d["serving_selection"] == [M, "model-c"] and d["free_for_load_gb"] == 21.5
    assert "k-fake" not in json.dumps(d)
    f = R.local_facts(NOW, snap=d)
    assert f["age_s"] == 3 and f["resident"] == [M, "model-b"] and f["selected"] == [M, "model-c"] and f["free_gb"] == 21.5


def test_lane_plan_routing_facts_are_unknown_for_a_missing_or_garbled_state(tmp_path):
    import lane_plan as LP
    assert LP.routing_facts(None) == {"written_at": None, "warm_models": (), "serving_selection": (), "free_for_load_gb": None}
    g = LP.routing_facts({"written_at": True, "warm_models": "x", "serving_selection": [3, None], "capacity": []})
    assert g["written_at"] is None and g["warm_models"] == () and g["serving_selection"] == ()
    assert LP.routing_facts({"written_at": -5})["written_at"] is None


# ---- configuration
def test_resident_config_defaults_are_shadow_mode():
    cfg = R.resident_config(get=lambda k, d=None: d)
    assert cfg["enabled"] is True and cfg["ledger_url"] == "" and cfg["private_ok"] is False
    assert all(v["url"] == "" for v in cfg["lanes"].values()) and set(cfg["lanes"]) == {M2, M3}
    assert cfg["stale_s"] == R.STALE_S and cfg["busy_wait_s"] == R.BUSY_WAIT_S


def test_resident_config_reads_the_keys():
    vals = {"routing.ledger_url": "http://198.51.100.9:8080", "routing.mac2_url": "http://192.0.2.2:8001/",
            "routing.mac2_machine_id": "id-2", "routing.mac2_key_file": "/k", "routing.stale_s": "60",
            "routing.enabled": "off", "routing.private_ok": "yes"}
    cfg = R.resident_config(get=lambda k, d=None: vals.get(k, d))
    assert cfg["enabled"] is False and cfg["stale_s"] == 60.0 and cfg["private_ok"] is True
    assert cfg["lanes"][M2] == {"machine_id": "id-2", "url": "http://192.0.2.2:8001", "key_file": "/k"}
    assert cfg["lanes"][M3]["url"] == ""


def test_lane_key_reads_the_first_line_and_never_raises(tmp_path):
    p = tmp_path / "k"
    p.write_text("secret-1\nmore\n")
    assert R.lane_key(str(p)) == "secret-1" and R.lane_key(str(tmp_path / "none")) == "" and R.lane_key("") == ""


def test_build_macs_and_status_lines():
    cfg = R.resident_config(get=lambda k, d=None: {"routing.mac2_machine_id": "id-2",
                                                    "routing.mac2_url": "http://192.0.2.2:8001"}.get(k, d))
    macs = R.build_macs(mac(age=3), doc(), NOW - 10, cfg, NOW)
    assert macs[M2]["age_s"] == pytest.approx(40.0) and M3 not in macs
    lines = R.status_lines(macs, cfg)
    assert lines[0] == "routing studio-db: facts 3s old"
    assert "(live)" in lines[1] and "40s old" in lines[1] and "unknown (shadow: no URL)" in lines[2]


# ---- the queue wiring (shadow mode: no URL = decision recorded, job stays here)
@pytest.fixture
def oq_mod(tmp_path):
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location("oq_route", str(Path(__file__).resolve().parent / "ollama-queue.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    m.ROUTING_FACTS_PATH = tmp_path / "routing-facts.json"       # never the real state dir
    return m


def _wire(oq, monkeypatch, cfg_vals, resident=(M,), remote_doc=None):
    monkeypatch.setattr(oq, "_darkbloom_url", lambda: "http://198.51.100.7:8000")
    monkeypatch.setattr(oq, "_darkbloom_model", lambda m: m)
    monkeypatch.setattr(oq, "darkbloom_loaded_models", lambda path=None: set(resident))
    monkeypatch.setattr(oq, "darkbloom_cold_gate", lambda m, now=None: None)
    monkeypatch.setattr(oq, "_routing_local_snapshot", lambda: None)
    _clear(oq, monkeypatch)                          # nothing blocks the lane (hold, crash, Autopilot, not serving, down)
    monkeypatch.setattr(R, "local_facts", lambda now, **kw: {**mac(list(resident), [M], age=1.0), **{
        k: kw[k] for k in ("cold_gate", "load") if k in kw}})
    monkeypatch.setattr(R, "resident_config", lambda get=None, file_get=None: _cfg(cfg_vals))
    oq._ROUTING.update(cache=None, url=None, busy={}, persisted=None)

    class FakeCache:
        def __init__(self, url):
            pass

        def get(self, now=None):
            return remote_doc, (now if remote_doc else None)
    monkeypatch.setattr(R, "LedgerCache", FakeCache)


_real_cfg = R.resident_config


def _cfg(vals):
    return _real_cfg(get=lambda k, d=None: vals.get(k, d))


def test_wiring_shadow_mode_records_would_route_and_does_not_move_the_job(oq_mod, monkeypatch):
    d = doc()
    vals = {"routing.ledger_url": "http://198.51.100.9:8080", "routing.mac2_machine_id": "id-2"}
    _wire(oq_mod, monkeypatch, vals, resident=(), remote_doc=d)
    monkeypatch.setattr(R, "local_facts", lambda now, **kw: mac([], [OTHER], age=1.0))     # this Mac: not selected, not resident
    j = {"id": "j1", "label": "x", "model": M, "host_pref": "auto", "status": "pending"}
    r = oq_mod.route_resident(j, {"jobs": [j]})
    assert r["lane"] == M2 and r["shadow"] is True and r["url"] is None
    assert oq_mod._resident_lanes() == {}


def test_wiring_with_a_url_returns_the_lane_url_and_a_route(oq_mod, monkeypatch, tmp_path):
    key = tmp_path / "k"
    key.write_text("fake-key\n")
    vals = {"routing.ledger_url": "http://198.51.100.9:8080", "routing.mac2_machine_id": "id-2",
            "routing.mac2_url": "http://192.0.2.2:8001", "routing.mac2_key_file": str(key)}
    _wire(oq_mod, monkeypatch, vals, resident=(), remote_doc=doc())
    monkeypatch.setattr(R, "local_facts", lambda now, **kw: mac([], [OTHER], age=1.0))
    j = {"id": "j1", "label": "x", "model": M, "host_pref": "auto", "status": "pending"}
    r = oq_mod.route_resident(j, {"jobs": [j]})
    assert r["lane"] == M2 and r["url"] == "http://192.0.2.2:8001" and r["shadow"] is False
    xr = oq_mod._extra_lane_route("http://192.0.2.2:8001")
    assert xr["lane"] == M2 and xr["api_key"] == "fake-key" and xr["resident"] is True
    assert oq_mod._lane_name("http://192.0.2.2:8001") == M2
    assert oq_mod._xl_approve_model(j, "http://192.0.2.2:8001") == M
    assert oq_mod.extra_lane_launch_wait("http://192.0.2.2:8001") is None


def test_wiring_failures_and_non_darkbloom_jobs_change_nothing(oq_mod, monkeypatch):
    _wire(oq_mod, monkeypatch, {}, remote_doc=None)
    j = {"id": "j1", "label": "x", "model": M, "host_pref": "unraid", "status": "pending"}
    assert oq_mod.route_resident(j, {"jobs": [j]}) is None
    j["host_pref"] = "auto"
    monkeypatch.setattr(R, "local_facts", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert oq_mod.route_resident(j, {"jobs": [j]}) is None
    monkeypatch.setattr(oq_mod, "_darkbloom_url", lambda: None)
    assert oq_mod.route_resident(j, {"jobs": [j]}) is None


def test_wiring_disabled_by_config(oq_mod, monkeypatch):
    _wire(oq_mod, monkeypatch, {"routing.enabled": "0"}, remote_doc=None)
    j = {"id": "j1", "label": "x", "model": M, "host_pref": "auto", "status": "pending"}
    assert oq_mod.route_resident(j, {"jobs": [j]}) is None and oq_mod.routing_status_lines() == []


# ================= fix round 1 =====================================================================================
LANE_URL = "http://198.51.100.7:8000"
EXTRA = "http://192.0.2.50:11434"


def _job(jid="j1", **kw):
    return {"id": jid, "label": "lbl", "model": M, "host_pref": "auto", "status": "pending", **kw}


def doc_selected():
    """mac2-db selects the job's model but has it cold (not resident), with room to load it."""
    d = doc()
    d["machines"][0]["status"]["darkbloom"]["warm_models"] = []
    return d


def _routed(oq, monkeypatch, tmp_path, url=True, local=None, remote=None):
    """Wiring where the ledger says mac2-db has M resident and this Mac does not (so the rule picks mac2-db)."""
    key = tmp_path / "k"
    key.write_text("fake-key\n")
    vals = {"routing.ledger_url": "http://198.51.100.9:8080", "routing.mac2_machine_id": "id-2"}
    if url:
        vals.update({"routing.mac2_url": "http://192.0.2.2:8001", "routing.mac2_key_file": str(key)})
    _wire(oq, monkeypatch, vals, resident=(), remote_doc=remote or doc())
    monkeypatch.setattr(R, "local_facts", lambda now, **kw: local or mac([], [OTHER], age=1.0))
    return vals


# ---- the launch loop's use of the rule (item 2): lane list and order
def test_shadow_mode_leaves_the_lane_list_and_its_order_exactly_as_it_was(oq_mod, monkeypatch, tmp_path):
    _routed(oq_mod, monkeypatch, tmp_path, url=False)
    lanes = [LANE_URL, EXTRA]
    j = _job()
    out, changed = oq_mod._route_launch_lanes(j, {"jobs": [j]}, lanes)
    assert out == [LANE_URL, EXTRA] and out is lanes and None not in out
    assert changed is True and j["route_lane"] == M2 and j["route_reason"].startswith("would route to mac2-db")


def test_a_decision_with_no_lane_never_puts_none_in_the_lane_list(oq_mod, monkeypatch):
    monkeypatch.setattr(oq_mod, "route_resident", lambda job, state, now=None: {
        "lane": None, "reason": "model-q is selected in no Mac's Autopilot list", "url": None, "shadow": False})
    lanes = [LANE_URL, EXTRA]
    j = _job(model="model-q")
    out, changed = oq_mod._route_launch_lanes(j, {"jobs": [j]}, lanes)
    assert out == [LANE_URL, EXTRA] and None not in out and j["route_lane"] is None and changed is True


def test_a_routed_job_goes_to_the_routed_lane_only(oq_mod, monkeypatch, tmp_path):
    _routed(oq_mod, monkeypatch, tmp_path, url=True)
    j = _job()
    out, changed = oq_mod._route_launch_lanes(j, {"jobs": [j]}, [LANE_URL, EXTRA])
    assert out == ["http://192.0.2.2:8001"] and changed is True and j["route_lane"] == M2
    assert j["route_reason"] == "resident on mac2-db" or "mac2-db" in j["route_reason"]


def test_a_job_that_stays_on_this_mac_keeps_the_usual_lanes(oq_mod, monkeypatch, tmp_path):
    _routed(oq_mod, monkeypatch, tmp_path, url=True, local=mac([M], [M], age=1.0))
    monkeypatch.setattr(oq_mod, "darkbloom_loaded_models", lambda path=None: {M})
    j = _job()
    out, changed = oq_mod._route_launch_lanes(j, {"jobs": [j]}, [LANE_URL, EXTRA])
    assert out == [LANE_URL, EXTRA] and j["route_reason"] == "resident on this Mac"


def test_jobs_the_rule_does_not_cover_and_failures_leave_the_lanes_alone(oq_mod, monkeypatch, tmp_path):
    _routed(oq_mod, monkeypatch, tmp_path, url=True)
    j = _job(host_pref="unraid")
    assert oq_mod._route_launch_lanes(j, {"jobs": [j]}, [EXTRA]) == ([EXTRA], False) and "route_reason" not in j
    j = _job()
    monkeypatch.setattr(oq_mod, "route_resident", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert oq_mod._route_launch_lanes(j, {"jobs": [j]}, [LANE_URL]) == ([LANE_URL], False)


def test_cmd_run_takes_its_lanes_from_the_candidate_list_then_the_route_helper():
    import inspect
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location("oq_route_src", str(Path(__file__).resolve().parent / "ollama-queue.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    src = inspect.getsource(m.cmd_run)
    a = src.index("_lanes_try = list(_candidate_lanes(job, w))")
    b = src.index("_lanes_try, _rt_changed = _route_launch_lanes(job, state, _lanes_try)")
    c = src.index("changed = changed or _rt_changed")
    d = src.index("for lane_url in _lanes_try:")
    assert a < b < c < d
    assert src.count("_route_launch_lanes(") == 1


# ---- reasons reach status and qctl (item 2)
def test_status_prints_the_route_reason_of_live_rows_only(oq_mod, monkeypatch, capsys):
    jobs = [_job("a1", route_reason="resident on this Mac"), _job("b2", status="running", route_reason="loads here"),
            _job("c3", status="done", route_reason="old reason"), _job("d4")]

    class Lock:
        def __enter__(self):
            return self

        def __exit__(self, *e):
            return False

        def load(self):
            return {"jobs": jobs}
    monkeypatch.setattr(oq_mod, "_Locked", Lock)
    monkeypatch.setattr(oq_mod, "wait_view", lambda *a, **k: {"source": "none", "jobs": {}, "lanes": {}})
    monkeypatch.setattr(oq_mod, "wait_header_lines", lambda v: [])
    monkeypatch.setattr(oq_mod, "lane_down_header_lines", lambda s: [])
    monkeypatch.setattr(oq_mod, "routing_status_lines", lambda state=None, now=None: ["routing studio-db: facts 3s old"])
    monkeypatch.setattr(oq_mod, "_load_job_result", lambda jid: None)
    oq_mod.cmd_status(None)
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "routing studio-db: facts 3s old"
    row = {k: next(l for l in out if f"[{k}]" in l or f" {k} " in l) for k in ("a1", "b2", "c3", "d4")}
    assert "<route: resident on this Mac>" in row["a1"] and "<route: loads here>" in row["b2"]
    assert "route:" not in row["c3"] and "route:" not in row["d4"]


def test_qctl_why_shows_the_route_reason(monkeypatch, capsys):
    import importlib.util
    from importlib.machinery import SourceFileLoader
    from pathlib import Path
    from types import SimpleNamespace
    loader = SourceFileLoader("qctl_route", str(Path(__file__).resolve().parent / "qctl"))
    spec = importlib.util.spec_from_loader("qctl_route", loader)
    q = importlib.util.module_from_spec(spec)
    loader.exec_module(q)
    rows = [{"id": "j1", "status": "pending", "label": "x", "wait_reason": "next in line", "route_reason": "resident on mac2-db"},
            {"id": "j2", "status": "pending", "label": "y"}]
    monkeypatch.setattr(q, "_api", lambda *a, **k: (200, rows))
    assert q.cmd_why(SimpleNamespace(job="j1")) == 0
    assert "  route: resident on mac2-db" in capsys.readouterr().out
    assert q.cmd_why(SimpleNamespace(job="j2")) == 0
    assert "route:" not in capsys.readouterr().out


# ---- item 3: the busy wait counts from when the job first found this Mac busy
def test_track_busy_starts_at_the_first_busy_sight_and_resets_when_free():
    book = {}
    assert R.track_busy(book, "j", True, 100.0) == 0.0
    assert R.track_busy(book, "j", True, 160.0) == 60.0
    assert R.track_busy(book, "k", True, 170.0) == 0.0 and R.track_busy(book, "j", True, 200.0) == 100.0
    assert R.track_busy(book, "j", False, 210.0) == 0.0 and "j" not in book
    assert R.track_busy(book, "j", True, 300.0) == 0.0
    R.forget_busy(book, {"k"})
    assert set(book) == {"k"}


def test_a_job_that_waited_hours_on_a_dependency_still_waits_the_bound_for_a_busy_lane(oq_mod, monkeypatch, tmp_path):
    _routed(oq_mod, monkeypatch, tmp_path, url=False, remote=doc_selected())
    monkeypatch.setattr(R, "local_facts", lambda now, **kw: {**mac([], [M], age=1.0), "load": kw["load"],
                                                            "cold_gate": kw["cold_gate"], "blocked": kw.get("blocked", False)})
    j = _job(enqueued_at="2026-12-01T00:00:00")                            # enqueued days ago
    busy = _job("run1", status="running", lane=oq_mod.DARKBLOOM_LANE)
    st = {"jobs": [j, busy]}
    t0 = 5_000_000.0
    r = oq_mod.route_resident(j, st, t0)
    assert r["lane"] == L and "waiting for its busy lane" in r["reason"]    # NOT sent away on its first busy sight
    assert oq_mod.route_resident(j, st, t0 + 299)["lane"] == L
    r = oq_mod.route_resident(j, st, t0 + 301)
    assert r["lane"] == M2 and r["shadow"] is True
    st["jobs"].remove(busy)                                                # the lane frees: the clock restarts
    assert oq_mod.route_resident(j, st, t0 + 400)["lane"] == L
    st["jobs"].append(busy)
    assert oq_mod.route_resident(j, st, t0 + 500)["lane"] == L              # busy again: counts from here
    assert oq_mod.route_resident(j, st, t0 + 801)["lane"] == M2


# ---- item 4: the cold gate runs only while the lane is free, and nothing computed while busy is cached
def test_the_cold_gate_is_not_asked_while_the_lane_is_busy_and_nothing_is_cached(oq_mod, monkeypatch, tmp_path):
    real_gate = oq_mod.darkbloom_cold_gate
    _routed(oq_mod, monkeypatch, tmp_path, url=False, remote=doc_selected())
    monkeypatch.setattr(oq_mod, "darkbloom_cold_gate", real_gate)
    calls = []

    class Ctl:
        @staticmethod
        def cold_infeasible(model):
            calls.append(model)
            return {"reason": "needs 30 GB, have 20 GB usable"}
    monkeypatch.setattr(oq_mod, "_darkbloom_coldgate_mod", lambda: Ctl)
    oq_mod._DB_COLD_GATE.clear()
    monkeypatch.setattr(R, "local_facts", lambda now, **kw: {**mac([], [M], age=1.0), "load": kw["load"],
                                                            "cold_gate": kw["cold_gate"]})
    j = _job()
    busy = _job("run1", status="running", lane=oq_mod.DARKBLOOM_LANE)
    r = oq_mod.route_resident(j, {"jobs": [j, busy]}, 1000.0)
    assert r["lane"] == L and calls == [] and dict(oq_mod._DB_COLD_GATE) == {}           # busy: no call, no cached verdict
    r = oq_mod.route_resident(j, {"jobs": [j]}, 1001.0)
    assert calls == [M] and r["lane"] == M2 and "does not fit here" in r["reason"]        # free: asked once, honoured
    oq_mod.route_resident(j, {"jobs": [j]}, 1002.0)
    assert calls == [M]                                                                   # its verdict is cached as before


# ---- item 6: `status` reads the facts ages the daemon persisted
def test_route_resident_persists_the_facts_ages_and_status_reads_them(oq_mod, monkeypatch, tmp_path):
    _routed(oq_mod, monkeypatch, tmp_path, url=False, remote=doc_selected())
    j = _job()
    t0 = 7_000_000.0
    assert oq_mod.routing_status_lines(now=t0) == [
        "routing studio-db: facts unknown", "routing mac2-db: facts unknown (shadow: no URL)",
        "routing mac3-db: facts unknown (shadow: no URL)"]                                   # nothing persisted yet
    oq_mod.route_resident(j, {"jobs": [j]}, t0)
    d = json.loads(oq_mod.ROUTING_FACTS_PATH.read_text())
    assert d["version"] == 1 and d["written_at"] == t0 and d["ages"][L] == 1.0 and d["ages"][M2] == 30.0
    assert d["ages"].get(M3) is None
    lines = oq_mod.routing_status_lines(now=t0 + 20)                                         # `status` is another process
    assert lines[0] == "routing studio-db: facts 21s old"
    assert lines[1] == "routing mac2-db: facts 50s old (shadow: no URL)" and "mac3-db: facts unknown" in lines[2]
    assert not list(tmp_path.glob("routing-facts.json.tmp*"))                                # atomic: no temp file left


def test_the_facts_file_is_written_at_most_every_few_seconds(oq_mod, monkeypatch, tmp_path):
    _routed(oq_mod, monkeypatch, tmp_path, url=False)
    writes = []
    monkeypatch.setattr(oq_mod, "write_wait_state", lambda d, p=None: writes.append(d["written_at"]) or True)
    j = _job()
    for dt in (0, 1, 4, 5, 6, 11):
        oq_mod.route_resident(j, {"jobs": [j]}, 100.0 + dt)
    assert writes == [100.0, 105.0, 111.0]


def test_facts_from_doc_is_unknown_when_missing_or_malformed():
    for bad in (None, [], {}, {"version": 2, "written_at": 1, "ages": {L: 1}}, {"version": 1, "ages": {L: 1}},
                {"version": 1, "written_at": "x", "ages": {L: 1}}):
        assert all(v["age_s"] is None for v in R.facts_from_doc(bad, NOW).values())
    good = R.facts_doc({L: mac(age=4.0), M2: mac(age=None), "bogus": 1}, NOW, NOW)
    got = R.facts_from_doc(good, NOW + 10)
    assert got[L]["age_s"] == 14.0 and got[M2]["age_s"] is None and got[M3]["age_s"] is None and "bogus" not in got
    assert R.facts_from_doc({**good, "ages": {L: -50}}, NOW + 10)[L]["age_s"] == 10.0


# ---- item 1: this Mac's facts come from the snapshot the queue receives (container: the Mac's status service)
def test_the_container_queue_reads_this_macs_facts_from_the_agent_snapshot_not_a_file(oq_mod, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".darkbloom").mkdir()
    (tmp_path / ".darkbloom" / "daemon-state.json").write_text(json.dumps({"written_at": NOW, "warm_models": ["wrong"]}))
    block = {"state": "up", "written_at": NOW - 9, "warm_models": [M], "serving_selection": [M], "free_for_load_gb": 30.0}
    qc = oq_mod.queue_config
    monkeypatch.setattr(qc, "agent_url", lambda: "http://198.51.100.3:9999")
    monkeypatch.setattr(qc, "agent_get", lambda path, timeout=3.0, text=False: {"facts": {"x": 1}, "snapshot": {"darkbloom": block}})
    monkeypatch.setitem(oq_mod._AGENT_LANE_FACTS, "facts", None)
    monkeypatch.setitem(oq_mod._AGENT_LANE_FACTS, "snapshot", None)
    monkeypatch.setitem(oq_mod._AGENT_LANE_FACTS, "tried", None)
    assert oq_mod._routing_local_snapshot() == block
    f = R.local_facts(NOW, snap=oq_mod._routing_local_snapshot())
    assert f["age_s"] == 9 and f["resident"] == [M] and f["free_gb"] == 30.0
    monkeypatch.setitem(oq_mod._AGENT_LANE_FACTS, "snapshot", None)             # an agent with no snapshot: unknown, never a file
    monkeypatch.setitem(oq_mod._AGENT_LANE_FACTS, "facts", {"x": 1})
    monkeypatch.setitem(oq_mod._AGENT_LANE_FACTS, "at", time.monotonic())
    assert oq_mod._routing_local_snapshot() is None


def test_the_queue_on_the_mac_reads_the_tick_snapshot(oq_mod, monkeypatch):
    block = {"state": "up", "written_at": NOW, "warm_models": [M]}

    class Snap:
        def public(self):
            return {"darkbloom": block}
    monkeypatch.setattr(oq_mod.queue_config, "agent_url", lambda: "")
    monkeypatch.setattr(oq_mod, "_PLAN_SNAP", [Snap()])
    assert oq_mod._routing_local_snapshot() == block
    monkeypatch.setattr(oq_mod, "_PLAN_SNAP", ["not a snapshot"])
    assert oq_mod._routing_local_snapshot() is None


# ---- item 8 lives in test_autopilot_guard.py (the _gpu_busy tests)

# ---- item 9: private rows
def test_a_private_row_that_stays_here_says_it_is_private():
    for macs in ({L: mac(), M2: mac([M])}, {L: mac([], [OTHER]), M2: mac([], [M]), M3: mac([], [M])},
                 {L: mac([], [M], cold="short"), M2: mac([], [M])}, {L: mac([], [OTHER]), M2: mac([], [OTHER])}):
        lane, why = route(job(private=True), macs)
        assert lane == L and "private" in why and "stays on this Mac" in why
    assert "private" not in route(job(), {L: mac(), M2: mac([M])})[1]


def test_a_private_row_still_runs_where_it_is_resident_here_and_goes_to_a_cleared_mac():
    assert route(job(private=True), {L: mac([M]), M2: mac([M])}) == (L, "resident on this Mac")
    assert route(job(private=True), {L: mac(), M2: mac([M]), M3: mac([M], private_ok=True)})[0] == M3
    assert route(job(private=True), {L: mac([], [OTHER]), M2: mac([], [M], private_ok=True)})[0] == M2


def test_private_ok_must_be_literally_true_on_a_remote():
    assert route(job(private=True), {L: mac(), M2: {**mac([M]), "private_ok": "yes"}})[0] == L


def test_routing_private_fails_closed(oq_mod, monkeypatch):
    assert oq_mod._routing_private({"runner": "docsum_run.py"}) is True
    assert oq_mod._routing_private({"runner": "other.py"}) is False
    monkeypatch.setattr(oq_mod, "_ql", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    assert oq_mod._routing_private({"runner": "other.py"}) is True


def test_route_resident_treats_an_unclassifiable_row_as_private(oq_mod, monkeypatch, tmp_path):
    _routed(oq_mod, monkeypatch, tmp_path, url=False)
    monkeypatch.setattr(oq_mod, "_ql", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    j = _job()
    r = oq_mod.route_resident(j, {"jobs": [j]})
    assert r["lane"] == L and "private" in r["reason"]


def test_the_resident_lane_refuses_a_private_row_unless_the_config_file_clears_it(oq_mod, monkeypatch, tmp_path):
    vals = _routed(oq_mod, monkeypatch, tmp_path, url=True)
    url = "http://192.0.2.2:8001"
    docsum = _job(runner="/x/docsum_run.py")
    plain = _job("j2")
    assert oq_mod._xl_approve_model(plain, url) == M
    assert oq_mod._xl_approve_model(docsum, url) is None
    assert "private" in oq_mod._xl_refusal_why(docsum, url) and "private" not in oq_mod._xl_refusal_why(plain, url)
    vals["routing.private_ok"] = "yes"
    assert oq_mod._xl_approve_model(docsum, url) == M
    monkeypatch.setattr(oq_mod, "_resident_cfg", lambda: None)                     # config unreadable: fail closed
    assert oq_mod._xl_approve_model(docsum, url) is None


def test_private_ok_comes_from_the_config_file_only(monkeypatch):
    import queue_config as qc
    monkeypatch.setenv("QUEUE_ROUTING_PRIVATE_OK", "yes")
    monkeypatch.setattr(qc, "_load", lambda: {})
    assert R.resident_config()["private_ok"] is False
    monkeypatch.setattr(qc, "_load", lambda: {"routing": {"private_ok": True}})
    assert R.resident_config()["private_ok"] is True
    monkeypatch.setenv("QUEUE_ROUTING_PRIVATE_OK", "no")
    assert R.resident_config()["private_ok"] is True                       # and the environment cannot take it back either
    monkeypatch.setenv("QUEUE_ROUTING_STALE_S", "7")
    assert R.resident_config()["stale_s"] == 7.0                           # the other keys keep their env override


# ================= fix round 2 =====================================================================================
_real_local_facts = R.local_facts


def _free_local(oq, monkeypatch):
    """This Mac selects M and does not have it resident; the facts carry the load and cold gate the queue computed."""
    monkeypatch.setattr(R, "local_facts", lambda now, **kw: {**mac([], [M], age=1.0), "load": kw["load"],
                                                            "cold_gate": kw["cold_gate"], "blocked": kw.get("blocked", False)})


def _block_hold(oq, mp):
    mp.setattr(oq, "darkbloom_hold_wait", lambda dbm, now=None, view=None: "note")


def _block_crash(oq, mp):
    mp.setattr(oq, "darkbloom_crash_wait", lambda dbm, now=None, view=None: "note")


def _block_autopilot(oq, mp):
    mp.setattr(oq, "darkbloom_model_ready", lambda m, now, probe=None, cache=None: True)
    mp.setattr(oq, "darkbloom_autopilot_wait", lambda dbm, now=None, **kw: "note")


def _block_not_ready(oq, mp):
    mp.setattr(oq, "darkbloom_model_ready", lambda m, now, probe=None, cache=None: False)
    mp.setattr(oq, "darkbloom_warm_hold", lambda m, now=None: None)
    mp.setattr(oq, "darkbloom_fix_hint", lambda models: "fix")
    mp.setattr(oq, "darkbloom_cause_phrase", lambda now=None: "")


def _block_lane_down(oq, mp):
    mp.setattr(oq, "lane_down_wait", lambda lane: "lane down: x")


def _clear(oq, mp):
    mp.setattr(oq, "darkbloom_hold_wait", lambda dbm, now=None, view=None: None)
    mp.setattr(oq, "darkbloom_crash_wait", lambda dbm, now=None, view=None: None)
    mp.setattr(oq, "darkbloom_model_ready", lambda m, now, probe=None, cache=None: True)
    mp.setattr(oq, "darkbloom_autopilot_wait", lambda dbm, now=None, **kw: None)
    mp.setattr(oq, "lane_down_wait", lambda lane: None)


BLOCKS = {"hold": _block_hold, "crash": _block_crash, "autopilot": _block_autopilot, "not-ready": _block_not_ready,
          "lane-down": _block_lane_down}


@pytest.mark.parametrize("kind", ["hold", "crash", "autopilot", "not-ready", "lane-down", "free"])
def test_shadow_routing_asks_the_cold_gate_exactly_as_often_as_the_base_does(oq_mod, monkeypatch, tmp_path, kind):
    """The base stops at each wait before the cold gate (and the lane-down wait before darkbloom_launch_wait at all); only
    a free lane reaches it. Shadow mode must not add a call (a `darkbloom status` under the state lock, maybe a purge)."""
    real_gate = oq_mod.darkbloom_cold_gate
    _routed(oq_mod, monkeypatch, tmp_path, url=False, remote=doc_selected())
    _free_local(oq_mod, monkeypatch)
    monkeypatch.setattr(oq_mod, "darkbloom_cold_gate", real_gate)
    calls = []

    class Ctl:
        @staticmethod
        def cold_infeasible(model):
            calls.append(model)
            return None
    monkeypatch.setattr(oq_mod, "_darkbloom_coldgate_mod", lambda: Ctl)
    _clear(oq_mod, monkeypatch)
    if kind != "free":
        BLOCKS[kind](oq_mod, monkeypatch)
    j = _job()
    st = {"jobs": [j]}

    def base():
        """What the launch loop does without the router: lane-down continues before darkbloom_launch_wait."""
        if oq_mod.lane_down_wait(oq_mod.DARKBLOOM_LANE):
            return
        oq_mod.darkbloom_launch_wait(M, 100.0)
    oq_mod._DB_COLD_GATE.clear()
    base()
    base_calls = list(calls)
    calls.clear()
    oq_mod._DB_COLD_GATE.clear()
    assert oq_mod.route_resident(j, st, 100.0) is not None
    base()
    assert calls == base_calls == ([M] if kind == "free" else [])


@pytest.mark.parametrize("kind", list(BLOCKS))
def test_a_blocked_lane_counts_like_a_busy_one_toward_the_bounded_wait_in_live_mode(oq_mod, monkeypatch, tmp_path, kind):
    _routed(oq_mod, monkeypatch, tmp_path, url=True, remote=doc_selected())
    _free_local(oq_mod, monkeypatch)
    _clear(oq_mod, monkeypatch)
    j = _job(enqueued_at="2026-12-01T00:00:00")
    st = {"jobs": [j]}
    t0 = 5_000_000.0
    BLOCKS[kind](oq_mod, monkeypatch)
    r = oq_mod.route_resident(j, st, t0)
    assert r["lane"] == L and "waiting for its blocked lane" in r["reason"] and r["url"] is None   # first sight: stays, the clock starts
    assert oq_mod.route_resident(j, st, t0 + 299)["lane"] == L
    r = oq_mod.route_resident(j, st, t0 + 301)
    assert r["lane"] == M2 and r["shadow"] is False and r["url"] == "http://192.0.2.2:8001"
    _clear(oq_mod, monkeypatch)                                                    # the lane frees: the clock restarts
    r = oq_mod.route_resident(j, st, t0 + 400)
    assert r["lane"] == L and "on demand" in r["reason"]
    BLOCKS[kind](oq_mod, monkeypatch)
    assert oq_mod.route_resident(j, st, t0 + 500)["lane"] == L
    assert oq_mod.route_resident(j, st, t0 + 801)["lane"] == M2


@pytest.mark.parametrize("kind", list(BLOCKS))
def test_a_blocked_lane_in_shadow_mode_never_moves_the_job(oq_mod, monkeypatch, tmp_path, kind):
    _routed(oq_mod, monkeypatch, tmp_path, url=False, remote=doc_selected())
    _free_local(oq_mod, monkeypatch)
    _clear(oq_mod, monkeypatch)
    BLOCKS[kind](oq_mod, monkeypatch)
    j = _job()
    st = {"jobs": [j]}
    t0 = 5_000_000.0
    lanes = [LANE_URL, EXTRA]
    for dt in (0, 100, 301, 10_000):
        out, _ = oq_mod._route_launch_lanes(j, st, lanes, t0 + dt)
        assert out == [LANE_URL, EXTRA] and out is lanes
    assert j["route_lane"] == M2 and j["route_reason"].startswith("would route to mac2-db")


def test_a_blocked_lane_does_not_ask_the_cold_gate_and_the_blocked_checks_do_not_alert(oq_mod, monkeypatch, tmp_path):
    _routed(oq_mod, monkeypatch, tmp_path, url=False, remote=doc_selected())
    _free_local(oq_mod, monkeypatch)
    _clear(oq_mod, monkeypatch)
    seen = []
    monkeypatch.setattr(oq_mod, "darkbloom_autopilot_wait", lambda dbm, now=None, **kw: seen.append(kw) or "note")
    asked = []
    monkeypatch.setattr(oq_mod, "darkbloom_cold_gate", lambda m, now=None: asked.append(m))
    j = _job()
    r = oq_mod.route_resident(j, {"jobs": [j]}, 100.0)
    assert asked == [] and seen == [{"quiet": True}] and r["lane"] == L


# ---- stale or missing snapshot from the Mac status service (the container path) keeps the job here
@pytest.mark.parametrize("written_at,ok", [(NOW - 5, True), (NOW - 119, True), (NOW - 121, False), (NOW - 100_000, False),
                                           (None, False), (NOW + 500, True)])
def test_a_stale_agent_snapshot_keeps_the_job_on_this_mac(oq_mod, monkeypatch, tmp_path, written_at, ok):
    real_snap = oq_mod._routing_local_snapshot
    _routed(oq_mod, monkeypatch, tmp_path, url=True, remote=doc_selected())
    monkeypatch.setattr(R, "local_facts", _real_local_facts)
    monkeypatch.setattr(oq_mod, "_routing_local_snapshot", real_snap)
    block = {"state": "up", "warm_models": [], "serving_selection": [OTHER], "free_for_load_gb": 30.0}
    if written_at is not None:
        block["written_at"] = written_at
    qc = oq_mod.queue_config
    monkeypatch.setattr(qc, "agent_url", lambda: "http://198.51.100.3:9999")
    monkeypatch.setattr(qc, "agent_get", lambda path, timeout=3.0, text=False: {"facts": {"x": 1}, "snapshot": {"darkbloom": block}})
    for k in ("facts", "snapshot", "tried"):
        monkeypatch.setitem(oq_mod._AGENT_LANE_FACTS, k, None)
    j = _job()
    r = oq_mod.route_resident(j, {"jobs": [j]}, NOW)
    if ok:
        assert r["lane"] == M2 and r["shadow"] is False, r["reason"]           # fresh: the model is not selected here
    else:
        assert r["lane"] == L and "unknown or stale" in r["reason"]            # stale or undated: never leaves this Mac


# ---- _resident_refuses_private on its own
def test_resident_refuses_private_fails_closed_and_follows_the_config_file(oq_mod, monkeypatch):
    docsum, plain = _job(runner="/x/docsum_run.py"), _job("j2")
    vals = {}
    monkeypatch.setattr(oq_mod, "_resident_cfg", lambda: _cfg(vals))
    assert oq_mod._resident_refuses_private(docsum) is True and oq_mod._resident_refuses_private(plain) is False
    vals["routing.private_ok"] = "yes"
    assert oq_mod._resident_refuses_private(docsum) is False and oq_mod._resident_refuses_private(plain) is False
    monkeypatch.setattr(oq_mod, "_resident_cfg", lambda: None)                  # config unreadable: private rows refused
    assert oq_mod._resident_refuses_private(docsum) is True and oq_mod._resident_refuses_private(plain) is False
    monkeypatch.setattr(oq_mod, "_resident_cfg", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    assert oq_mod._resident_refuses_private(docsum) is True
    monkeypatch.setattr(oq_mod, "_resident_cfg", lambda: _cfg({"routing.private_ok": "yes"}))
    monkeypatch.setattr(oq_mod, "_ql", lambda: (_ for _ in ()).throw(RuntimeError("boom")))   # cannot classify: refused
    assert oq_mod._resident_refuses_private(plain) is True and oq_mod._resident_refuses_private(docsum) is True


# ================= items 5 (fixed, round 3) and 7 (lane-trial: tests only; the code it targets is NOT changed) =====
def test_the_busy_wait_reason_text_does_not_change_while_it_waits():
    macs = {L: mac([], [M], load=1), M2: mac([], [M])}
    a = route(job(waited=10), macs, busy_wait_s=300)
    b = route(job(waited=20), macs, busy_wait_s=300)
    assert a[0] == b[0] == L and a[1] == b[1]                              # seconds waited are kept out of the text


def test_a_waiting_job_saves_state_logs_and_adds_an_event_only_when_the_reason_changes(oq_mod, monkeypatch, tmp_path, capsys):
    _routed(oq_mod, monkeypatch, tmp_path, url=False, remote=doc_selected())
    monkeypatch.setattr(R, "local_facts", lambda now, **kw: {**mac([], [M], age=1.0), "load": kw["load"],
                                                            "cold_gate": kw["cold_gate"]})
    j = _job()
    st = {"jobs": [j, _job("run1", status="running", lane=oq_mod.DARKBLOOM_LANE)]}
    t0 = 5_000_000.0
    first = oq_mod._route_launch_lanes(j, st, [LANE_URL], t0)
    capsys.readouterr()
    second = oq_mod._route_launch_lanes(j, st, [LANE_URL], t0 + 30)       # same decision, 30 s later
    assert first[1] is True and second[1] is False                         # nothing to save the second time
    assert capsys.readouterr().out == "" and len(j["route_events"]) == 1   # no log line, no new event


@pytest.mark.xfail(strict=True, reason="lane-trial")
def test_an_empty_selection_list_here_is_unknown_and_never_moves_the_job_off_this_mac():
    lane, why = route(job(), {L: mac([], []), M2: mac([], [M]), M3: mac([], [M])})
    assert lane == L                                                       # empty = the provider is restarting, not "not selected"
    lane, why = route(job(), {L: mac([], [], cold="short"), M2: mac([], [M])})
    assert lane == L


def test_a_blocked_lane_reason_is_stable_and_says_blocked_not_busy():
    macs = {L: {**mac([], [M], load=1), "blocked": True}, M2: mac([], [M])}
    a, b = route(job(waited=10), macs, busy_wait_s=300), route(job(waited=250), macs, busy_wait_s=300)
    assert a == b and a[0] == L and "blocked" in a[1] and "busy" not in a[1]
    c = route(job(waited=300), macs, busy_wait_s=300)
    d = route(job(waited=9000), macs, busy_wait_s=300)
    assert c == d and c[0] == M2 and "blocked" in c[1] and "9000" not in c[1]


# ---- round 3: shadow mode is inert while a job waits (one state save, one log line, one event, like the base)
@pytest.mark.parametrize("kind", ["hold", "crash", "autopilot", "not-ready", "lane-down", "busy"])
def test_shadow_mode_a_held_job_writes_state_log_and_event_once_over_450_seconds(oq_mod, monkeypatch, tmp_path, capsys, kind):
    vals = _routed(oq_mod, monkeypatch, tmp_path, url=False, remote=doc_selected())
    vals["routing.busy_wait_s"] = "600"                     # the bound is not crossed inside the 450 s window
    _free_local(oq_mod, monkeypatch)
    _clear(oq_mod, monkeypatch)
    j = _job()
    st = {"jobs": [j]}
    if kind == "busy":
        st["jobs"].append(_job("run1", status="running", lane=oq_mod.DARKBLOOM_LANE))
    else:
        BLOCKS[kind](oq_mod, monkeypatch)
    t0 = 5_000_000.0
    saves = 0
    for dt in range(0, 451, 5):
        out, changed = oq_mod._route_launch_lanes(j, st, [LANE_URL], t0 + dt)
        saves += bool(changed)
        assert out == [LANE_URL]
    logs = [ln for ln in capsys.readouterr().out.splitlines() if "routing:" in ln]
    assert saves == 1 and len(logs) == 1 and len(j["route_events"]) == 1
    for dt in range(455, 901, 5):                           # crossing the bound is one real change, then quiet again
        saves += bool(oq_mod._route_launch_lanes(j, st, [LANE_URL], t0 + dt)[1])
    assert saves == 2 and len(j["route_events"]) == 2 and j["route_lane"] == M2


# ---- round 3: darkbloom_blocked_wait keeps the base's order (hold before crash)
def test_hold_is_reported_before_crash_when_both_apply_as_in_the_base(oq_mod, monkeypatch):
    _clear(oq_mod, monkeypatch)
    monkeypatch.setattr(oq_mod, "darkbloom_hold_wait", lambda dbm, now=None, view=None: "hold-note")
    monkeypatch.setattr(oq_mod, "darkbloom_crash_wait", lambda dbm, now=None, view=None: "crash-note")
    assert oq_mod.darkbloom_launch_wait(M, 100.0) == "hold-note"            # what the base returns
    assert oq_mod.darkbloom_blocked_wait(M, 100.0, quiet=True) == "hold-note"
    monkeypatch.setattr(oq_mod, "darkbloom_hold_wait", lambda dbm, now=None, view=None: None)
    assert oq_mod.darkbloom_blocked_wait(M, 100.0, quiet=True) == "crash-note"


# ---- round 3: an unreadable lane check counts as "not blocked", which keeps the job on this Mac in every mode
def test_a_failing_blocked_check_counts_as_not_blocked_and_never_moves_the_job(oq_mod, monkeypatch, tmp_path):
    def boom(*a, **k):
        raise RuntimeError("boom")
    for url in (False, True):
        _routed(oq_mod, monkeypatch, tmp_path, url=url, remote=doc_selected())
        _free_local(oq_mod, monkeypatch)
        _clear(oq_mod, monkeypatch)
        monkeypatch.setattr(oq_mod, "darkbloom_blocked_wait", boom)
        assert oq_mod._routing_lane_blocked(M, 100.0) is False
        monkeypatch.setattr(oq_mod, "darkbloom_blocked_wait", lambda *a, **k: None)
        monkeypatch.setattr(oq_mod, "lane_down_wait", boom)
        assert oq_mod._routing_lane_blocked(M, 100.0) is False
        j = _job()
        for dt in (0, 100, 301, 10_000):
            r = oq_mod.route_resident(j, {"jobs": [j]}, 5_000_000.0 + dt)
            assert r["lane"] == L and r["url"] is None and "on demand" in r["reason"]


def test_launch_wait_passes_its_url_to_the_not_serving_note(oq_mod, monkeypatch):
    _clear(oq_mod, monkeypatch)
    _block_not_ready(oq_mod, monkeypatch)
    note = oq_mod.darkbloom_launch_wait(M, 100.0, url="http://203.0.113.5:9")
    assert "http://203.0.113.5:9" in note["sentence"]


def test_commit_route_lanes_lets_a_studio_routed_job_past_the_hold(oq_mod):
    D = oq_mod.DARKBLOOM_LANE
    calls = []
    def route(rr):
        def f():
            calls.append(1)
            return rr
        return f
    remote = {"lane": "mac2-db", "url": "http://mac2.example.test/v1", "reason": "resident"}
    assert oq_mod.commit_route_lanes([D], {D}, route(remote)) == ["mac2-db"]
    # shadow (no URL), this Mac, no decision, or a failing router: the hold stands
    assert oq_mod.commit_route_lanes([D], {D}, route({"lane": "mac2-db", "url": None})) == [D]
    assert oq_mod.commit_route_lanes([D], {D}, route({"lane": D, "url": None})) == [D]
    assert oq_mod.commit_route_lanes([D], {D}, route(None)) == [D]
    def boom():
        raise RuntimeError("x")
    assert oq_mod.commit_route_lanes([D], {D}, boom) == [D]
    # a job with a lane outside the commitment, an unknown footprint, or no lanes: the router is never asked
    calls.clear()
    assert oq_mod.commit_route_lanes([D, "unraid"], {D}, route(remote)) == [D, "unraid"]
    assert oq_mod.commit_route_lanes([D], None, route(remote)) == [D]
    assert oq_mod.commit_route_lanes([], {D}, route(remote)) == []
    assert calls == []
    assert oq_mod.focus_skips_job({"id": "q"}, "b2", "b1", True, "b1", set(), None, None,
                                  job_lanes=oq_mod.commit_route_lanes([D], {D}, route(remote)), commit_lanes={D}) is False


def test_route_resident_cold_gate_only_when_allowed(oq_mod):
    src = open(oq_mod.__file__).read()
    assert "cold = None if (busy or blocked or not cold_ok) else darkbloom_cold_gate(dbm, now=now)" in src
    assert "commit_route_lanes(_jl, _commit_lanes, lambda: route_resident(job, state, cold_ok=False))" in src
