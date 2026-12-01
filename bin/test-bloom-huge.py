"""Tests for `bloom-mode huge` (exo across the Macs) + exo_stage.py. Reuses the fakes of test-bloom-mode.py (fake ssh, fake
darkbloom, fake BloomGauge), adds a fake exo-cluster and a fake exo API. Run in claude-sandbox: python3 test-bloom-huge.py"""
import json, os, subprocess, sys, tempfile, threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
exec(open(HERE / "test-bloom-mode.py").read().split("# 1. dry run")[0])   # check(), setup(), run(), fakes, serve()
DB = DB.replace("sys.exit(9)", "if a[:1] == ['stop']: sys.exit(0)\nsys.exit(9)")
sys.path.insert(0, str(HERE))
import exo_stage

M = "Org/huge-model"


class Exo(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _send(self, d, code=200):
        b = json.dumps(d).encode(); self.send_response(code); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        st = self.server.st
        if self.path == "/models" or self.path == "/v1/models":
            return self._send({"data": [{"id": M}] if st.get("card", True) else []})
        if self.path == "/state":
            if st["inst"]:
                st["polls"] += 1
                run = {"RunnerReady": {}} if st["polls"] > 1 else {"RunnerLoading": {}}
                if st.get("fail"): run = {"RunnerFailed": {}}
                return self._send({"instances": {"i1": {"MlxRingInstance": {"shardAssignments": {"modelId": M, "nodeToRunner": {"a": "r1", "b": "r2"}}}}},
                                   "runners": {"r1": run, "r2": run}})
            return self._send({"instances": {}, "runners": {}})
        self._send({}, 404)
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        self.server.st["posts"].append((self.path, body))
        if self.path == "/place_instance":
            self.server.st["inst"] = True
        self._send({"message": "ok"})


EXO_CLUSTER = r'''#!PY
import json, os, sys
root = os.environ["BP_ROOT"]
a = [x for x in sys.argv[1:] if x != "--json"]
if a[:1] == ["--config"]: a = a[2:]
open(root + "/exo_calls", "a").write(" ".join(a) + "\n")
if a[0] == "up":
    if os.path.exists(root + "/exo_up_fail"): print(json.dumps({"ok": False})); sys.exit(3)
    open(root + "/exo_state", "w").write("up")
    print(json.dumps({"ok": True, "api_url": "http://127.0.0.1:" + open(root + "/exoport").read()})); sys.exit(0)
if a[0] == "down":
    open(root + "/exo_state", "w").write("down"); print(json.dumps({"ok": True})); sys.exit(0)
if a[0] == "status":
    s = open(root + "/exo_state").read() if os.path.exists(root + "/exo_state") else "down"
    print(json.dumps({"ok": True, "state": s})); sys.exit(0 if s == "up" else 3)
sys.exit(9)
'''


def hf_cache(base, model=M, index=True):
    snap = Path(base, "models--" + model.replace("/", "--"), "snapshots", "rev1"); snap.mkdir(parents=True)
    blobs = Path(base, "models--" + model.replace("/", "--"), "blobs"); blobs.mkdir()
    Path(base, "models--" + model.replace("/", "--"), "refs").mkdir(); Path(base, "models--" + model.replace("/", "--"), "refs", "main").write_text("rev1")
    (blobs / "b1").write_text("weights-1"); (blobs / "b2").write_text('{"weight_map": {"w": "model-00001.safetensors"}}'); (blobs / "b3").write_text("{}")
    os.symlink("../../blobs/b1", snap / "model-00001.safetensors")
    if index:
        os.symlink("../../blobs/b2", snap / "model.safetensors.index.json")
    os.symlink("../../blobs/b3", snap / "config.json")
    return blobs


def huge_setup(extra_nodes=None, allow=False, cache=True):
    root, env, bgs = setup()
    exo = serve(Exo, {"inst": False, "polls": 0, "posts": []}); Path(root, "exoport").write_text(str(exo.server_port))
    Path(root, "exo-cluster").write_text(EXO_CLUSTER.replace("#!PY", "#!" + PY)); os.chmod(root + "/exo-cluster", 0o755)
    nodes = [{"name": n, "host": "127.0.0.1", "models_dir": root + "/exo_" + n, "hf_cache": root + "/hf_" + n} for n in ("sorna", "nublar")]
    nodes += extra_nodes or []
    Path(root, "exo.json").write_text(json.dumps({"nodes": nodes}))
    if cache:
        for n in ("sorna", "nublar"):
            hf_cache(root + "/hf_" + n)
    cfg = json.loads(Path(root, "cluster.json").read_text())
    cfg["huge"] = {"exo_config": root + "/exo.json", "models": [M], "allow_two_node": allow, "place_timeout_s": 20, "up_wait_s": 5}
    Path(root, "cluster.json").write_text(json.dumps(cfg))
    env = dict(env, BPAIR_EXO_CLUSTER=root + "/exo-cluster")
    return root, env, bgs, exo


def exo_calls(root):
    p = Path(root, "exo_calls"); return p.read_text().splitlines() if p.exists() else []


# --- not ready: a node with host null
root, env, bgs, exo = huge_setup(extra_nodes=[{"name": "third", "host": None}])
rc, out, err = run(env, "huge", "--model", M)
check("dry run: null-host node -> exit 3 not ready", rc == 3 and json.loads(out)["not_ready"], out + err)
rc, out, err = run(env, "huge", "--apply", "--model", M)
check("apply: null-host node -> exit 3, nothing touched", rc == 3 and not bgs["sorna"][1]["posts"] and calls(root, "sorna") == [] and exo_calls(root) == [], out + err)

# --- explicitly allowed 2-node run: dry run
root, env, bgs, exo = huge_setup(extra_nodes=[{"name": "third", "host": None}], allow=True)
rc, out, err = run(env, "huge", "--model", M)
r = json.loads(out)
check("dry run with allow_two_node ok, plan + stage check, nothing changed",
      rc == 0 and r["dry_run"] and r["members"] == ["sorna", "nublar"] and all(v["ok"] for v in r["stage_check"].values())
      and not bgs["sorna"][1]["posts"] and calls(root, "sorna") == [] and exo_calls(root) == [] and not Path(root, "exo_sorna").exists(), out + err)

# --- full apply, status, solo
root, env, bgs, exo = huge_setup()
rc, out, err = run(env, "huge", "--apply", "--model", M)
r = json.loads(out)
check("huge apply ok", rc == 0 and r["ok"] and r["url"].startswith("http://127.0.0.1:"), out + err)
check("managers off on both members", not bgs["sorna"][1]["on"] and not bgs["nublar"][1]["on"])
check("darkbloom stop on each, never start/--model", all("stop" in calls(root, n) for n in ("sorna", "nublar"))
      and not any("start" in c or "--model" in c for n in ("sorna", "nublar") for c in calls(root, n)), calls(root, "sorna"))
check("no darkbloom cluster commands for huge", not any(c.startswith("cluster") for c in calls(root, "sorna")))
check("exo-cluster up --apply called", any(c.startswith("up --apply") for c in exo_calls(root)), exo_calls(root))
pl = [p for p in exo.st["posts"] if p[0] == "/place_instance"]
check("model placed once with min_nodes 2", len(pl) == 1 and pl[0][1]["model_id"] == M and pl[0][1]["min_nodes"] == 2, exo.st["posts"])
rec = json.loads(Path(root, "home", "cluster-api.json").read_text())
check("API record kind exo with models list", rec["kind"] == "exo" and rec["models"] == [M] and rec["base_url"].endswith("/v1"), rec)
st = json.loads(Path(root, "home", "bloom-pair.json").read_text())
check("state is huge with members", st["phase"] == "huge" and st["members"] == ["sorna", "nublar"], st)
d = Path(root, "exo_sorna", "Org--huge-model")
files = [p for p in d.rglob("*") if p.is_file() or p.is_symlink()]
check("staged layout is flat org--name and links to blobs (no byte copy)",
      d.is_dir() and files and all(p.is_symlink() for p in files)
      and os.path.samefile(d / "model-00001.safetensors", Path(root, "hf_sorna", "models--Org--huge-model", "blobs", "b1")), files)
check("exo accepts the layout (mirror of exo's completeness check)", exo_stage.exo_complete(d)[0], exo_stage.exo_complete(d))
rc, out, _ = run(env, "status", "--json")
check("status reports huge", json.loads(out)["status"] == "huge", out)
rc, out, err = run(env, "solo", "--apply")
check("solo takes huge down: exo down, managers on, record gone, state solo",
      rc == 0 and any(c.startswith("down --apply") for c in exo_calls(root)) and bgs["sorna"][1]["on"] and bgs["nublar"][1]["on"]
      and not Path(root, "home", "cluster-api.json").exists()
      and json.loads(Path(root, "home", "bloom-pair.json").read_text())["phase"] == "solo", out + err)
check("solo after huge ran no darkbloom cluster stop", not any(c.startswith("cluster") for c in calls(root, "sorna")))
rc, out, _ = run(env, "huge", "--apply", "--model", M)
check("second huge run works (staging idempotent)", rc == 0, out)
run(env, "solo", "--apply")

# --- rollbacks
root, env, bgs, exo = huge_setup()
Path(root, "exo_up_fail").write_text("1")
rc, out, err = run(env, "huge", "--apply", "--model", M)
r = json.loads(out)
check("exo up failure rolls back to solo with Managers on", rc == 1 and r["failed_step"] == "exo-cluster up" and r["rolled_back"]
      and bgs["sorna"][1]["on"] and bgs["nublar"][1]["on"] and any(c.startswith("down --apply") for c in exo_calls(root)), out + err)
root, env, bgs, exo = huge_setup()
exo.st["fail"] = True
rc, out, err = run(env, "huge", "--apply", "--model", M)
check("runner failure rolls back", rc == 1 and json.loads(out)["failed_step"] == "place model" and bgs["sorna"][1]["on"], out + err)
root, env, bgs, exo = huge_setup()
exo.st["card"] = False
rc, out, err = run(env, "huge", "--apply", "--model", M)
check("no exo model card: refused with reason, rolled back", rc == 1 and "model card" in json.loads(out)["detail"] and bgs["sorna"][1]["on"], out + err)
root, env, bgs, exo = huge_setup(cache=False)
rc, out, err = run(env, "huge", "--apply", "--model", M)
r = json.loads(out)
check("weights not in the HF cache: preflight stop, Managers never touched", rc == 1 and r["nothing_changed"] and not bgs["sorna"][1]["posts"] and exo_calls(root) == [], out + err)
root, env, bgs, exo = huge_setup()
bgs["nublar"][1]["agent"] = False
rc, out, err = run(env, "huge", "--apply", "--model", M)
check("agent access off on a member: rolled back, exo never started", rc == 1 and not any(c.startswith("up") for c in exo_calls(root)) and bgs["sorna"][1]["on"], out + err)

# --- exo_stage unit: no byte copy, refuses a clone it cannot make, rejects a layout exo would reject
t = tempfile.mkdtemp(prefix="st-")
hf_cache(t + "/hf")
r = exo_stage.stage({"model": M, "cache": t + "/hf", "models_dir": t + "/m", "mode": "link"})
check("stage link ok", r["ok"] and exo_stage.exo_complete(t + "/m/Org--huge-model")[0], r)
ino = os.stat(t + "/m/Org--huge-model/model-00001.safetensors").st_ino
check("same inode as the HF blob (nothing written)", ino == os.stat(t + "/hf/models--Org--huge-model/blobs/b1").st_ino)
check("second stage is a no-op", exo_stage.stage({"model": M, "cache": t + "/hf", "models_dir": t + "/m"})["action"] == "already staged")
fake = Path(t, "bin"); fake.mkdir(); (fake / "cp").write_text("#!/bin/sh\nexit 1\n"); os.chmod(fake / "cp", 0o755)
old = os.environ["PATH"]; os.environ["PATH"] = str(fake) + ":" + old
r = exo_stage.stage({"model": M, "cache": t + "/hf", "models_dir": t + "/m2", "mode": "clone"})
os.environ["PATH"] = old
check("clone impossible: refuses, leaves nothing behind", not r["ok"] and "refusing a byte copy" in r["error"] and not any(Path(t, "m2").glob("*")), r)
check("copy mode does not exist", not exo_stage.stage({"model": M, "cache": t + "/hf", "models_dir": t + "/m3", "mode": "copy"})["ok"])
hf_cache(t + "/hf2", index=False)
r = exo_stage.stage({"model": M, "cache": t + "/hf2", "models_dir": t + "/m4"})
check("no safetensors index: staging refuses (exo would not accept it)", not r["ok"] and "index" in r["error"], r)

# --- lease: huge models are held/routed through the same record, kind exo
os.environ.update(BPAIR_HOME=t + "/home", BPAIR_CONFIG=root + "/cluster.json")
import bloom_pair as bp, cluster_lease as cl
cfg = bp.load_config()
cl._CACHE["at"] = 0; cl._CACHE["ids"] = set()
ids = cl.refresh_ids(cfg, 1.0, loader=lambda c, g: [])
check("huge model counts as pair-only for the lease", cl.is_pair_only(M, ids) and cl.kind_for(cfg, M) == "huge" and cl.kind_for(cfg, "x/other") == "big")
cl._CACHE["ids"] = ids
check("held while no pair", cl.held(M, "on"))
bp.state_save({"phase": "huge", "since": 1, "kind": "huge"})
bp.api_save({"kind": "exo", "base_url": "http://127.0.0.1:52415/v1", "api_key": "exo", "model": M, "models": [M]})
r = cl.route(M, "on")
check("routed to exo's API once huge", r and r["base"] == "http://127.0.0.1:52415" and r["model"] == M and not cl.held(M, "on"), r)
check("a darkbloom pair-only model is not served by the exo record", cl.route("nvidia/other", "on") is None)
print("all passed" if not fails else "FAILED: %s" % fails)
sys.exit(1 if fails else 0)
