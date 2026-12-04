"""Tests for model-pool-sync.py. The real script runs as a subprocess against a pool folder and two fake peers on
this machine. Stubs chosen by env override: MPS_DARKBLOOM is a fake `darkbloom` that lists the model folders in
FAKE_CACHE and prints catalog.json; MPS_SSH is a fake ssh that maps a host name to a peer folder (setting
FAKE_CACHE, MPS_DARKBLOOM and MPS_RAM_BYTES for it) and runs the command with sh, so tar|ssh really copies.
Run (in claude-sandbox, needs tar and find): python3 test-model-pool-sync.py"""
import fcntl
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SCRIPT = str(Path(__file__).resolve().parent / "model-pool-sync.py")
PY = sys.executable
GiB = 2 ** 30

DARKBLOOM_STUB = r'''#!PY
import json, os, sys
cache = os.environ["FAKE_CACHE"]
root = os.path.dirname(cache)
args = sys.argv[1:]
if args[:2] == ["models", "catalog"]:
    if os.path.exists(os.environ["FAKE_ROOT"] + "/catalog_fail"):
        sys.exit(1)
    print(open(os.environ["FAKE_ROOT"] + "/catalog.json").read())
elif args[:2] == ["models", "list"]:
    if os.path.exists(root + "/list_fail"):
        sys.exit(2)
    hide = open(root + "/hide").read().split() if os.path.exists(root + "/hide") else []
    rows = []
    for d in sorted(os.listdir(cache)):
        if not d.startswith("models--") or not os.path.isdir(os.path.join(cache, d)):
            continue
        mid = d[len("models--"):].replace("--", "/")
        if mid in hide:
            continue
        size = sum(os.path.getsize(os.path.join(r, f)) for r, _, fs in os.walk(os.path.join(cache, d)) for f in fs)
        rows.append({"id": mid, "size_bytes": size, "estimated_memory_gb": 1})
    print(json.dumps({"cacheDirectory": cache, "models": rows}))
else:
    sys.exit(9)
'''

SSH_STUB = r'''#!PY
import os, subprocess, sys
root = os.environ["FAKE_ROOT"]
host, cmd = sys.argv[1], sys.argv[2:]
open(root + "/ssh.log", "a").write(host + " " + " ".join(cmd) + "\n")
peer = os.path.join(root, "peers", host)
if host == "down" or not os.path.isdir(peer) or os.path.exists(peer + "/down"):
    sys.stderr.write("ssh: connect to host %s: Connection refused\n" % host)
    sys.exit(255)
env = dict(os.environ, FAKE_CACHE=peer + "/hub", MPS_DARKBLOOM=root + "/darkbloom",
           MPS_RAM_BYTES=open(peer + "/ram").read().strip())
sys.exit(subprocess.call(["sh", "-c", " ".join(cmd)], env=env))
'''

CATALOG = [
    {"id": "small-a", "active": True, "min_ram_gb": 24},        # pool only: pushed to both peers
    {"id": "Org/slash-b", "active": True, "min_ram_gb": 24},    # peerA only: pulled, then pushed to peerB
    {"id": "big-c", "active": True, "min_ram_gb": 128, "version": "v1", "size_gb": 0.001},         # pool only, needs more memory than the peers have
    {"id": "old-d", "active": False, "min_ram_gb": 24},         # pool only, not active
    {"id": "shared-e", "active": True, "min_ram_gb": 24},       # pool and peerA (different bytes): left alone
    {"id": "../evil", "active": True, "min_ram_gb": 24},        # unsafe id: never copied
]


def write_model(cache, mid, seed, extra=b""):
    d = Path(cache) / ("models--" + mid.replace("/", "--"))
    snap = d / "snapshots" / (".revision-" + hashlib.sha256(seed.encode()).hexdigest())
    snap.mkdir(parents=True)
    (d / "refs").mkdir()
    (d / "refs" / "main").write_text(snap.name + "\n")
    (snap / "config.json").write_text(json.dumps({"model": mid, "seed": seed}))
    (snap / "model.safetensors").write_bytes(os.urandom(200_000) + seed.encode() + extra)
    return d


def tree_digest(path):
    """{relative path: sha256} of every file under path (empty when it does not exist)."""
    out = {}
    for r, _, fs in os.walk(path):
        for f in fs:
            p = os.path.join(r, f)
            out[os.path.relpath(p, path)] = hashlib.sha256(open(p, "rb").read()).hexdigest()
    return out


class Env:
    def __init__(self):
        self.root = Path(tempfile.mkdtemp(prefix="mps-"))
        self.pool = self.root / "nvme" / "hf-cache"
        self.pool.mkdir(parents=True)
        for name, stub in (("darkbloom", DARKBLOOM_STUB), ("ssh", SSH_STUB)):
            p = self.root / name
            p.write_text(stub.replace("#!PY", "#!" + PY))
            p.chmod(0o755)
        (self.root / "catalog.json").write_text(json.dumps(CATALOG))
        for peer in ("peerA", "peerB"):
            (self.root / "peers" / peer / "hub").mkdir(parents=True)
            (self.root / "peers" / peer / "ram").write_text(str(96 * GiB))
        (self.root / "peers.json").write_text(json.dumps([
            {"name": "peerA", "hosts": ["down", "peerA"]},
            {"name": "peerB", "hosts": ["peerB"]},
            {"name": "gone", "hosts": ["down"]},
        ]))
        for mid in ("small-a", "big-c", "old-d", "shared-e"):
            write_model(self.pool, mid, "pool-" + mid)
        write_model(self.peer("peerA"), "Org/slash-b", "peerA-b")
        write_model(self.peer("peerA"), "shared-e", "peerA-e")        # differs from the pool's copy
        write_model(self.peer("peerA"), "local-only-f", "peerA-f")    # not in the catalog
        write_model(self.peer("peerA"), "../evil", "peerA-evil")
        (self.root / "cluster.json").write_text(json.dumps({"leader": "peerA", "follower": "peerB", "macs": {}}))

    def peer(self, name):
        return self.root / "peers" / name / "hub"

    def model(self, cache, mid):
        return Path(cache) / ("models--" + mid.replace("/", "--"))

    def env(self, **kw):
        e = dict(os.environ, FAKE_ROOT=str(self.root), FAKE_CACHE=str(self.pool),
                 MPS_PEERS=str(self.root / "peers.json"), MPS_STATE=str(self.root / "state.json"),
                 MPS_LOCK=str(self.root / "sync.lock"), MPS_DARKBLOOM=str(self.root / "darkbloom"),
                 MPS_SSH=str(self.root / "ssh"), MPS_SETTLE_S="0", MPS_DISK_FLOOR_GB="0",
                 MPS_CLONE_ANY="1", MPS_CLUSTER=str(self.root / "cluster.json"), MPS_LOCAL_RAM_BYTES=str(64 * GiB))
        e.update({k: str(v) for k, v in kw.items()})
        return e

    def run(self, *args, **kw):
        p = subprocess.run([PY, SCRIPT, *args], env=self.env(**kw), capture_output=True, text=True, timeout=120)
        return p.returncode, p.stdout + p.stderr

    def digests(self):
        return {"pool": tree_digest(self.root / "nvme"),
                "peerA": tree_digest(self.root / "peers" / "peerA"),
                "peerB": tree_digest(self.root / "peers" / "peerB")}

    def state(self):
        return json.loads((self.root / "state.json").read_text())

    def has(self, cache, mid):
        return self.model(cache, mid).is_dir()

    def same(self, a, b):
        return tree_digest(a) == tree_digest(b) and tree_digest(a)

    def age(self, path, seconds=7200):
        t = time.time() - seconds
        for r, ds, fs in os.walk(path):
            for f in fs:
                os.utime(os.path.join(r, f), (t, t))


def staging_empty(env):
    for d in (env.pool / ".model-pool-staging", env.peer("peerA") / ".model-pool-staging",
              env.peer("peerB") / ".model-pool-staging"):
        if d.exists() and any(d.iterdir()):
            return False
    return True


# ------------------------------------------------------------------------------------------------ tests
def test_dry_run_prints_the_plan_and_changes_nothing():
    env = Env()
    before = env.digests()
    rc, out = env.run()
    assert rc == 0, out
    assert "DRY-RUN" in out
    assert "would pull Org/slash-b" in out and "from peerA" in out, out
    assert "would push small-a" in out and "to peerA" in out, out
    assert "would push Org/slash-b" in out and "to peerB" in out, out      # planned pull goes on to peerB
    for bad in ("big-c", "old-d", "local-only-f", "evil"):
        assert "would push %s" % bad not in out and "would pull %s" % bad not in out, (bad, out)
    assert not any("shared-e" in l and "peerA" in l for l in out.splitlines()), out
    assert env.digests() == before
    assert not (env.root / "state.json").exists()


def test_apply_copies_what_each_mac_lacks_and_touches_nothing_else():
    env = Env()
    shared_a = tree_digest(env.model(env.peer("peerA"), "shared-e"))
    pool_before = {m: tree_digest(env.model(env.pool, m)) for m in ("small-a", "big-c", "old-d", "shared-e")}
    rc, out = env.run("--apply")
    assert rc == 0, out
    assert "gone: skipped, not reachable" in out, out
    assert "peerA: via peerA" in out, out
    # pull: identical bytes in the pool
    assert env.same(env.model(env.peer("peerA"), "Org/slash-b"), env.model(env.pool, "Org/slash-b")), out
    # pushes
    for peer in ("peerA", "peerB"):
        assert env.same(env.model(env.pool, "small-a"), env.model(env.peer(peer), "small-a")), (peer, out)
        for mid in ("big-c", "old-d"):
            assert not env.has(env.peer(peer), mid), (peer, mid)
    assert env.same(env.model(env.peer("peerA"), "Org/slash-b"), env.model(env.peer("peerB"), "Org/slash-b"))
    assert env.same(env.model(env.pool, "shared-e"), env.model(env.peer("peerB"), "shared-e"))
    # never overwritten, never pulled outside the catalog, never an unsafe id
    assert tree_digest(env.model(env.peer("peerA"), "shared-e")) == shared_a
    assert {m: tree_digest(env.model(env.pool, m)) for m in pool_before} == pool_before
    assert not env.has(env.pool, "local-only-f")
    assert not any("evil" in p.name for p in env.pool.iterdir())
    assert not (env.root / "nvme" / "models--..--evil").exists()
    assert "pool: Darkbloom lists every pulled model" in out, out
    assert "peerA: Darkbloom lists every copied model" in out and "peerB: Darkbloom lists every copied model" in out
    assert staging_empty(env)
    st = env.state()
    assert "Org/slash-b" in st["seen"]["pool"] and "small-a" in st["seen"]["peerB"], st


def test_second_run_has_nothing_to_do():
    env = Env()
    assert env.run("--apply")[0] == 0
    before = env.digests()
    rc, out = env.run("--apply")
    assert rc == 0, out
    assert " push " not in out and " pull " not in out and "would" not in out, out
    assert env.digests() == before


def test_a_model_removed_from_a_mac_is_never_copied_back():
    env = Env()
    assert env.run("--apply")[0] == 0
    shutil.rmtree(env.model(env.peer("peerA"), "small-a"))
    shutil.rmtree(env.model(env.pool, "Org/slash-b"))
    rc, out = env.run("--apply")
    assert rc == 0, out
    assert "push small-a to peerA: skipped, removed there earlier" in out, out
    assert "pull Org/slash-b from peerA: skipped, removed from the pool earlier" in out, out
    assert not env.has(env.peer("peerA"), "small-a")
    assert not env.has(env.pool, "Org/slash-b")
    # peerB keeps its copy, and the pool doesn't take it back from peerB either
    assert env.has(env.peer("peerB"), "Org/slash-b")
    assert "pull Org/slash-b from peerB: skipped, removed from the pool earlier" in out, out


def test_a_model_put_back_by_hand_clears_its_removal():
    env = Env()
    assert env.run("--apply")[0] == 0
    shutil.copytree(env.model(env.peer("peerA"), "small-a"), env.root / "keep")
    shutil.rmtree(env.model(env.peer("peerA"), "small-a"))
    assert env.run("--apply")[0] == 0
    assert "small-a" in env.state()["removed"]["peerA"]
    shutil.copytree(env.root / "keep", env.model(env.peer("peerA"), "small-a"))
    assert env.run("--apply")[0] == 0
    assert "small-a" not in env.state()["removed"]["peerA"]


def test_a_failed_copy_is_reported_left_in_staging_and_resumed_next_run():
    env = Env()
    bad = next(env.model(env.peer("peerA"), "Org/slash-b").rglob("model.safetensors"))
    bad.chmod(0)
    rc, out = env.run("--apply")
    assert rc == 1, out
    assert "pull Org/slash-b" in out and "copy failed" in out, out
    assert not env.has(env.pool, "Org/slash-b")
    assert (env.pool / ".model-pool-staging" / "models--Org--slash-b").is_dir()      # partial copy kept
    assert "failed" in out.splitlines()[-1], out
    bad.chmod(0o644)
    rc, out = env.run("--apply")
    assert rc == 0, out
    assert env.same(env.model(env.peer("peerA"), "Org/slash-b"), env.model(env.pool, "Org/slash-b"))
    assert staging_empty(env)


def test_a_file_error_on_one_model_is_reported_and_the_run_goes_on():
    env = Env()
    env.pool.chmod(0o555)          # the pool cache is read-only: no staging folder there
    try:
        rc, out = env.run("--apply")
    finally:
        env.pool.chmod(0o755)
    assert rc == 1, out
    assert "pull Org/slash-b" in out and "failed: " in out, out
    assert "Traceback" not in out, out
    assert env.has(env.peer("peerB"), "small-a"), out


def test_disk_floor_skips_copies():
    env = Env()
    before = env.digests()
    rc, out = env.run("--apply", MPS_DISK_FLOOR_GB=10 ** 9)
    assert rc == 0, out
    assert "skipped, pool would drop under" in out and "skipped, it would drop under" in out, out
    assert env.digests() == before


def test_models_still_being_written_are_skipped_until_they_settle():
    env = Env()
    before = env.digests()
    rc, out = env.run("--apply", MPS_SETTLE_S=600)
    assert rc == 0, out
    assert "pull Org/slash-b from peerA: skipped, still being written" in out, out
    assert "push small-a to peerA: skipped, still being written in the pool" in out, out
    assert env.digests() == before
    env.age(env.root / "nvme")
    env.age(env.root / "peers")
    rc, out = env.run("--apply", MPS_SETTLE_S=600)
    assert rc == 0, out
    assert env.has(env.pool, "Org/slash-b") and env.has(env.peer("peerB"), "small-a"), out


def test_one_run_at_a_time():
    env = Env()
    with open(env.root / "sync.lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        before = env.digests()
        rc, out = env.run("--apply")
    assert rc == 0 and "another model-pool-sync run is going" in out, out
    assert env.digests() == before


def test_unreadable_catalog_does_nothing():
    env = Env()
    (env.root / "catalog_fail").write_text("")
    before = env.digests()
    rc, out = env.run("--apply")
    assert rc != 0 and "catalog read failed" in out, out
    assert env.digests() == before


def test_a_peer_whose_list_fails_is_skipped_and_the_rest_still_sync():
    env = Env()
    (env.root / "peers" / "peerB" / "list_fail").write_text("")
    rc, out = env.run("--apply")
    assert rc == 0, out
    assert "peerB: skipped, model list failed" in out, out
    assert env.has(env.peer("peerA"), "small-a") and not env.has(env.peer("peerB"), "small-a")


def test_a_copy_darkbloom_does_not_list_fails_and_is_not_taken_for_a_removal():
    env = Env()
    (env.root / "peers" / "peerB" / "hide").write_text("small-a")
    rc, out = env.run("--apply")
    assert rc == 1, out
    assert "peerB: Darkbloom lists all but small-a" in out, out
    assert "small-a" not in env.state()["seen"]["peerB"]
    os.remove(env.root / "peers" / "peerB" / "hide")
    rc, out = env.run("--apply")
    assert rc == 0, out
    assert "small-a" not in env.state()["removed"]["peerB"]


def test_memory_fit_uses_each_peers_ram():
    env = Env()
    (env.root / "peers" / "peerB" / "ram").write_text(str(256 * GiB))
    rc, out = env.run("--apply")
    assert rc == 0, out
    assert env.has(env.peer("peerB"), "big-c") and not env.has(env.peer("peerA"), "big-c")


def test_place_helpers_never_replace_an_existing_folder():
    spec = importlib.util.spec_from_file_location("mps", SCRIPT)
    mps = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mps)
    env = Env()
    stage = env.pool / ".model-pool-staging"
    stage.mkdir()
    src = write_model(stage, "small-a", "staged")
    final = env.model(env.pool, "small-a")
    keep = tree_digest(final)
    assert mps.place_local(str(src), str(final)) == "exists"
    assert tree_digest(final) == keep and not src.exists()
    # remote: same over the fake ssh
    os.environ.update(env.env())
    peer = mps.Peer({"name": "peerA", "hosts": ["peerA"]})
    peer.connect()
    peer.probe()
    pstage = env.peer("peerA") / ".model-pool-staging"
    pstage.mkdir()
    psrc = write_model(pstage, "shared-e", "staged")
    pfinal = env.model(env.peer("peerA"), "shared-e")
    pkeep = tree_digest(pfinal)
    assert mps.place_remote(peer, str(psrc), str(pfinal), psrc.name) == "exists"
    assert tree_digest(pfinal) == pkeep and not psrc.exists()
    psrc = write_model(pstage, "new-g", "staged")
    pfinal = env.model(env.peer("peerA"), "new-g")
    assert mps.place_remote(peer, str(psrc), str(pfinal), psrc.name) == "ok"
    assert pfinal.is_dir() and not psrc.exists()


def test_copies_carry_symlinks_empty_folders_and_many_files_over_parallel_streams():
    env = Env()
    d = env.model(env.pool, "small-a")
    (d / "blobs").mkdir()
    for i in range(5):
        (d / "blobs" / ("b%d" % i)).write_bytes(os.urandom(50_000 + i))
    snap = next((d / "snapshots").iterdir())
    os.symlink("../../blobs/b0", snap / "shard0.safetensors")
    (d / ".no_exist").mkdir()
    rc, out = env.run("--apply", MPS_STREAMS=3)
    assert rc == 0, out
    assert "3 streams" in out, out
    for peer in ("peerA", "peerB"):
        dst = env.model(env.peer(peer), "small-a")
        assert env.same(d, dst), (peer, out)
        link = next((dst / "snapshots").iterdir()) / "shard0.safetensors"
        assert link.is_symlink() and os.readlink(link) == "../../blobs/b0", peer
        assert (dst / ".no_exist").is_dir(), peer
    assert not any(env.peer("peerB").rglob("._*")), "AppleDouble files copied"
    assert staging_empty(env)


def test_a_resumed_copy_sends_only_what_is_missing_and_drops_stray_files():
    env = Env()
    src = env.model(env.pool, "small-a")
    stage = env.peer("peerB") / ".model-pool-staging" / "models--small-a"
    shutil.copytree(src, stage, symlinks=True)
    cut = next(stage.rglob("model.safetensors"))
    cut.write_bytes(cut.read_bytes()[:1000])                 # what a stopped copy leaves
    (stage / ".model.safetensors.Xa1b2c").write_bytes(b"an old rsync temp file")
    rc, out = env.run("--apply")
    assert rc == 0, out
    dst = env.model(env.peer("peerB"), "small-a")
    assert env.same(src, dst), out
    assert not (dst / ".model.safetensors.Xa1b2c").exists(), out
    assert "2 file(s) already there" in out, out           # refs/main and config.json were not sent again
    assert staging_empty(env)


def test_a_peer_reached_only_on_its_lan_address_waits_for_thunderbolt():
    env = Env()
    peers = [{"name": "peerA", "hosts": ["down", "peerA"], "lan_hosts": ["peerA"]},
             {"name": "peerB", "hosts": ["peerB"], "lan_hosts": ["somewhere-else"]}]
    (env.root / "peers.json").write_text(json.dumps(peers))
    rc, out = env.run("--apply")
    assert rc == 0, out
    assert "peerA: via peerA (LAN only: copies wait for Thunderbolt)" in out, out
    assert "pull Org/slash-b from peerA: waits for Thunderbolt" in out, out
    assert "push small-a to peerA: waits for Thunderbolt" in out, out
    assert not env.has(env.pool, "Org/slash-b") and not env.has(env.peer("peerA"), "small-a"), out
    assert env.has(env.peer("peerB"), "small-a"), out       # reached at its first address: copies go
    peers[0]["lan_copies"] = True
    (env.root / "peers.json").write_text(json.dumps(peers))
    rc, out = env.run("--apply")
    assert rc == 0, out
    assert env.has(env.pool, "Org/slash-b") and env.has(env.peer("peerA"), "small-a"), out


def test_listing_parser_reads_macos_find_ls_lines():
    spec = importlib.util.spec_from_file_location("mps", SCRIPT)
    mps = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mps)
    text = ("12345678        8 -rw-r--r--    1 owner             staff            5366101717 Nov 30 14:00 ./snapshots/x/model 1.safetensors\n"
            "12345679        0 lrwxr-xr-x    1 owner             staff                    52 Nov 30  2025 ./snapshots/x/l -> ../../blobs/b0\n"
            "12345680        0 drwxr-xr-x    3 owner             staff                    96 Nov 30 14:00 ./snapshots/x\n"
            "12345681        8 -rw-r--r--    1 owner             staff                  6148 Nov 30 14:00 ./.DS_Store\n")
    files, links, dirs = mps._parse_ls(text)
    assert files == {"./snapshots/x/model 1.safetensors": 5366101717}, files
    assert links == {"./snapshots/x/l"} and dirs == {"./snapshots/x"}, (links, dirs)
    for bad in ("garbage\n", "1 2 -rw-r--r-- 1 u g notanumber Nov 30 14:00 ./f\n"):
        try:
            mps._parse_ls(bad)
            raise AssertionError("parsed %r" % bad)
        except mps.CopyError:
            pass


def test_copy_tree_only_ever_writes_into_staging():
    spec = importlib.util.spec_from_file_location("mps", SCRIPT)
    mps = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mps)
    try:
        mps.copy_tree(mps.Peer({"name": "x", "hosts": []}), "push", "/a/models--m", "/b/hf-cache/models--m")
        raise AssertionError("wrote outside staging")
    except ValueError:
        pass


def test_folder_names():
    spec = importlib.util.spec_from_file_location("mps", SCRIPT)
    mps = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mps)
    assert mps.folder("EigenLabs/Qwen3.8-27B-4bit-mtp") == "models--EigenLabs--Qwen3.8-27B-4bit-mtp"
    assert mps.folder("gemma-4-26b-8bit") == "models--gemma-4-26b-8bit"
    for bad in ("../x", "a/../b", "a b", "a;rm", "a$(x)", ""):
        assert mps.folder(bad) is None, bad


# ------------------------------------------------------------------------------------------------ cluster store
STORE = "darkbloom-cluster-models"


def store_of(env, where):
    return (env.root / "nvme" / STORE) if where == "pool" else (env.root / "peers" / where / STORE)


def put_store(path, name="big-c-v1", seed="s"):
    d = Path(path) / name
    d.mkdir(parents=True)
    (d / "manifest.json").write_text(json.dumps({"created_at": seed, "files": ["w.bin"]}))
    (d / "w.bin").write_bytes(os.urandom(5000) + seed.encode())
    return d


def store_tree(env):
    return {w: tree_digest(store_of(env, w)) for w in ("pool", "peerA", "peerB")}


def test_store_is_untouched_without_the_flag():
    env = Env()
    put_store(store_of(env, "pool"))
    rc, out = env.run("--apply")
    assert rc == 0, out
    assert "store" not in out.lower().replace("darkbloom-cluster-models", ""), out
    assert not store_of(env, "peerA").exists() and not store_of(env, "peerB").exists()


def test_store_dry_run_plans_pair_only_models_and_changes_nothing():
    env = Env()
    put_store(store_of(env, "pool"))
    before = store_tree(env)
    rc, out = env.run("--store")
    assert rc == 0, out
    assert "1 model(s) need the pair" in out, out
    assert "would push store big-c-v1" in out and "to peerA" in out and "to peerB" in out, out
    assert store_tree(env) == before


def test_store_apply_copies_whole_folders_to_both_studios_and_only_adds():
    env = Env()
    src = put_store(store_of(env, "pool"))
    other = put_store(store_of(env, "pool"), "gemma-4-26b-8bit-x", "g")     # not pair-only: never copied
    keep = tree_digest(src)
    rc, out = env.run("--store", "--apply")
    assert rc == 0, out
    for peer in ("peerA", "peerB"):
        d = store_of(env, peer) / "big-c-v1"
        assert tree_digest(d) == keep, (peer, out)                       # manifest.json byte for byte
        assert not (store_of(env, peer) / other.name).exists()
        assert not (store_of(env, peer) / ".model-pool-store-staging").exists()
        assert not any(store_of(env, peer).glob(".*")), "staging must be beside the store, not inside"
        assert (env.root / "peers" / peer / ".model-pool-store-staging").is_dir()
        assert not any((env.root / "peers" / peer / ".model-pool-store-staging").iterdir())
    assert tree_digest(src) == keep
    rc, out = env.run("--store", "--apply")
    assert rc == 0 and "store push" not in out and "would" not in out, out


def test_store_never_overwrites_a_folder_a_studio_already_has():
    env = Env()
    put_store(store_of(env, "pool"), seed="pool")
    mine = put_store(store_of(env, "peerA"), seed="peerA")
    keep = tree_digest(mine)
    rc, out = env.run("--store", "--apply")
    assert rc == 0, out
    assert tree_digest(mine) == keep
    assert tree_digest(store_of(env, "peerB") / "big-c-v1") == tree_digest(store_of(env, "pool") / "big-c-v1")


def test_store_pulls_a_studios_copy_into_the_pool_then_pushes_it_on():
    env = Env()
    d = put_store(store_of(env, "peerA"), seed="A")
    rc, out = env.run("--store", "--apply")
    assert rc == 0, out
    assert "store pull big-c-v1 from peerA: ok" in out, out
    for w in ("pool", "peerB"):
        assert tree_digest(store_of(env, w) / "big-c-v1") == tree_digest(d), w


def test_store_reports_a_model_no_store_has_and_makes_nothing():
    env = Env()
    rc, out = env.run("--store", "--apply")
    assert rc == 0, out
    assert "in no store" in out and "must create it first" in out, out
    assert not store_of(env, "pool").exists() and not store_of(env, "peerA").exists()


def test_store_removed_folder_is_never_put_back():
    env = Env()
    put_store(store_of(env, "pool"))
    assert env.run("--store", "--apply")[0] == 0
    shutil.rmtree(store_of(env, "peerA") / "big-c-v1")
    rc, out = env.run("--store", "--apply")
    assert rc == 0, out
    assert "store push big-c-v1 to peerA: skipped, removed there earlier" in out, out
    assert not (store_of(env, "peerA") / "big-c-v1").exists()


def test_store_disk_floor_and_a_missing_studio():
    env = Env()
    put_store(store_of(env, "pool"))
    before = store_tree(env)
    rc, out = env.run("--store", "--apply", MPS_DISK_FLOOR_GB=10 ** 9)
    assert rc == 0 and "it would drop under" in out, out
    assert store_tree(env) == before
    (env.root / "peers" / "peerB" / "down").write_text("")
    rc, out = env.run("--store", "--apply")
    assert rc == 0 and "store: skipped, both Studios must answer" in out, out
    assert store_tree(env) == before


def test_store_pair_only_is_decided_from_the_catalog_not_an_id():
    env = Env()
    put_store(store_of(env, "pool"))
    (env.root / "peers" / "peerA" / "ram").write_text(str(192 * GiB))      # one Mac now holds 128 GB: not pair-only
    rc, out = env.run("--store")
    assert rc == 0 and "0 model(s) need the pair" in out, out


# ------------------------------------------------------------------------------------------------ content verification
import contextlib
import io


def load_mod(env):
    """Import model-pool-sync.py in this process with the test env applied (restored by the returned closer)."""
    saved = dict(os.environ)
    os.environ.update(env.env())
    spec = importlib.util.spec_from_file_location("mps_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod, lambda: (os.environ.clear(), os.environ.update(saved))


class FakePeer:
    """A 'remote' that is this machine: sh runs bash -s locally."""
    def __init__(self, name, cache):
        self.name, self.cache, self.calls = name, str(cache), 0

    def sh(self, script, timeout=0):
        self.calls += 1
        p = subprocess.run(["bash", "-s"], input=script, capture_output=True, text=True)
        return p.returncode, p.stdout, p.stderr

    def settling_path(self, path):
        return False

    def staging(self):
        return self.cache + "/.model-pool-staging"


def hide(root, where, *mids):
    (Path(root) / where / "hide").write_text(" ".join(mids))


def test_pull_skips_a_model_the_list_omits_when_its_folder_is_there_and_identical():
    env = Env()
    shutil.copytree(env.model(env.peer("peerA"), "Org/slash-b"), env.model(env.pool, "Org/slash-b"))
    hide(env.root, "nvme", "Org/slash-b")                 # Darkbloom here does not list it (e.g. not enough RAM)
    before = tree_digest(env.model(env.pool, "Org/slash-b"))
    rc, out = env.run("--apply")
    assert rc == 0, out
    assert "Org/slash-b: verified identical, skipped" in out, out
    assert "pull Org/slash-b from peerA: copy" not in out and "pull Org/slash-b (" not in out, out
    assert tree_digest(env.model(env.pool, "Org/slash-b")) == before
    assert staging_empty(env)
    assert any(env.state()["hashes"].values()), "hashes should be cached in the state file"


def test_push_skips_a_model_the_peer_omits_when_its_folder_is_there_and_identical_one_ssh_check():
    env = Env()
    shutil.copytree(env.model(env.pool, "small-a"), env.model(env.peer("peerA"), "small-a"))
    hide(env.root, "peers/peerA", "small-a")
    rc, out = env.run("--apply")
    assert rc == 0, out
    assert "small-a: verified identical, skipped" in out, out
    assert not any(l.startswith("  push small-a") and " to peerA" in l for l in out.splitlines()), out
    assert env.same(env.model(env.pool, "small-a"), env.model(env.peer("peerB"), "small-a"))   # peerB still got it
    # the existence check is one call per peer: Peer.existing is exercised directly below
    fp = FakePeer("p", env.peer("peerA"))
    mod, done = load_mod(env)
    try:
        fp.cache = str(env.peer("peerA"))
        got = mod.Peer.existing(fp, ["models--small-a", "models--nothere", "models--Org--slash-b"])
        assert got == {"models--small-a", "models--Org--slash-b"} and fp.calls == 1, (got, fp.calls)
    finally:
        done()


def test_pull_repair_copies_only_the_truncated_and_missing_files_then_swaps():
    env = Env()
    mine = env.model(env.pool, "Org/slash-b")
    shutil.copytree(env.model(env.peer("peerA"), "Org/slash-b"), mine)
    snap = next((mine / "snapshots").iterdir())
    big = snap / "model.safetensors"
    big.write_bytes(big.read_bytes()[:1000])              # truncated
    (snap / "config.json").unlink()                       # missing
    untouched = tree_digest(mine / "refs")
    hide(env.root, "nvme", "Org/slash-b")
    rc, out = env.run("--apply")
    assert rc == 0, out
    assert "Org/slash-b: repaired 2 file(s)" in out, out
    assert env.same(env.model(env.peer("peerA"), "Org/slash-b"), mine), out
    assert tree_digest(mine / "refs") == untouched
    assert not (env.pool / ".model-pool-staging" / "models--Org--slash-b.replaced").exists()
    assert staging_empty(env), list((env.pool / ".model-pool-staging").iterdir())


def test_push_repair_fixes_a_same_size_corrupt_file_on_the_peer():
    env = Env()
    theirs = env.model(env.peer("peerA"), "small-a")
    shutil.copytree(env.model(env.pool, "small-a"), theirs)
    f = next((theirs / "snapshots").iterdir()) / "model.safetensors"
    data = bytearray(f.read_bytes())
    data[100] ^= 0xFF                                     # same size, different hash
    f.write_bytes(bytes(data))
    hide(env.root, "peers/peerA", "small-a")
    rc, out = env.run("--apply")
    assert rc == 0, out
    assert "small-a: repaired 1 file(s)" in out, out
    assert env.same(env.model(env.pool, "small-a"), theirs), out
    assert staging_empty(env)


def _darkbloom_manifest(snap, doc):
    (snap / ".darkbloom-manifest.json").write_text(json.dumps(doc, indent=2))


def test_pull_repairs_a_reordered_darkbloom_manifest_once_then_skips():
    # Byte compare, no per-file exceptions: a manifest that differs only in key order is a different file, so the
    # first run copies that one file; the next run finds the folders identical and writes nothing.
    env = Env()
    theirs, mine = env.model(env.peer("peerA"), "Org/slash-b"), env.model(env.pool, "Org/slash-b")
    doc = {"schema_version": 1, "files": [{"path": "config.json", "size_bytes": 12, "role": "config"}]}
    _darkbloom_manifest(next((theirs / "snapshots").iterdir()), doc)
    shutil.copytree(theirs, mine)
    reordered = {"files": [{"role": "config", "path": "config.json", "size_bytes": 12}], "schema_version": 1}
    _darkbloom_manifest(next((mine / "snapshots").iterdir()), reordered)
    hide(env.root, "nvme", "Org/slash-b")
    rc, out = env.run("--apply")
    assert rc == 0, out
    assert "Org/slash-b: repaired 1 file(s)" in out, out
    assert env.same(theirs, mine), out
    after = tree_digest(mine)
    rc, out = env.run("--apply")
    assert rc == 0, out
    assert "repaired" not in out and "copied" not in out, out
    assert tree_digest(mine) == after
    assert staging_empty(env)


def test_pull_repairs_a_darkbloom_manifest_whose_content_differs():
    env = Env()
    theirs, mine = env.model(env.peer("peerA"), "Org/slash-b"), env.model(env.pool, "Org/slash-b")
    _darkbloom_manifest(next((theirs / "snapshots").iterdir()), {"files": [{"path": "config.json", "size_bytes": 12}]})
    shutil.copytree(theirs, mine)
    _darkbloom_manifest(next((mine / "snapshots").iterdir()), {"files": [{"path": "config.json", "size_bytes": 13}]})
    hide(env.root, "nvme", "Org/slash-b")
    rc, out = env.run("--apply")
    assert rc == 0, out
    assert "Org/slash-b: repaired 1 file(s)" in out, out
    assert env.same(theirs, mine), out
    assert staging_empty(env)


def test_same_size_different_hash_with_both_sides_listing_it_is_a_conflict_and_untouched():
    env = Env()
    a, b = env.model(env.pool, "small-a"), env.model(env.peer("peerA"), "small-a")
    shutil.copytree(a, b)
    f = next((b / "snapshots").iterdir()) / "model.safetensors"
    data = bytearray(f.read_bytes())
    data[5] ^= 0x01
    f.write_bytes(bytes(data))
    before_a, before_b = tree_digest(a), tree_digest(b)
    mod, done = load_mod(env)
    try:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            act, plan = mod.gate(FakePeer("peerA", env.peer("peerA")), "push", "small-a", str(a), str(b), True,
                                 {"exists": []}, src_listed=True, dst_listed=True)
    finally:
        done()
    assert act == "skip" and plan is None and "CONFLICT" in buf.getvalue(), buf.getvalue()
    assert tree_digest(a) == before_a and tree_digest(b) == before_b


def test_an_unsettled_destination_is_skipped():
    env = Env()
    mine = env.model(env.pool, "Org/slash-b")
    shutil.copytree(env.model(env.peer("peerA"), "Org/slash-b"), mine)
    f = next((mine / "snapshots").iterdir()) / "model.safetensors"
    f.write_bytes(f.read_bytes()[:500])
    hide(env.root, "nvme", "Org/slash-b")
    env.age(env.root / "peers")
    for d in env.pool.iterdir():
        if d != mine:
            env.age(d)
    before = tree_digest(mine)
    rc, out = env.run("--apply", MPS_SETTLE_S=3600)
    assert rc == 0, out
    assert "the folder already there is still being written" in out, out
    assert tree_digest(mine) == before


def test_the_hash_cache_means_an_unchanged_file_is_not_hashed_again():
    env = Env()
    mod, done = load_mod(env)
    try:
        mod.HASHES.clear()
        calls = []
        real = mod._sha256_file
        mod._sha256_file = lambda p: (calls.append(p), real(p))[1]
        m = env.model(env.pool, "small-a")
        first = mod.local_manifest(str(m))
        n = len(calls)
        assert n == len(first[0]) and n > 0
        assert mod.local_manifest(str(m)) == first and len(calls) == n          # nothing re-hashed
        f = next((m / "snapshots").iterdir()) / "config.json"
        f.write_text("changed")
        os.utime(f, (time.time() + 5, time.time() + 5))
        again = mod.local_manifest(str(m))
        assert len(calls) == n + 1 and again != first                           # only the changed file
        # remote side: second manifest sends the cache back, so the script hashes nothing new
        fp = FakePeer("p", env.peer("peerA"))
        r1 = mod.remote_manifest(fp, str(m))
        assert r1 == again
        r2 = mod.remote_manifest(fp, str(m))
        assert r2 == r1 and fp.calls == 2
    finally:
        done()


def test_a_post_copy_hash_mismatch_means_no_rename():
    env = Env()
    mod, done = load_mod(env)
    try:
        peer = FakePeer("peerA", env.peer("peerA"))

        def fake_copy(peer_, direction, src, dst, streams=None):
            shutil.copytree(src, dst)
            f = next((Path(dst) / "snapshots").iterdir()) / "model.safetensors"
            data = bytearray(f.read_bytes())
            data[7] ^= 0x10                              # same size: only the hash can tell
            f.write_bytes(bytes(data))
            return 0, ""
        mod.copy_tree = fake_copy
        res = mod.pull(peer, "Org/slash-b", "models--Org--slash-b", str(env.pool))
        assert res.startswith("copy failed (verification failed"), res
        assert not (env.pool / "models--Org--slash-b").exists()
    finally:
        done()


def test_a_copy_that_ends_in_exists_is_recorded_and_not_repeated():
    env = Env()
    hide(env.root, "nvme", "Org/slash-b")
    mod, done = load_mod(env)
    calls = []
    try:
        def exists_pull(peer, mid, name, pool_cache, repair=None):
            calls.append(mid)
            os.makedirs(os.path.join(pool_cache, name, "snapshots"), exist_ok=True)     # appeared meanwhile
            return "exists"
        mod.pull = exists_pull
        with contextlib.redirect_stdout(io.StringIO()):
            assert mod.main(["--apply"]) == 0
        assert calls == ["Org/slash-b"], calls
        assert "pull|peerA|Org/slash-b" in json.loads((env.root / "state.json").read_text())["exists"]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            mod.main(["--apply"])
        assert calls == ["Org/slash-b"], calls            # not tried again
        assert "recorded as already there, skipped" in buf.getvalue(), buf.getvalue()
    finally:
        done()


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
