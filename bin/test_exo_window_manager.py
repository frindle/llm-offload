"""exo window x BloomGauge Manager: the window turns the Managers it finds on off and back on, the queue's control step
on Ingen stands still while a window is open. Fake Macs at the edge: a fake BloomGauge HTTP server per Mac (the real
BLOOM_PY talks to it) and a stateful fake of mlx-dist's run(); the real cmd_up / cmd_down / restore / tick / guard code
drives them. Fake data only; no real Mac, key or darkbloom is touched."""
import argparse
import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import threading
import time
import types
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

import bloom_window as bw
import bloomgauge_control as C
import bloomgauge_lease_guard as G
import bloomgauge_policy as P
import bloomgauge_tick as T
from bgc_fake_client import FakeClient

HERE = Path(__file__).resolve().parent
NAMES = ("sorna", "nublar", None)   # None = Ingen, this Mac
BUSY = {"busy": True, "why": "1 lane row(s)", "target": "m1"}
IDLE = {"busy": False, "why": "queue done", "target": None}


class Mac:
    """One fake Mac: Darkbloom state plus a BloomGauge HTTP server. A Manager that is on restarts a stopped provider
    by itself (the hazard the window exists to avoid): world.hazards then records it."""

    def __init__(self, world, name, tmp_path, manager_on=True, agent_access=True, bg_up=True, provider=True):
        self.world, self.name, self.manager_on, self.agent_access = world, name or "ingen", manager_on, agent_access
        self.bg_up, self.provider, self.stuck, self.ap_paused = bg_up, provider, False, False
        self.start_fails, self.posts, self.vms, self.requests = False, [], 0, 0
        self.on_outcomes, self.op, self.pending_reads = [], None, 0   # BloomGauge's Manager-on is an operation: see test_a_pending_manager_on
        self.key = tmp_path / ("key-" + self.name)
        self.key.write_text("fake-key")
        mac = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, obj):
                body = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/api/agent-access":
                    return self._send({"enabled": mac.agent_access, "keyPath": str(mac.key)})
                if self.path == "/api/optimizer/control":
                    if mac.op and mac.op["status"] == "pending":
                        if mac.pending_reads <= 0:   # the operation ends: blocked reads Manual again
                            mac.op["status"] = mac.on_outcomes.pop(0)
                            mac.manager_on = mac.op["status"] == "active"
                        mac.pending_reads -= 1
                    oc = {"automatic": {"mode": "auto" if mac.manager_on else "manual"},
                          "providerRunning": mac.provider, "controlVersion": "c1", "providerVersion": "p1"}
                    if mac.op:
                        oc["operation"] = dict(mac.op)
                    return self._send(oc)
                self.send_response(404)
                self.end_headers()

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                assert self.headers.get("X-Bloom-Agent") == "fake-key"
                want = bool(body["enabled"])
                mac.posts.append((want, mac.provider))
                world.log.append((mac.name, "manager_on" if want else "manager_off"))
                if want and not mac.provider:      # BloomGauge starts the provider it was told to expect
                    mac.provider = True
                    world.hazards.append("%s: Manager-on started a stopped provider" % mac.name)
                mac.manager_on = want
                if want and mac.on_outcomes:   # accepted at once as pending, reads on, ends active or blocked
                    mac.op, mac.pending_reads = {"id": body["requestId"], "status": "pending"}, 2
                self._send({"status": "ok"})

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.port = self.srv.server_address[1]

    def probe_text(self):
        return ("##D\n%s\n##A\n%s\n##S\n" % (
            ("Daemon: running" if self.provider else "Daemon: stopped") + (
                "\nNot serving: drained; restart it" if self.stuck else ""),
            "Autopilot: paused" if self.ap_paused else "Autopilot: active"))


class World:
    def __init__(self, tmp_path, **per_mac):
        self.log, self.hazards = [], []
        self.macs = {n: Mac(self, n, tmp_path, **per_mac.get(n or "ingen", {})) for n in NAMES}
        self.exo_fail = set()

    def run(self, n, script, t=120):
        m = self.macs[n]
        if "PYEOF" in script:
            body = script.split("<<'PYEOF'\n", 1)[1].rsplit("\nPYEOF", 1)[0]
            want = body.split("WANT = ", 1)[1].split()[0].strip('"')
            self.log.append((m.name, "bloom_" + want))
            port = m.port if m.bg_up else 9
            r = subprocess.run([sys.executable, "-c", body.replace("127.0.0.1:8765", "127.0.0.1:%d" % port)],
                               capture_output=True, text=True, timeout=60)
            return r.returncode, r.stdout, r.stderr
        if "##D" in script:
            return 0, m.probe_text(), ""
        for key, fn in (("autopilot pause", lambda: setattr(m, "ap_paused", True)),
                        ("autopilot resume", lambda: setattr(m, "ap_paused", False)),
                        ("stop --solo", self._stop(m)), ("kickstart", self._start(m)),
                        ("restart --solo", self._start(m))):
            if key in script:
                self.log.append((m.name, key.split()[0]))
                return fn() or (0, "ok", "")
        if "exo-run.sh" in script:
            ok = m.name not in self.exo_fail or "stop" in script
            return (0 if ok else 1), "exo", ""
        if "VirtualMachine" in script:   # work left: one job less at each look
            self.log.append((m.name, "work %d" % m.vms))
            m.vms, n = max(0, m.vms - 1), m.vms
            return 0, "%d %d\n" % (n, n), ""
        if "is_complete" in script:
            return 0, "True", ""
        if "pkill" in script:
            return 0, "", ""
        raise AssertionError("unexpected script: " + script[:80])

    def _stop(self, m):
        def f():
            if m.requests:
                m.requests -= 1
                return 1, "1 accepted request(s) remaining (deadline: 300s)", ""
            m.provider = False
            if m.manager_on and m.bg_up:
                m.provider = True
                self.hazards.append("%s: the Manager restarted the stopped provider" % m.name)
        return f

    def _start(self, m):
        def f():
            if m.start_fails:
                return 1, "launchctl failed", ""
            m.provider, m.stuck = True, False
        return f

    def ops(self, name, kind):
        return [i for i, (n, k) in enumerate(self.log) if n == name and k == kind]


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("OLLAMA_DISPATCH_DIR", str(tmp_path))
    monkeypatch.setenv("QUEUE_BG_HOME", str(tmp_path))
    monkeypatch.setattr(time, "sleep", lambda s: None)
    return tmp_path


def load_window(world, monkeypatch):
    """exo-window (and the mlx-dist it loads) bound to the fake Macs, with exo's own HTTP API and the watcher faked."""
    ldr = importlib.machinery.SourceFileLoader("exo_window_mgr", str(HERE / "exo-window"))
    ew = importlib.util.module_from_spec(importlib.util.spec_from_loader("exo_window_mgr", ldr))
    ldr.exec_module(ew)
    monkeypatch.setattr(ew.md, "run", world.run)
    ready = {"r%d" % i: "RunnerReady" for i in range(3)}

    def http(path, body=None, t=30, method=None):
        if path == "/membership":
            return {"reachable": 3}
        if path.startswith("/instance/placement"):
            return {"i1": {"shardAssignments": {"nodeToRunner": {"a": 1, "b": 2, "c": 3}}}}
        if path == "/state":
            return {"instances": {"i1": 1}, "runners": ready}
        return {}
    monkeypatch.setattr(ew, "http", http)
    monkeypatch.setattr(ew, "health", lambda: {n: [1, 40, 5, 0, 5000] for n in NAMES})
    monkeypatch.setattr(ew, "subprocess", types.SimpleNamespace(
        Popen=lambda *a, **k: None, DEVNULL=subprocess.DEVNULL, STDOUT=subprocess.STDOUT))
    return ew


def up(ew):
    return ew.cmd_up(argparse.Namespace(max_min=130, meta="MlxRing", model="org/test-model", json=False))


def down(ew):
    return ew.cmd_down(argparse.Namespace())


def ledger(path):
    p = Path(path)
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def state_files(d):
    return sorted(p.name for p in Path(d).iterdir() if p.name in ("mlx-dist-state.json", "exo-window-ingen.json"))


def all_on_and_serving(w):
    return all(m.manager_on and m.provider and not m.stuck and not m.ap_paused for m in w.macs.values())


def test_everything_drains_before_any_darkbloom_stops(env, monkeypatch):
    w = World(env)
    w.macs["sorna"].vms, w.macs[None].vms = 60, 3   # 60 looks are 30 min: no time limit
    w.macs["nublar"].requests = 9                   # 9 stops of 300 s with requests still running
    ew = load_window(w, monkeypatch)
    assert up(ew) == 0
    last_job = max(i for i, (_, k) in enumerate(w.log) if k.startswith("work ") and k != "work 0")
    stops = [i for i, (_, k) in enumerate(w.log) if k == "stop"]
    assert len(stops) == 12 and min(stops) > last_job
    st = json.loads((env / "mlx-dist-state.json").read_text())
    assert 7700 < st["deadline"] - time.time() <= 7800      # the window's clock starts after the drain
    assert json.loads((env / "exo-window-ingen.json").read_text())["deadline"] == st["deadline"]
    assert down(ew) == 0 and all_on_and_serving(w) and not w.hazards and not state_files(env)


def test_a_drain_ends_with_the_pair_hours_and_hands_everything_back(env, monkeypatch):
    w = World(env)
    w.macs["sorna"].vms = 99
    ew = load_window(w, monkeypatch)
    monkeypatch.setattr(ew.md, "drain_end", lambda: 1.0)
    assert up(ew) == 1
    assert not [1 for _, k in w.log if k == "stop"] and all_on_and_serving(w) and not w.hazards and not state_files(env)


def test_drain_end_follows_the_pair_hours(env, monkeypatch):
    import cluster_lease as cl
    ew = load_window(World(env), monkeypatch)
    cfg = env / "cluster.json"
    monkeypatch.setenv("BPAIR_CONFIG", str(cfg))
    at = lambda h: time.mktime((2027, 1, 2, h, 0, 0, 0, 0, -1))
    cfg.write_text(json.dumps({"lease": {"pair_hours": "02:00-07:00"}}))
    assert ew.md.drain_end(at(3)) == at(7) - cl.MIN_LEFT_S and ew.md.drain_end(at(12)) is None
    cfg.write_text("{}")
    assert ew.md.drain_end(at(3)) is None


def test_the_watcher_closes_a_window_whose_start_died_while_draining(env, monkeypatch):
    w = World(env)
    ew = load_window(w, monkeypatch)
    monkeypatch.setattr(ew.md, "drain_sandboxes", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))   # killed: no clean-up of its own
    with pytest.raises(KeyboardInterrupt):
        up(ew)
    p = env / "mlx-dist-state.json"
    st = json.loads(p.read_text())
    p.write_text(json.dumps({**st, "up_pid": 2 ** 22 + 1}))
    ew.cmd_watch(argparse.Namespace(deadline=str(st["deadline"])))
    assert all_on_and_serving(w) and not w.hazards and not state_files(env)


def test_open_and_close_with_all_three_managers_on(env, monkeypatch):
    w = World(env)
    ew = load_window(w, monkeypatch)
    assert up(ew) == 0
    for n, m in w.macs.items():
        assert not m.manager_on and not m.provider, n
        # the Manager went off BEFORE Darkbloom was stopped, and was recorded as ours before the request
        assert w.ops(m.name, "manager_off")[0] < w.ops(m.name, "stop")[0]
    st = json.loads((env / "mlx-dist-state.json").read_text())
    assert all(st["studios"][n]["ours"]["mgr"] and st["studios"][n]["pre"]["manager"] is True for n in ("sorna", "nublar"))
    ing = json.loads((env / "exo-window-ingen.json").read_text())
    assert ing["ours"]["mgr"] is True and ing["deadline"] == st["deadline"] and bw.window_open(home=env)
    assert down(ew) == 0
    assert all_on_and_serving(w) and state_files(env) == [] and not bw.window_open(home=env)
    assert w.hazards == []
    for m in w.macs.values():   # one off, one on, and the on only while Darkbloom was running again
        assert [p[0] for p in m.posts] == [False, True] and m.posts[1][1] is True, m.name
        assert w.ops(m.name, "manager_on")[0] > w.ops(m.name, "kickstart")[-1]


def test_ingen_change_is_in_the_queue_ledger_both_ways(env, monkeypatch):
    w = World(env)
    ew = load_window(w, monkeypatch)
    up(ew)
    down(ew)
    rows = ledger(C.config(home=env)["ledger_path"])
    got = [(r["phase"], r["action"], r.get("result")) for r in rows]
    assert got == [("attempt", "mgr_off", None), ("result", "mgr_off", "ok"), ("attempt", "mgr_on", None), ("result", "mgr_on", "ok")]
    assert all(r["mode"] == "on" and r["cause"] == "exo-window" for r in rows)


def test_failed_up_after_the_studios_are_off_restores_every_manager(env, monkeypatch):
    w = World(env)
    w.exo_fail = {"ingen"}          # exo will not start on Ingen: the failure comes after all three are off
    ew = load_window(w, monkeypatch)
    assert up(ew) == 1
    assert all_on_and_serving(w) and state_files(env) == [] and w.hazards == []
    assert [p[0] for p in w.macs["sorna"].posts] == [False, True]


def test_watcher_at_the_deadline_closes_the_window_the_same_way(env, monkeypatch):
    w = World(env)
    ew = load_window(w, monkeypatch)
    up(ew)
    dl = json.loads((env / "mlx-dist-state.json").read_text())["deadline"]
    monkeypatch.setattr(time, "time", lambda: dl + 1)
    assert ew.cmd_watch(argparse.Namespace(deadline=str(dl))) == 0
    assert all_on_and_serving(w) and state_files(env) == [] and w.hazards == []


def test_watcher_at_the_deadline_keeps_the_window_while_the_queue_is_alive(env, monkeypatch):
    w = World(env)
    ew = load_window(w, monkeypatch)
    assert up(ew) == 0
    dl = ew.md.load()["deadline"]
    ew.md.save(dict(ew.md.load(), deadline=1.0))
    ew.INGEN.write_text(json.dumps(dict(json.loads(ew.INGEN.read_text()), deadline=1.0)))
    import bloom_pair
    monkeypatch.setattr(bloom_pair, "lease_load", lambda: {"heartbeat": time.time() - 20})
    watched = []
    monkeypatch.setattr(ew, "watch", watched.append)
    assert ew.cmd_watch(argparse.Namespace(deadline="1.0")) == 0
    new = ew.md.load()["deadline"]
    assert new > time.time() + 1700 and json.loads(ew.INGEN.read_text())["deadline"] == new and watched == [new]
    monkeypatch.setattr(bloom_pair, "lease_load", lambda: {"heartbeat": time.time() - 900})   # the queue died: close it
    ew.md.save(dict(ew.md.load(), deadline=2.0))
    ew.INGEN.write_text(json.dumps(dict(json.loads(ew.INGEN.read_text()), deadline=2.0)))
    assert ew.cmd_watch(argparse.Namespace(deadline="2.0")) == 0
    assert ew.md.load() is None and dl > 2


def test_an_old_windows_watcher_leaves_a_newer_window_open(env, monkeypatch):
    w = World(env)
    ew = load_window(w, monkeypatch)
    up(ew)
    assert ew.cmd_watch(argparse.Namespace(deadline=str(time.time() - 1))) == 0
    assert state_files(env) == ["exo-window-ingen.json", "mlx-dist-state.json"]
    assert not any(m.manager_on or m.provider for m in w.macs.values())


def test_a_kept_studio_state_past_its_deadline_is_restored_before_the_next_window(env, monkeypatch):
    w = World(env)
    ew = load_window(w, monkeypatch)
    assert up(ew) == 0
    w.macs["nublar"].agent_access = False      # nublar's Manager-on is refused at the close
    assert down(ew) == 1 and state_files(env) == ["mlx-dist-state.json"]
    with pytest.raises(SystemExit) as e:       # before the deadline it may be a live window: refuse as before
        up(ew)
    assert "window is open" in str(e.value)
    dl = json.loads((env / "mlx-dist-state.json").read_text())["deadline"]
    monkeypatch.setattr(time, "time", lambda: dl + 1)
    with pytest.raises(SystemExit) as e:       # cause not fixed
        up(ew)
    assert "not restored" in str(e.value) and state_files(env) == ["mlx-dist-state.json"]
    w.macs["nublar"].agent_access = True
    assert up(ew) == 0
    assert json.loads((env / "mlx-dist-state.json").read_text())["studios"]["nublar"]["ours"]["mgr"]
    assert down(ew) == 0 and all_on_and_serving(w) and state_files(env) == []


def test_mlx_dist_down_as_fallback_turns_the_studios_managers_on(env, monkeypatch):
    w = World(env)
    ew = load_window(w, monkeypatch)
    up(ew)
    assert ew.md.cmd_down(argparse.Namespace(json=False), quiet=True) == 0
    assert all(w.macs[n].manager_on and w.macs[n].provider for n in ("sorna", "nublar"))
    assert not w.macs[None].manager_on and state_files(env) == ["exo-window-ingen.json"]
    assert ew.ingen_restore() is True and all_on_and_serving(w) and w.hazards == []



def test_a_kept_ingen_state_is_restored_before_the_next_window_not_overwritten(env, monkeypatch):
    w = World(env)
    ew = load_window(w, monkeypatch)
    assert up(ew) == 0
    w.macs[None].agent_access = False          # Ingen's Manager-on is refused at the close
    assert down(ew) == 1 and state_files(env) == ["exo-window-ingen.json"]
    with pytest.raises(SystemExit) as e:       # cause not fixed: the next window must not open over the kept file
        up(ew)
    assert "not restored" in str(e.value) and json.loads((env / "exo-window-ingen.json").read_text())["ours"]["mgr"]
    w.macs[None].agent_access = True           # fixed: opening restores first, then goes on
    assert up(ew) == 0
    assert w.macs[None].manager_on is False and json.loads((env / "exo-window-ingen.json").read_text())["ours"]["mgr"]
    assert down(ew) == 0 and all_on_and_serving(w) and state_files(env) == []


@pytest.mark.parametrize("bad", ["nublar", None])
def test_a_manager_read_that_fails_at_the_handoff_fails_the_window_instead_of_going_on(env, monkeypatch, bad):
    w = World(env)
    ew = load_window(w, monkeypatch)
    real, seen = ew.md.manager, {}

    def flaky(n, want):
        if want == "read":
            seen[n] = seen.get(n, 0) + 1
            if n == bad and seen[n] == 2:      # the precheck read was fine, the handoff read is an ssh timeout
                return {"ok": False, "refused": "bad_answer"}
        return real(n, want)
    monkeypatch.setattr(ew.md, "manager", flaky)
    assert up(ew) == 1
    assert all_on_and_serving(w) and w.hazards == [] and state_files(env) == []


def test_bloomgauge_timeout_is_not_taken_for_bloomgauge_not_running(env, monkeypatch):
    import socket
    import bloom_pair as bp
    hung = socket.socket()
    hung.bind(("127.0.0.1", 0)); hung.listen(1)   # accepts, never answers
    body = (bp.BLOOM_PY % {"want": json.dumps("read")}).replace("127.0.0.1:8765", "127.0.0.1:%d" % hung.getsockname()[1]).replace("timeout=20", "timeout=1")
    r = subprocess.run([sys.executable, "-c", body], capture_output=True, text=True, timeout=30)
    assert json.loads(r.stdout)["refused"] == "bloomgauge_timeout"
    w = World(env)
    ew = load_window(w, monkeypatch)
    monkeypatch.setattr(ew.md, "manager", lambda n, want: {"ok": False, "refused": "bloomgauge_timeout"})
    assert len(ew.md.precheck_managers(("sorna",))) == 1    # refuses; "bloomgauge_down" alone is skipped


def test_provider_down_at_the_open_with_the_manager_on_still_closes(env, monkeypatch):
    w = World(env, sorna={"provider": False})   # a crash or Manager restart in progress when the window probed it
    ew = load_window(w, monkeypatch)
    assert up(ew) == 0
    assert down(ew) == 0 and all_on_and_serving(w) and w.hazards == [] and state_files(env) == []


def test_log_does_not_claim_an_on_request_that_was_never_sent(env, monkeypatch):
    w = World(env)
    ew = load_window(w, monkeypatch)
    up(ew)
    run = ew.md.run

    def run_(n, script, t=120):
        return (1, "boom", "") if n == "nublar" and "autopilot resume" in script else run(n, script, t)
    monkeypatch.setattr(ew.md, "run", run_)
    assert down(ew) == 1 and not w.ops("nublar", "bloom_on")
    assert "nublar: BloomGauge Manager not back on (not asked: an earlier restore step is still open)" in (env / "mlx-dist.log").read_text()


@pytest.mark.parametrize("bad", ["sorna", "nublar", "ingen"])
def test_agent_access_off_refuses_and_touches_nothing(env, monkeypatch, bad):
    w = World(env, **{bad: {"agent_access": False}})
    ew = load_window(w, monkeypatch)
    with pytest.raises(SystemExit) as e:
        up(ew)
    assert bad in str(e.value) and "agent access is off" in str(e.value) and "nothing stopped" in str(e.value)
    assert all(m.manager_on and m.provider and not m.posts for m in w.macs.values())
    assert [k for _, k in w.log if k not in ("bloom_read",)] == []
    assert state_files(env) == []


def test_agent_access_off_is_fine_where_the_manager_is_already_off(env, monkeypatch):
    w = World(env, nublar={"agent_access": False, "manager_on": False})
    ew = load_window(w, monkeypatch)
    assert up(ew) == 0 and down(ew) == 0
    assert w.macs["nublar"].posts == [] and not w.macs["nublar"].manager_on and w.macs["nublar"].provider
    assert w.macs["sorna"].manager_on and w.macs[None].manager_on


def test_precheck_is_also_used_by_the_studios_only_path(env, monkeypatch):
    w = World(env, sorna={"agent_access": False})
    ew = load_window(w, monkeypatch)
    bad = ew.md.precheck_managers(ew.md.STUDIOS)
    assert len(bad) == 1 and bad[0].startswith("sorna:") and w.log == [("sorna", "bloom_read"), ("nublar", "bloom_read")]


def test_bloomgauge_not_running_means_nothing_to_turn_off_there(env, monkeypatch):
    w = World(env, ingen={"bg_up": False})
    ew = load_window(w, monkeypatch)
    assert up(ew) == 0 and not w.macs[None].provider
    assert "mgr" not in json.loads((env / "exo-window-ingen.json").read_text())["ours"]
    assert down(ew) == 0
    assert w.macs[None].provider and w.macs[None].posts == [] and w.hazards == []


def test_a_manager_that_was_off_stays_off(env, monkeypatch):
    w = World(env, sorna={"manager_on": False}, ingen={"manager_on": False})
    ew = load_window(w, monkeypatch)
    assert up(ew) == 0
    assert "mgr" not in json.loads((env / "mlx-dist-state.json").read_text())["studios"]["sorna"]["ours"]
    assert down(ew) == 0
    assert not w.macs["sorna"].manager_on and not w.macs[None].manager_on and w.macs["nublar"].manager_on
    assert w.macs["sorna"].posts == [] and w.macs[None].posts == [] and ledger(C.config(home=env)["ledger_path"]) == []
    assert all(m.provider for m in w.macs.values())


@pytest.mark.parametrize("name", ["sorna", None])
def test_no_manager_on_while_darkbloom_is_not_running_and_the_restore_stays_incomplete(env, monkeypatch, name):
    w = World(env)
    ew = load_window(w, monkeypatch)
    up(ew)
    w.macs[name].start_fails = True
    assert down(ew) == 1
    m = w.macs[name]
    assert not m.provider and not m.manager_on and [p[0] for p in m.posts] == [False]   # no "on" sent over a stopped provider
    assert w.hazards == []
    assert state_files(env) == (["exo-window-ingen.json"] if name is None else ["mlx-dist-state.json"])
    logs = (env / "exo-window.log").read_text() + (env / "mlx-dist.log").read_text()
    who = name or "ingen"
    assert "%s: BloomGauge Manager not back on (Darkbloom is not running" % who in logs
    w.macs[name].start_fails = False    # the retry (mlx-dist down / the next down) finishes the job
    assert down(ew) == 0 and all_on_and_serving(w)


def test_a_manager_that_does_not_come_back_keeps_the_state_and_is_asked_at_most_twice(env, monkeypatch):
    w = World(env)
    ew = load_window(w, monkeypatch)
    up(ew)
    w.macs["nublar"].agent_access = False      # revoked while the window was open: the Manager-on is refused
    assert down(ew) == 1
    assert len(w.ops("nublar", "bloom_on")) == 2 and w.macs["nublar"].provider and not w.macs["nublar"].manager_on
    assert state_files(env) == ["mlx-dist-state.json"]
    assert "nublar: BloomGauge Manager not back on (BloomGauge Manager still reads off" in (env / "mlx-dist.log").read_text()
    assert w.macs["sorna"].manager_on and w.macs[None].manager_on


def test_queue_lease_on_ingen_is_handed_back_by_the_queue_not_the_window(env, monkeypatch):
    w = World(env, ingen={"manager_on": False})   # the queue turned it off for its own work
    c = C.config({"QUEUE_BLOOMGAUGE_CONTROL": "on"}, env)
    T0 = time.time()
    lease = {"state": "HELD", "since": T0 - 900, "heartbeat": T0 - 100, "daemon_pid": 4242, "prior_manager_on": True}
    C.lease_save(c["lease_path"], lease)
    ew = load_window(w, monkeypatch)
    assert up(ew) == 0
    cl = FakeClient(manager_on=False)
    assert T.tick(IDLE, T0 + 500, c, cl) is None and cl.reads == [] and cl.writes == []   # held still
    assert C.lease_load(c["lease_path"])["heartbeat"] == T0 + 500                          # but kept alive
    assert down(ew) == 0
    assert not w.macs[None].manager_on and w.macs[None].posts == []                  # the window left it off
    stale = time.time() + 5000
    cl = FakeClient(manager_on=False)
    d = G.guard(stale, c, cl, alive=lambda pid: False)                                      # the queue's hand-back
    assert d["action"] == "mgr_on" and cl.writes == [("set_manager", {"on": True})]
    assert not os.path.exists(c["lease_path"])


def window_file(d, deadline, mode="exo", name="mlx-dist-state.json", age=0):
    p = Path(d) / name
    p.write_text(json.dumps({"mode": mode, "deadline": deadline, "studios": {}}))
    if age:
        os.utime(p, (time.time() - age, time.time() - age))
    return p


def test_tick_during_a_window_changes_nothing_and_keeps_the_lease_beating(env):
    c = C.config({"QUEUE_BLOOMGAUGE_CONTROL": "on", "QUEUE_BG_IDLE_MIN": "0"}, env)
    now = time.time()
    window_file(env, now + 3600)
    cl = FakeClient(manager_on=True)
    T._STATE.update(idle_since=123.0, next_poll=0.0)
    assert T.tick(BUSY, now, c, cl) is None
    assert cl.reads == [] and cl.writes == [] and not os.path.exists(c["lease_path"]) and T._STATE["idle_since"] is None
    C.lease_save(c["lease_path"], {"state": "HELD", "since": now - 5000, "heartbeat": now - 5000, "daemon_pid": 1,
                                   "prior_manager_on": True})
    assert T.tick(IDLE, now + 40, c, cl) is None and cl.reads == [] and cl.writes == []
    lease = C.lease_load(c["lease_path"])
    assert lease["heartbeat"] == now + 40 and lease["daemon_pid"] == os.getpid() and lease["state"] == "HELD"
    leak = FakeClient(manager_on=False)   # the ownerless path (the queue's own leaked Manager-off) stays quiet too
    C.lease_save(c["lease_path"], None)
    C._ledger_append(c["ledger_path"], {"ts": 10.0, "action": "mgr_off", "mode": "on", "phase": "result", "result": "ok"})
    assert T.tick(IDLE, now + 9999, c, leak) is None and leak.reads == [] and leak.writes == []


def test_autopilot_step_during_a_window_starts_no_pause_or_resume_and_beats(env):
    from test_autopilot_guard import FakeAP
    c = C.config({"QUEUE_BLOOMGAUGE_CONTROL": "on"}, env)
    now = time.time()
    window_file(env, now + 3600)
    f = FakeAP(enr=True, phase="active")
    assert T.autopilot_step(BUSY, now, c, ap=f) is None and f.calls == []
    C._ap_write(c["ledger_path"], {"ours": True, "hb": now - 1000, "pid": 1})
    assert T.autopilot_step(IDLE, now + 20000, c, ap=f) is None and f.calls == []          # no resume either
    assert C._ap_read(c["ledger_path"])["hb"] == now + 20000


def test_guard_during_a_window_leaves_a_stale_lease_and_a_dead_autopilot_pause_alone(env):
    c = C.config({"QUEUE_BLOOMGAUGE_CONTROL": "on"}, env)
    now = time.time()
    window_file(env, now + 3600, name="exo-window-ingen.json")
    C.lease_save(c["lease_path"], {"state": "HELD", "since": 1.0, "heartbeat": now - 5000, "daemon_pid": 4242,
                                   "prior_manager_on": True})
    C._ap_write(c["ledger_path"], {"ours": True, "hb": now - 5000, "pid": 4242})
    from test_autopilot_guard import FakeAP
    cl, f = FakeClient(manager_on=False), FakeAP(enr=True, phase="paused")
    assert G.guard(now, c, cl, alive=lambda pid: False, ap=f) is None
    assert cl.reads == [] and cl.writes == [] and f.calls == [] and os.path.exists(c["lease_path"])


def test_a_studios_only_window_does_not_pause_ingens_control(env):
    c = C.config({"QUEUE_BLOOMGAUGE_CONTROL": "on"}, env)
    now = time.time()
    window_file(env, now + 3600, mode="jaccl")        # mlx-dist's own window: Studios only
    assert not bw.window_open(now, env)
    cl = FakeClient(manager_on=True)
    T._STATE.update(idle_since=None, next_poll=0.0)
    assert T.tick(BUSY, now, c, cl)["action"] == "mgr_off" and cl.writes == [("set_manager", {"on": False})]


@pytest.mark.parametrize("age,deadline_in,open_", [
    (0, 3600, True),                      # a live window
    (0, -bw.MARGIN_S + 60, True),         # past the deadline but inside the margin: the watcher's down is still running
    (0, -bw.MARGIN_S - 60, False),        # a leftover file of a crashed window
    (bw.MAX_S + bw.MARGIN_S + 60, 90 * 60, True),       # exo-window up --max-min 240, 150 min in: the deadline is 90 min away, still open
    (bw.MAX_S + bw.MARGIN_S + 60, 90 * 60 - 3 * 3600, False),   # the same file long after its deadline + margin
    (bw.MAX_S + bw.MARGIN_S + 60, None, False),      # no deadline at all: bounded by the file's age
    (60, None, True),
])
def test_window_open_is_bounded(env, age, deadline_in, open_):
    now = time.time()
    p = window_file(env, None if deadline_in is None else now + deadline_in, age=age)
    assert bw.window_open(now, env) is open_
    p.write_text("{not json")
    assert bw.window_open(now, env) is False


def test_a_leftover_state_file_does_not_freeze_the_tick_for_ever(env):
    c = C.config({"QUEUE_BLOOMGAUGE_CONTROL": "on"}, env)
    now = time.time()
    window_file(env, now - 4 * 3600, name="exo-window-ingen.json", age=4 * 3600)
    cl = FakeClient(manager_on=True)
    T._STATE.update(idle_since=None, next_poll=0.0)
    assert T.tick(BUSY, now, c, cl)["action"] == "mgr_off"


# ---- F: the policy must not read the window's own change as the owner's manual one

def agent_req(at, result, what="manager"):
    return {"at": at, "event": "agent.request", "fields": {"what": what, "model": None, "result": result}}


def ctl_req(at, result, on="no"):
    return {"at": at, "event": "control.request",
            "fields": {"what": "manager", "on": on, "why": "user", "result": result, "from": "mac"}}


def flip(at, to):
    return {"at": at, "event": "mode.change", "fields": {"from": "on" if to == "off" else "off", "to": to, "why": "user-" + to}}


def activity_for(rows):
    """What BloomGauge's log shows for each Manager change the ledger says was attempted (one agent.request,
    one control.request, one mode.change, as in the attribution tests' simulated run)."""
    ev = []
    for r in rows:
        if r["phase"] == "attempt":
            on = r["action"] == "mgr_on"
            ev += [agent_req(r["ts"] + 3, "ok"), ctl_req(r["ts"] + 3, "ok", "yes" if on else "no"), flip(r["ts"] + 8, "on" if on else "off")]
    return ev


def usage(rows, events, since):
    att = [r for r in rows if r["phase"] == "attempt"]
    return P._other_usage(events, P._outcomes(rows, att), since)


def test_the_windows_ingen_manager_changes_are_not_manual_changes_to_the_policy(env, monkeypatch):
    w = World(env)
    ew = load_window(w, monkeypatch)
    up(ew)
    down(ew)
    rows = ledger(C.config(home=env)["ledger_path"])
    events = activity_for(rows)
    assert len(events) == 6
    since = time.time() - 3600
    assert usage(rows, events, since) == (0, 0, None)                  # with the ledger rows: ours
    assert usage([], events, since)[2] is not None                     # without them the same rows read as manual
    assert usage([r for r in rows if r["action"] == "mgr_on"], events, since)[2] is not None   # the off alone is not enough


def arm_pending(m, *outcomes):
    m.on_outcomes = list(outcomes)


@pytest.mark.parametrize("name", ["nublar", None])
def test_a_pending_manager_on_that_ends_blocked_is_retried_then_kept_incomplete(env, monkeypatch, name):
    w = World(env)
    ew = load_window(w, monkeypatch)
    up(ew)
    m = w.macs[name]
    arm_pending(m, "blocked", "blocked")           # reads on while pending, then Manual again
    assert down(ew) == 1                           # never "restored" on the strength of the pending read
    assert len(w.ops(m.name, "bloom_on")) == 2 and not m.manager_on
    assert state_files(env) == (["mlx-dist-state.json"] if name else ["exo-window-ingen.json"])
    assert "%s: BloomGauge Manager not back on" % m.name in (env / "mlx-dist.log").read_text() + (env / "exo-window.log").read_text()


@pytest.mark.parametrize("name", ["nublar", None])
def test_a_pending_manager_on_blocked_once_comes_back_on_the_retry(env, monkeypatch, name):
    w = World(env)
    ew = load_window(w, monkeypatch)
    up(ew)
    arm_pending(w.macs[name], "blocked", "active")
    assert down(ew) == 0 and all_on_and_serving(w) and state_files(env) == []
    assert len(w.ops(w.macs[name].name, "bloom_on")) == 2


def test_a_pending_manager_on_that_ends_active_is_one_request_and_gives_ingens_op_id_to_the_queue(env, monkeypatch):
    w = World(env)
    ew = load_window(w, monkeypatch)
    up(ew)
    arm_pending(w.macs["nublar"], "active")
    arm_pending(w.macs[None], "active")
    assert down(ew) == 0 and all_on_and_serving(w) and state_files(env) == []
    assert len(w.ops("nublar", "bloom_on")) == 1 and len(w.ops("ingen", "bloom_on")) == 1
    rows = [r for r in ledger(C.config()["ledger_path"]) if r.get("action") == "mgr_on" and r.get("phase") == "result"]
    assert rows and rows[-1]["result"] == "ok" and rows[-1]["op_id"] == w.macs[None].op["id"]
    assert P._turn_on(ledger(C.config()["ledger_path"]))["op_id"] == w.macs[None].op["id"]


def test_a_mac_in_trouble_closes_the_window_and_keeps_it_closed(env, monkeypatch):
    w = World(env)
    ew = load_window(w, monkeypatch)
    up(ew)
    dl = json.loads(ew.INGEN.read_text())["deadline"]
    seen = iter([1, 2, 1, 2, 2, 2])   # one bad reading is not enough, three in a row are
    monkeypatch.setattr(ew, "health", lambda: {"sorna": [next(seen), 9, 5, 0, 5000]})
    assert ew.cmd_watch(argparse.Namespace(deadline=str(dl))) == 0
    assert next(seen, None) is None and not state_files(env)
    assert (env / "cluster-control.mode").read_text() == "shadow"
    assert all_on_and_serving(w)


def test_what_counts_as_trouble(env, monkeypatch):
    ew = load_window(World(env), monkeypatch)
    ok, base = [1, 60, 5, 0, 5000], {}
    assert ew.trouble({"a": ok}, base, {}) is None
    assert "restarted" in ew.trouble({"a": [1, 60, 9, 0, 5000]}, base, {})
    assert "GPU" in ew.trouble({"a": [1, 60, 5, 1, 5000]}, base, {})
    assert "level 4" in ew.trouble({"a": [4, 2, 5, 0, 5000]}, base, {})
    assert "ports" in ew.trouble({"a": [1, 60, 5, 0, 20000]}, base, {})
    bad = {}
    assert [bool(ew.trouble({"a": None}, base, bad)) for _ in range(3)] == [False, False, True]
    old = {"a": [1, 60, 5, 200, 5000]}   # a count from before exo started its new log
    assert ew.trouble({"a": ok}, old, {}) is None and "GPU" in ew.trouble({"a": [1, 60, 5, 1, 5000]}, old, {})
