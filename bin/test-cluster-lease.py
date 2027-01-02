"""Tests for cluster_lease.py: the pure policy, the hook (off / shadow / on), hold and route. Run in claude-sandbox."""
import json, os, sys, tempfile, time
from datetime import datetime, timezone
from pathlib import Path
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
home = tempfile.mkdtemp(prefix="cl-")
os.environ["BPAIR_HOME"] = home
os.environ["BPAIR_CONFIG"] = home + "/none.json"
os.environ.pop("QUEUE_CLUSTER_CONTROL", None)
import bloom_pair as bp
import cluster_lease as cl
fails = []
def check(n, c, x=""):
    print(("ok   " if c else "FAIL ") + n + ("" if c else " " + str(x)))
    if not c: fails.append(n)

L = bp.load_config()["lease"]
T = 1_000_000.0
iso = lambda age: datetime.fromtimestamp(T - age, timezone.utc).isoformat()
# pure policy
d = lambda **k: cl.decide(L, **{"phase": "solo", "since": T, "waiting": 0, "oldest_wait": 0, "running": 0, "idle_since": None, "last_solo_at": 0, "now": T, **k})
check("nothing waiting: nothing", d()[0] is None)
check("one job, young: wait", d(waiting=1, oldest_wait=60)[0] is None)
check("min_jobs jobs: pair", d(waiting=2, oldest_wait=1)[0] == "pair")
check("oldest past threshold: pair", d(waiting=1, oldest_wait=2000)[0] == "pair")
check("cooldown after solo", d(waiting=5, last_solo_at=T - 100)[0] is None)
check("in progress: wait", d(waiting=5, child_alive=True)[0] is None and d(waiting=5, phase="switching")[0] is None)
check("broken: leave to the guard", d(waiting=5, phase="broken")[0] is None)
check("big in use: keep", d(phase="big", since=T - 10, running=1)[0] is None)
a = d(phase="big", since=T - 10)
check("big idle starts the clock", a[0] is None and a[2] == T)
check("idle gap passed: solo", d(phase="big", since=T - 10, idle_since=T - 700)[0] == "solo")
check("max window: solo when idle-less", d(phase="big", since=T - 8000, waiting=1)[0] == "solo")
check("max window with a running job gets grace", d(phase="big", since=T - 7300, running=1)[0] is None and d(phase="big", since=T - 7600, running=1)[0] == "solo")

# pair_hours clock gate (local time)
at = lambda h, m=0: time.mktime((2030, 1, 15, h, m, 0, 0, 0, -1))
dh = lambda hrs, now, **k: cl.decide({**L, "pair_hours": hrs} if hrs else L, **{"phase": "solo", "since": now, "waiting": 3, "oldest_wait": 1, "running": 0, "idle_since": None, "last_solo_at": 0, "now": now, **k})
check("hours: inside pairs", dh("03:00-08:00", at(4))[0] == "pair")
r = dh("03:00-08:00", at(14))
check("hours: outside holds with the reason", r[0] is None and r[1] == "outside pair hours 03:00-08:00", r)
check("hours: MIN_LEFT_S = tail + 15 min", cl.MIN_LEFT_S == cl.TAIL_S + 900 == 2700)
check("hours: last 45 min refuse", dh("03:00-08:00", at(7, 16))[0] is None and dh("03:00-08:00", at(7, 14))[0] == "pair")
# tail: paired, inside pair_hours, < TAIL_S left: solo at once unless a pair-only job runs
check("tail: no running job goes solo early", dh("03:00-08:00", at(7, 40), phase="big", since=at(7, 15))[0:2] == ("solo", "pair window tail: no pair-only job running"))
check("tail: waiting-only still goes solo", dh("03:00-08:00", at(7, 40), phase="big", since=at(7, 15), waiting=2)[0] == "solo")
check("tail: a running job keeps the pair", dh("03:00-08:00", at(7, 40), phase="big", since=at(7, 15), running=1)[0] is None)
check("tail: not yet in the tail keeps an idle pair", dh("03:00-08:00", at(7, 20), phase="big", since=at(7, 15))[0] is None)
check("tail: no pair_hours, no tail", dh(None, at(7, 40), phase="big", since=at(7, 15), running=1)[0] is None)
check("hours: window end goes solo", dh("03:00-08:00", at(8, 1), phase="big", since=at(7, 15))[0:2] == ("solo", "outside pair hours 03:00-08:00"))
check("hours: running job gets grace past the end", dh("03:00-08:00", at(8, 4), phase="big", since=at(6, 10), running=1)[0] is None and dh("03:00-08:00", at(8, 6), phase="big", since=at(6, 10), running=1)[0] == "solo")
check("hours: inside keeps a busy pair", dh("03:00-08:00", at(6), phase="big", since=at(7, 15), running=1)[0] is None)
check("hours: midnight crossing", dh("22:00-02:00", at(23))[0] == "pair" and dh("22:00-02:00", at(1))[0] == "pair" and dh("22:00-02:00", at(12))[0] is None and dh("22:00-02:00", at(2, 5), phase="big", since=at(23))[0] == "solo")
check("hours: absent = unchanged", dh(None, at(14))[0] == "pair" and dh(None, at(14), phase="big", since=at(13), running=1)[0] is None)
r = dh("3:00-8:00", at(4))
check("hours: malformed spec fails closed", r[0] is None and r[1].startswith("unreadable pair_hours") and dh("03:00 - 08:00", at(4))[0] is None and dh("03:00-08:00", at(4), phase="big", since=at(3))[0] is None and dh("3:00-8:00", at(4), phase="big", since=at(3))[0] == "solo", r)

ids = {"nvidia/nvidia-nemotron-3.5-super"}
check("is_pair_only by id and last segment", cl.is_pair_only("nvidia/nvidia-nemotron-3.5-super", ids) and cl.is_pair_only("nvidia-nemotron-3.5-super", ids) and not cl.is_pair_only("qwen", ids))
job = lambda i, m, st="pending", age=10: {"id": i, "model": m, "status": st, "enqueued_at": iso(age)}
jobs = [job("a", "nvidia-nemotron-3.5-super"), job("b", "nvidia-nemotron-3.5-super"), job("c", "qwen3.5-9b")]
spawned = []
sp = lambda argv: spawned.append(argv)

# mode off: no effect at all
before = sorted(os.listdir(home))
check("off: hook returns None", cl.hook(jobs, T, mode="off", spawn=sp, ids=ids) is None and not spawned)
check("off: hold/route do nothing", not cl.held("nvidia-nemotron-3.5-super", "off") and cl.route("nvidia-nemotron-3.5-super", "off") is None)
check("off: nothing written", sorted(os.listdir(home)) == before)
check("default mode is off", bp.control_mode() == "off")

# shadow: logs, spawns nothing, holds nothing
r = cl.hook(jobs, T, mode="shadow", spawn=sp, ids=ids)
check("shadow: decides pair, spawns nothing", r["action"] == "pair" and not spawned)
check("shadow: logged", "SHADOW cluster lease: would pair" in Path(home, "bloom-pair.log").read_text())
check("shadow: no lease written, nothing held", bp.lease_load() is None and not cl.held("nvidia-nemotron-3.5-super", "shadow"))

# work already on the Macs finishes before the cluster takes their models; the endpoint closes the Macs to new work meanwhile
busy = {**job("n", "qwen3.5-9b"), "status": "running", "lane": "studio-db"}
r = cl.hook(jobs + [busy], T, mode="on", spawn=sp, ids=ids, pid=4242)
check("on, a job running on a Mac: nothing spawned, no lease", not spawned and bp.lease_load() is None and r["action"] is None and "waiting for 1 job" in r["reason"], r)
check("on, a job running on a Mac: endpoint says the cluster is next", cl.endpoint("on", now=T)["next"] is True)
cl.request_write("pair", now=T)
cl.hook([busy], T, mode="on", spawn=sp, ids=ids, pid=4242)
check("the button's request waits too, it is not lost", not spawned and cl.request_path().exists())
cl.request_path().unlink()
cl.hook([busy], T, mode="on", spawn=sp, ids=ids, pid=4242)
check("no cluster job waiting: the Macs are open again", cl.endpoint("on", now=T)["next"] is False)
r = cl.hook(jobs + [{**busy, "lane": "unraid"}], T, mode="shadow", spawn=sp, ids=ids)
check("shadow mode never closes the Macs", cl.endpoint("on", now=T)["next"] is False)

# on: spawns bloom-mode big for the waiting model, normal job untouched
r = cl.hook(jobs, T, mode="on", spawn=sp, ids=ids, pid=4242)
check("on: spawns big --apply with the model", spawned and spawned[0][-4:] == ["big", "--apply", "--model", "nvidia/nvidia-nemotron-3.5-super"], spawned)
check("on: lease written with daemon pid", bp.lease_load()["daemon_pid"] == 4242)
cl._CACHE["ids"] = ids
check("on: pair-only job held while not big", cl.held("nvidia-nemotron-3.5-super", "on") and cl.route("nvidia-nemotron-3.5-super", "on") is None)
check("on: normal job not held", not cl.held("qwen3.5-9b", "on"))
# pair comes up
bp.state_save({"phase": "big", "since": T})
bp.api_save({"base_url": "http://192.0.2.134:8001/v1", "api_key": "K", "model": "nvidia/nvidia-nemotron-3.5-super"})
rt = cl.route("nvidia-nemotron-3.5-super", "on")
check("on: routed to the leader API", rt and rt["base"] == "http://192.0.2.134:8001" and rt["api_key"] == "K", rt)
check("route_for_url recognises the lane (with or without /v1)", cl.route_for_url("http://192.0.2.134:8001", "on") and cl.route_for_url("http://192.0.2.134:8001/v1", "on") and not cl.route_for_url("http://127.0.0.1:8000", "on"))
check("route off outside on", cl.route("nvidia-nemotron-3.5-super", "shadow") is None and cl.route_for_url("http://192.0.2.134:8001", "shadow") is None)
check("held false once routed", not cl.held("nvidia-nemotron-3.5-super", "on"))
# heartbeat refreshed while big; idle then solo
spawned.clear()
cl.hook([job("c", "qwen3.5-9b")], T + 10, mode="on", spawn=sp, ids=ids, pid=4242)
check("big: heartbeat refreshed, idle clock set", bp.lease_load()["heartbeat"] == T + 10 and bp.lease_load()["idle_since"] == T + 10 and not spawned)
cl.hook([], T + 10 + 700, mode="on", spawn=sp, ids=ids, pid=4242)
check("idle gap: spawns solo", spawned and spawned[0][-2:] == ["solo", "--apply"], spawned)
bp.state_save({"phase": "solo", "since": T + 800, "last_solo_at": T + 800})
cl.hook([], T + 900, mode="on", spawn=sp, ids=ids)
check("solo again: lease cleared", bp.lease_load() is None)

# endpoint() / api_target(): what the agent serves a queue away from the Mac. Never a key.
bp.state_save({"phase": "solo", "since": T}); bp.api_clear()
cl._CACHE.update(ids=ids, at=time.time())
e = cl.endpoint("off")
check("endpoint off/shadow: nothing", e["models"] == [] and not e["serving"] and cl.endpoint("shadow")["routes"] == {})
e = cl.endpoint("on")
check("endpoint on, pair down: ids, not serving", e["mode"] == "on" and e["models"] == sorted(ids) and not e["serving"] and e["routes"] == {})
check("api_target none while nothing serves", cl.api_target("on") is None)
bp.state_save({"phase": "big", "since": T})
bp.api_save({"base_url": "http://127.0.0.1:8800/v1", "api_key": "K2", "model": "nvidia/nvidia-nemotron-3.5-super", "serves": "dir"})
e = cl.endpoint("on")
check("endpoint on, pair up: route alias + served dir", e["serving"] and e["routes"] == {"nvidia/nvidia-nemotron-3.5-super": {"model": "nvidia/nvidia-nemotron-3.5-super"}} and e["serves"] == "dir", e)
check("endpoint never carries the key", "K2" not in json.dumps(e) and "base_url" not in e)
check("api_target from the live record only in mode on", cl.api_target("on") == ("127.0.0.1", 8800) and cl.api_target("shadow") is None)
bp.api_clear()
check("api_target none once the record is gone", cl.api_target("on") is None)
# a window that is still starting says what it waits for; a dead start or a serving window does not
_st = {"stage": "handoff", "up_pid": os.getpid(), "studios": {"sorna": {"t_off": 1}, "nublar": {"t_off": 1}}}
check("start step: names the Mac still finishing its work", cl.exo_start_step(_st, {}) == ("waiting for work already running on Ingen", ["Ingen"]), cl.exo_start_step(_st, {}))
check("start step: all drained reads loading", cl.exo_start_step(_st, {"t_off": 1}) == ("loading the model on all three Macs", []))
check("start step: a dead start has none", cl.exo_start_step({**_st, "up_pid": 2 ** 30}, {}) == (None, []))
check("start step: a serving window has none", cl.exo_start_step({**_st, "stage": "serving"}, {}) == (None, []))
# window backend with two cluster models: a job for the model not loaded closes the window (then the next tick opens it for that model)
wcfg = Path(home) / "win.json"
wcfg.write_text(json.dumps({"backend": "exo-window", "exo_window": {"enabled": True, "models": {"glm-5.3-flash": "org/GLM", "mimo-v2.6-flash": "org/MiMo"}}}))
os.environ["BPAIR_CONFIG"] = str(wcfg)
wids = {"glm-5.3-flash", "mimo-v2.6-flash"}
cl._CACHE.update(ids=wids, at=time.time())   # route() reads the cached ids, as refresh_ids leaves them in the agent
bp.lease_clear(); bp.state_save({"phase": "solo", "since": T, "last_solo_at": 0})
bp.api_save({"backend": "exo-window", "base_url": "http://127.0.0.1:52415/v1", "model": "org/GLM", "serves": "org/GLM"})
check("window: GLM job routed to the loaded window", (cl.route("glm-5.3-flash", "on") or {}).get("model") == "org/GLM")
spawned.clear()
cl.hook([job("g", "glm-5.3-flash")], T + 2000, mode="on", spawn=sp, ids=wids, pid=4242)
check("window: waiting job for the loaded model keeps it", not spawned, spawned)
cl.hook([job("m", "mimo-v2.6-flash")], T + 2010, mode="on", spawn=sp, ids=wids, pid=4242)
check("window: waiting job for the other model closes it", spawned and spawned[-1][-1] == "down", spawned)
spawned.clear()
cl.hook([job("g", "glm-5.3-flash", "running"), job("m", "mimo-v2.6-flash")], T + 2020, mode="on", spawn=sp, ids=wids, pid=4242)
check("window: never closed under a running job", not spawned, spawned)
check("pair_only_model: window backend model, mode on only", cl.pair_only_model("glm-5.3-flash", mode="on") and not cl.pair_only_model("qwen3.5-9b", mode="on") and not cl.pair_only_model("glm-5.3-flash", mode="shadow"))
bp.api_clear()
# tail: held and endpoint (cluster.json with pair_hours 03:00-08:00, window backend, mode on)
tcfg = Path(home) / "tail.json"
tcfg.write_text(json.dumps({"backend": "exo-window", "exo_window": {"enabled": True, "models": {"glm-5.3-flash": "org/GLM"}},
                            "lease": {"pair_hours": "03:00-08:00"}}))
os.environ["BPAIR_CONFIG"] = str(tcfg)
cl._CACHE.update(ids={"glm-5.3-flash"}, at=time.time())
bp.state_save({"phase": "solo", "since": T}); bp.api_save({"backend": "exo-window", "base_url": "http://127.0.0.1:52415/v1", "model": "org/GLM", "serves": "org/GLM"})
check("tail: served and mid-window: not held", not cl.held("glm-5.3-flash", "on", now=at(5)))
check("tail: served but in the tail: held", cl.held("glm-5.3-flash", "on", now=at(7, 40)))
check("tail: the route of a running lane is kept", cl.route("glm-5.3-flash", "on") is not None)
check("tail: a normal model is never held", not cl.held("qwen3.5-9b", "on", now=at(7, 40)))
check("tail: held only for mode on", not cl.held("glm-5.3-flash", "shadow", now=at(7, 40)))
check("endpoint: tail flag", cl.endpoint("on", now=at(7, 40))["tail"] is True and cl.endpoint("on", now=at(5))["tail"] is False)
check("endpoint: tail False when mode is not on", cl.endpoint("off", now=at(7, 40))["tail"] is False and cl.endpoint("shadow", now=at(7, 40))["tail"] is False)
bp.api_clear()
print("FAILED: %s" % fails if fails else "all passed"); sys.exit(1 if fails else 0)
