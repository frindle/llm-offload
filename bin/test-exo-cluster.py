"""Tests for exo-cluster. The real script runs as a subprocess against fake nodes on this machine. Stubs (put first in
PATH) fake sw_vers, rdma_ctl, launchctl, ifconfig, lsof, pgrep, vm_stat, sysctl, networksetup and ping; a fake `exo`
binary serves the few GET endpoints the tool uses and logs every HTTP method it receives. EXO_CLUSTER_SSH is a fake ssh
that maps a host to a peer home dir (script still on stdin); EXO_CLUSTER_RSYNC maps `user@host:/path` to the peer dir.
Run (in claude-sandbox, needs rsync): python3 test-exo-cluster.py"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SCRIPT = str(Path(__file__).resolve().parent / "exo-cluster")
PY = sys.executable

STUBS = {}
STUBS["sw_vers"] = r'''#!PY
import os, sys
h = os.environ["HOME"] + "/.fake/"
a = sys.argv[1:]
def rd(n, d):
    return open(h + n).read().strip() if os.path.exists(h + n) else d
print(rd("osver", "27.2.1") if a == ["-productVersion"] else rd("build", "26B131"))
'''
STUBS["rdma_ctl"] = r'''#!PY
import os
h = os.environ["HOME"] + "/.fake/rdma"
print(open(h).read().strip() if os.path.exists(h) else "enabled")
'''
STUBS["launchctl"] = r'''#!PY
import json, os, plistlib, signal, subprocess, sys
h = os.environ["HOME"] + "/.fake/"
os.makedirs(h, exist_ok=True)
a = sys.argv[1:]
def alive():
    try:
        pid = json.load(open(h + "agent.json"))["pid"]
        os.kill(pid, 0)
        return pid
    except Exception:
        return None
open(os.environ["FAKE_ROOT"] + "/launchctl.log", "a").write(os.environ["HOME"].rsplit("/", 1)[-1] + " " + " ".join(a) + "\n")
if a[0] == "print":
    pid = alive()
    if pid is None:
        sys.exit(113)
    print("gui/501/x = {\n\tpid = %d\n\tstate = running\n}" % pid)
elif a[0] == "bootstrap":
    pl = plistlib.load(open(a[2], "rb"))
    env = dict(pl["EnvironmentVariables"], FAKE_SHARED=os.environ["FAKE_SHARED"], FAKE_NODE=os.environ["HOME"].rsplit("/", 1)[-1])
    if os.path.exists(h + "exo_fail"):
        sys.exit(5)
    p = subprocess.Popen(pl["ProgramArguments"], env=env, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    json.dump({"pid": p.pid, "plist": a[2]}, open(h + "agent.json", "w"))
elif a[0] == "bootout":
    pid = alive()
    if pid:
        os.kill(pid, signal.SIGTERM)
        for _ in range(50):
            try:
                os.kill(pid, 0)
            except OSError:
                break
            import time; time.sleep(0.05)
    if os.path.exists(h + "agent.json"):
        os.remove(h + "agent.json")
'''
STUBS["ifconfig"] = r'''#!PY
import os, sys
h = os.environ["HOME"] + "/.fake/"
a = sys.argv[1:]
if a == ["bridge0"]:
    if os.path.exists(h + "bridge0"):
        print("bridge0: flags=8863<UP>\n\tmember: en1 flags=3<LEARNING>")
    else:
        sys.exit(1)
else:
    print(open(h + "ifconfig").read() if os.path.exists(h + "ifconfig") else "")
'''
STUBS["networksetup"] = "#!/bin/sh\necho Disabled\n"
STUBS["sysctl"] = "#!/bin/sh\necho 103079215104\n"
STUBS["vm_stat"] = ("#!/bin/sh\necho 'Mach Virtual Memory Statistics: (page size of 16384 bytes)'\necho 'Pages free: 1000.'\n"
                    "echo 'Pages inactive: 3000000.'\necho 'Pages speculative: 10.'\n")
STUBS["lsof"] = r'''#!PY
import os, sys
h = os.environ["HOME"] + "/.fake/"
port = [x for x in sys.argv[1:] if x.startswith("-iTCP:")][0].split(":")[1]
sys.exit(0 if os.path.exists(h + "port_" + port) else 1)
'''
STUBS["pgrep"] = r'''#!PY
import os, sys
sys.exit(0 if os.path.exists(os.environ["HOME"] + "/.fake/darkbloom") else 1)
'''
STUBS["ping"] = r'''#!PY
import os, sys
sys.exit(1 if os.path.exists(os.environ["FAKE_ROOT"] + "/noping") else 0)
'''
FAKE_EXO = r'''#!PY
import json, os, sys, threading, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
a = sys.argv[1:]
if "--help" in a:
    print("usage: EXO [-h]")
    sys.exit(0)
port = int(a[a.index("--api-port") + 1])
shared = os.environ["FAKE_SHARED"]
node = os.environ["FAKE_NODE"]
nid = "id-" + node
os.makedirs(shared + "/nodes", exist_ok=True)
json.dump({"pid": os.getpid(), "argv": a, "env": {k: v for k, v in os.environ.items() if k.startswith(("EXO_", "HF_"))}},
          open(shared + "/nodes/" + nid, "w"))

def peers():
    out = []
    for f in sorted(os.listdir(shared + "/nodes")):
        try:
            os.kill(json.load(open(shared + "/nodes/" + f))["pid"], 0)
            out.append(f)
        except Exception:
            pass
    return out

class H(BaseHTTPRequestHandler):
    def log_message(self, *x):
        pass
    def send(self, obj, code=200):
        b = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        open(shared + "/requests.log", "a").write("GET " + self.path + "\n")
        if self.path == "/node_id":
            return self.send(nid)
        if self.path == "/state":
            ps = peers()
            rdma = os.path.exists(shared + "/rdma")
            conns = {x: {y: [({"sourceRdmaIface": "rdma_en5", "sinkRdmaIface": "rdma_en5"} if rdma else {"sinkMultiaddr": "/ip4/192.0.2.134/tcp/1"})]
                         for y in ps if y != x} for x in ps}
            return self.send({"instances": {}, "topology": {"nodes": ps, "connections": conns},
                              "nodeRdmaCtl": {x: {"enabled": rdma} for x in ps},
                              "nodeThunderboltBridge": {x: {"enabled": False, "exists": False} for x in ps}})
        if self.path == "/models":
            return self.send({"data": [{"id": "mlx-community/GLM-4.7-4bit"}]})
        if self.path.startswith("/instance/previews"):
            return self.send({"previews": [
                {"model_id": "m", "sharding": "Pipeline", "instance_meta": "MlxRing", "error": None,
                 "memory_delta_by_node": {"id-ingen": 1, "id-sorna": 2},
                 "instance": {"i1": {"shardAssignments": {"nodeToRunner": {"id-ingen": "r1", "id-sorna": "r2"}}}}},
                {"model_id": "m", "sharding": "Tensor", "instance_meta": "MlxJaccl", "error": "no RDMA cycles", "instance": None}]})
        self.send({"error": "nope"}, 404)
    def do_POST(self):
        open(shared + "/requests.log", "a").write("POST " + self.path + "\n")
        self.send({"error": "not allowed"}, 405)
    do_DELETE = do_PUT = do_POST

ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
'''
SSH_STUB = r'''#!PY
import os, subprocess, sys
root = os.environ["FAKE_ROOT"]
host = [x for x in sys.argv[1:] if "@" in x][0].split("@")[1]
open(root + "/ssh.log", "a").write(" ".join(sys.argv[1:]) + "\n")
home = root + "/homes/" + host
if host == "down" or not os.path.isdir(home):
    sys.stderr.write("ssh: connect to host %s: Connection refused\n" % host)
    sys.exit(255)
env = dict(os.environ, HOME=home, PATH=root + "/stubs:" + os.environ["PATH"])
sys.exit(subprocess.call(["bash", "-s"], env=env))
'''
RSYNC_STUB = r'''#!PY
import os, subprocess, sys
a = sys.argv[1:]
out, skip = [], False
for x in a:
    if skip:
        skip = False
        continue
    if x == "-e":
        skip = True
        continue
    out.append(x)
dest = out[-1].split(":", 1)[1]
open(os.environ["FAKE_ROOT"] + "/rsync.log", "a").write(" ".join(out[:-1]) + " -> " + dest + "\n")
sys.exit(subprocess.call(["rsync"] + out[:-1] + [dest]))
'''


class Env:
    def __init__(self, nodes=("ingen", "sorna"), install=("ingen", "sorna")):
        self.root = Path(tempfile.mkdtemp(prefix="exoc-"))
        self.stubs = self.root / "stubs"
        self.stubs.mkdir()
        for k, v in STUBS.items():
            self._write(self.stubs / k, v)
        self._write(self.root / "ssh", SSH_STUB)
        self._write(self.root / "rsync", RSYNC_STUB)
        (self.root / "shared").mkdir()
        self.homes = {}
        cfg_nodes = []
        for i, name in enumerate(["ingen", "sorna", "nublar"]):
            home = self.root / "homes" / name
            (home / ".fake").mkdir(parents=True)
            self.homes[name] = home
            if name == "ingen":
                cfg_nodes.append({"name": name, "local": True, "host": "localhost", "tb_ip": "127.0.0.1", "api_port": 41000,
                                  "libp2p_port": 41001, "home": str(home), "darkbloom_ports": [8000]})
            else:
                cfg_nodes.append({"name": name, "host": name if name in nodes else None, "user": "owner",
                                  "tb_ip": "127.0.0.1" if name in nodes else None, "key": None, "host_key_alias": None,
                                  "api_port": 41000 + 10 * i, "libp2p_port": 41001 + 10 * i, "home": str(home), "darkbloom_ports": [8001]})
            (home / ".fake" / "ifconfig").write_text("\tinet 127.0.0.1 netmask 0xff000000\n")
            if name in install:
                self.fake_install(home)
        self.cfg = {"version": "v1.0.71", "api_port": 41000, "libp2p_port": 41001, "namespace": "t", "root": "~/exo-root",
                    "build_node": "ingen", "mlx_pypi_version": "0.31.2", "nodes": cfg_nodes}
        # the fake ssh maps host name -> homes/<host>; ingen is local
        self.write_cfg()

    @staticmethod
    def _write(p, text):
        p.write_text(text.replace("#!PY", "#!" + PY))
        p.chmod(0o755)

    def fake_install(self, home):
        b = home / "exo-root" / "src" / ".venv" / "bin"
        b.mkdir(parents=True, exist_ok=True)
        self._write(b / "exo", FAKE_EXO)
        (b / "python").write_text("#!/bin/sh\necho import ok mlx fake\n")
        (b / "python").chmod(0o755)
        (home / "exo-root" / "INSTALLED").write_text("tag=v1.0.71 version=0.3.70 mlx=pypi-0.31.2\n")

    def write_cfg(self):
        (self.root / "exo.json").write_text(json.dumps(self.cfg))

    def env(self, **kw):
        e = dict(os.environ, FAKE_ROOT=str(self.root), FAKE_SHARED=str(self.root / "shared"),
                 EXO_CLUSTER_CONFIG=str(self.root / "exo.json"), EXO_CLUSTER_SSH=str(self.root / "ssh"),
                 EXO_CLUSTER_RSYNC=str(self.root / "rsync"), HOME=str(self.homes["ingen"]),
                 PATH=str(self.stubs) + ":" + os.environ["PATH"])
        e.update({k: str(v) for k, v in kw.items()})
        return e

    def run(self, *args, **kw):
        p = subprocess.run([PY, SCRIPT, *args], env=self.env(**kw), capture_output=True, text=True, timeout=180)
        return p.returncode, p.stdout, p.stderr

    def fake(self, node, name, text=""):
        (self.homes[node] / ".fake" / name).write_text(text)

    def requests(self):
        p = self.root / "shared" / "requests.log"
        return p.read_text().splitlines() if p.exists() else []

    def nodes_running(self):
        d = self.root / "shared" / "nodes"
        out = []
        for f in (d.iterdir() if d.exists() else []):
            try:
                os.kill(json.loads(f.read_text())["pid"], 0)
                out.append(f.name)
            except OSError:
                pass
        return sorted(out)

    def cleanup(self):
        for f in (self.root / "shared" / "nodes").glob("*") if (self.root / "shared" / "nodes").exists() else []:
            try:
                os.kill(json.loads(f.read_text())["pid"], 9)
            except Exception:
                pass
        shutil.rmtree(self.root, ignore_errors=True)


def with_env(**ekw):
    def deco(fn):
        def wrapped():
            env = Env(**ekw)
            try:
                fn(env)
            finally:
                env.cleanup()
        wrapped.__name__ = fn.__name__
        return wrapped
    return deco


@with_env()
def test_missing_config_is_exit_2_and_placeholders_do_not_count(env):
    rc, out, err = env.run("status", EXO_CLUSTER_CONFIG=str(env.root / "nope.json"))
    assert rc == 2 and "no config" in err, (rc, err)
    rc, out, err = env.run("status", "--json")
    j = json.loads(out)
    assert rc == 3 and j["state"] == "down" and j["downloads"] == "disabled", out
    names = {n["name"]: n for n in j["nodes"]}
    assert names["nublar"]["configured"] is False and names["nublar"]["active"] is False
    assert names["ingen"]["installed"] and names["sorna"]["version"] == "v1.0.71" and names["sorna"]["running"] is False
    assert names["sorna"]["rdma_ctl"] == "enabled" and names["sorna"]["macos_build"] == "26B131"


@with_env()
def test_up_dry_run_changes_nothing(env):
    rc, out, err = env.run("up")
    assert rc == 0 and "dry run" in out and "would write" in out, out
    assert not (env.root / "launchctl.log").exists() or "bootstrap" not in (env.root / "launchctl.log").read_text()
    assert env.nodes_running() == []
    assert not list(env.root.glob("homes/*/exo-root/launchd/*"))


@with_env()
def test_up_status_place_down_cycle_with_downloads_off(env):
    rc, out, err = env.run("up", "--apply", "--wait", "30", "--poll", "1", "--json")
    j = json.loads(out)
    assert rc == 0 and j["peers"] == 2 and j["api_url"] == "http://127.0.0.1:41000", (rc, out, err)
    assert env.nodes_running() == ["id-ingen", "id-sorna"], env.nodes_running()
    for f in (env.root / "shared" / "nodes").iterdir():
        info = json.loads(f.read_text())
        a, e = info["argv"], info["env"]
        assert "--offline" in a and "--no-downloads" in a, a
        assert e["EXO_OFFLINE"] == "true" and e["HF_HUB_OFFLINE"] == "1" and e["EXO_LIBP2P_NAMESPACE"] == "t", e
        peers = a[a.index("--bootstrap-peers") + 1]
        assert peers.count("/ip4/") == 1 and "/tcp/" in peers, peers      # the other node over its Thunderbolt address
    plists = list(env.root.glob("homes/*/exo-root/launchd/local.exo-cluster.node.plist"))
    assert len(plists) == 2          # transient agents live under the install root, never in ~/Library/LaunchAgents
    rc, out, err = env.run("status", "--json")
    j = json.loads(out)
    assert rc == 0 and j["state"] == "up" and j["cluster"]["peers"] == 2 and not j["cluster"]["rdma_full_mesh"], out
    assert all(n["running"] and n["api_reachable"] for n in j["nodes"] if n["active"])
    # second up is idempotent
    rc, out, err = env.run("up", "--apply", "--wait", "10", "--poll", "1")
    assert rc == 0 and out.count("already running") == 2, out
    # place: known card works, unknown is refused without the flag, non-dry-run is refused
    rc, out, err = env.run("place", "mlx-community/GLM-4.7-4bit", "--dry-run", "--json")
    j = json.loads(out)
    assert rc == 0 and j["valid_placements"] == 1 and j["previews"][0]["nodes"] == ["id-ingen", "id-sorna"], out
    rc, out, err = env.run("place", "someorg/Unknown-Model", "--dry-run")
    assert rc == 1 and "--allow-metadata-fetch" in out, out
    rc, out, err = env.run("place", "mlx-community/GLM-4.7-4bit")
    assert rc == 1 and "--dry-run" in err, err
    assert all(r.startswith("GET ") for r in env.requests()), env.requests()
    # RDMA mesh shows up in the cluster view
    (env.root / "shared" / "rdma").write_text("")
    rc, out, err = env.run("status", "--json")
    assert json.loads(out)["cluster"]["rdma_full_mesh"] is True
    # down: dry run first, then apply
    rc, out, err = env.run("down")
    assert rc == 0 and "would bootout" in out and env.nodes_running() == ["id-ingen", "id-sorna"]
    rc, out, err = env.run("down", "--apply")
    assert rc == 0 and out.count("stopped") == 2, out
    time.sleep(0.3)
    assert env.nodes_running() == [] and not list(env.root.glob("homes/*/exo-root/launchd/*.plist"))
    rc, out, err = env.run("status", "--json")
    assert rc == 3 and json.loads(out)["state"] == "down"


@with_env(nodes=("ingen", "sorna", "nublar"), install=("ingen", "sorna", "nublar"))
def test_three_nodes_discover_each_other_and_bootstrap_lists_both_peers(env):
    rc, out, err = env.run("up", "--apply", "--wait", "30", "--poll", "1", "--json")
    j = json.loads(out)
    assert rc == 0 and j["peers"] == 3, (rc, out)
    for f in (env.root / "shared" / "nodes").iterdir():
        a = json.loads(f.read_text())["argv"]
        assert a[a.index("--bootstrap-peers") + 1].count("/ip4/") == 2
    env.run("down", "--apply")


@with_env()
def test_up_refuses_busy_port_and_missing_install_and_reports_timeout(env):
    env.fake("sorna", "port_41010")
    rc, out, err = env.run("up", "--apply", "--wait", "3", "--poll", "1")
    assert rc == 3 and "port busy" in out, (rc, out)
    assert env.nodes_running() == ["id-ingen"], env.nodes_running()          # ingen did start, sorna was left alone
    env.run("down", "--apply")
    shutil.rmtree(env.homes["sorna"] / "exo-root")
    (env.homes["sorna"] / ".fake" / "port_41010").unlink()
    rc, out, err = env.run("up")
    assert rc == 3 and "not installed" in out, out


@with_env()
def test_unreachable_node_is_reported_not_fatal(env):
    env.cfg["nodes"][1]["host"] = "down"
    env.write_cfg()
    rc, out, err = env.run("status", "--json")
    j = json.loads(out)
    assert rc == 3 and j["nodes"][1]["reachable"] is False and "Connection refused" in j["nodes"][1]["error"], out
    rc, out, err = env.run("doctor")
    assert rc == 3 and "reachable:sorna" in out


@with_env()
def test_doctor_ok_then_each_failure_is_reported_and_nothing_is_changed(env):
    rc, out, err = env.run("doctor", "--json")
    j = json.loads(out)
    assert rc == 0 and not [c for c in j["checks"] if c["level"] == "fail"], out
    assert any(c["check"] == "macos-build" and c["level"] == "ok" for c in j["checks"])
    assert any(c["check"] == "node:nublar" and c["level"] == "info" for c in j["checks"])
    env.fake("sorna", "build", "26B999")
    rc, out, err = env.run("doctor")
    assert rc == 3 and "builds differ" in out, out
    env.fake("sorna", "build", "26B131")
    env.fake("ingen", "rdma", "disabled")
    env.fake("ingen", "bridge0")
    rc, out, err = env.run("doctor")
    assert rc == 0 and "[warn]" in out and "bridge0 exists" in out and "rdma_ctl status: 'disabled'" in out, out
    env.fake("sorna", "ifconfig", "")
    (env.root / "noping").write_text("")
    env.fake("sorna", "darkbloom")
    rc, out, err = env.run("doctor")
    assert rc == 3 and "NOT configured" in out and "does not answer" in out and "process running" in out, out
    log = (env.root / "launchctl.log")
    assert not log.exists() or "bootstrap" not in log.read_text()


@with_env(install=("ingen",))
def test_install_dry_run_then_apply_copies_tree_and_verifies(env):
    rc, out, err = env.run("install")
    assert rc == 0 and "would rsync" in out and "already installed" in out, out
    assert not (env.homes["sorna"] / "exo-root" / "src").exists()
    # build node has the fake tree; add a node_modules dir and a models dir that must not be copied
    root = env.homes["ingen"] / "exo-root"
    (root / "src" / "dashboard" / "node_modules").mkdir(parents=True)
    (root / "src" / "dashboard" / "node_modules" / "x").write_text("x")
    (root / "models").mkdir()
    (root / "models" / "big").write_text("weights")
    (root / "src" / "src" / "exo" / "shared" / "models").mkdir(parents=True)        # a package dir named models is source
    (root / "src" / "src" / "exo" / "shared" / "models" / "model_cards.py").write_text("x = 1\n")
    rc, out, err = env.run("install", "--apply", "--json")
    j = json.loads(out)
    assert rc == 0 and j["results"][1]["action"] == "copied", out
    dst = env.homes["sorna"] / "exo-root"
    assert (dst / "src" / ".venv" / "bin" / "exo").exists() and (dst / "INSTALLED").exists()
    assert (dst / "src" / "src" / "exo" / "shared" / "models" / "model_cards.py").exists()
    assert not (dst / "models").exists() and not (dst / "src" / "dashboard" / "node_modules").exists()
    rc, out, err = env.run("status", "--json")
    assert json.loads(out)["nodes"][1]["installed"] is True


def test_source_never_does_the_forbidden_things():
    src = Path(SCRIPT).read_text().split('"""', 2)[2]        # code only, the docstring says what it never does
    for bad in ("sudo", "networksetup -set", "networksetup -create", "rdma_ctl enable", "rdma_ctl disable", "pmset", "sysctl -w",
                "ifconfig bridge0 destroy", "ifconfig en", "darkbloom stop", "bloomgauge", "method=\"POST\"", "method=\"DELETE\"",
                "/instance\"", "download/start"):
        assert bad not in src, bad
    assert '"--offline", "--no-downloads"' in src
    assert src.count("urllib.request.Request(") == 1 and 'method="GET"' in src


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    passed = failed = 0
    for t in tests:
        try:
            t()
            print("  PASS:", t.__name__)
            passed += 1
        except Exception as e:
            import traceback
            print("  FAIL:", t.__name__, "-", repr(e))
            traceback.print_exc()
            failed += 1
    print("\n%d/%d passed" % (passed, passed + failed))
    sys.exit(1 if failed else 0)
