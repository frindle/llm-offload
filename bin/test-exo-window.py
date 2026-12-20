#!/usr/bin/env python3
"""exo_window(): None without an exo state file, node/layer/status/busy summary from a synthetic exo /state,
error when the API is down, nothing sensitive in the output. Prints EXO_WINDOW_OK."""
import json, os, sys, tempfile, threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
home = tempfile.mkdtemp(prefix="qexo-")
os.environ.update(BPAIR_HOME=home, BPAIR_CONFIG=home + "/none.json")
import cluster_lease as cl
fails = 0
def chk(n, c, d=""):
    global fails
    print(("ok   - " if c else "FAIL - ") + n + ("" if c else f": {d!r}")); fails += 0 if c else 1

def shard(a, b): return {"PipelineShardMetadata": {"startLayer": a, "endLayer": b, "nLayers": 45}}
STATE = {
    "instances": {"inst-1": {"MlxRingInstance": {"shardAssignments": {
        "modelId": "org/Fake-Model-MLX-4bit",
        "nodeToRunner": {"node-aaa": "run-1", "node-bbb": "run-2", "node-ccc": "run-3"},
        "runnerToShard": {"run-1": shard(0, 17), "run-2": shard(17, 34), "run-3": shard(34, 45)}},
        "hostsByNode": {"node-aaa": [{"ip": "192.0.2.10"}]}}}},
    "runners": {"run-1": {"RunnerReady": {}}, "run-2": {"RunnerReady": {}}, "run-3": {"RunnerWarmingUp": {}}},
    "tasks": {"t1": {"StartWarmup": {"taskStatus": "Running"}}, "t2": {"TextGeneration": {"taskStatus": "Running"}},
              "t3": {"TextGeneration": {"taskStatus": "Pending"}}, "t4": {"TextGeneration": {"taskStatus": "Complete"}}},
    "nodeIdentities": {"node-aaa": {"friendlyName": "Someone’s Mac Studio"}, "node-bbb": {"friendlyName": "Mac Studio Alpha"},
                       "node-ccc": {"friendlyName": "Someone's Mac Studio Beta"}},
    "nodeMemory": {n: {"ramAvailable": {"inBytes": 32 * 2**30}} for n in ("node-aaa", "node-bbb", "node-ccc")},
}
class H(BaseHTTPRequestHandler):
    def do_GET(self):
        b = json.dumps(STATE).encode(); self.send_response(200); self.end_headers(); self.wfile.write(b)
    def log_message(self, *a): pass
srv = HTTPServer(("127.0.0.1", 0), H); threading.Thread(target=srv.serve_forever, daemon=True).start()
sf = Path(home) / "state.json"; cl.EXO_STATE = sf
os.environ["EXO_API_URL"] = f"http://127.0.0.1:{srv.server_address[1]}"
def fresh(**kw):
    sf.write_text(json.dumps({"t0": 1.0, "deadline": 99.0, "model": "org/Fake-Model-MLX-4bit", "mode": "exo", **kw}))
    cl._EXO_CACHE.update(at=0.0, val=None)

chk("no state file -> None", cl.exo_window() is None and cl.status()["exo"] is None)
fresh(mode="darkbloom"); chk("mode not exo -> None", cl.exo_window() is None)
fresh(); w = cl.exo_window()
chk("model/t0/deadline", w["model"] == "Fake-Model" and w["t0"] == 1.0 and w["deadline"] == 99.0 and w["error"] is None, w)
chk("labels", [n["label"] for n in w["nodes"]] == ["controller", "Alpha", "Beta"], w["nodes"])
chk("layers/status/ram", [(n["layers"], n["status"], n["ram_free_gb"]) for n in w["nodes"]] ==
    [([0, 17], "Ready", 32.0), ([17, 34], "Ready", 32.0), ([34, 45], "WarmingUp", 32.0)] and w["nodes"][0]["n_layers"] == 45, w["nodes"])
chk("busy counts non-warmup pending/running", w["busy"] == {"TextGeneration": 2}, w["busy"])
chk("status() carries it", cl.status()["exo"] == w)
blob = json.dumps(w)
chk("nothing sensitive", not any(x in blob for x in ("192.0.2", "node-", "run-", "Someone", "Mac Studio", "key", "token")), blob)
STATE["runners"]["run-1"] = {"RunnerFailed": {}}; cl._EXO_CACHE["at"] = 0.0
chk("failed status", cl.exo_window()["nodes"][0]["status"] == "Failed")
STATE["runners"]["run-1"] = {"RunnerReady": {}}
_inst = STATE.pop("instances"); cl._EXO_CACHE["at"] = 0.0
chk("no instance -> model not placed", cl.exo_window()["error"] == "model not placed")
STATE["instances"] = _inst
srv.shutdown(); srv.server_close(); cl._EXO_CACHE["at"] = 0.0
w = cl.exo_window()
chk("API down -> error, model/deadline kept", w["error"] == "exo api unreachable" and w["nodes"] == [] and w["deadline"] == 99.0, w)
print("EXO_WINDOW_OK" if not fails else f"{fails} FAILED"); sys.exit(1 if fails else 0)
