#!/usr/bin/env python3
"""Queue integration of the cluster lease: mode off changes nothing; mode on holds a pair-only job until the pair
serves, then routes it to the leader API with --api openai, the pair's model and the pair's key in the worker env.
Prints CLUSTER_LANE_OK. Needs PyYAML and python >= 3.12 (like the other queue tests)."""
import inspect
import os, sys, tempfile
from importlib.machinery import SourceFileLoader
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
home = tempfile.mkdtemp(prefix="qcl-")
os.environ["BPAIR_HOME"] = home
os.environ["BPAIR_CONFIG"] = home + "/none.json"
os.environ.pop("QUEUE_CLUSTER_CONTROL", None)
os.environ.pop("DARKBLOOM_BASE_URL", None)
q = SourceFileLoader("q_cluster_lane", str(HERE / "ollama-queue.py")).load_module()
import bloom_pair as bp
import cluster_lease as cl
fails = 0


def chk(name, cond, detail=""):
    global fails
    print(("ok   - " if cond else "FAIL - ") + name + ("" if cond else f": {detail!r}"))
    fails += 0 if cond else 1


tf = tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False)
tf.write("task"); tf.close()
M = "nvidia/nvidia-nemotron-3.5-super"
job = {"id": "x", "model": M, "cwd": "/tmp", "task_file": tf.name, "num_ctx": 8192, "host_pref": "auto",
       "api": "ollama", "verify": "true", "status": "pending"}
q._darkbloom_record = lambda: {"api_key": "local-k", "base_url": "http://127.0.0.1:8000/v1"}
cl._CACHE["ids"] = {M}
w = q.worker()

before = q._candidate_lanes(job, w)
chk("mode off: lanes are the normal Darkbloom lane", before == ["http://127.0.0.1:8000"], before)
cmd = q._build_cmd(job, before[0])
chk("mode off: no cluster env, model as before", cmd[cmd.index("--model") + 1] != "cluster-x")

os.environ["QUEUE_CLUSTER_CONTROL"] = "shadow"
chk("shadow: lanes unchanged", q._candidate_lanes(job, w) == before)
os.environ["QUEUE_CLUSTER_CONTROL"] = "on"
chk("on, pair not up: the job holds (no lane)", q._candidate_lanes(job, w) == [])
other = dict(job, model="qwen3.5-9b")
chk("on: a normal job is unaffected", q._candidate_lanes(other, w) == ["http://127.0.0.1:8000"])
bp.state_save({"phase": "big", "since": 1})
bp.api_save({"base_url": "http://203.0.113.193:8001/v1", "api_key": "pair-k", "model": M})
lanes = q._candidate_lanes(job, w)
chk("on, pair up: routed to the leader API", lanes == ["http://203.0.113.193:8001"], lanes)
cmd = q._build_cmd(job, lanes[0])
chk("worker gets --host leader, --api openai, the pair's model",
    cmd[cmd.index("--host") + 1] == "http://203.0.113.193:8001" and cmd[cmd.index("--api") + 1] == "openai"
    and cmd[cmd.index("--model") + 1] == M, cmd)
chk("_cluster_lane gives the key for the env", q._cluster_lane(lanes[0])["api_key"] == "pair-k")
chk("normal lane is not a cluster lane", q._cluster_lane("http://127.0.0.1:8000") is None)
chk("hook is a no-op when off", (os.environ.update(QUEUE_CLUSTER_CONTROL="off") or True) and q.cluster_lease_hook({"jobs": [job]}, 1.0) is None)

# ---- container: QUEUE_AGENT_URL set, the lease is decided on the Mac and read from the agent's /v1/cluster-endpoint
os.environ.pop("QUEUE_CLUSTER_CONTROL", None)          # the container has no mode file or env: the answer carries it
os.environ["QUEUE_AGENT_URL"] = "http://agent.invalid:7691"
ANS = {"v": None}
calls = []
def fake_get(path, timeout=3.0, text=False):
    calls.append(path)
    return ANS["v"]
q.queue_config.agent_get = fake_get
def fresh(ans):
    ANS["v"] = ans; q._CL_EP.update(at=0.0); calls.clear()
EP = lambda **k: {"mode": "on", "serving": False, "models": [M], "routes": {}, "serves": None, "base": "http://192.0.2.20:8801", **k}
fresh(EP())
chk("container, mode on, pair down: pair-only holds", q._cluster_held(M) and q._candidate_lanes(job, w) == [])
chk("container: normal job untouched", not q._cluster_held("qwen3.5-9b") and q._candidate_lanes(other, w) == ["http://127.0.0.1:8000"])
chk("container: asked the agent once (cached)", calls.count("/v1/cluster-endpoint") == 1, calls)
fresh(EP(serving=True, routes={M: {"model": "alias"}}, serves="dir"))
lanes = q._candidate_lanes(job, w)
chk("container, pair serving: routed to the relay base", lanes == ["http://192.0.2.20:8801"], lanes)
cl_route = q._cluster_lane(lanes[0])
chk("container: lane route has alias, empty key", cl_route == {"base": "http://192.0.2.20:8801", "api_key": "", "model": "alias"}, cl_route)
chk("container: other url is not the cluster lane", q._cluster_lane("http://127.0.0.1:8000") is None)
fresh(EP(serving=True, routes={M: {"model": "alias"}}, base=None))
chk("container: serving but no relay base -> held, not routed", q._cluster_held(M) and q._cluster_route(M) is None)
fresh(EP(mode="shadow"))
chk("container: shadow -> nothing held or routed", not q._cluster_held(M) and q._candidate_lanes(job, w) == ["http://127.0.0.1:8000"])
fresh(EP(mode="off"))
chk("container: off -> unchanged", not q._cluster_held(M))
# window tail: the answer's tail flag holds a pending pair-only job (no lane), a running lane keeps its route
fresh(EP(serving=True, routes={M: {"model": "alias"}}, tail=True))
chk("container, tail: pending pair-only job held, no lane", q._cluster_held(M) and q._candidate_lanes(job, w) == [])
chk("container, tail: the route itself is kept (a running job keeps its lane)", q._cluster_route(M) == {"base": "http://192.0.2.20:8801", "api_key": "", "model": "alias"})
chk("container, tail: a normal job is untouched", not q._cluster_held("qwen3.5-9b") and q._candidate_lanes(other, w) == ["http://127.0.0.1:8000"])
fresh(EP(serving=True, routes={M: {"model": "alias"}}, tail=False))
chk("container, no tail: routed as before", not q._cluster_held(M) and q._candidate_lanes(job, w) == ["http://192.0.2.20:8801"])
# agent goes away after an on answer: pair-only jobs wait (with the agent note), normal jobs unchanged, nothing fails
fresh(EP(serving=True, routes={M: {"model": "alias"}}))
q._cluster_held(M)
ANS["v"] = None; q._CL_EP["at"] = 0.0
chk("agent down: pair-only job holds, no route", q._cluster_held(M) and q._cluster_route(M) is None and q._candidate_lanes(job, w) == [])
chk("agent down: wait note, not a failure", q._cluster_wait_why()["code"] == "cluster-agent" and job["status"] == "pending")
chk("agent down: normal job untouched", not q._cluster_held("qwen3.5-9b") and q._candidate_lanes(other, w) == ["http://127.0.0.1:8000"])
# under the state lock the cache is only read: the daemon loop must fetch it before taking the lock
q._CL_EP.update(at=0.0, ans=None, ok=False); ANS["v"] = EP(serving=True, routes={M: {"model": "alias"}}); calls.clear()
q._STATE_LOCK_DEPTH += 1          # as _Locked() marks it, without touching the real lock file
q.cluster_lease_hook({"jobs": [job]}, 1.0)
q._STATE_LOCK_DEPTH -= 1
chk("under the lock: agent not asked", "/v1/cluster-endpoint" not in calls, calls)
_src = inspect.getsource(q.cmd_run)
_loop_lock = _src.find("with _Locked() as lock:", _src.find("_plan_tick()"))   # the per-tick lock, not the startup one
chk("daemon loop fetches the cluster answer before the lock", 0 <= _src.find("_cluster_ep()") < _loop_lock, (_src.find("_cluster_ep()"), _loop_lock))
# the cluster is next: nothing new starts on the Macs, other lanes carry on
mac = q._candidate_lanes(other, w)
fresh(EP(next=True))
chk("cluster next: a normal job for the Macs waits, one for Unraid does not", q._cluster_next(mac) and not q._cluster_next(["http://192.0.2.9:11434"]) and not q._cluster_next([]))
fresh(EP())
chk("cluster not next: nothing waits", not q._cluster_next(mac))
chk("the launch loop asks it", "_cluster_next(_lanes_try)" in _src)
# never answered at all: nothing known, nothing held
ANS["v"] = None
q._CL_EP.update(at=0.0, ans=None, ok=False)
chk("agent never answered: nothing held", not q._cluster_held(M))
os.environ["QUEUE_CLUSTER_CONTROL"] = "off"
fresh(EP(serving=True))
chk("env kill switch off in the container: agent not asked", not q._cluster_held(M) and "/v1/cluster-endpoint" not in calls)
# the hook only refreshes the cache and never runs the lease here
os.environ.pop("QUEUE_CLUSTER_CONTROL")
fresh(EP())
chk("container hook returns None and refreshes the answer", q.cluster_lease_hook({"jobs": [job]}, 1.0) is None and calls.count("/v1/cluster-endpoint") == 1)
print("CLUSTER_LANE_OK" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
