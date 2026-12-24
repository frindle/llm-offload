"""BloomGauge control of the Studios: the real queue-agent BloomTick, bloomgauge_tick, bloomgauge_policy, lease guard and the
script RemoteBloom sends, against a fake ssh that runs that script here with a fake agent_mcp.py. Run in claude-sandbox."""
import importlib.util
import json
import sys
import textwrap
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import bloom_pair as bp  # noqa: E402
import bloom_window as bw  # noqa: E402
import bloomgauge_control as C  # noqa: E402
import bloomgauge_lease_guard as G  # noqa: E402

FAKE_MCP = '''
import json, os
P = os.path.join(os.environ["FAKE_BG"], os.environ["FAKE_MAC"] + ".json")
class Unavailable(Exception):
    pass
def load():
    return json.load(open(P))
def get(path, params=None):
    s = load()
    if s.get("down"):
        raise Unavailable("BloomGauge is not answering on this Mac.")
    if path in s.get("broken", []):
        raise RuntimeError("secret-key /private/key/path")
    return s["doc"][path]
def post(path, body):
    s = load()
    s["posts"].append([path, body])
    if path.endswith("automatic"):
        s["doc"]["/api/optimizer/control"]["automatic"]["mode"] = "automatic" if body["enabled"] else "manual"
    else:
        s["doc"]["/api/model-control"].update(servingModels=[body["model"]], currentModel=body["model"])
    json.dump(s, open(P, "w"))
    return {"operation": None, "secret": "agent-key"}
def set_manager(args):
    return post("/api/optimizer/automatic", {"enabled": args["on"]})
def pick_model(args):
    row = next(r for r in get("/api/model-control")["models"] if r["id"] == args["model"])
    body = {"model": args["model"]}
    if row.get("memoryShortOnly") and not row.get("canSwitch"):
        body["memoryOverride"] = True
    return post("/api/model-control/switch", body)
'''
QWEN4 = "qwen4-35b-a3b"
T0 = 1800000000.0


class Rig:
    def __init__(self, tmp, monkeypatch):
        self.tmp, self.home, self.now = tmp, tmp / "disp", T0
        self.home.mkdir()
        (tmp / "agent_mcp.py").write_text(FAKE_MCP)
        monkeypatch.setattr(C, "MCP_CANDIDATES", (str(tmp / "agent_mcp.py"),))
        ssh = tmp / "fakessh.sh"
        ssh.write_text(textwrap.dedent('''\
            #!/bin/bash
            echo "$1" >> "$FAKE_BG/ssh.log"
            [ -f "$FAKE_BG/$1.hang" ] && sleep 60
            [ -f "$FAKE_BG/$1.off" ] && exit 255
            export FAKE_MAC="$1" HOME="$FAKE_BG/home-$1"
            exec bash -s
            '''))
        ssh.chmod(0o755)
        (tmp / "cluster.json").write_text(json.dumps({"macs": {
            "hub": {"local": True}, "sorna": {"hosts": ["x"]}, "nublar": {"hosts": ["y"]}}}))
        for k, v in {"FAKE_BG": tmp, "BPAIR_SSH": ssh, "BPAIR_CONFIG": tmp / "cluster.json", "BPAIR_HOME": self.home,
                     "QUEUE_BG_HOME": self.home, "OLLAMA_DISPATCH_DIR": self.home, "BPAIR_NOW": T0,
                     "QUEUE_BLOOMGAUGE_CONTROL": "off"}.items():
            monkeypatch.setenv(k, str(v))
        self.mp = monkeypatch
        for n in ("sorna", "nublar"):
            self.put(n)
            cfg = tmp / ("home-" + n) / ".darkbloom"
            cfg.mkdir(parents=True)
        spec = importlib.util.spec_from_file_location("queue_agent_studios", HERE / "queue-agent.py")
        self.qa = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.qa)
        self.qa._mods["bgc"] = C
        self.qa._mods["bloom_pair"] = bp
        self.told = []
        self.bt = self.qa.BloomTick(notify=lambda *a: self.told.append(a) or "desktop", clock=lambda: self.now)
        self.mp.setattr(bp.RemoteBloom, "enrolled", lambda s: False)

    def put(self, name, manager="automatic", serving=("gemma",), **row):
        self.st(name, {"posts": [], "doc": {
            "/api/model-control": {"servingModels": list(serving), "currentModel": serving[0],
                                   "providerControl": {"status": "running"},
                                   "models": [{"id": "gemma", "available": True, "canSwitch": True},
                                              dict({"id": QWEN4, "available": True, "canSwitch": True}, **row)]},
            "/api/optimizer/control": {"automatic": {"mode": manager, "canEnable": True}},
            "/api/agent-access": {"enabled": True, "keyPath": "/private/key/path"},
            "/api/activity/log": {"events": []}}})

    def st(self, name, doc=None):
        p = self.tmp / (name + ".json")
        if doc is not None:
            p.write_text(json.dumps(doc))
        return json.loads(p.read_text())

    def posts(self, name):
        return self.st(name)["posts"]

    def ssh(self, name=None):
        p = self.tmp / "ssh.log"
        return [x for x in (p.read_text().split() if p.exists() else []) if name in (None, x)]

    def step(self, dt=31.0, join=True, **studios):
        self.now += dt
        self.mp.setenv("BPAIR_NOW", str(self.now))
        ans, bad = self.bt.handle({"busy": False, "studios": studios})
        assert bad is None
        if join:
            for n in ("sorna", "nublar"):
                self.qa._mods["bgt-" + n]._STATE["thread"].join(30)
        return self.bt.status()["macs"]

    def rows(self, name):
        p = self.home / ("bloomgauge-" + name) / "bloomgauge-control.jsonl"
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []

    def lease(self, name, shadow=False):
        return self.home / ("bloomgauge-" + name) / ("bloomgauge-lease.shadow.json" if shadow else "bloomgauge-lease.json")

    def mode(self, m):
        (self.home / "bloomgauge-studio.mode").write_text(m)


@pytest.fixture
def rig(tmp_path, monkeypatch):
    return Rig(tmp_path, monkeypatch)


WANT = {"model": QWEN4, "why": "job j1 needs it"}


def test_both_studios_lists_are_read_and_nothing_is_changed_without_a_want(rig):
    rig.mode("on")
    macs = rig.step()
    for n in ("sorna", "nublar"):
        assert macs[n]["allowed"] == ["gemma", QWEN4] and macs[n]["mode"] == "on" and macs[n]["blocked"] is None
    for _ in range(6):
        rig.step()
    assert rig.posts("sorna") == rig.posts("nublar") == [] and not rig.lease("sorna").exists()
    assert len(rig.ssh("sorna")) <= 4            # at most one read a minute


def test_default_is_shadow_it_records_the_switch_and_writes_nothing(rig):
    assert C.studio_config("sorna")["mode"] == "shadow"
    for _ in range(3):
        rig.step(sorna=WANT)
    assert [(r["phase"], r["action"], r["model"]) for r in rig.rows("sorna") if r["phase"] == "shadow"] == [
        ("shadow", "mgr_off", QWEN4), ("shadow", "pick", QWEN4)]
    assert rig.posts("sorna") == rig.posts("nublar") == [] and rig.rows("nublar") == []
    assert rig.lease("sorna", shadow=True).exists() and not rig.lease("sorna").exists()


def test_on_switches_that_studio_only_and_gives_the_manager_back(rig):
    rig.mode("on")
    rig.step(sorna=WANT)
    assert [b for _p, b in rig.posts("sorna")] == [{"enabled": False}]
    rig.step(sorna=WANT)
    assert rig.posts("sorna")[1][1] == {"model": QWEN4}
    macs = rig.step(sorna=WANT)
    assert len(rig.posts("sorna")) == 2 and rig.posts("nublar") == []        # served: only held
    assert macs["sorna"]["blocked"] is None or "pick" in macs["sorna"]["blocked"]
    rig.step()                          # the job is done
    rig.step()
    assert len(rig.posts("sorna")) == 2     # idle_s first
    rig.step(dt=901)
    assert rig.posts("sorna")[2][1] == {"enabled": True}
    rig.step()
    assert not rig.lease("sorna").exists() and "agent-key" not in json.dumps(rig.rows("sorna"))


def test_a_model_already_served_or_control_that_cannot_pick_never_takes_the_manager(rig):
    rig.mode("on")
    rig.step(sorna={"model": "gemma"})
    assert rig.posts("sorna") == [] and not rig.lease("sorna").exists()
    rig.mp.setattr(bp.RemoteBloom, "enrolled", lambda s: None)            # Autopilot unknown: a pick would be skipped
    assert "Autopilot" in rig.step(sorna=WANT)["sorna"]["blocked"]
    assert rig.posts("sorna") == []


def test_a_model_the_studio_does_not_allow_is_not_picked(rig):
    rig.mode("on")
    rig.put("sorna", available=False, reason="Exceeds this Mac's memory eligibility")
    for _ in range(3):
        rig.step(sorna=WANT)
    assert not [b for _p, b in rig.posts("sorna") if "model" in b]


def test_no_memory_override_and_a_row_that_cannot_switch_now_is_refused_on_the_mac(rig):
    rig.put("sorna", canSwitch=False, memoryShortOnly=True, switchReason="Not enough free memory")
    rb = bp.RemoteBloom({"name": "sorna"}, bp.load_config())
    with pytest.raises(rb.Unavailable, match="Not enough free memory"):
        rb.pick_model({"model": QWEN4})
    assert rig.posts("sorna") == []


def test_errors_and_answers_never_carry_the_key_or_its_path(rig):
    d = rig.st("sorna")
    d["broken"] = ["/api/activity/log"]
    rig.st("sorna", d)
    rb = bp.RemoteBloom({"name": "sorna"}, bp.load_config())
    with pytest.raises(rb.Unavailable) as e:
        rb.get("/api/activity/log")
    assert "secret" not in str(e.value) and "RuntimeError" in str(e.value)
    assert rb.get("/api/agent-access") == {"enabled": True, "keyPath": "set"}
    assert set(rb.set_manager({"on": False})) <= {"operation", "lastRequestId", "status"}


def test_an_unreachable_studio_blocks_neither_the_call_nor_the_other_studio(rig):
    rig.mode("on")
    (rig.tmp / "sorna.hang").write_text("")
    rig.mp.setattr(bp.RemoteBloom, "READ_S", 1)
    t = time.monotonic()
    rig.step(join=False, sorna=WANT, nublar=WANT)
    assert time.monotonic() - t < 1.0
    for n in ("sorna", "nublar"):
        rig.qa._mods["bgt-" + n]._STATE["thread"].join(30)
    assert [b for _p, b in rig.posts("nublar")] == [{"enabled": False}]
    assert "not answering" in rig.bt.cat["sorna"]["blocked"] and rig.posts("sorna") == []


def test_a_cluster_window_leaves_both_studios_alone(rig):
    rig.mode("on")
    for name, doc in (("mlx-dist-state.json", {"mode": "lm", "deadline": T0 + 3600}), ("bloom-pair.json", {"phase": "big"})):
        (rig.home / name).write_text(json.dumps(doc))
        assert bw.window_open(T0, rig.home, studios=True)
        rig.step(sorna=WANT)
        assert rig.ssh() == [] and rig.posts("sorna") == []
        (rig.home / name).unlink()
    assert not bw.window_open(T0, rig.home, studios=True)


def test_shared_manager_budget_stops_the_take_over(rig):
    rig.mode("on")
    bp.state_save({"mgr_changes": {"sorna": [T0] * 5}})
    assert "Manager" in rig.step(sorna=WANT)["sorna"]["blocked"] and rig.posts("sorna") == []
    rig.step(nublar=WANT)
    assert len(bp.state_load()["mgr_changes"]["nublar"]) == 1        # and the control's own change is counted for the pair


def test_the_pair_cannot_use_the_slot_kept_for_the_hand_back(rig):
    """While the queue holds a Studio's Manager off, a pair or window 'off' finds it off already and counts nothing, and its
    'on' IS the hand-back. The real BLOOM_PY runs here against a small server on the rig's state."""
    key = rig.tmp / "key"
    key.write_text("k")

    class H(BaseHTTPRequestHandler):
        def _send(self, doc):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(doc).encode())

        def do_GET(self):
            self._send(dict(rig.st("sorna")["doc"][self.path], **({"keyPath": str(key)} if "agent" in self.path else {})))

        def do_POST(self):
            on, s = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["enabled"], rig.st("sorna")
            s["doc"]["/api/optimizer/control"]["automatic"]["mode"] = "automatic" if on else "manual"
            rig.st("sorna", s)
            self._send({})

        def log_message(self, *a):
            pass
    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    real = bp.run_on
    rig.mp.setattr(bp, "run_on", lambda mac, script, t=120: real(
        mac, script.replace("127.0.0.1:8765", "127.0.0.1:%d" % srv.server_address[1]), t))
    state = lambda: (len(bp.state_load()["mgr_changes"]["sorna"]),
                     rig.st("sorna")["doc"]["/api/optimizer/control"]["automatic"]["mode"])
    rig.mode("on")
    bp.state_save({"mgr_changes": {"sorna": [T0] * 4}})
    rig.step(sorna=WANT)
    assert state() == (5, "manual") and rig.lease("sorna").exists()                 # the queue took it: one slot is left
    cfg, mac = bp.load_config(), dict(bp.load_config()["macs"]["sorna"], name="sorna")
    for want, after in (("off", (5, "manual")), ("on", (6, "automatic"))):
        s = bp.state_load()
        r = bp.bloom_manager(mac, want, cfg, s)
        bp.state_save(s)
        assert r["ok"] and state() == after, (want, r)
    for _ in range(40):                                                             # the want is gone: nothing left to give back
        rig.step(dt=61)
    assert state() == (6, "automatic") and not rig.lease("sorna").exists()
    srv.shutdown()


def test_off_and_the_kill_switch_only_hand_back(rig):
    rig.mode("on")
    rig.step(sorna=WANT)
    (rig.home / "bloomgauge-control.off").write_text("")
    for _ in range(3):
        rig.step(sorna=WANT)
    assert [b for _p, b in rig.posts("sorna")] == [{"enabled": False}, {"enabled": True}]
    assert not rig.lease("sorna").exists()


def test_a_shadow_want_is_never_acted_on_by_a_studio_that_is_on(rig):
    rig.mode("on")
    rig.step(sorna=dict(WANT, shadow=True))
    assert rig.posts("sorna") == [] and not rig.lease("sorna").exists()
    rig.step(sorna=WANT)
    assert [b for _p, b in rig.posts("sorna")] == [{"enabled": False}]


def test_a_bad_want_is_dropped_and_the_request_still_answers(rig):
    ans, bad = rig.bt.handle({"busy": False, "studios": {"sorna": {"model": "a; rm"}, "nublar": 5, "x": None}})
    assert bad is None and ans["mode"] == "off"
    assert rig.qa.studio_wants({"studios": {"sorna": {"model": "a; rm"}, "nublar": WANT}}) == {"nublar": WANT}


def test_guard_hands_back_a_studio_when_the_queue_died(rig):
    rig.mode("on")
    rig.step(sorna=WANT)
    before = len(rig.ssh())
    out = G.guard_all(alert=lambda *a: None, now=rig.now + 60)          # fresh heartbeat
    assert out["sorna"] is None and "nublar" not in out and len(rig.ssh()) == before
    out = G.guard_all(alert=lambda *a: None, now=rig.now + 7200)
    assert out["sorna"]["action"] == "mgr_on" and rig.posts("sorna")[-1][1] == {"enabled": True}
    assert not rig.lease("sorna").exists() and rig.posts("nublar") == []


def test_window_change_on_a_studio_is_in_that_studios_ledger(rig):
    bw.ledger_change("off", lambda: {"ok": True}, mac="sorna")
    assert [(r["phase"], r["action"], r["cause"]) for r in rig.rows("sorna")] == [
        ("attempt", "mgr_off", "exo-window"), ("result", "mgr_off", "exo-window")]
    assert not (rig.home / "bloomgauge-control.jsonl").exists()


def test_janitor_closes_a_studio_alert_from_that_studios_ledger(rig):
    import escalation_index_janitor as J
    rig.mode("on")
    C._ledger_append(str(rig.home / "bloomgauge-sorna" / "bloomgauge-control.jsonl"),
                     {"ts": T0, "phase": "result", "action": "pick", "mode": "on", "result": "ok"})
    doc = rig.qa.bloomgauge_ledger_payload(T0)
    assert doc["rows"] == [] and len(doc["studios"]["sorna"]["rows"]) == 1
    f = J.Facts(runs_dir=rig.tmp, plans_dir=rig.tmp, queue_state=rig.tmp / "none")
    f._agent_doc = doc
    rig.mp.setattr(J.queue_config, "agent_url", lambda: "http://x")
    assert f.for_studio("sorna").bg_last_write(("pick",))["result"] == "ok"
    assert f.for_studio("nublar").bg_last_write(("pick",)) == {} and f.for_studio("zz").bg_control_mode() is None


LOSES_THE_ANSWER = '''#!/bin/bash
echo "$1" >> "$FAKE_BG/ssh.log"
export FAKE_MAC="$1" HOME="$FAKE_BG/home-$1"
S=$(cat)
printf '%s\\n' "$S" | bash -s
rc=$?
if [ -f "$FAKE_BG/$1.lose" ] && printf '%s' "$S" | grep -q "op.: .manager"; then rm -f "$FAKE_BG/$1.lose"; sleep 20; fi
exit $rc
'''


def test_a_lost_answer_to_the_take_over_still_gets_the_manager_handed_back(rig):
    """The Manager-off went through but its ssh answer was lost, and the job's want is gone before the retry: the lease must
    exist anyway, or nothing ever turns that Studio's Manager back on."""
    rig.mode("on")
    (rig.tmp / "fakessh.sh").write_text(LOSES_THE_ANSWER)
    rig.mp.setattr(bp.RemoteBloom, "WRITE_S", 2)
    (rig.tmp / "sorna.lose").write_text("")
    rig.step(sorna=WANT)
    assert rig.st("sorna")["doc"]["/api/optimizer/control"]["automatic"]["mode"] == "manual"       # it went through
    for _ in range(40):                                                                          # the want is gone
        rig.step(dt=61)
    assert rig.st("sorna")["doc"]["/api/optimizer/control"]["automatic"]["mode"] == "automatic"
