"""Tests for bloom_pair.py / bloom-mode. Fake ssh runs the script locally against a per-Mac fake `darkbloom` and a
fake BloomGauge HTTP server; the leader API is a local HTTP server. Run in claude-sandbox: python3 test-bloom-mode.py"""
import json, os, subprocess, sys, tempfile, threading, shutil
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
PY = sys.executable
fails = []


def check(name, cond, extra=""):
    print(("ok   " if cond else "FAIL ") + name + (" " + str(extra) if not cond else ""))
    if not cond:
        fails.append(name)


class Bloom(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _send(self, d):
        b = json.dumps(d).encode(); self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        st = self.server.st
        if self.path == "/api/agent-access":
            return self._send({"enabled": st["agent"], "keyPath": st["keyfile"]})
        if self.path == "/api/optimizer/control":
            return self._send({"automatic": {"mode": "auto" if st["on"] else "manual"}, "controlVersion": "v1", "providerRunning": True})
        self._send({})
    def do_POST(self):
        st = self.server.st
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        st["posts"].append({"key": self.headers.get("X-Bloom-Agent"), "action_hdr": self.headers.get("X-Bloom-Action"), "body": body})
        if self.headers.get("X-Bloom-Agent") != "KEY-" + st["name"]:
            return self._send({"status": "session"})
        st["on"] = bool(body["enabled"])
        self._send({"status": "ok"})


class Api(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        ok = self.headers.get("Authorization") == "Bearer APIKEY"
        self.send_response(200 if ok else 401); self.send_header("Content-Length", "2"); self.end_headers(); self.wfile.write(b"{}")


def serve(h, st=None):
    s = HTTPServer(("127.0.0.1", 0), h); s.st = st
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s


DB = r'''#!PY
import json, os, sys
d = os.environ["FAKE_MAC"]
a = sys.argv[1:]
def st(): return open(d + "/state").read().strip()
def put(x): open(d + "/state", "w").write(x)
open(d + "/calls", "a").write(" ".join(a) + "\n")
if a[:2] == ["cluster", "status"]:
    s = st()
    print(json.dumps({"state": s})); sys.exit({"serving": 0, "not_paired": 6}.get(s, 3))
if a[:2] == ["cluster", "local"]:
    if os.path.exists(d + "/../local_fail"): print("boom"); sys.exit(1)
    for m in os.listdir(d + "/.."):
        if os.path.isdir(d + "/../" + m) and os.path.exists(d + "/../" + m + "/state") and not open(d + "/../" + m + "/state").read().strip() == "not_paired":
            open(d + "/../" + m + "/state", "w").write("serving")
    print("serving"); sys.exit(0)
if a[:2] == ["cluster", "stop"]:
    if os.path.exists(d + "/../stop_fail") and "--local-only" not in a: sys.exit(1)
    put("stopped") if "--local-only" in a else [open(d + "/../" + m + "/state", "w").write("stopped") for m in os.listdir(d + "/..") if os.path.exists(d + "/../" + m + "/state")]
    sys.exit(0)
if a[:2] == ["local", "--json"]:
    print(json.dumps({"api_key": "APIKEY", "port": int(open(d + "/../apiport").read()), "base_url": "x"})); sys.exit(0)
sys.exit(9)
'''
SSH = r'''#!PY
import os, subprocess, sys
root = os.environ["BP_ROOT"]; name = sys.argv[1]
port = open(root + "/bgport_" + name).read().strip()
if os.path.exists(root + "/down_" + name): sys.exit(255)
script = sys.stdin.read().replace("127.0.0.1:8765", "127.0.0.1:" + port)
env = dict(os.environ, FAKE_MAC=root + "/" + name, PATH=root + "/bin:" + os.environ["PATH"])
p = subprocess.run(["bash", "-s"], input=script, text=True, env=env, capture_output=True)
sys.stdout.write(p.stdout); sys.stderr.write(p.stderr); sys.exit(p.returncode)
'''


def setup(model="Org/big-model", paired=True):
    root = tempfile.mkdtemp(prefix="bm-")
    (Path(root) / "bin").mkdir()
    (Path(root) / "bin" / "darkbloom").write_text(DB.replace("#!PY", "#!" + PY)); os.chmod(root + "/bin/darkbloom", 0o755)
    Path(root, "ssh").write_text(SSH.replace("#!PY", "#!" + PY)); os.chmod(root + "/ssh", 0o755)
    api = serve(Api); Path(root, "apiport").write_text(str(api.server_port))
    bgs = {}
    for n in ("sorna", "nublar"):
        Path(root, n).mkdir(); Path(root, n, "state").write_text("stopped" if paired else "not_paired")
        kf = Path(root, "key_" + n); kf.write_text("KEY-" + n + "\n")
        st = {"name": n, "on": True, "agent": True, "keyfile": str(kf), "posts": []}
        bgs[n] = (serve(Bloom, st), st); Path(root, "bgport_" + n).write_text(str(bgs[n][0].server_port))
        sd = Path(root, "store_" + n); sd.mkdir()
        (sd / "big-model-2026-01-01-r1").mkdir()
    cfg = {"leader": "sorna", "follower": "nublar", "serve_timeout_s": 8, "poll_s": 0.2, "api_access": "direct",
           "macs": {n: {"hosts": ["127.0.0.1"], "bind_ip": "127.0.0.1", "ram_gb": 96, "store": root + "/store_" + n} for n in ("sorna", "nublar")}}
    Path(root, "cluster.json").write_text(json.dumps(cfg))
    env = dict(os.environ, BPAIR_CONFIG=root + "/cluster.json", BPAIR_HOME=root + "/home", BPAIR_SSH=root + "/ssh", BP_ROOT=root)
    return root, env, bgs


def run(env, *a):
    p = subprocess.run([PY, str(HERE / "bloom-mode"), *a], env=env, capture_output=True, text=True)
    return p.returncode, p.stdout, p.stderr


def calls(root, n):
    p = Path(root, n, "calls"); return p.read_text().splitlines() if p.exists() else []


# 1. dry run changes nothing
root, env, bgs = setup()
rc, out, err = run(env, "big", "--model", "Org/big-model")
check("dry run big exits 0", rc == 0 and json.loads(out)["dry_run"], out + err)
check("dry run touches no Mac", calls(root, "sorna") == [] and not bgs["sorna"][1]["posts"])
rc, out, _ = run(env, "solo")
check("dry run solo touches nothing", rc == 0 and not bgs["sorna"][1]["posts"] and calls(root, "sorna") == [])

# 2. status solo
rc, out, _ = run(env, "status", "--json")
d = json.loads(out)
check("status solo", d["status"] == "solo", d)

# 3. big --apply
rc, out, err = run(env, "big", "--apply", "--model", "Org/big-model")
r = json.loads(out)
check("big ok", rc == 0 and r["ok"], out + err)
check("managers off on both", not bgs["sorna"][1]["on"] and not bgs["nublar"][1]["on"])
check("posted with that Mac's own key and action header",
      bgs["sorna"][1]["posts"][0]["key"] == "KEY-sorna" and bgs["sorna"][1]["posts"][0]["action_hdr"] == "optimizer"
      and bgs["nublar"][1]["posts"][0]["key"] == "KEY-nublar")
check("cluster local called on leader with --bind and the model, not on follower",
      any(c.startswith("cluster local Org/big-model --bind 127.0.0.1") for c in calls(root, "sorna"))
      and not any(c.startswith("cluster local") for c in calls(root, "nublar")))
check("never --model start", not any("start" in c.split()[:1] for c in calls(root, "sorna") + calls(root, "nublar")))
rec = json.loads(Path(root, "home", "cluster-api.json").read_text())
check("api record saved 0600", oct(os.stat(root + "/home/cluster-api.json").st_mode & 0o777) == "0o600" and rec["api_key"] == "APIKEY" and rec["base_url"].endswith("/v1"), rec)
rc, out, _ = run(env, "status", "--json")
check("status big", json.loads(out)["status"] == "big", out)
# idempotent: a second big adds no Manager change
n0 = len(bgs["sorna"][1]["posts"])
rc, out, _ = run(env, "big", "--apply", "--model", "Org/big-model")
check("big again idempotent", rc == 0 and len(bgs["sorna"][1]["posts"]) == n0, out)

# 4. solo --apply
rc, out, err = run(env, "solo", "--apply")
check("solo ok", rc == 0 and json.loads(out)["ok"], out + err)
check("managers back on", bgs["sorna"][1]["on"] and bgs["nublar"][1]["on"])
check("api record removed", not Path(root, "home", "cluster-api.json").exists())
rc, out, _ = run(env, "status", "--json")
check("status solo after", json.loads(out)["status"] == "solo", out)
n0 = len(bgs["sorna"][1]["posts"])
run(env, "solo", "--apply")
check("solo again idempotent (no Manager post)", len(bgs["sorna"][1]["posts"]) == n0)
log = Path(root, "home", "bloom-pair.log").read_text()
check("steps logged", "cluster local" in log and "manager off" in log)
shutil.rmtree(root)

# 5. cluster local fails -> rolled back, Managers on
root, env, bgs = setup()
Path(root, "local_fail").write_text("1")
rc, out, _ = run(env, "big", "--apply", "--model", "Org/big-model")
r = json.loads(out)
check("failed local rolls back", rc == 1 and r["failed_step"] == "cluster local" and r["rolled_back"], out)
check("managers on after rollback", bgs["sorna"][1]["on"] and bgs["nublar"][1]["on"])
shutil.rmtree(root)

# 6. not paired -> nothing changed
root, env, bgs = setup(paired=False)
rc, out, _ = run(env, "big", "--apply", "--model", "Org/big-model")
r = json.loads(out)
check("not paired stops in preflight", rc == 1 and r.get("nothing_changed") and not bgs["sorna"][1]["posts"], out)
shutil.rmtree(root)

# 7. model missing from a store
root, env, bgs = setup()
shutil.rmtree(root + "/store_nublar/big-model-2026-01-01-r1")
rc, out, _ = run(env, "big", "--apply", "--model", "Org/big-model")
check("missing store folder stops in preflight", rc == 1 and json.loads(out).get("nothing_changed") and not bgs["nublar"][1]["posts"], out)
shutil.rmtree(root)

# 8. agent access off on the follower -> clean refusal, rollback
root, env, bgs = setup()
bgs["nublar"][1]["agent"] = False
rc, out, _ = run(env, "big", "--apply", "--model", "Org/big-model")
r = json.loads(out)
check("agent access off is a clean refusal", rc == 1 and "agent_access_off" in r["detail"] and r["rolled_back"], out)
check("leader Manager handed back after refusal", bgs["sorna"][1]["on"])
shutil.rmtree(root)

# 9. unreachable Mac -> status broken
root, env, bgs = setup()
Path(root, "down_nublar").write_text("1")
rc, out, _ = run(env, "status", "--json")
check("status broken when a Mac is unreachable", json.loads(out)["status"] == "broken", out)
shutil.rmtree(root)

# 10. lock held -> switching, and a second run refuses
root, env, bgs = setup()
sys.path.insert(0, str(HERE))
os.environ["BPAIR_HOME"] = root + "/home"
import bloom_pair as bp
with bp.Lock() as lk:
    rc, out, _ = run(env, "status", "--json")
    check("status switching while locked", json.loads(out)["status"] == "switching", out)
    rc, out, _ = run(env, "solo", "--apply")
    check("second run refused while locked", rc == 1 and "in progress" in out, out)
shutil.rmtree(root)

# 11. pair-only from data
cat = [{"id": "a/small", "min_ram_gb": 24, "active": True}, {"id": "n/super", "min_ram_gb": 128, "active": True},
       {"id": "g/glm", "min_ram_gb": 256, "active": True}, {"id": "x/off", "min_ram_gb": 128, "active": False}]
check("pair-only picks only the 128 GB model", bp.pair_only_models(cat, 96, 192) == ["n/super"])
check("a bigger single Mac removes it", bp.pair_only_models(cat, 128, 192) == [])

print("FAILED: %s" % fails if fails else "all passed")
sys.exit(1 if fails else 0)
