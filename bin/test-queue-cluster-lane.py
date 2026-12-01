#!/usr/bin/env python3
"""Queue integration of the cluster lease: mode off changes nothing; mode on holds a pair-only job until the pair
serves, then routes it to the leader API with --api openai, the pair's model and the pair's key in the worker env.
Prints CLUSTER_LANE_OK. Needs PyYAML and python >= 3.12 (like the other queue tests)."""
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
print("CLUSTER_LANE_OK" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
