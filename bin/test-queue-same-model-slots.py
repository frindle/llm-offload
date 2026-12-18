#!/usr/bin/env python3
"""test-queue-same-model-slots.py -- same_model_slot_decision / lane_same_model_gate / config.
Prints SAME_MODEL_SLOTS_OK."""
import argparse, os, sys, tempfile, json
from importlib.machinery import SourceFileLoader
from pathlib import Path

ap = argparse.ArgumentParser()
ap.add_argument("--queue", default=str(Path(__file__).resolve().parent / "ollama-queue.py"))
A = ap.parse_args()
HOME = tempfile.mkdtemp(prefix="smslots-")
os.environ["HOME"] = HOME
os.environ["OLLAMA_QUEUE_NO_NOTIFY"] = "1"
q = SourceFileLoader("q_smslots", A.queue).load_module()
fails = 0


def chk(name, got, want):
    global fails
    ok = got == want
    print(("ok   - " if ok else "FAIL - ") + name + ("" if ok else f": got {got!r} want {want!r}"))
    fails += 0 if ok else 1


M = "mlx-community/test-model-4bit"
cfg = dict(q.SLOT_CONFIG_DEFAULT, same_model_slots=3)
J = {"model": M, "gpu_exclusive": False}
R = {"model": M, "gpu_exclusive": False}
ST = {"unfinished": 1, "usable_gb": 30.0, "default_cap": 4}
RES = {M.lower()}
d = lambda job=J, running=(R,), c=cfg, st=ST, kv=2.0, resident=RES, guard=None: q.same_model_slot_decision(job, list(running), c, "studio-db-x", st, kv, resident, guard)

# config
chk("default is 2 (owner 12-14, full capacity)", q.SLOT_CONFIG_DEFAULT["same_model_slots"], 2)
p = Path(HOME) / "slots.json"
p.write_text(json.dumps({"same_model_slots": 3}))
chk("file sets it", q.load_slot_config(p, {})["same_model_slots"], 3)
for bad in ("x", -1, True, None):
    p.write_text(json.dumps({"same_model_slots": bad}))
    chk(f"bad value {bad!r} -> default", q.load_slot_config(p, {})["same_model_slots"], 2)

chk("allow: 1 running, limit 3", d()[0], True)
chk("allow: 2 running (3rd job)", d(running=(R, R), st=dict(ST, unfinished=2))[0], True)
chk("deny: 3 running, limit 3", d(running=(R, R, R))[0], False)
chk("deny: different model", d(running=({"model": "other", "gpu_exclusive": False},), resident=None)[0], False)
chk("deny: mixed running models", d(running=(R, {"model": "other"}), resident=None)[0], False)
ok, why = d(st=dict(ST, unfinished=4))
chk("deny: cap reached", ok, False)
chk("cap reason reads plainly", "serving cap 4 reached (4 in flight)" in why, True)
chk("deny: per-model cap from status", d(st=dict(ST, concurrency={M.lower(): 1}))[0], False)
chk("deny: unknown status", d(st=None)[0], False)
chk("deny: status without unfinished", d(st={"usable_gb": 30.0})[0], False)
chk("deny: low memory", d(st=dict(ST, usable_gb=4.0))[0], False)
chk("allow: memory exactly kv+reserve", d(st=dict(ST, usable_gb=5.0))[0], True)
chk("deny: memory unknown", d(st={"unfinished": 0})[0], False)
chk("deny: kv unknown", d(kv=None)[0], False)
chk("deny: candidate GPU-exclusive", d(job=dict(J, gpu_exclusive=True))[0], False)
chk("deny: running GPU-exclusive", d(running=(dict(R, gpu_exclusive=True),))[0], False)
chk("deny: same_model_slots=1", d(c=dict(cfg, same_model_slots=1))[0], False)
chk("deny: same_model_slots=0", d(c=dict(cfg, same_model_slots=0))[0], False)
chk("deny: no candidate model", d(job={"model": None})[0], False)
chk("empty lane allows", d(running=(), st=None)[0], True)

# extra lane uses ITS Mac's status, not the local one
import time
now = time.time()
q._XL["obs"].clear()
q._XL["obs"]["local"] = {"at": now, "ok": True, "loaded": [M], "status": {"unfinished": 4, "usable_gb": 40.0, "default_cap": 4}}
q._XL["obs"]["peerx"] = {"at": now, "ok": True, "loaded": [M], "status": {"unfinished": 1, "usable_gb": 40.0, "default_cap": 4}}
q._XL["obs"]["peery"] = {"at": now - 10 ** 6, "ok": True, "loaded": [M], "status": {"unfinished": 0, "usable_gb": 40.0, "default_cap": 4}}
q._darkbloom_model_config = lambda m: {}
q.kv_bytes_per_token = lambda c: 20480
job = {"id": "j", "model": M, "num_ctx": 32768}
def mklog(tps):
    f = Path(HOME) / f"log{tps}.txt"
    f.write_text(f"[worker] iteration 1/9 generated {int(tps)} tokens in 1.0s ({tps} tok/s)\n")
    return str(f)
def SS(level=3, base=(100.0, 100.0, 100.0), mac="peerx", model=M, hold=0):
    return {"keys": {q.speed_key(mac, model): {"base": list(base), "level": level, "good": 0, "hold_until": hold}},
            "events": [], "jobs": {}}
run = [{"id": "r1", "model": M, "status": "running", "log_path": mklog(98.0)}]
chk("extra lane allowed on its own ok status (local is full)", q.lane_same_model_gate(job, "studio-db-peerx", "peerx", run, cfg, speed_state=SS())[0], True)
chk("local lane denied on its own full status", q.lane_same_model_gate(job, "studio-db", "local", run, cfg, speed_state=SS(mac="local"))[0], False)
# staleness must be the ONLY reason to deny: the same job, running job and speed state on a fresh status admit
q._XL["obs"]["peery2"] = {"at": now, "ok": True, "loaded": [M], "status": {"unfinished": 0, "usable_gb": 40.0, "default_cap": 4}}
chk("control: peery2 fresh status + speed state admits", q.lane_same_model_gate(job, "studio-db-peery2", "peery2", run, cfg, speed_state=SS(mac="peery2"))[0], True)
g = q.lane_same_model_gate(job, "studio-db-peery", "peery", run, cfg, speed_state=SS(mac="peery"))
chk("stale status denies (speed state would admit)", (g[0], "no fresh Darkbloom status" in g[1]), (False, True))
chk("no obs denies", q.lane_same_model_gate(job, "studio-db-peerz", "peerz", run, cfg, speed_state=SS(mac="peerz"))[0], False)
chk("gate off by config", q.lane_same_model_gate(job, "studio-db-peerx", "peerx", run, dict(cfg, same_model_slots=1))[0], False)
gx = dict(job, job_kind=q.GPU_JOB_KIND, runner=q.GPU_JOB_RUNNER)
chk("gpu-exclusive candidate denied", q.lane_same_model_gate(gx, "studio-db-peerx", "peerx", run, cfg)[0], False)
chk("running gpu-exclusive denied", q.lane_same_model_gate(job, "studio-db-peerx", "peerx",
    [dict(run[0], job_kind=q.GPU_JOB_KIND, runner=q.GPU_JOB_RUNNER)], cfg, speed_state=SS())[0], False)

# launch-loop simulation: the loop's per-candidate lane step (busy-candidate -> same-model gate)
# against the real functions; a launched job is marked running with its lane, as the loop does.
q._darkbloom_url = lambda: "http://198.51.100.1:8080"
q._extra_lane_route = lambda url: None
# lane names without the worker module (the launch loop gets them from _lane_name)
_LN = {"http://198.51.100.1:8080": "studio-db", "http://203.0.113.5:8080": "studio-db-peerx", "http://203.0.113.9:8080": "studio-db-peerx"}
q._lane_name = lambda u: _LN.get(u, u)
def tick(jobs, c, lane_url, name, peer):
    """One launch-loop pass for one lane, through the real per-candidate step (same_model_overlap_step)."""
    launched, tk = 0, q.new_overlap_tick()
    for j in [x for x in jobs if x["status"] == "pending"]:
        here = [x for x in jobs if x["status"] == "running" and x.get("lane") == name]
        if here:
            if not q.same_model_busy_candidate(j, lane_url, name, jobs, c):
                continue
            if not q.same_model_overlap_step(j, lane_url, name, jobs, c, tk, speed_state=SS(mac=peer, level=3))[0]:
                continue
        j["status"], j["lane"], j["launched_epoch"] = "running", name, time.time()
        j["log_path"] = mklog(97.0)
        launched += 1
    return launched
def mk():
    return [{"id": f"p{i}", "model": M, "num_ctx": 8192, "status": "pending"} for i in range(2)] + \
           [{"id": "r", "model": M, "status": "running", "lane": "studio-db", "log_path": mklog(97.0)}]
q._XL["obs"]["local"] = {"at": time.time(), "ok": True, "loaded": [M], "status": {"unfinished": 1, "usable_gb": 40.0, "default_cap": 4}}
def ticks(jobs, c, n=2):
    return [tick(jobs, c, q._darkbloom_url(), "studio-db", "local") for _ in range(n)]
chk("tick: ONE extra job per lane per tick, the second on the next tick", ticks(mk(), cfg), [1, 1])
chk("tick off: none launch", tick(mk(), dict(cfg, same_model_slots=1), q._darkbloom_url(), "studio-db", "local"), 0)
chk("tick limit 2: only one launches over two ticks", ticks(mk(), dict(cfg, same_model_slots=2)), [1, 0])
js = [{"id": "a", "model": M, "num_ctx": 8192, "status": "pending"}, {"id": "b", "model": M, "num_ctx": 8192, "status": "pending"}]
chk("empty lane, same_model_slots=1: one launches (serial)", tick(js, dict(cfg, same_model_slots=1), q._darkbloom_url(), "studio-db", "local"), 1)


# ---- speed guard (items 8-10) ----
cfg2 = dict(cfg, min_speed_ratio=0.9, speed_level_k=3, speed_cooldown_min=30.0)
ST2 = {"keys": {}, "events": [], "jobs": {}}
t0 = 1000.0
def fin(conc, tps, now, jid="j", mac="peerx", model=M):
    return q.speed_record_finish(ST2, mac, model, jid, tps, conc, now, cfg2, label=mac)
K = q.speed_key("peerx", M)
rec = lambda: ST2["keys"][K]
chk("no baseline -> level stays 1 after 2 solo jobs", (fin(1, 100.0, t0), fin(1, 100.0, t0 + 1), rec()["level"]), (None, None, 1))
g = q.lane_same_model_gate(job, "studio-db-peerx", "peerx", run, cfg, speed_state=ST2)
chk("no baseline yet (2 samples): solo", g[0], False)
chk("no-baseline reason says solo", "baseline" in g[1], True)
ev = fin(1, 100.0, t0 + 2)
chk("3 solo samples + K=3 good -> level 2 event", (rec()["level"], ev is not None and "2 at once" in ev["text"]), (2, True))
chk("level 2 admits a 2nd job", q.lane_same_model_gate(job, "studio-db-peerx", "peerx", run, cfg, speed_state=ST2)[0], True)
chk("level 2 denies a 3rd job", q.lane_same_model_gate(job, "studio-db-peerx", "peerx", run + run, cfg, speed_state=ST2)[0], False)
fin(2, 95.0, t0 + 3); fin(2, 92.0, t0 + 4)
chk("2 good jobs at level 2: still 2", rec()["level"], 2)
ev = fin(2, 97.0, t0 + 5)
chk("K=3 good jobs at level 2 -> level 3, speed in text", (rec()["level"], "speed 97% of solo" in ev["text"]), (3, True))
ev = fin(3, 70.0, t0 + 6)
chk("slow job at level 3 -> back to 2 with event", (rec()["level"], ev is not None and "70% of solo" in ev["text"]), (2, True))
for i in range(4): fin(2, 99.0, t0 + 7 + i)
chk("held during cool-down despite good jobs", rec()["level"], 2)
g = q.lane_same_model_gate(job, "studio-db-peerx", "peerx", run + run, cfg, now=t0 + 20, speed_state=ST2)
chk("cool-down: 3rd job denied", g[0], False)
ev = fin(2, 99.0, t0 + 6 + 1800 + 1)
chk("after cool-down and K good jobs -> level 3 again", rec()["level"], 3)
chk("unmeasured job ignored", fin(2, None, t0 + 5000), None)
chk("persisted atomically", (q.speed_state_save(ST2, Path(HOME) / "sp.json"), q.speed_state_load(Path(HOME) / "sp.json")["keys"][K]["level"]), (True, 3))
chk("bad state file -> empty", q.speed_state_load(Path(HOME) / "nope.json")["keys"], {})
chk("parse decode_tok_s preferred", q.parse_job_tokps("[worker] USAGE SUMMARY: prompt_tokens=5 completion_tokens=9 tok_s=40.0 decode_tok_s=55.5 calls=2"), 55.5)
chk("parse tok_s fallback", q.parse_job_tokps("[worker] USAGE SUMMARY: prompt_tokens=5 completion_tokens=9 tok_s=40.0 decode_tok_s=n/a calls=2"), 40.0)
# running job slowed below ratio -> deny
slow = [{"id": "r1", "model": M, "status": "running", "log_path": mklog(80.0)}]
chk("running job below 90% of solo -> deny", q.lane_same_model_gate(job, "studio-db-peerx", "peerx", slow, cfg, speed_state=SS())[0], False)
nolog = [{"id": "r1", "model": M, "status": "running", "launched_epoch": time.time() - 900}]
chk("old running job without reading -> deny", q.lane_same_model_gate(job, "studio-db-peerx", "peerx", nolog, cfg, speed_state=SS())[0], False)
# other resident model
M2 = "mlx-community/other-model-4bit"
job2 = dict(job, model=M2)
def SS2(**kw):
    s = SS(**kw); s["keys"][q.speed_key("peerx", M2)] = {"base": [50.0] * 3, "level": 3, "good": 0, "hold_until": 0}; return s
q._XL["obs"]["peerx"] = {"at": time.time(), "ok": True, "loaded": [M, M2],
                         "status": {"unfinished": 1, "usable_gb": 40.0, "default_cap": 4}}
chk("different RESIDENT model admitted when speeds hold", q.lane_same_model_gate(job2, "studio-db-peerx", "peerx", run, cfg, speed_state=SS2())[0], True)
chk("different resident model denied when running job slow", q.lane_same_model_gate(job2, "studio-db-peerx", "peerx", slow, cfg, speed_state=SS2())[0], False)
q._XL["obs"]["peerx"]["loaded"] = [M]
chk("different model NOT resident -> deny", q.lane_same_model_gate(job2, "studio-db-peerx", "peerx", run, cfg, speed_state=SS2())[0], False)
del q._XL["obs"]["peerx"]["loaded"]
chk("residency unknown -> deny", q.lane_same_model_gate(job2, "studio-db-peerx", "peerx", run, cfg, speed_state=SS2())[0], False)
chk("pure: other model denied without resident", d(job=dict(J, model="other"))[0], False)
chk("pure: other model allowed when resident", d(job=dict(J, model="other"), resident={"other"})[0], True)
chk("pure: guard None skips speed", d(guard=None)[0], True)
chk("config speed keys default", (q.SLOT_CONFIG_DEFAULT["min_speed_ratio"], q.SLOT_CONFIG_DEFAULT["speed_level_k"], q.SLOT_CONFIG_DEFAULT["speed_cooldown_min"]), (0.9, 3, 30.0))
p.write_text(json.dumps({"min_speed_ratio": 1.5, "speed_level_k": 0}))
c3 = q.load_slot_config(p, {})
chk("bad ratio/k -> defaults", (c3["min_speed_ratio"], c3["speed_level_k"]), (0.9, 3))


# ======================= review round 1 =======================
import io, contextlib, inspect
tn = time.time()
PEER_URL = "http://203.0.113.5:8080"
ROUTE = {"lane": "studio-db-peerx", "peer": "peerx", "base": PEER_URL, "model": M, "api_key": "k"}
q._extra_lane_route = lambda url: ROUTE if url == PEER_URL else None
def obs(at, unfinished, **kw):
    st = {"unfinished": unfinished, "usable_gb": 40.0, "default_cap": 4, "warm": [M], "served": 5, "daemon_running": True}
    st.update(kw)
    q._XL["obs"]["peerx"] = {"at": at, "ok": True, "loaded": [M], "status": st}
q._XL["paid_at"].pop("peerx", None)
def mine(launched, n=1, **kw):
    return [dict({"id": f"o{i}", "model": M, "status": "running", "lane": "studio-db-peerx", "launched_epoch": launched,
                  "num_ctx": 8192, "log_path": mklog(98.0)}, **kw) for i in range(n)]

# --- 1. a second concurrent job passes EXACTLY the first job's extra_lane_launch_wait checks
obs(tn, 0)
chk("1 first job: idle peer, no wait", q.extra_lane_launch_wait(PEER_URL, now=tn, job=job), None)
obs(tn, 1)
chk("1 first job: a peer serving 1 paid request waits", "unfinished" in (q.extra_lane_launch_wait(PEER_URL, now=tn, job=job) or ""), True)
obs(tn - 20, 1)    # probe BEFORE our launch (10 s ago): its 1 request is paid, ours is not in it yet
chk("1 second job: 1 paid request, probe older than our launch -> wait",
    "unfinished" in (q.extra_lane_launch_wait(PEER_URL, now=tn, job=job) or ""), True)
obs(tn, 2)         # probe AFTER our launch: 2 in flight = ours + 1 paid
chk("1 second job: ours + 1 paid request in flight -> wait",
    "unfinished" in (q.extra_lane_launch_wait(PEER_URL, now=tn, job=job) or ""), True)
obs(tn, 1)         # probe AFTER our launch: the 1 in flight MAY be ours alone -- but it cannot be proven (review round 2, P1)
chk("1 second job: 1 request in flight that may be paid -> wait, exactly like a first job",
    "unfinished" in (q.extra_lane_launch_wait(PEER_URL, now=tn, job=job) or ""), True)
obs(tn, 0, daemon_running=False)
chk("1 second job: daemon not running -> wait", "daemon" in (q.extra_lane_launch_wait(PEER_URL, now=tn, job=job) or ""), True)
obs(tn, 0)
q._XL["paid_at"]["peerx"] = tn - 5
chk("1 second job: paid cooldown -> wait", "paid requests served" in (q.extra_lane_launch_wait(PEER_URL, now=tn, job=job) or ""), True)
q._XL["paid_at"].pop("peerx", None)
ROUTE["api_key"] = None
chk("1 second job: no api key -> wait", "api key" in (q.extra_lane_launch_wait(PEER_URL, now=tn, job=job) or ""), True)
ROUTE["api_key"] = "k"
q._XL["obs"]["peerx"]["at"] = tn - 10 ** 6
chk("1 second job: no fresh probe -> wait", "no fresh probe" in (q.extra_lane_launch_wait(PEER_URL, now=tn, job=job) or ""), True)
src = inspect.getsource(q.cmd_run)
chk("1 cmd_run runs extra_lane_launch_wait for every candidate lane (busy ones too), subtracting nothing",
    ("if _extra_lane_route(lane_url):\n                        # the SAME" in src and "extra_lane_launch_wait(lane_url, job=job)" in src
     and "ours=" not in src and "and not _sm_busy:\n                        _xw" not in src), True)
chk("1 cmd_run wires the overlap step, idle-first, drain, tick state and the concurrency integrator",
    (src.count("lane_busy_decision(") == 2, all(x in src for x in ("lanes_idle_first(", "note_drain_need(", "new_overlap_tick()", "lane_conc_step("))), (True, True))

# --- 2. cap / memory count OUR OWN jobs from the queue's state; one extra per lane per tick; no grace
def gate2(running, cfg_=cfg, tick_=None, st_at=None, **kw):
    return q.same_model_overlap_step(job, PEER_URL, "studio-db-peerx", running, cfg_, tick_ or q.new_overlap_tick(), speed_state=SS(mac="peerx"))
cap3 = dict(cfg, same_model_slots=4)
def sim2():
    jobs = mine(tn - 30)                       # one of ours, launched before the probe
    obs(tn - 5, 2, default_cap=3)              # cap 3, 2 in flight (ours + 1 other), probe taken after that launch
    admitted = 0
    for n_tick in range(2):                    # two consecutive ticks, no fresh status in between
        ok, why = gate2(jobs, cap3)
        if ok:
            admitted += 1
            jobs = jobs + mine(time.time(), 1)  # launched now: AFTER the probe
            jobs[-1]["id"] = f"new{n_tick}"
    return admitted
chk("2 cap 3, 2 in flight + 1 of ours running: none admitted (worst case 4 > 3), whatever the probe age", sim2(), 0)
obs(tn - 5, 2, default_cap=3)
chk("2 cap 3, 2 unfinished + our 1 running: the next job is denied (ours always counted)", gate2(mine(tn - 30), cap3)[0], False)
obs(tn - 5, 2, default_cap=4)
chk("2 control: cap 4 admits (2 unfinished + our 1 + the new one = 4)", gate2(mine(tn - 30), cap3)[0], True)
# memory: 15 GB usable, our 2 jobs need 23.5 GB, probe older than their launch
obs(tn - 20, 1, usable_gb=15.0)
two = mine(tn - 10, 2, need_gb=11.75)
g = gate2(two, cap3)
chk("2 15 GB usable, 2 jobs needing 23.5 GB: second denied", (g[0], "usable" in g[1]), (False, True))
obs(tn - 20, 0, usable_gb=40.0)
chk("2 control: 40 GB usable admits", gate2(mine(tn - 10, 2, need_gb=11.75), cap3)[0], True)
obs(tn, 1, usable_gb=15.0)
chk("2 probe taken AFTER our launches is no proof their memory is counted: denied (ours always subtracted)", gate2(mine(tn - 10, 2, need_gb=11.75), cap3)[0], False)
tk = q.new_overlap_tick(); obs(tn, 1)
chk("2 one extra job per lane per tick: first granted", gate2(mine(tn - 10), cap3, tk)[0], True)
g = gate2(mine(tn - 10), cap3, tk)
chk("2 one extra job per lane per tick: second in the same tick denied", (g[0], "per tick" in g[1]), (False, True))
fresh_launch = [dict(mine(time.time())[0], log_path=None)]
fresh_launch[0].pop("log_path")
g = gate2(fresh_launch, cap3)
chk("2 no 120 s grace: a just-launched job without a reading denies", (g[0], "no speed reading" in g[1]), (False, True))
chk("2 speed_guard_decision has no first-read grace", "age_s" in inspect.getsource(q.speed_guard_decision), False)

# --- 3. any finished concurrent job below the ratio drops the level and starts the cool-down
S3 = {"keys": {}, "events": [], "jobs": {}}
K3 = q.speed_key("peerx", M)
S3["keys"][K3] = {"base": [100.0, 100.0, 100.0], "level": 3, "good": 0, "hold_until": 0}
ev = q.speed_record_finish(S3, "peerx", M, "p1", 60.0, 2, t0, cfg2, label="peerx")
chk("3 level 3, a pair at 60% of solo: level drops to 1 with an event", (S3["keys"][K3]["level"], ev is not None), (1, True))
chk("3 cool-down started", S3["keys"][K3]["hold_until"] > t0, True)
for i in range(4): q.speed_record_finish(S3, "peerx", M, f"s{i}", 100.0, 1, t0 + 1 + i, cfg2, label="peerx")
chk("3 good solo jobs during the cool-down do not raise it", S3["keys"][K3]["level"], 1)
chk("3 the pair is not formed again during the cool-down",
    q.lane_same_model_gate(job, "studio-db-peerx", "peerx", mine(tn - 10), cfg, now=t0 + 10, speed_state=S3)[0], False)
S3["keys"][K3] = {"base": [100.0] * 3, "level": 3, "good": 0, "hold_until": 0}
q.speed_record_finish(S3, "peerx", M, "p2", 50.0, 3, t0, cfg2, label="peerx")
chk("3 a slow 3-at-once job at level 3 -> 2", S3["keys"][K3]["level"], 2)
S3["keys"][K3] = {"base": [100.0] * 3, "level": 2, "good": 0, "hold_until": 0}
q.speed_record_finish(S3, "peerx", M, "p3", 50.0, 3, t0, cfg2, label="peerx")
chk("3 a slow 3-at-once job at level 2 (a count that is not the level) still drops it", S3["keys"][K3]["level"], 2)
S3["keys"][K3] = {"base": [100.0] * 3, "level": 3, "good": 2, "hold_until": 0}
q.speed_record_finish(S3, "peerx", M, "p4", 99.0, 2, t0, cfg2, label="peerx")
chk("3 a good pair at level 3 is not a level-3 sample (no good count)", (S3["keys"][K3]["level"], S3["keys"][K3]["good"]), (3, 2))

# --- 4. time-weighted concurrency
a = {"id": "a", "status": "running", "lane": "L"}
b = {"id": "b", "status": "pending", "lane": None}
jobs4 = [a, b]
q.lane_conc_step(jobs4, 0.0)
b.update(status="running", lane="L", lane_conc_secs={}, lane_conc_n=None, lane_conc_at=None)
q.lane_conc_step(jobs4, 60.0)
a["status"] = "done"; q.lane_conc_close(a, 100.0); q.lane_conc_step(jobs4, 100.0)
q.lane_conc_close(b, 160.0)
chk("4 integration: a ran 60 s alone then 40 s with b", a["lane_conc_secs"], {"1": 60.0, "2": 40.0})
chk("4 integration: b ran 40 s with a then 60 s alone", b["lane_conc_secs"], {"2": 40.0, "1": 60.0})
chk("4 time-weighted mean", q.lane_conc_mean(a["lane_conc_secs"]), 1.4)
chk("4 overlap of 1 minute in 10 is a SOLO sample (not a 2-at-once one)", q.lane_conc_sample({"1": 540, "2": 60}), 1)
chk("4 70% of the time at 2 is a 2-at-once sample", q.lane_conc_sample({"1": 180, "2": 420}), 2)
chk("4 exactly 70% counts", q.lane_conc_sample({"1": 30, "2": 70}), 2)
chk("4 mixed job (60/40) is no evidence", (q.lane_conc_sample(a["lane_conc_secs"]), q.lane_conc_sample({"1": 500, "2": 500})), (None, None))
chk("4 70% at >= 3 with the rest at 2 is a 3 sample", q.lane_conc_sample({"2": 30, "3": 70}), 3)
chk("4 no data", q.lane_conc_sample({}), None)

# speed_note_finish end to end
q._darkbloom_url = lambda: "http://198.51.100.1:8080"
LOCAL = q._darkbloom_url()
def done_job(jid, secs, tps_text="tok_s=40.0 decode_tok_s=100.0", runner=None):
    f = Path(HOME) / f"{jid}.log"
    f.write_text(f"[worker] USAGE SUMMARY: prompt_tokens=5 completion_tokens=9 {tps_text} calls=2\n")
    return {"id": jid, "model": M, "status": "done", "lane": "studio-db", "log_path": str(f),
            "lane_conc_secs": dict(secs), "lane_conc_n": 1, "lane_conc_at": None, "runner": runner}
sp = q.slot_speed_path()
if sp.exists(): sp.unlink()
for i in range(3):
    q.speed_note_finish(done_job(f"solo{i}", {"1": 100}), LOCAL, cfg2, now=200.0 + i)
KL = q.speed_key("local", M)
st_ = q.speed_state_load()
chk("4 speed_note_finish: 3 solo jobs build the baseline and reach level 2", (len(st_["keys"][KL]["base"]), st_["keys"][KL]["level"]), (3, 2))
q.speed_note_finish(done_job("mixed", {"1": 50, "2": 50}, "tok_s=1.0 decode_tok_s=1.0"), LOCAL, cfg2, now=210.0)
chk("4 speed_note_finish: a mixed job is no evidence", ("mixed" in q.speed_state_load()["jobs"], q.speed_state_load()["keys"][KL]["level"]), (False, 2))
q.speed_note_finish(done_job("short", {"1": 540, "2": 60}, "tok_s=1.0 decode_tok_s=1.0"), LOCAL, cfg2, now=211.0)
chk("4 speed_note_finish: a 1-minute overlap is a solo sample, never a 2-at-once drop",
    (q.speed_state_load()["jobs"]["short"]["conc"], q.speed_state_load()["keys"][KL]["level"]), (1, 2))
ev = q.speed_note_finish(done_job("pair", {"1": 20, "2": 80}, "tok_s=1.0 decode_tok_s=60.0"), LOCAL, cfg2, now=212.0)
chk("4 speed_note_finish: a real pair at 60% drops the level to 1", (ev is not None, q.speed_state_load()["keys"][KL]["level"]), (True, 1))
chk("4 speed_note_finish: no usage line -> nothing recorded", q.speed_note_finish(dict(done_job("none", {"1": 9}), log_path=str(Path(HOME) / "nope.log")), LOCAL, cfg2, now=1.0), None)
chk("4 speed_note_finish: unknown lane -> nothing", q.speed_note_finish(done_job("alien", {"1": 9}), "http://198.51.100.99:1", cfg2, now=1.0), None)
# the launch records are gone (nothing reads them any more)
chk("4 old per-launch fields are gone", ("lane_concurrent_at_launch" in inspect.getsource(q), "lane_conc_peak" in inspect.getsource(q)), (False, False))

# --- 5a. drain: a higher-priority job that needs a model not resident there is not starved by new overlaps
M2b = "mlx-community/other-resident-4bit"
q._XL["obs"]["local"] = {"at": time.time(), "ok": True, "loaded": [M], "status": {"unfinished": 1, "usable_gb": 40.0, "default_cap": 4}}
def sim_tick(jobs, c, order):
    """One pass in priority `order`, as cmd_run: first claim on a free lane; busy lane -> overlap step; a job left
    pending notes its drain need."""
    tk, launched = q.new_overlap_tick(), []
    for j in [x for x in order if x["status"] == "pending"]:
        urls = q.lanes_idle_first(j, [LOCAL], jobs, c)
        chosen = None
        for u in urls:
            here = [x for x in jobs if x["status"] == "running" and x.get("lane") == "studio-db"]
            if not here:
                chosen = u; break
            if q.same_model_busy_candidate(j, u, "studio-db", jobs, c) and \
                    q.same_model_overlap_step(j, u, "studio-db", jobs, c, tk, speed_state=SS(mac="local", level=3))[0]:
                chosen = u; break
        if chosen is None:
            q.note_drain_need(j, urls, jobs, c, tk)
        else:
            j.update(status="running", lane="studio-db", launched_epoch=time.time(), log_path=mklog(97.0)); launched.append(j["id"])
    return launched
def world():
    A1 = {"id": "A1", "model": M, "num_ctx": 8192, "status": "running", "lane": "studio-db", "launched_epoch": time.time() - 99, "log_path": mklog(97.0)}
    Bj = {"id": "B", "model": M2b, "num_ctx": 8192, "status": "pending"}
    As = [{"id": f"A{i}", "model": M, "num_ctx": 8192, "status": "pending"} for i in (2, 3)]
    return A1, Bj, As
A1, Bj, As = world(); jobs5 = [A1, Bj] + As
chk("5a B (higher priority, model not resident) pending: no new A job launches", sim_tick(jobs5, cfg, [Bj] + As), [])
A1["status"] = "done"
chk("5a the lane drained: B loads on the idle lane first", sim_tick(jobs5, cfg, [Bj] + As), ["B"])
A1, Bj, As = world(); jobs5 = [A1, Bj] + As
chk("5a B LOWER priority than A2: A2 still overlaps", sim_tick(jobs5, cfg, As + [Bj]), ["A2"])
A1, Bj, As = world(); Bj["model"] = M; jobs5 = [A1, Bj] + As
chk("5a a higher-priority job whose model IS resident does not drain", sim_tick(jobs5, cfg, [Bj] + As), ["B"])

# --- 5b. idle first, whatever the list order
PEER2 = "http://203.0.113.9:8080"
route2 = {"lane": "studio-db-peerx", "peer": "peerx", "base": PEER2, "model": M, "api_key": "k"}
q._extra_lane_route = lambda url: route2 if url == PEER2 else None
busy_local = [{"id": "r", "model": M, "status": "running", "lane": "studio-db"}]
for lanes_ in ([LOCAL, PEER2], [PEER2, LOCAL]):
    chk(f"5b busy local + idle peer, order {['local' if u == LOCAL else 'peer' for u in lanes_]}: the idle lane first",
        q.lanes_idle_first(job, lanes_, busy_local, cfg)[0], PEER2)
busy_peer = [{"id": "r", "model": M, "status": "running", "lane": "studio-db-peerx"}]
for lanes_ in ([LOCAL, PEER2], [PEER2, LOCAL]):
    chk(f"5b busy peer + idle local, order {['local' if u == LOCAL else 'peer' for u in lanes_]}: the idle lane first",
        q.lanes_idle_first(job, lanes_, busy_peer, cfg)[0], LOCAL)
chk("5b same_model_slots=1: order untouched", q.lanes_idle_first(job, [LOCAL, PEER2], busy_local, dict(cfg, same_model_slots=1)), [LOCAL, PEER2])
chk("5b wired after every routing step (right before the lane loop)",
    src.index("lanes_idle_first(") > src.index("size_admit_launch(") and src.index("lanes_idle_first(") > src.index("_mr_fallback_lanes(job")
    and src.index("lanes_idle_first(") < src.index("for lane_url in _lanes_try:"), True)

# --- 6. mini-swe-runner's usage line; a kind with no speed source runs alone
MINI = "[worker] USAGE SUMMARY: prompt_tokens=10 completion_tokens=20 tok_s=5.0 decode_tok_s=None tok_s_basis=wall-incl-prefill calls=3"
chk("6 parse mini line: tok_s used, None ignored", q.parse_job_tokps(MINI), 5.0)
chk("6 parse: both None -> None", q.parse_job_tokps("[worker] USAGE SUMMARY: prompt_tokens=1 completion_tokens=2 tok_s=None decode_tok_s=None calls=1"), None)
mini = dict(done_job("mini1", {"1": 100}, "tok_s=5.0 decode_tok_s=None tok_s_basis=wall-incl-prefill", runner="/x/mini-swe-runner.py"))
nb = len(q.speed_state_load()["keys"][KL]["base"])
q.speed_note_finish(mini, LOCAL, cfg2, now=300.0)
chk("6 a mini job records its speed (under its own key, never the worker baseline)",
    ("mini1" in q.speed_state_load()["jobs"], len(q.speed_state_load()["keys"][KL]["base"])), (True, nb))
q._XL["obs"]["peerx"] = {"at": time.time(), "ok": True, "loaded": [M], "status": {"unfinished": 1, "usable_gb": 40.0, "default_cap": 4}}
minirun = [{"id": "m", "model": M, "status": "running", "runner": "/x/mini-swe-runner.py", "launched_epoch": time.time() - 900}]
g = q.lane_same_model_gate(job, "studio-db-peerx", "peerx", minirun, cfg, speed_state=SS())
chk("6 a running mini job with no runner baseline denies by the baseline rule (worker job joining)", (g[0], "no solo speed baseline" in g[1]), (False, True))
# --- 6b. runner jobs share under their own "runner" key
def SSr(level=3, base=(5.0, 5.0, 5.0), worker=True, hold=0):
    k = {q.speed_key("peerx", M, "runner"): {"base": list(base), "level": level, "good": 0, "hold_until": hold}}
    if worker:
        k[q.speed_key("peerx", M)] = {"base": [100.0] * 3, "level": 3, "good": 0, "hold_until": 0}
    return {"keys": k, "events": [], "jobs": {}}
rj = dict(job, runner="/x/mini-swe-runner.py")
pj = dict(job, runner="/x/prompt-json-runner.py")
rrun = [{"id": "m", "model": M, "status": "running", "runner": "/x/mini-swe-runner.py", "launched_epoch": time.time() - 900}]
g = q.lane_same_model_gate(rj, "studio-db-peerx", "peerx", rrun, cfg, speed_state=SSr())
chk("6b runner allowed at its learned level (no live check on the running runner job)", g[0], True)
chk("6b prompt runner allowed too", q.lane_same_model_gate(pj, "studio-db-peerx", "peerx", rrun, cfg, speed_state=SSr())[0], True)
g = q.lane_same_model_gate(rj, "studio-db-peerx", "peerx", rrun, cfg, speed_state=SSr(base=()))
chk("6b runner denied without a runner baseline", (g[0], "no solo speed baseline" in g[1]), (False, True))
chk("6b worker baseline does not stand in for the runner's", q.lane_same_model_gate(rj, "studio-db-peerx", "peerx", rrun, cfg, speed_state=SSr(base=(), worker=True))[0], False)
chk("6b runner at level 1 denied", q.lane_same_model_gate(rj, "studio-db-peerx", "peerx", rrun, cfg, speed_state=SSr(level=1))[0], False)
g = q.lane_same_model_gate(rj, "studio-db-peerx", "peerx", rrun, cfg, speed_state=SSr(level=1, hold=time.time() + 600))
chk("6b a hold after a slow runner sample says cooling down", (g[0], "cooling down" in g[1]), (False, True))
for nm in ("bakeoff-runner.py", "gpu-exclusive-runner.py", "prr-bench.py", "prompt-eval-runner.py"):
    g = q.lane_same_model_gate(dict(job, runner="/x/" + nm), "studio-db-peerx", "peerx", rrun, cfg, speed_state=SSr())
    chk(f"6b {nm} candidate never shares", (g[0], "never shares" in g[1]), (False, True))
    g = q.lane_same_model_gate(rj, "studio-db-peerx", "peerx", [dict(rrun[0], runner="/x/" + nm)], cfg, speed_state=SSr())
    chk(f"6b a running {nm} is never joined", (g[0], "never shares" in g[1]), (False, True))
# a bench runner's finish never builds a baseline
q.speed_note_finish(dict(done_job("bench1", {"1": 100}, "tok_s=5.0 decode_tok_s=None", runner="/x/bakeoff-runner.py")), LOCAL, cfg2, now=301.0)
chk("6b a bench runner's speed is never recorded", "bench1" in q.speed_state_load()["jobs"], False)
# mixed lane: each job uses its own kind's key
chk("6b mixed: plain candidate joins a runner (worker key + runner key both ok)", q.lane_same_model_gate(job, "studio-db-peerx", "peerx", rrun, cfg, speed_state=SSr())[0], True)
g = q.lane_same_model_gate(job, "studio-db-peerx", "peerx", rrun, cfg, speed_state=SSr(worker=False))
chk("6b mixed: plain candidate denied when the plain key has no baseline", (g[0], "no solo speed baseline" in g[1]), (False, True))
chk("6b mixed: runner candidate joins a plain job (plain job keeps its live check)", q.lane_same_model_gate(rj, "studio-db-peerx", "peerx", run, cfg, speed_state=SSr())[0], True)
slowp = [{"id": "r1", "model": M, "status": "running", "log_path": mklog(50.0)}]
chk("6b mixed: a slow plain job still denies a runner candidate", q.lane_same_model_gate(rj, "studio-db-peerx", "peerx", slowp, cfg, speed_state=SSr())[0], False)
# prompt jobs are busy-lane candidates now
pjob = {"id": "p", "model": M, "status": "pending", "host_pref": "prompt", "runner": str(Path.home() / "bin" / "prompt-json-runner.py")}
chk("6b prompt job is a busy-lane candidate", q.same_model_busy_candidate(pjob, LOCAL, q._lane_name("studio-db"), [dict(rrun[0], lane="studio-db")], cfg), True)
chk("6b a default-worker job has a speed source", q._no_speed_source({"model": M}), False)
chk("6b real pr-review bench rows run code-review-agent.py and share", q._no_speed_source({"model": M, "runner": "/x/code-review-agent.py", "label": "bakeoff-prr-bench-s1"}), False)
chk("6b another bakeoff stays exclusive", q._no_speed_source({"model": M, "runner": "/x/bakeoff-runner.py", "label": "bakeoff-speed-1"}), True)
# the exact status line Darkbloom 0.10.25 prints on every Mac
chk("0.10.25 'Serving concurrency' line gives default_cap 4", q.parse_darkbloom_status(
    "Serving concurrency: Automatic default; unknown profiles keep default 4 (8 for automatically paged models on M5 Pro, Max and Ultra); "
    "higher widths require an exact reviewed model/runtime/hardware profile\n").get("default_cap"), 4)

# --- 8. speed state of the wrong shape
bad = Path(HOME) / "badstate.json"
buf = io.StringIO()
with contextlib.redirect_stderr(buf):
    outs = []
    for body in ('{"keys": {}, "events": [], "jobs": []}', '{"keys": {}, "events": [], "jobs": []}', '{"keys": [], "jobs": {}}',
                 '{"keys": {"a": 5}, "jobs": {}}', '{"keys": {}, "events": "x", "jobs": {}}'):
        bad.write_text(body)
        outs.append(q.speed_state_load(bad))
chk("8 wrong-typed state resets to empty", all(o == {"keys": {}, "events": [], "jobs": {}} for o in outs), True)
chk("8 logged once for the same file", buf.getvalue().count("wrong shape"), 1)
bad.write_text('{"keys": {}, "events": [], "jobs": []}')
q.slot_speed_path().write_text('{"keys": {}, "events": [], "jobs": []}')
with contextlib.redirect_stderr(io.StringIO()):
    ev = [q.speed_note_finish(done_job(f"w{i}", {"1": 100}), LOCAL, cfg2, now=400.0 + i) for i in range(3)]
chk("8 speed_note_finish records on a wrong-typed file (no TypeError swallowed)", (ev[-1] is not None, len(q.speed_state_load()["jobs"])), (True, 3))

# ======================= review round 2 =======================
# probes P1-P6 and badlevel come from the independent review (~/review-sms2/probe.py, badlevel.py)
LOCAL2 = "http://198.51.100.1:8080"
q._darkbloom_url = lambda: LOCAL2
q._extra_lane_route = lambda url: ROUTE if url == PEER_URL else None
_LN[LOCAL2] = "studio-db"; _LN[PEER_URL] = "studio-db-peerx"
q._lane_name = lambda u: _LN.get(u, u)
q._darkbloom_model_config = lambda m: {}
q.kv_bytes_per_token = lambda c: 20480
ROUTE["api_key"] = "k"
def mklog2(tps, tag="x"):
    f = Path(HOME) / f"r2-{tag}-{tps}-{time.time_ns()}.txt"
    f.write_text(f"[worker] iteration 1/9 generated {int(tps)} tokens in 1.0s ({tps} tok/s)\n")
    return str(f)
def SSp(mac, level=3):
    return {"keys": {q.speed_key(mac, M): {"base": [100.0] * 3, "level": level, "good": 0, "hold_until": 0}}, "events": [], "jobs": {}}
cfg3 = dict(q.SLOT_CONFIG_DEFAULT, same_model_slots=3)
tr = time.time()
cand = {"id": "c1", "model": M, "num_ctx": 8192, "status": "pending"}

# P1: extra lane, 1 in-flight request that may be paid, one of ours running: a second job waits like a first one
q._XL["obs"]["peerx"] = {"at": tr - 5, "ok": True, "loaded": [M],
                         "status": {"unfinished": 1, "usable_gb": 40.0, "default_cap": 4, "warm": [M], "served": 5, "daemon_running": True}}
q._XL["paid_at"].pop("peerx", None)
chk("P1 extra lane: a first job waits on unfinished > 0", "unfinished" in (q.extra_lane_launch_wait(PEER_URL, now=tr, job=cand) or ""), True)
chk("P1 extra lane: the second job waits identically (nothing subtracted)", q.extra_lane_launch_wait(PEER_URL, now=tr, job=cand),
    q.extra_lane_launch_wait(PEER_URL, now=tr, job=cand))
chk("P1 extra_lane_launch_wait takes no `ours`", "ours" in inspect.signature(q.extra_lane_launch_wait).parameters, False)
# the paid cooldown stays active when the served counter moves while one of ours runs
q._XL["obs"]["peerx"]["status"].update(unfinished=0, served=9)
q._XL["paid_at"]["peerx"] = tr - 5
chk("P1 paid cooldown active", "paid requests served" in (q.extra_lane_launch_wait(PEER_URL, now=tr, job=cand) or ""), True)
q._XL["paid_at"].pop("peerx", None)

# P2: cap. 3 unfinished (may be all fleet) + our 2 running, cap 4 -> third denied
q._XL["obs"]["local"] = {"at": tr - 2, "ok": True, "loaded": [M], "status": {"unfinished": 3, "usable_gb": 40.0, "default_cap": 4}}
two2 = [{"id": f"l{i}", "model": M, "status": "running", "lane": "studio-db", "launched_epoch": tr - 300, "num_ctx": 8192, "log_path": mklog2(97.0)} for i in range(2)]
ok_, why_ = q.same_model_overlap_step(cand, LOCAL2, "studio-db", two2, cfg3, q.new_overlap_tick(), now=tr, speed_state=SSp("local"))
chk("P2 cap: 3 unfinished + our 2 running, cap 4 -> denied", (ok_, "serving cap" in why_), (False, True))
q._XL["obs"]["local"]["status"]["unfinished"] = 0
ok_, why_ = q.same_model_overlap_step(cand, LOCAL2, "studio-db", two2, cfg3, q.new_overlap_tick(), now=tr, speed_state=SSp("local"))
chk("P2 control: 0 unfinished + our 2 + 1 = 3 <= 4 admitted", ok_, True)

# P3: memory. 15 GB usable, our running job needs 11.75 GB (between calls), candidate 11.75 + 3 reserve
q._XL["obs"]["local"] = {"at": tr - 2, "ok": True, "loaded": [M], "status": {"unfinished": 0, "usable_gb": 15.0, "default_cap": 4}}
one2 = [{"id": "m0", "model": M, "status": "running", "lane": "studio-db", "launched_epoch": tr - 300, "num_ctx": 8192, "need_gb": 11.75, "log_path": mklog2(97.0)}]
q.kv_bytes_per_token = lambda c: int(11.75e9 / 8192)
ok_, why_ = q.same_model_overlap_step(cand, LOCAL2, "studio-db", one2, cfg3, q.new_overlap_tick(), now=tr, speed_state=SSp("local"))
chk("P3 memory: 15 GB usable, running job 11.75 GB, candidate 11.75+3 -> denied", (ok_, "usable" in why_), (False, True))

# P4: a status cached from BEFORE our launch is stamped after it by local_lane_tick: the own job is still counted
calls = []
def fake_cli():
    calls.append(1)
    return ("darkbloom 1.2.3\nDaemon: running\n0 unfinished requests\nLive load memory: 15.0 GB usable\nServing concurrency: operator cap 4\n")
q._darkbloom_status_cli = fake_cli
q._darkbloom_loaded_ids = lambda: [M]
q._DARKBLOOM_STATUS_CACHE.clear()
t00 = time.time()
q.darkbloom_status(t00)
q.local_lane_tick(t00 + 3)
job_l = [{"id": "s0", "model": M, "status": "running", "lane": "studio-db", "launched_epoch": t00 + 1, "num_ctx": 8192, "need_gb": 11.75, "log_path": mklog2(97.0)}]
ok_, why_ = q.same_model_overlap_step(cand, LOCAL2, "studio-db", job_l, cfg3, q.new_overlap_tick(), now=t00 + 3, speed_state=SSp("local"))
chk("P4 local: status read before our launch, stamped after it -> own job still counted, denied", (len(calls), q._XL["obs"]["local"]["at"] > t00 + 1, ok_), (1, True, False))
q.kv_bytes_per_token = lambda c: 20480
chk("own_counted logic is gone", ("own_counted" in inspect.getsource(q), "probe taken after" in inspect.getsource(q.lane_same_model_gate)), (False, False))

# P5: starvation. A higher-priority job that may not overlap (runner job) on the SAME resident model must get the lane
q._XL["obs"]["local"] = {"at": time.time(), "ok": True, "loaded": [M], "status": {"unfinished": 0, "usable_gb": 40.0, "default_cap": 4}}
def sim5(c, ticks=4, bmodel=M, bextra=None, loaded=None):
    q._XL["obs"]["local"] = {"at": time.time(), "ok": True, "loaded": loaded or [M], "status": {"unfinished": 0, "usable_gb": 40.0, "default_cap": 4}}
    A1 = {"id": "A1", "model": M, "num_ctx": 8192, "status": "running", "lane": "studio-db", "launched_epoch": time.time() - 99, "log_path": mklog2(97.0)}
    B = dict({"id": "B", "model": bmodel, "num_ctx": 8192, "status": "pending", "runner": "/x/mini-swe-runner.py"}, **(bextra or {}))
    As = [{"id": f"A{i}", "model": M, "num_ctx": 8192, "status": "pending"} for i in range(2, 2 + ticks + 2)]
    jobs = [A1, B] + As
    order = [B] + As
    hist = []
    for t in range(ticks):
        if t:
            [x for x in jobs if x["status"] == "running"][0]["status"] = "done"
        tk, launched = q.new_overlap_tick(), []
        for j in [x for x in order if x["status"] == "pending"]:
            urls = q.lanes_idle_first(j, [LOCAL2], jobs, c)
            chosen = None
            for u in urls:
                here = [x for x in jobs if x["status"] == "running" and x.get("lane") == "studio-db"]
                if not here:
                    chosen = u; break
                if q.same_model_busy_candidate(j, u, "studio-db", jobs, c) and q.same_model_overlap_step(j, u, "studio-db", jobs, c, tk, speed_state=SSp("local"))[0]:
                    chosen = u; break
            if chosen is None:
                q.note_drain_need(j, urls, jobs, c, tk)
            else:
                j.update(status="running", lane="studio-db", launched_epoch=time.time(), log_path=mklog2(97.0)); launched.append(j["id"])
        hist.append(launched)
    return hist, B["status"]
h5, b5 = sim5(cfg3)
chk("P5 starvation: a higher-priority same-model runner job gets the lane (not left pending while overlaps refill it)", b5 != "pending", True)
chk("P5 B launches as soon as the lane is empty, no A job overlapped before it", (h5[0], "B" in h5[1]), ([], True))
h5o, b5o = sim5(dict(cfg3, same_model_slots=1))
chk("P5 control: slots=1 behaves the same for B", b5o != "pending", True)

# P6: a refused job whose different model IS resident also drains the lane
M2c = "mlx-community/other-model-4bit"
tk6 = q.new_overlap_tick()
A1_ = {"id": "A1", "model": M, "status": "running", "lane": "studio-db", "launched_epoch": time.time() - 99, "log_path": mklog2(97.0)}
q._XL["obs"]["local"]["loaded"] = [M, M2c]
q.note_drain_need({"id": "G", "model": M2c, "num_ctx": 8192, "status": "pending"}, [LOCAL2], [A1_], cfg3, tk6)
chk("P6 drain for a higher-priority job whose different model is resident", "studio-db" in tk6["drain"], True)
tk6 = q.new_overlap_tick()
q.note_drain_need({"id": "G", "model": M, "status": "pending"}, [LOCAL2], [dict(A1_, status="done")], cfg3, tk6)
chk("P6 no drain on an idle lane (first claims are never blocked)", tk6["drain"], set())
tk6 = q.new_overlap_tick()
q.note_drain_need({"id": "G", "model": M, "status": "pending"}, [LOCAL2], [A1_], dict(cfg3, same_model_slots=1), tk6)
chk("P6 no drain when same_model_slots=1", tk6["drain"], set())
chk("P6 the Mac-router wait path drains only the lanes of the Mac its plan names",
    ("note_drain_need(job, mr_wait_lanes(_mr_note)" in inspect.getsource(q.cmd_run), "_lanes_pre_mr" in inspect.getsource(q.cmd_run)), (True, False))

# 3. speed guard: rolling rate over the last N calls, not the latest call
def lg(calls_):
    f = Path(HOME) / f"roll-{time.time_ns()}.txt"
    f.write_text("".join(f"[worker] generated {t} tokens in {x}s ({t / x:.1f} tok/s)\n" for t, x in calls_))
    return str(f)
chk("3 rolling rate = sum(tokens)/sum(seconds) over the last 5 calls", round(q.parse_live_tokps(open(lg([(1000, 10.0)] * 4 + [(50, 5.0)])).read()), 2), round((4000 + 50) / (40 + 5.0), 2))
chk("3 only the last 5 calls count", round(q.parse_live_tokps(open(lg([(10, 10.0)] + [(100, 1.0)] * 5)).read()), 2), 100.0)
chk("3 no call -> None", q.parse_live_tokps("nothing"), None)
shortcall = [{"id": "r1", "model": M, "status": "running", "log_path": lg([(1000, 10.0)] * 4 + [(10, 1.0)])}]   # latest call 10 tok/s alone
q._XL["obs"]["peerx"] = {"at": time.time(), "ok": True, "loaded": [M], "status": {"unfinished": 0, "usable_gb": 40.0, "default_cap": 4}}
chk("3 one short-output call does not falsely deny (rolling ~99 tok/s vs solo 100)", q.lane_same_model_gate(job, "studio-db-peerx", "peerx", shortcall, cfg3, speed_state=SSp("peerx"))[0], True)
slowall = [{"id": "r1", "model": M, "status": "running", "log_path": lg([(500, 10.0)] * 5)}]
chk("3 a genuinely slow job (50 tok/s over 5 calls) still denies", q.lane_same_model_gate(job, "studio-db-peerx", "peerx", slowall, cfg3, speed_state=SSp("peerx"))[0], False)

# 4. speed_note_finish on every terminal exit with a USAGE SUMMARY (not only exit 0)
cs = inspect.getsource(q.cmd_run)
chk("4 speed_note_finish is called once, after the status chain, for done/done_unconverged/failed",
    (cs.count("speed_note_finish(job, lane_url)"), 'if job.get("status") in ("done", "done_unconverged", "failed"):\n                    speed_note_finish' in cs), (1, True))
chk("4 a failed job with a usage line records", (lambda j: (q.speed_note_finish(dict(j, status="failed"), LOCAL, cfg2, now=500.0) is not None or "fail1" in q.speed_state_load()["jobs"]))(done_job("fail1", {"1": 100})), True)

# 5. badlevel: an invalid level / good / hold_until resets the state instead of denying forever
for bad_rec in ({"base": [100, 100, 100], "level": "x", "good": 0, "hold_until": 0},
                {"base": [100, 100, 100], "level": 3, "good": "y", "hold_until": 0},
                {"base": [100, 100, 100], "level": 3, "good": 0, "hold_until": "z"},
                {"base": [100, 100, 100], "level": None, "good": 0, "hold_until": 0},
                {"base": [100, "q", 100], "level": 2, "good": 0, "hold_until": 0}):
    badp = Path(HOME) / "badrec.json"
    badp.write_text(json.dumps({"keys": {"k": bad_rec}, "events": [], "jobs": {}}))
    with contextlib.redirect_stderr(io.StringIO()):
        chk(f"5 invalid record {bad_rec} resets to empty", q.speed_state_load(badp), {"keys": {}, "events": [], "jobs": {}})
badp.write_text(json.dumps({"keys": {"k": {"base": [100] * 3, "level": 3, "good": 1, "hold_until": 12.5}}, "events": [], "jobs": {}}))
chk("5 a valid record is kept", q.speed_state_load(badp)["keys"]["k"]["level"], 3)
# badlevel.py end to end: a bad level on disk, a finishing job: state reset, job recorded, level sane
bp = q.slot_speed_path()
bp.write_text(json.dumps({"keys": {q.speed_key("local", M): {"base": [100, 100, 100], "level": "x", "good": 0, "hold_until": 0}}, "events": [], "jobs": {}}))
lgb = Path(HOME) / "bl.txt"; lgb.write_text("[worker] USAGE SUMMARY: prompt_tokens=1 completion_tokens=1 tok_s=50.0 decode_tok_s=n/a calls=1\n")
bj = {"id": "bj1", "model": M, "lane": "studio-db", "log_path": str(lgb), "lane_conc_secs": {"2": 100.0}, "lane_conc_n": 2, "lane_conc_at": time.time() - 1}
with contextlib.redirect_stderr(io.StringIO()):
    q.speed_note_finish(bj, LOCAL, dict(q.SLOT_CONFIG_DEFAULT, same_model_slots=3))
dd = json.loads(bp.read_text())
chk("5 badlevel.py: the invalid state was reset (job recorded, level not 'x')", ("bj1" in dd["jobs"], dd["keys"].get(q.speed_key("local", M), {}).get("level") != "x"), (True, True))
bp.write_text(json.dumps({"keys": {q.speed_key("local", M): {"base": [100, 100, 100], "level": "x", "good": 0, "hold_until": 0}}, "events": [], "jobs": {}}))
with contextlib.redirect_stderr(io.StringIO()):
    chk("5 a gate read of an invalid state does not deny forever (reset, then 'no baseline' only)", "check error" in q.lane_same_model_gate(cand, "studio-db", "local", [], cfg3)[1], False)

# 6. lane_conc_step at launch cannot fail the launch
chk("6 lane_conc_step at launch is wrapped in try/except with a logged warning",
    'except Exception as _lce:' in cs and "lane_conc_step failed at launch" in cs, True)

# ======================= review round 3 =======================
# --- R3-1. a same-model overlap needs the model KNOWN still loaded
chk("R3-1 pure: same model, residency unknown -> deny", d(resident=None)[0], False)
chk("R3-1 pure: same model, empty residency list -> deny", d(resident=set())[0], False)
chk("R3-1 pure: same model, listed resident -> allow", d(resident={M.lower()})[0], True)
chk("R3-1 pure: same model, another model listed -> deny", d(resident={"other"})[0], False)
r1run = lambda: mine(time.time() - 10)
obs(time.time(), 1)
chk("R3-1 gate control: model listed loaded admits", q.lane_same_model_gate(job, "studio-db-peerx", "peerx", r1run(), cfg3, speed_state=SSp("peerx"))[0], True)
q._XL["obs"]["peerx"]["loaded"] = []; q._XL["obs"]["peerx"]["status"].pop("warm", None)
g = q.lane_same_model_gate(job, "studio-db-peerx", "peerx", r1run(), cfg3, speed_state=SSp("peerx"))
chk("R3-1 gate: no loaded list and no warm list -> deny, residency named", (g[0], "resident" in g[1]), (False, True))
q._XL["obs"]["peerx"]["loaded"] = ["mlx-community/something-else"]
chk("R3-1 gate: loaded list without the model -> deny", q.lane_same_model_gate(job, "studio-db-peerx", "peerx", r1run(), cfg3, speed_state=SSp("peerx"))[0], False)

# --- R3-5. an unknown serving cap denies the overlap (single-job display still says 4)
chk("R3-5 pure: neither concurrency nor default_cap -> deny", d(st={"unfinished": 0, "usable_gb": 30.0})[0], False)
g = d(st={"unfinished": 0, "usable_gb": 30.0})
chk("R3-5 reason names the unknown cap", "cap unknown" in g[1], True)
chk("R3-5 per-model concurrency alone is a stated cap -> allow", d(st={"unfinished": 0, "usable_gb": 30.0, "concurrency": {M.lower(): 2}})[0], True)
chk("R3-5 default_cap alone is a stated cap -> allow", d(st={"unfinished": 0, "usable_gb": 30.0, "default_cap": 2})[0], True)
chk("R3-5 display cap for a single job is unchanged (4)", q.darkbloom_slot_cap({"unfinished": 0}, M), 4)

# --- R3-2. escalating hold: a Mac whose pairs always run at 60% of solo forms only a handful of slow pairs a day
S2 = {"keys": {}, "events": [], "jobs": {}}
KS = q.speed_key("peerz", M)
cfgs = dict(cfg2, speed_cooldown_min=30.0)
for i in range(3):
    q.speed_record_finish(S2, "peerz", M, f"b{i}", 100.0, 1, 100.0 + i, cfgs, label="peerz")
S2["keys"][KS]["level"] = 1
pairs, jid, holds = 0, 0, []
for step in range(24 * 12):                                  # 24 h in 5-minute steps, a job finishes every step
    now_s = 1000.0 + step * 300
    jid += 1
    if q.speed_level(S2["keys"][KS]) >= 2:                   # level 2: the gate would form a pair
        pairs += 1
        before = S2["keys"][KS].get("hold_until", 0)
        q.speed_record_finish(S2, "peerz", M, f"pa{jid}", 60.0, 2, now_s, cfgs, label="peerz")
        q.speed_record_finish(S2, "peerz", M, f"pb{jid}", 60.0, 2, now_s + 1, cfgs, label="peerz")   # the pair's second slow job
        holds.append(round((S2["keys"][KS]["hold_until"] - now_s) / 60))
    else:
        q.speed_record_finish(S2, "peerz", M, f"s{jid}", 100.0, 1, now_s, cfgs, label="peerz")
chk("R3-2 24 h of pairs at 60% of solo: at most 6 slow pairs (was ~36)", pairs <= 6, True)
chk("R3-2 the holds double (30, 60, 120, 240, ... min) and each pair counts once", holds[:4], [30, 60, 120, 240])
print(f"     R3-2 slow pairs in 24 h: {pairs}, holds (min): {holds}")
S2["keys"][KS]["drops"] = {"2": 20}
q.speed_record_finish(S2, "peerz", M, "cap", 60.0, 2, 10 ** 6, cfgs, label="peerz")
chk("R3-2 the hold is capped at 24 h", round((S2["keys"][KS]["hold_until"] - 10 ** 6) / 3600), 24)
# a solo job at level 1 is not evidence for level 2; a GOOD pair at level 2 ends the streak
S2["keys"][KS].update(level=1, good=0, hold_until=0, drops={"2": 3})
q.speed_record_finish(S2, "peerz", M, "solo-a", 100.0, 1, 2 * 10 ** 6, cfgs, label="peerz")
chk("R3-2 a good solo job at level 1 does not reset the drop streak", S2["keys"][KS]["drops"], {"2": 3})
S2["keys"][KS].update(level=2)
q.speed_record_finish(S2, "peerz", M, "pair-good", 99.0, 2, 2 * 10 ** 6 + 5, cfgs, label="peerz")
chk("R4-3 one good pair does not reset the streak", S2["keys"][KS]["drops"], {"2": 3})
S2["keys"][KS]["good"] = -10          # keep this check about the streak, not the climb
for _i in range(2):
    q.speed_record_finish(S2, "peerz", M, f"pair-good{_i}", 99.0, 2, 2 * 10 ** 6 + 6 + _i, cfgs, label="peerz")
chk("R3-2 SLOT_DROPS_CLEAR_K good pairs in a row at level 2 reset it", S2["keys"][KS]["drops"], {})
S2["keys"][KS].update(level=2, hold_until=0, drops={"2": 2})
q.speed_record_finish(S2, "peerz", M, "pair-bad", 50.0, 2, 3 * 10 ** 6, cfgs, label="peerz")
chk("R3-2 the next slow pair after a streak of 2 holds 2 h", round((S2["keys"][KS]["hold_until"] - 3 * 10 ** 6) / 60), 120)
bp2 = Path(HOME) / "drops-bad.json"
bp2.write_text(json.dumps({"keys": {KS: {"base": [1, 2, 3], "level": 1, "drops": [1]}}, "events": [], "jobs": {}}))
with contextlib.redirect_stderr(io.StringIO()):
    chk("R3-2 a state with a malformed drops field is reset, not trusted", q.speed_state_load(bp2)["keys"], {})

# --- R3-3 / R3-4. drain: prompt jobs drain the lanes they can use; only lanes the job could take when idle
LANE_LOCAL, LANE_X = LOCAL2, PEER_URL
q._extra_lane_route = lambda url: ROUTE if url == PEER_URL else None
q.prompt_db_lane_wait = lambda now=None: None
_REAL_XL_APPROVE = q._xl_approve_model
q._xl_approve_model = lambda job_, url: M
PJ = lambda i="p": {"id": i, "model": None, "host_pref": q.PROMPT_HOST_PREF, "runner": "/x/" + q.PROMPT_RUNNER_NAME,
                    "num_ctx": 8192, "status": "pending"}
def busy_world():
    return [{"id": "Rl", "model": M, "status": "running", "lane": "studio-db", "launched_epoch": time.time() - 99, "log_path": mklog2(97.0)},
            {"id": "Rx", "model": M, "status": "running", "lane": "studio-db-peerx", "launched_epoch": time.time() - 99, "log_path": mklog2(97.0)}]
tkd = q.new_overlap_tick()
q.note_drain_need(PJ(), [LANE_LOCAL, LANE_X], busy_world(), cfg3, tkd)
chk("R3-3 a waiting prompt job drains the busy Darkbloom lanes it can use", tkd["drain"], {"studio-db", "studio-db-peerx"})
q.prompt_db_lane_wait = lambda now=None: "darkbloom: no loaded model known"
tkd = q.new_overlap_tick()
q.note_drain_need(PJ(), [LANE_LOCAL, LANE_X], busy_world(), cfg3, tkd)
chk("R3-4 a prompt job the local lane refuses (no loaded model) does not drain it, the peer still drains", tkd["drain"], {"studio-db-peerx"})
q.prompt_db_lane_wait = lambda now=None: None
q._xl_approve_model = lambda job_, url: None            # private row on a peer without private_ok / model not accepted
tkd = q.new_overlap_tick()
q.note_drain_need(PJ(), [LANE_LOCAL, LANE_X], busy_world(), cfg3, tkd)
chk("R3-4 a lane that refuses the job even when idle (private_ok, model) is not drained", tkd["drain"], {"studio-db"})
tkd = q.new_overlap_tick()
q.note_drain_need(dict(cand, id="n"), [LANE_LOCAL, LANE_X], busy_world(), cfg3, tkd)
chk("R3-4 the same for an ordinary job", tkd["drain"], {"studio-db"})
q._xl_approve_model = lambda job_, url: M
tkd = q.new_overlap_tick()
q.note_drain_need(dict(cand, id="n"), [LANE_LOCAL], busy_world(), cfg3, tkd)
chk("R3-4 only the lanes passed are considered", tkd["drain"], {"studio-db"})

# R3-4 Mac-router wait: only the Mac its plan names
q._xl_enabled = lambda: ["peerx", "peery"]
q._xl_base = lambda n, i: {"peerx": PEER_URL, "peery": "http://203.0.113.77:8080"}[n]
wn = lambda mac: q.wait_note("mac-router-wait", "x", None, {"kind": "mac-router", "detail": "x", "mac": mac})
chk("R3-4 router wait naming an extra Mac drains that Mac's lane only", q.mr_wait_lanes(wn("peerx")), [PEER_URL])
chk("R3-4 router wait naming the local Mac", q.mr_wait_lanes(wn("local")), [LOCAL2])
chk("R3-4 router wait naming no Mac drains nothing", (q.mr_wait_lanes(wn(None)), q.mr_wait_lanes(None)), ([], []))
chk("R3-4 router wait naming an unknown Mac drains nothing", q.mr_wait_lanes(wn("nope")), [])
tkd = q.new_overlap_tick()
q.note_drain_need(cand, q.mr_wait_lanes(wn("peerx")), busy_world(), cfg3, tkd)
chk("R3-4 end to end: a router wait for peerx drains peerx, not the busy local lane", tkd["drain"], {"studio-db-peerx"})

# --- R4-1. the REAL _xl_approve_model: a router wait names a Mac that will try-load a model it does not run now
q._xl_approve_model = _REAL_XL_APPROVE
HJ = {"id": "H", "model": M2, "host_pref": "darkbloom", "num_ctx": 8192, "status": "pending"}     # not the model peerx runs (M)
chk("R4-1 control: the real approval says no for a model not on the lane", q._xl_approve_model(HJ, PEER_URL), None)
q._MR["go"].pop("H", None)
tkd = q.new_overlap_tick()
q.note_drain_need(HJ, [PEER_URL], busy_world(), cfg3, tkd)
chk("R4-1 control: without router_named nothing drains (the old miss)", tkd["drain"], set())
tkd = q.new_overlap_tick()
q.note_drain_need(HJ, q.mr_wait_lanes(wn("peerx")), busy_world(), cfg3, tkd, router_named=True)
chk("R4-1 a router wait naming peerx drains it for a model not yet on it (real approval code)", tkd["drain"], {"studio-db-peerx"})
chk("R4-1 lane_takes_job_when_idle router_named", q.lane_takes_job_when_idle(HJ, PEER_URL, router_named=True), True)
_ql = q._ql()
_pt, _ip = _ql.peer_takes_row, _ql.is_private_row
_ql.is_private_row = lambda j: True; _ql.peer_takes_row = lambda j, p: False
chk("R4-1 a private row on a peer without private_ok still does not drain", q.lane_takes_job_when_idle(HJ, PEER_URL, router_named=True), False)
_ql.peer_takes_row, _ql.is_private_row = _pt, _ip
chk("R4-1 the launch loop passes router_named", "router_named=True" in inspect.getsource(q.cmd_run), True)

# --- R4-2. REAL _mac_router_step with the only Mac in refusal backoff: the wait names no Mac but drains the refusing one
sys.path.insert(0, str(Path(q.__file__).resolve().parent if hasattr(q, "__file__") else Path(__file__).resolve().parent))
import queue_mac_router as _mrm
_mr_stubs = (q._mr_enabled, q._mr_eligible, q._mr_macs, q._mr_pin)
q._mr_enabled = lambda: True; q._mr_eligible = lambda j: True; q._mr_pin = lambda j: None
q._mr_macs = lambda j, now, state=None: [{"name": "peerx", "lane": "peerx", "fresh": True, "loaded": {M.lower()}, "budget_gb": 100,
                                          "takes_private": True, "busy": "2 jobs running"}]
_nw = 5000.0
with q._MR_LOCK:
    q._MR["refused"].clear(); q._MR["needs"].clear()
    _mrm.note_refusal(q._MR["refused"], "peerx", M2, _nw - 30, '{"error": {"message": "Provider capacity is temporarily unavailable"}}', None, q._MR["needs"])
_lanes, _note, _ = q._mac_router_step(dict(HJ), {"jobs": []}, [PEER_URL], now=_nw, post=lambda *a, **k: None, threaded=False)
chk("R4-2 the router waits (no lanes, a note)", (_lanes, _note is not None), ([], True))
chk("R4-2 the plan names no Mac", (_note["waiting_on"].get("mac")), None)
chk("R4-2 the wait drains the refusing Mac", q.mr_wait_lanes(_note), [PEER_URL])
tkd = q.new_overlap_tick()
q.note_drain_need(HJ, q.mr_wait_lanes(_note), busy_world(), cfg3, tkd, router_named=True)
chk("R4-2 and that Mac's lane drains", tkd["drain"], {"studio-db-peerx"})
chk("R4-2 mr_drain_macs picks refused and busy Macs only",
    q.mr_drain_macs({"a": "refused (x)", "b": "loaded but busy (2)", "c": "busy (1)", "d": "private row: peer needs private_ok", "e": "reserved for the x batch"}), ["a", "b", "c"])
with q._MR_LOCK:
    q._MR["refused"].clear(); q._MR["needs"].clear()
q._MR["go"].pop("H", None)
q._mr_enabled, q._mr_eligible, q._mr_macs, q._mr_pin = _mr_stubs

# R3-3 the launch loop's per-candidate lane step (lane_busy_decision, the helper cmd_run uses) driven through a pass:
# a chained same-model backlog + a waiting prompt job: the next finish frees the lane and the prompt job launches.
q._XL["obs"]["local"] = {"at": time.time(), "ok": True, "loaded": [M], "status": {"unfinished": 0, "usable_gb": 40.0, "default_cap": 4}}
def pass_(jobs, order, c=cfg3):
    """One cmd_run pass over the local lane: free -> first claim, busy -> lane_busy_decision, left pending -> drain."""
    tk, launched = q.new_overlap_tick(), []
    for j in [x for x in order if x["status"] == "pending"]:
        st_, _w = q.lane_busy_decision(j, LOCAL2, "studio-db", jobs, c, tk, speed_state=SSp("local"))
        if st_ in ("free", "grant"):
            j.update(status="running", lane="studio-db", launched_epoch=time.time(), log_path=mklog2(97.0)); launched.append(j["id"])
        else:
            q.note_drain_need(j, [LOCAL2], jobs, c, tk)
    return launched
Rl = {"id": "Rl", "model": M, "status": "running", "lane": "studio-db", "launched_epoch": time.time() - 99, "log_path": mklog2(97.0)}
pj = PJ("prompt")
bl = [{"id": f"b{i}", "model": M, "num_ctx": 8192, "status": "pending"} for i in range(3)]
jobs3 = [Rl, pj] + bl
chk("R3-3 chained backlog: with a prompt job waiting first, no same-model job overlaps", pass_(jobs3, [pj] + bl), [])
Rl["status"] = "done"
chk("R3-3 the next finish frees the lane and the prompt job launches (before the backlog)", pass_(jobs3, [pj] + bl), ["prompt"])
jobs3c = [dict(Rl, status="running")] + [dict(b, status="pending") for b in bl]
chk("R3-3 control: without the prompt job the backlog overlaps (the chain it would have kept alive)", pass_(jobs3c, jobs3c[1:]), ["b0"])
chk("R3-3 cmd_run uses lane_busy_decision on both lane paths and drains for prompt jobs too",
    (inspect.getsource(q.cmd_run).count("lane_busy_decision("), "_is_prompt_job(job) or _is_gpu_exclusive_job" in inspect.getsource(q.note_drain_need)), (2, False))

# --- R4-3. escalating hold vs one slow + one fine job per pair (REAL speed_record_finish)
def r4_pairs(order, steps=24 * 12):
    S = {"keys": {}, "events": [], "jobs": {}}
    K = q.speed_key("peerq", M)
    for i in range(3):
        q.speed_record_finish(S, "peerq", M, f"b{i}", 100.0, 1, 100.0 + i, cfgs, label="peerq")
    S["keys"][K]["level"] = 1
    pairs, holds = 0, []
    for step in range(steps):
        now_s = 1000.0 + step * 300
        if q.speed_level(S["keys"][K]) >= 2:
            pairs += 1
            for k, (tps, dt) in enumerate(order):
                q.speed_record_finish(S, "peerq", M, f"p{step}-{k}", tps, 2, now_s + dt, cfgs, label="peerq")
            holds.append(round((S["keys"][K]["hold_until"] - now_s) / 60))
        else:
            q.speed_record_finish(S, "peerq", M, f"s{step}", 100.0, 1, now_s, cfgs, label="peerq")
    return pairs, holds
for nm, order in (("slow then fine", [(85.0, 0), (95.0, 1)]), ("fine then slow", [(95.0, 0), (85.0, 1)])):
    pr, hl = r4_pairs(order)
    chk(f"R4-3 {nm} mate: holds still double", hl[:4], [30, 60, 120, 240])
    chk(f"R4-3 {nm} mate: at most 6 slow pairs a day", pr <= 6, True)
# a good job at another level than the current one leaves the streak alone
S3 = {"keys": {}, "events": [], "jobs": {}}
K3 = q.speed_key("peerr", M)
for i in range(3):
    q.speed_record_finish(S3, "peerr", M, f"b{i}", 100.0, 1, 100.0 + i, cfgs, label="peerr")
S3["keys"][K3].update(level=1, drops={"2": 2})
q.speed_record_finish(S3, "peerr", M, "g2", 99.0, 2, 10 ** 5, cfgs, label="peerr")     # conc 2 != level 1
chk("R4-3 a good sample in the conc != level branch leaves the streak", S3["keys"][K3]["drops"], {"2": 2})

# --- R4-4. a huge drops value: validated, never raises, the slow pair still drops the level
bigp = Path(HOME) / "drops-big.json"
S4 = {"keys": {}, "events": [], "jobs": {}}
K4 = q.speed_key("peerw", M)
for i in range(3):
    q.speed_record_finish(S4, "peerw", M, f"b{i}", 100.0, 1, 100.0 + i, cfgs, label="peerw")
S4["keys"][K4].update(level=2, drops={"2": 5000}, hold_until=0)
bigp.write_text(json.dumps(S4))
with contextlib.redirect_stderr(io.StringIO()):
    chk("R4-4 a drops count above the cap is rejected at load", q.speed_state_load(bigp)["keys"], {})
S4["keys"][K4]["drops"] = {"2": q.SLOT_DROPS_MAX}
bigp.write_text(json.dumps(S4))
L4 = q.speed_state_load(bigp)
chk("R4-4 a count at the cap is accepted", K4 in L4["keys"], True)
ev4 = q.speed_record_finish(L4, "peerw", M, "slow", 50.0, 2, 10 ** 6, cfgs, label="peerw")
chk("R4-4 the slow pair at the cap drops the level, no exception, hold at 24 h", (ev4 is not None, L4["keys"][K4]["level"], round((L4["keys"][K4]["hold_until"] - 10 ** 6) / 3600)), (True, 1, 24))
chk("R4-4 the stored count never passes the cap", L4["keys"][K4]["drops"]["2"] <= q.SLOT_DROPS_MAX, True)

print("SAME_MODEL_SLOTS_OK" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
