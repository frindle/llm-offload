#!/usr/bin/env python3
"""model-pool-sync.py: one pool of Darkbloom model weights across the Macs (the owner, 2026-11-30).

The pool is the M4 Max's model cache on the NVMe drive (darkbloom's cacheDirectory there,
/Volumes/NVMe-Models/hf-cache). Each Studio keeps its own copy on its internal SSD, which loads models
far faster than the NVMe enclosure can (13 vs 3.7 GB/s), copied over the Thunderbolt cable:

  pull  Studio -> pool: each model in Darkbloom's active catalog that a Studio has and the pool lacks
        (a model BloomGauge downloaded on a Studio lands in the pool too);
  push  pool -> Studio: each active catalog model in the pool that fits the Studio's memory (catalog
        min_ram_gb <= its RAM) and that it lacks.

Safety:
  * A folder that is already there is never trusted by name: its contents are checked against the source's (every
    file's size and sha256, symlink targets, folders; hashes cached in the state file per host, remote hashing in one
    ssh call per model, reads only). Identical = skipped ("verified identical"). A folder is replaced only after
    its replacement fully verifies against the source, and only when ALL hold: it differs, both folders are
    settled (nothing changed within SETTLE_S), the source side's Darkbloom lists the model and the destination's
    does not. Both listing it and differing is a conflict: logged, nothing touched. The repair clones the folder
    (cp -c, no data written; no clone = no repair, never a full copy), copies only the missing or different files,
    verifies the whole staging folder, renames the old folder aside, renames the new one in, deletes the old one
    (any failure puts the original back). Otherwise it never deletes or overwrites a model folder; the only thing
    it removes is its own staging copy when the model folder appeared by other means meanwhile. A new copy is
    verified by hash too before the rename. A copy that still ends in "exists" is recorded in the state file
    ("exists"): later runs skip that (model, peer, direction) until the folder is gone.
  * A copy goes to a staging folder inside the cache (.model-pool-staging), and is renamed into place
    only once complete, so Darkbloom never sees half a model. If the folder appeared meanwhile (Darkbloom
    downloaded it), that copy wins and ours is dropped. A failed copy stays in staging and the next run
    resumes it.
  * A model that disappears from a Mac after this job saw it there was removed on purpose (by the owner or
    BloomGauge): it is never copied back to that Mac. The state file's "removed" list holds these; a model
    that shows up there again by other means clears its entry.
  * A source model with a file changed in the last SETTLE_S seconds is skipped (still being written).
  * Leaves at least DISK_FLOOR_GB free on the destination drive.
  * One run at a time (lock file). A Mac that does not answer is skipped. The cluster model store
    (darkbloom-cluster-models) is touched only with --store (see below).

  model-pool-sync.py            dry run: prints the plan, copies nothing
  model-pool-sync.py --apply    copies
  model-pool-sync.py --store [--apply]   also syncs the cluster model store (below); off by default

Cluster model store (--store, or "store_sync": true in cluster.json): a model that needs BOTH Studios
(catalog min_ram_gb more than one Mac holds, at most the pair holds; decided from the catalog, not a fixed
id) must sit in <cache parent>/darkbloom-cluster-models on both Studios before they are paired. Each store
folder is <id's last segment>-<catalog version>/ with the CDN's own manifest.json, which cannot be rebuilt
from the pool cache, so a folder is only ever COPIED whole from another store (the pool's, or a Studio's)
and a model no store has is reported, not made: Darkbloom's own pairing (clone-in or download on the
leader) has to create it once. Same safety as above: verified, adds or repairs only, staged in a sibling folder
(.model-pool-store-staging, never inside the store the cluster scans) and renamed into place, tombstones
for folders that were removed on purpose, disk floor, settle check, pair members from cluster.json.

Peers: PEERS_FILE (~/.config/model-pool/peers.json), a list of
  {"name": "sorna", "hosts": ["<thunderbolt ip>", "<lan ip>"], "user": "owner",
   "key": "~/.ssh/id_ed25519_studios", "host_key_alias": "<lan ip>"}
Hosts are tried in order (Thunderbolt first). host_key_alias checks the Mac's ssh host key under the
name it was first saved as (its LAN address) when reached through another address. Optional:
  "lan_hosts": ["<lan ip>"]   reached only there, the peer is still listed but copies wait for Thunderbolt,
                              so a model never crowds the home network ("lan_copies": true allows them);
  "streams": 2                parallel tar|ssh pipes per copy (default 2, MPS_STREAMS).
Copies are tar over ssh (aes128-gcm, no compression), not rsync: Apple's openrsync manages ~0.36 GB/s on the
cable against ~1.7 GB/s per tar stream. A copy resumes by skipping files already in staging at full size and
is checked file by file (sizes, symlinks) before the rename.

Env overrides (tests): MPS_PEERS, MPS_STATE, MPS_LOCK, MPS_DARKBLOOM, MPS_SSH (whole ssh command, no
options added), MPS_SETTLE_S, MPS_DISK_FLOOR_GB, MPS_STREAMS, MPS_CLONE_ANY (tests: a plain copy counts as a clone).
"""
import argparse
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import stat
import sys
import tempfile
import threading
import time
from pathlib import Path

E = os.environ.get
HOME = Path.home()
PEERS_FILE = Path(E("MPS_PEERS", str(HOME / ".config/model-pool/peers.json")))
STATE_FILE = Path(E("MPS_STATE", str(HOME / ".local/state/model-pool-sync.json")))
LOCK_FILE = Path(E("MPS_LOCK", str(HOME / ".local/state/model-pool-sync.lock")))
DARKBLOOM = E("MPS_DARKBLOOM", str(HOME / ".darkbloom/bin/darkbloom"))
SETTLE_S = float(E("MPS_SETTLE_S", "600"))
DISK_FLOOR_GB = float(E("MPS_DISK_FLOOR_GB", "100"))
STAGING = ".model-pool-staging"       # inside the cache folder (same drive); Darkbloom only reads models--*
STORE_NAME = "darkbloom-cluster-models"   # beside the model cache
STORE_STAGING = ".model-pool-store-staging"   # beside the store (same drive), never inside it
SAFE_STORE = re.compile(r"[A-Za-z0-9._-]+")
CMD_TIMEOUT_S = 120
SAFE_PATH = re.compile(r"/[A-Za-z0-9._/-]+")
SAFE_DIR = re.compile(r"models--[A-Za-z0-9._-]+")
SKIP_NAMES = {".DS_Store"}
GB = 1e9


class Skip(Exception):
    """This peer can't be used this run."""


def say(msg):
    print(msg, flush=True)


def folder(model_id):
    """Darkbloom's cache folder for a model id: models--<id with / as -->; None if it isn't a plain name."""
    name = "models--" + model_id.replace("/", "--")
    return name if SAFE_DIR.fullmatch(name) and ".." not in name else None


def run(argv, stdin=None, timeout=CMD_TIMEOUT_S):
    p = subprocess.run(argv, input=stdin, capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout, p.stderr


def parse_list(text):
    """`darkbloom models list --all --json` -> ({id: size_bytes}, cacheDirectory)."""
    data = json.loads(text)
    rows = data.get("models") if isinstance(data, dict) else None
    cache = data.get("cacheDirectory") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not isinstance(cache, str) or not SAFE_PATH.fullmatch(cache.rstrip("/")):
        raise ValueError("unexpected model list")
    return {r["id"]: int(r.get("size_bytes") or 0) for r in rows if isinstance(r, dict) and r.get("id")}, cache.rstrip("/")


def local_catalog():
    """-> {id: min_ram_gb} of active catalog models."""
    rc, out, err = run([DARKBLOOM, "models", "catalog", "--json"])
    data = json.loads(out) if rc == 0 else None
    if not isinstance(data, list):
        raise SystemExit("catalog read failed (exit %s): nothing done" % rc)
    cat = {m["id"]: float(m.get("min_ram_gb") or 0) for m in data
           if isinstance(m, dict) and m.get("id") and m.get("active") is not False}
    if not cat:
        raise SystemExit("catalog is empty: nothing done")
    return cat


def local_catalog_full():
    """-> the active catalog entries (dicts) as Darkbloom prints them."""
    rc, out, err = run([DARKBLOOM, "models", "catalog", "--json"])
    data = json.loads(out) if rc == 0 else None
    if not isinstance(data, list):
        raise SystemExit("catalog read failed (exit %s): nothing done" % rc)
    return [m for m in data if isinstance(m, dict) and m.get("id") and m.get("active") is not False]


def local_pool():
    rc, out, err = run([DARKBLOOM, "models", "list", "--all", "--json"])
    try:
        if rc != 0:
            raise ValueError("exit %s" % rc)
        return parse_list(out)
    except ValueError as e:
        raise SystemExit("pool model list failed (%s): nothing done" % e)


def settling(path):
    """True when a file under path changed in the last SETTLE_S seconds."""
    cutoff = time.time() - SETTLE_S
    for root, dirs, files in os.walk(path):
        for f in files:
            try:
                if os.lstat(os.path.join(root, f)).st_mtime > cutoff:
                    return True
            except OSError:
                return True
    return False


# ------------------------------------------------------------------------------------------------ peer
class Peer:
    def __init__(self, cfg):
        self.name = cfg["name"]
        self.cfg = cfg
        self.target = self.host = None
        self.models, self.cache, self.ram_gb, self.free_gb = {}, None, 0.0, 0.0
        self.removed, self.dead = set(), False

    def ssh(self):
        if E("MPS_SSH"):
            return [E("MPS_SSH")]
        argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-o", "ServerAliveInterval=15",
                "-o", "ServerAliveCountMax=4", "-o", "Compression=no", "-c", "aes128-gcm@openssh.com"]
        if self.cfg.get("key"):
            argv += ["-i", os.path.expanduser(self.cfg["key"]), "-o", "IdentitiesOnly=yes"]
        if self.cfg.get("host_key_alias"):
            argv += ["-o", "HostKeyAlias=" + self.cfg["host_key_alias"]]
        return argv

    def dest(self, host):
        return "%s@%s" % (self.cfg["user"], host) if self.cfg.get("user") else host

    def sh(self, script, timeout=CMD_TIMEOUT_S):
        """Run a bash script on the peer (sent on stdin, never as ssh arguments)."""
        return run(self.ssh() + [self.target, "bash -s"], stdin=script, timeout=timeout)

    def connect(self):
        for host in self.cfg.get("hosts") or []:
            self.target = self.dest(host)
            try:
                rc, out, err = self.sh("echo ok\n", timeout=20)
            except subprocess.TimeoutExpired:
                continue
            if rc == 0 and out.strip() == "ok":
                self.host = host
                return host
        raise Skip("not reachable at %s" % ", ".join(self.cfg.get("hosts") or ["(no hosts)"]))

    def probe(self):
        script = (
            'DB=${MPS_DARKBLOOM:-$HOME/.darkbloom/bin/darkbloom}\n'
            'list=$("$DB" models list --all --json 2>/dev/null) || exit 3\n'
            'printf "%s\\n" "${MPS_RAM_BYTES:-$(sysctl -n hw.memsize 2>/dev/null)}"\n'
            'printf "%s\\n" "$list"\n'
        )
        rc, out, err = self.sh(script)
        if rc != 0:
            raise Skip("model list failed (exit %s)" % rc)
        first, _, rest = out.partition("\n")
        try:
            self.ram_gb = int(first.strip()) / 2 ** 30
            self.models, self.cache = parse_list(rest)
        except ValueError:
            raise Skip("unreadable model list")
        self.free_gb = self.free()

    def lan_only(self):
        """True when this run reached the peer only at one of its lan_hosts: listings still work, but copies wait
        for the Thunderbolt address so tens of GB never crowd the home network (unless "lan_copies": true)."""
        return self.host in (self.cfg.get("lan_hosts") or []) and not self.cfg.get("lan_copies")

    def staging(self):
        return self.cache + "/" + STAGING

    def free(self):
        rc, out, err = self.sh('df -Pk %s | awk \'NR==2 {print $4}\'\n' % shlex.quote(os.path.dirname(self.cache)))
        try:
            return int(out.strip()) * 1024 / GB
        except ValueError:
            raise Skip("free space unreadable")

    def settling_path(self, path):
        mins = max(1, int(SETTLE_S // 60)) if SETTLE_S > 0 else 0
        if not mins:
            return False
        rc, out, err = self.sh('find %s -type f -mmin -%d 2>/dev/null | head -1\n' % (shlex.quote(path), mins))
        return rc != 0 or bool(out.strip())

    def existing(self, names):
        """Which of these folder names exist in the peer's cache: ONE ssh call for all of them."""
        names = [n for n in names if SAFE_DIR.fullmatch(n)]
        if not names:
            return set()
        rc, out, err = self.sh("cd %s || exit 3\nfor n in %s; do [ -e \"$n\" ] && echo \"$n\"; done\nexit 0\n"
                               % (shlex.quote(self.cache), " ".join(shlex.quote(n) for n in names)))
        if rc != 0:
            raise CopyError("could not list %s (exit %s)" % (self.cache, rc))
        return {l.strip() for l in out.splitlines() if l.strip() in names}

    def settling(self, name):
        mins = max(1, int(SETTLE_S // 60)) if SETTLE_S > 0 else 0
        if not mins:
            return False
        rc, out, err = self.sh('find %s -type f -mmin -%d 2>/dev/null | head -1\n'
                               % (shlex.quote(self.cache + "/" + name), mins))
        return rc != 0 or bool(out.strip())


# ------------------------------------------------------------------------------------------------ copy
# tar over ssh, not rsync: macOS ships openrsync, which moved 0.36 GB/s over the Thunderbolt cable where tar|ssh
# moves 1.6-1.8 GB/s per stream (2.5 with two; 0.7 / 1.24 at the launchd job's Background priority), 2026-11-30.
class CopyError(Exception):
    pass


def _parse_ls(text):
    """`find . -mindepth 1 -ls` output -> ({path: size} regular files, {symlinks}, {dirs}); .DS_Store left out."""
    files, links, dirs = {}, set(), set()
    for line in text.splitlines():
        if not line.strip():
            continue
        f = line.split(None, 10)
        if len(f) < 11 or not f[10].startswith("./"):
            raise CopyError("unreadable listing line %r" % line[:120])
        kind, path = f[2][:1], f[10]
        if kind == "l":
            path = path.split(" -> ", 1)[0]
        if os.path.basename(path) in SKIP_NAMES:
            continue
        if kind == "-":
            try:
                files[path] = int(f[6])
            except ValueError:
                raise CopyError("unreadable listing line %r" % line[:120])
        elif kind == "l":
            links.add(path)
        elif kind == "d":
            dirs.add(path)
    return files, links, dirs


def _local_listing(base):
    """Same shape as _parse_ls for a folder here; a folder or entry it cannot read is an error, never a gap."""
    files, links, dirs = {}, set(), set()

    def boom(e):
        raise CopyError("cannot read %s: %s" % (e.filename, e.strerror))
    for root, ds, fs in os.walk(base, onerror=boom):
        for n in ds + fs:
            if n in SKIP_NAMES:
                continue
            p = os.path.join(root, n)
            rel = "./" + os.path.relpath(p, base)
            try:
                st = os.lstat(p)
            except OSError as e:
                raise CopyError("cannot read %s: %s" % (p, e.strerror))
            if stat.S_ISLNK(st.st_mode):
                links.add(rel)
            elif stat.S_ISDIR(st.st_mode):
                dirs.add(rel)
            elif stat.S_ISREG(st.st_mode):
                files[rel] = st.st_size
    return files, links, dirs


def _remote_listing(peer, base, make=False):
    script = ("base=%s\n%scd \"$base\" || exit 3\nfind . -mindepth 1 -ls\n"
              % (shlex.quote(base), 'mkdir -p "$base" || exit 4\n' if make else ""))
    rc, out, err = peer.sh(script)
    if rc != 0:                    # find exits non-zero on any entry it could not read: never a silent gap
        raise CopyError("listing %s failed (exit %s: %s)" % (base, rc, err.strip()[-200:]))
    return _parse_ls(out)


def _split(sized, n):
    """[(path, size)] -> up to n lists of paths with about equal bytes each (largest first)."""
    bins = [[0, []] for _ in range(max(1, n))]
    for path, size in sorted(sized, key=lambda x: (-x[1], x[0])):
        b = min(bins, key=lambda x: x[0])
        b[0] += size
        b[1].append(path)
    return [b[1] for b in bins if b[1]]


def _run_streams(peer, direction, src, dst, lists):
    """One `tar -c | ssh | tar -x` pipe per list, all at once. -> [error text] (empty when every pipe ended 0).
    The remote side gets ONE quoted command string (as rsync -e does); scripts still go on stdin only."""
    env = dict(os.environ, COPYFILE_DISABLE="1")         # no AppleDouble ._ files from bsdtar
    create = ["tar", "-C", src, "--null", "--no-recursion", "-cf", "-", "-T", "-"]
    extract = ["tar", "-C", dst, "-xf", "-"]
    ssh = peer.ssh() + [peer.target]
    procs, errs = [], []
    try:
        for names in lists:
            ea, eb = tempfile.TemporaryFile(), tempfile.TemporaryFile()
            if direction == "push":
                a = subprocess.Popen(create, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=ea, env=env)
                b = subprocess.Popen(ssh + [shlex.join(extract)], stdin=a.stdout, stdout=subprocess.DEVNULL, stderr=eb)
            else:
                a = subprocess.Popen(ssh + ["COPYFILE_DISABLE=1 " + shlex.join(create)], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=ea)
                b = subprocess.Popen(extract, stdin=a.stdout, stdout=subprocess.DEVNULL, stderr=eb, env=env)
            a.stdout.close()
            procs.append((a, b, ea, eb, b"".join(n.encode() + b"\0" for n in names)))

        def feed(p, data):
            try:
                p.stdin.write(data)
                p.stdin.close()
            except (BrokenPipeError, OSError):
                pass
        feeders = [threading.Thread(target=feed, args=(a, data), daemon=True) for a, _, _, _, data in procs]
        for t in feeders:
            t.start()
        for a, b, ea, eb, _ in procs:
            ra, rb = a.wait(), b.wait()
            if ra or rb:
                tail = b""
                for e in (ea, eb):
                    e.seek(0)
                    tail += e.read()[-300:]
                errs.append("tar/ssh %s/%s: %s" % (ra, rb, tail.decode(errors="replace").strip()[-300:]))
    finally:
        for a, b, *_ in procs:
            for p in (a, b):
                if p.poll() is None:
                    p.kill()
                    p.wait()
    return errs


# A model folder can hold a snapshot that is a byte-for-byte copy of another: Darkbloom's .revision-<hash> beside local/.
# On an APFS drive that copy is a clone and costs no space, but tar sends it and writes it out in full (45 GB extra on a
# fresh Studio, 2026-11-30). So an exact twin stays out of the stream and is remade on the other side as a clone of the
# snapshot it copies (cp -c on macOS, --reflink=auto elsewhere, which falls back to a plain copy).
# $1 = model folder; prints "<twin>\t<original>" per twin. Symlinks or any difference (names, folders, bytes): no twin.
TWIN_SH = r'''
cd "$1/snapshots" 2>/dev/null || exit 0
for r in .revision-*; do
  [ -d "$r" ] && [ ! -L "$r" ] || continue
  for s in *; do
    [ -d "$s" ] && [ ! -L "$s" ] || continue
    [ -z "$(find "$r" "$s" -type l -print 2>/dev/null | head -n 1)" ] || continue
    a=$(cd "$r" && find . -type f | LC_ALL=C sort); b=$(cd "$s" && find . -type f | LC_ALL=C sort)
    [ -n "$a" ] && [ "$a" = "$b" ] || continue
    [ "$(cd "$r" && find . -type d | LC_ALL=C sort)" = "$(cd "$s" && find . -type d | LC_ALL=C sort)" ] || continue
    same=1
    while IFS= read -r f; do cmp -s "$r/$f" "$s/$f" || { same=0; break; }; done <<EOF
$a
EOF
    if [ "$same" = 1 ]; then printf '%s\t%s\n' "$r" "$s"; break; fi
  done
done
'''
SAFE_SNAP = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*|\.revision-[A-Za-z0-9._-]+")
TWIN_TIMEOUT_S = 1800             # cmp reads both copies: ~40 GB for the largest pooled model


def _sh_at(peer, here, script, timeout=CMD_TIMEOUT_S):
    """Run a bash script here or on the peer, on stdin either way."""
    return run(["bash", "-s"], stdin=script, timeout=timeout) if here else peer.sh(script, timeout=timeout)


def find_twins(peer, here, folder):
    """{twin snapshot: the snapshot it copies} in model folder `folder`; {} when unsure (the copy then sends it all)."""
    try:
        rc, out, _ = _sh_at(peer, here, "set -- %s\n%s" % (shlex.quote(folder), TWIN_SH), TWIN_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return {}
    twins = {}
    for line in out.splitlines() if rc == 0 else []:
        r, _, s = line.partition("\t")
        if SAFE_SNAP.fullmatch(r) and SAFE_SNAP.fullmatch(s) and r.startswith(".revision-") and not s.startswith("."):
            twins[r] = s
    return twins


def clone_twins(peer, here, folder, twins):
    """Remake each twin in `folder` (a staging copy) as a clone of its original. -> (0, "") or (1, why)."""
    lines = ['cd %s/snapshots || exit 3' % shlex.quote(folder),
             'if [ "$(uname)" = Darwin ]; then cl() { cp -cpR "$1" "$2"; }; else cl() { cp -pR --reflink=auto "$1" "$2"; }; fi']
    for r, s in sorted(twins.items()):
        lines.append('rm -rf %s && cl %s %s || exit 4' % (shlex.quote(r), shlex.quote(s), shlex.quote(r)))
    rc, _, err = _sh_at(peer, here, "\n".join(lines) + "\n", TWIN_TIMEOUT_S)
    return (0, "") if rc == 0 else (1, "could not clone %d snapshot twin(s) (exit %s: %s)" % (len(twins), rc, err.strip()[-200:]))


def copy_tree(peer, direction, src, dst, streams=None):
    """Copy folder src to staging folder dst: pull = src on the peer, dst here; push = the other way.
    Files already in dst at full size (an earlier run that stopped) are not sent again; afterwards every source file
    must be in dst at its size and every symlink there, and files dst has that src lacks are removed (dst is our own
    staging copy). -> (0, "") or (1, why)."""
    if "/%s/" % STAGING not in dst and "/%s/" % STORE_STAGING not in dst:
        raise ValueError("copy_tree only writes into a staging folder: %s" % dst)
    n = int(streams or peer.cfg.get("streams") or E("MPS_STREAMS") or 2)
    t0 = time.time()
    try:
        if direction == "pull":
            sfiles, slinks, sdirs = _remote_listing(peer, src)
            os.makedirs(dst, exist_ok=True)
            have = _local_listing(dst)
        else:
            sfiles, slinks, sdirs = _local_listing(src)
            have = _remote_listing(peer, dst, make=True)
        if not sfiles:
            return 1, "no files in %s" % src
        all_files, all_links = dict(sfiles), set(slinks)
        twins = find_twins(peer, direction == "push", src)
        if twins:
            under = tuple("./snapshots/%s/" % r for r in twins)
            roots = {"./snapshots/%s" % r for r in twins}
            keep = lambda p: p not in roots and not p.startswith(under)  # noqa: E731
            sfiles = {p: s for p, s in sfiles.items() if keep(p)}
            slinks = {p for p in slinks if keep(p)}
            sdirs = {p for p in sdirs if keep(p)}
        todo = [(p, s) for p, s in sfiles.items() if have[0].get(p) != s]
        lists = _split(todo, n)
        # folders and symlinks first, in one pass of their own: two tars making the same parent folder at once
        # can fail ("Cannot open: No such file or directory", GNU tar's make_directories race)
        first = sorted(sdirs - have[2]) + sorted(slinks - have[1])
        for batch in ([first] if first else []) + ([lists] if lists else []):
            errs = _run_streams(peer, direction, src, dst, batch if batch is lists else [batch])
            if errs:
                return 1, "; ".join(errs)[-400:]
        if twins:
            rc, why = clone_twins(peer, direction == "pull", dst, twins)
            if rc != 0:
                return 1, why
        sfiles, slinks = all_files, all_links
        after = _local_listing(dst) if direction == "pull" else _remote_listing(peer, dst)
        bad = sorted(p for p, s in sfiles.items() if after[0].get(p) != s) + sorted(slinks - after[1])
        if bad:
            return 1, "%d file(s) missing or short after the copy, first %s" % (len(bad), bad[0])
        extra = sorted((set(after[0]) - set(sfiles)) | (after[1] - slinks))
        if extra and direction == "pull":
            for p in extra:
                os.remove(os.path.join(dst, p))
        elif extra:
            rc, _, err = peer.sh("cd %s || exit 3\nrm -f -- %s\n" % (shlex.quote(dst), " ".join(shlex.quote(p) for p in extra)))
            if rc != 0:
                return 1, "could not clear %d stray file(s) from staging (exit %s)" % (len(extra), rc)
    except CopyError as e:
        return 1, str(e)
    sent, dt = sum(s for _, s in todo) / GB, max(time.time() - t0, 0.001)
    say("    sent %.1f GB in %.0fs (%.2f GB/s, %d stream%s)%s%s" % (
        sent, dt, sent / dt, len(lists), "" if len(lists) == 1 else "s",
        "" if not have[0] else ", %d file(s) already there" % (len(sfiles) - len(todo)),
        "" if not twins else ", %d snapshot twin(s) cloned, not sent" % len(twins)))
    return 0, ""


# ------------------------------------------------------------------------------------------------ verify
# A model folder that is already at the destination is never trusted by name: its CONTENTS are checked against the
# source's. A manifest is {relative path: (size, sha256)} for files, {path: target} for symlinks and the set of
# folders. Hashes are cached in the state file per host (keyed by path, size, mtime), so a file is read again only
# when it is new or changed. Verification only reads.
MANIFEST_TIMEOUT_S = 7200
HASHES = {}                       # host -> folder -> {rel: [size, mtime, sha256]}; saved in the state file
SHA_RE = re.compile(r"[0-9a-f]{64}")


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def local_manifest(path, host="local"):
    """-> (files {rel: (size, sha256)}, links {rel: target}, dirs {rel}) of a folder here; unreadable = CopyError."""
    cache = HASHES.setdefault(host, {})
    old, new = cache.get(path) or {}, {}
    files, links, dirs = {}, {}, set()

    def boom(e):
        raise CopyError("cannot read %s: %s" % (e.filename, e.strerror))
    for root, ds, fs in os.walk(path, onerror=boom):
        for n in ds + fs:
            if n in SKIP_NAMES:
                continue
            p = os.path.join(root, n)
            rel = "./" + os.path.relpath(p, path)
            try:
                st = os.lstat(p)
                if stat.S_ISLNK(st.st_mode):
                    links[rel] = os.readlink(p)
                elif stat.S_ISDIR(st.st_mode):
                    dirs.add(rel)
                elif stat.S_ISREG(st.st_mode):
                    m, ent = str(st.st_mtime_ns), old.get(rel)
                    sha = ent[2] if ent and ent[0] == st.st_size and ent[1] == m else _sha256_file(p)
                    files[rel] = (st.st_size, sha)
                    new[rel] = [st.st_size, m, sha]
            except OSError as e:
                raise CopyError("cannot read %s: %s" % (p, e.strerror))
    cache[path] = new
    return files, links, dirs


REMOTE_MANIFEST_SH = r'''
set -o pipefail
cd "$base" || exit 3
if [ "$(uname)" = Darwin ]; then st() { stat -f '%z %Fm' -- "$1"; }; else st() { stat -c '%s %.9Y' -- "$1"; }; fi
if command -v shasum >/dev/null 2>&1; then hs() { shasum -a 256 -- "$1" | cut -d' ' -f1; }; else hs() { sha256sum -- "$1" | cut -d' ' -f1; }; fi
find . -mindepth 1 | LC_ALL=C sort | while IFS= read -r p; do
  case "${p##*/}" in .DS_Store) continue;; esac
  if [ -L "$p" ]; then printf 'L\t%s\t%s\n' "$p" "$(readlink "$p")"
  elif [ -d "$p" ]; then printf 'D\t%s\t-\n' "$p"
  elif [ -f "$p" ]; then s=$(st "$p") || exit 5; printf 'F\t%s\t%s\t%s\n' "$p" "${s% *}" "${s#* }"
  fi
done | awk -F'\t' -v OFS='\t' 'NR==FNR{k[$1 FS $2 FS $3]=$4; next} $1=="F"{key=$2 FS $3 FS $4; print $0, (key in k)?k[key]:"?"; next} {print}' "$tmp" - | while IFS=$'\t' read -r t p a b c; do
  if [ "$t" = F ]; then
    if [ "$c" = "?" ]; then c=$(hs "$p") || exit 7; fi
    printf 'F\t%s\t%s\t%s\t%s\n' "$p" "$a" "$b" "$c"
  else printf '%s\t%s\t%s\n' "$t" "$p" "$a"; fi
done
'''


def remote_manifest(peer, path):
    """Same as local_manifest for a folder on the peer: ONE ssh call, hashing only files the cache doesn't know."""
    cache = HASHES.setdefault(peer.name, {})
    old = cache.get(path) or {}
    known = "-\t0\t0\t-\n" + "".join("%s\t%d\t%s\t%s\n" % (rel, e[0], e[1], e[2]) for rel, e in sorted(old.items())
                    if "\t" not in rel and "\n" not in rel)
    script = ("base=%s\ntmp=$(mktemp) || exit 6\ntrap 'rm -f \"$tmp\"' EXIT\ncat > \"$tmp\" <<'MPS_KNOWN_EOF'\n%sMPS_KNOWN_EOF\n%s"
              % (shlex.quote(path), known, REMOTE_MANIFEST_SH))
    rc, out, err = peer.sh(script, timeout=MANIFEST_TIMEOUT_S)
    if rc != 0:
        raise CopyError("manifest of %s failed (exit %s: %s)" % (path, rc, err.strip()[-200:]))
    files, links, dirs, new = {}, {}, set(), {}
    for line in out.splitlines():
        f = line.split("\t")
        try:
            if f[0] == "F" and len(f) == 5 and SHA_RE.fullmatch(f[4]):
                files[f[1]] = (int(f[2]), f[4])
                new[f[1]] = [int(f[2]), f[3], f[4]]
            elif f[0] == "L" and len(f) == 3:
                links[f[1]] = f[2]
            elif f[0] == "D" and len(f) == 3:
                dirs.add(f[1])
            else:
                raise ValueError
        except ValueError:
            raise CopyError("unreadable manifest line %r" % line[:120])
    cache[path] = new
    return files, links, dirs


def diff_manifests(src, dst):
    """What makes dst differ from src (dicts of sorted lists); d["same"] when nothing does."""
    sf, sl, sd = src
    df, dl, dd = dst
    d = {"fix": sorted(p for p, v in sf.items() if df.get(p) != v),            # missing or different in dst
         "drop_files": sorted(p for p in df if sf.get(p) != df[p]),             # in dst but wrong or extra
         "drop_links": sorted(p for p, t in dl.items() if sl.get(p) != t),
         "new_links": sorted(p for p, t in sl.items() if dl.get(p) != t),
         "drop_dirs": sorted(dd - sd, reverse=True), "new_dirs": sorted(sd - dd)}
    d["same"] = not any(d.values())
    return d


def manifests(peer, direction, src, dst):
    if direction == "push":
        return local_manifest(src), remote_manifest(peer, dst)
    return remote_manifest(peer, src), local_manifest(dst)


def verify_copy(peer, direction, src, stage):
    """The finished staging copy must match the source in every file's size AND hash. -> (True, "") or (False, why)."""
    try:
        d = diff_manifests(*manifests(peer, direction, src, stage))
    except CopyError as e:
        return False, str(e)
    if d["same"]:
        return True, ""
    first = (d["fix"] or d["new_links"] or d["new_dirs"] or d["drop_files"] or d["drop_links"] or d["drop_dirs"])[0]
    return False, "verification failed: %d file(s) differ, first %s" % (len(d["fix"]), first)


def gate(peer, direction, mid, src, dst, dst_exists, state, src_listed=True, dst_listed=False):
    """Decide what to do with a model whose folder `dst` may already exist. -> ("copy"|"skip"|"repair", plan).
    Never writes. An existing folder is replaced only when it differs from the source, both folders are settled,
    the source's Darkbloom lists the model and the destination's does not (both listing it = conflict, untouched)."""
    key = "%s|%s|%s" % (direction, peer.name, mid)
    ex = state.setdefault("exists", [])
    tag = "  %s %s %s %s" % (direction, mid, "from" if direction == "pull" else "to", peer.name)
    if key in ex:
        if dst_exists:
            say("%s: recorded as already there, skipped" % tag)
            return "skip", None
        ex.remove(key)
    if not dst_exists:
        return "copy", None
    busy = settling(dst) if direction == "pull" else peer.settling_path(dst)
    if SETTLE_S > 0 and busy:
        say("%s: skipped, the folder already there is still being written" % tag)
        return "skip", None
    try:
        src_m, dst_m = manifests(peer, direction, src, dst)
    except CopyError as e:
        say("%s: skipped, could not verify the folder already there (%s)" % (tag, e))
        return "skip", None
    d = diff_manifests(src_m, dst_m)
    if d["same"]:
        say("%s: verified identical, skipped" % mid)
        return "skip", None
    if dst_listed:
        say("%s: CONFLICT, both sides list it and the folders differ (%d file(s)); touched nothing" % (tag, len(d["fix"])))
        return "skip", None
    if not src_listed:
        say("%s: skipped, folder there differs but the source does not list the model" % tag)
        return "skip", None
    return "repair", (src_m, dst_m)


def _clone_script(dst, stage):
    anyfs = bool(E("MPS_CLONE_ANY"))
    return ('dst=%s; stg=%s\nmkdir -p "$(dirname "$stg")" || exit 3\nrm -rf "$stg"\n'
            'if [ "$(uname)" = Darwin ]; then cp -cpR "$dst" "$stg"\n'
            'elif [ %s ]; then cp -a "$dst" "$stg"\nelse cp -a --reflink=always "$dst" "$stg"; fi || { rm -rf "$stg"; exit 4; }\n'
            % (shlex.quote(dst), shlex.quote(stage), "1 = 1" if anyfs else "0 = 1"))


def repair_folder(peer, direction, src, dst, stage, plan):
    """Make the folder at dst match src without a full copy: clone dst into `stage` (cp -c, no data written; no clone =
    no repair), send only the missing or different files, check the whole staging folder against the source's manifest
    (sizes and hashes), then swap it in (dst renamed aside, stage renamed into place, aside deleted; any failure puts
    the original back). -> (0, "repaired N file(s), X GB") or (1, why)."""
    if "/%s/" % STAGING not in stage and "/%s/" % STORE_STAGING not in stage:
        raise ValueError("repair only writes into a staging folder: %s" % stage)
    src_m, dst_m = plan
    d = diff_manifests(src_m, dst_m)
    dst_here = direction == "pull"
    rc, _, err = _sh_at(peer, dst_here, _clone_script(dst, stage), TWIN_TIMEOUT_S)
    if rc != 0:
        return 1, "repair refused: could not clone the folder (exit %s: %s); not copying it in full" % (rc, err.strip()[-150:])
    q = shlex.quote
    rm = ["cd %s || exit 3" % q(stage)]
    for key, flags in (("drop_files", "-f"), ("drop_links", "-f"), ("drop_dirs", "-rf")):
        rm += ["rm %s -- %s" % (flags, q(p)) for p in d[key]]
    rc, _, err = _sh_at(peer, dst_here, "\n".join(rm) + "\n", CMD_TIMEOUT_S * 5)
    if rc != 0:
        return 1, "could not trim the staging clone (exit %s)" % rc
    try:
        rc, why = copy_tree(peer, direction, src, stage)
    except (CopyError, ValueError) as e:
        return 1, str(e)
    if rc != 0:
        return 1, why
    ok, why = verify_copy(peer, direction, src, stage)
    if not ok:
        return 1, why
    aside = stage + ".replaced"
    if dst_here:
        shutil.rmtree(aside, ignore_errors=True)
        try:
            os.rename(dst, aside)
        except OSError as e:
            return 1, "could not set the old folder aside: %s" % e.strerror
        try:
            os.rename(stage, dst)
        except OSError as e:
            os.rename(aside, dst)
            return 1, "swap failed, original put back: %s" % e.strerror
        shutil.rmtree(aside, ignore_errors=True)
    else:
        script = ('dst=%s; stg=%s; old=%s\nrm -rf "$old"\nmv "$dst" "$old" || { echo setaside; exit 0; }\n'
                  'mv "$stg" "$dst" || { mv "$old" "$dst"; echo swap; exit 0; }\nrm -rf "$old"; echo ok\n'
                  % (q(dst), q(stage), q(aside)))
        rc, out, _ = peer.sh(script)
        if rc != 0 or out.strip() != "ok":
            return 1, "swap failed (%s), original kept" % (out.strip() or "exit %s" % rc)
    gb = sum(src_m[0][p][0] for p in d["fix"]) / GB
    return 0, "repaired %d file(s), %.1f GB" % (len(d["fix"]), gb)


def run_repair(peer, mid, direction, src, dst, stage, plan):
    rc, msg = repair_folder(peer, direction, src, dst, stage, plan)
    if rc != 0:
        return "repair failed (%s)" % msg
    say("  %s: %s" % (mid, msg))
    return "ok"


def place_local(stage_dir, final):
    """Rename a finished staging copy into the cache unless the folder appeared meanwhile."""
    if os.path.exists(final):
        shutil.rmtree(stage_dir, ignore_errors=True)
        return "exists"
    try:
        os.rename(stage_dir, final)
    except OSError as e:
        return "rename failed: %s" % e.strerror
    return "ok"


def place_remote(peer, stage_dir, final, name):
    script = (
        'src=%s; dst=%s\n'
        'if [ -e "$dst" ]; then rm -rf "$src"; echo exists; exit 0; fi\n'
        'mv "$src" "$dst" || { echo "rename failed"; exit 0; }\n'
        # a folder created between the test and the rename takes ours inside it: take ours back out
        'if [ -e "$dst/%s" ]; then mv "$dst/%s" "$src" && rm -rf "$src"; echo exists; else echo ok; fi\n'
    ) % (shlex.quote(stage_dir), shlex.quote(final), name, name)
    rc, out, err = peer.sh(script)
    return out.strip() if rc == 0 else "rename failed (exit %s)" % rc


def pull(peer, mid, name, pool_cache, repair=None):
    stage = os.path.join(pool_cache, STAGING)
    os.makedirs(stage, exist_ok=True)
    src, dst = peer.cache + "/" + name, os.path.join(pool_cache, name)
    if repair:
        return run_repair(peer, mid, "pull", src, dst, os.path.join(stage, name), repair)
    rc, msg = copy_tree(peer, "pull", src, os.path.join(stage, name))
    if rc != 0:
        return "copy failed (%s)" % msg
    ok, why = verify_copy(peer, "pull", src, os.path.join(stage, name))
    if not ok:
        return "copy failed (%s)" % why
    return place_local(os.path.join(stage, name), dst)


def push(peer, mid, name, pool_cache, repair=None):
    rc, out, err = peer.sh("mkdir -p %s\n" % shlex.quote(peer.staging()))
    if rc != 0:
        return "staging folder failed (exit %s)" % rc
    src, dst = os.path.join(pool_cache, name), peer.cache + "/" + name
    if repair:
        return run_repair(peer, mid, "push", src, dst, peer.staging() + "/" + name, repair)
    rc, msg = copy_tree(peer, "push", src, peer.staging() + "/" + name)
    if rc != 0:
        return "copy failed (%s)" % msg
    ok, why = verify_copy(peer, "push", src, peer.staging() + "/" + name)
    if not ok:
        return "copy failed (%s)" % why
    return place_remote(peer, peer.staging() + "/" + name, dst, name)


# ------------------------------------------------------------------------------------------------ cluster store
def store_folder(entry):
    """Store folder name of a catalog entry: <id's last segment>-<version>; None when unsafe or no version."""
    last = str(entry.get("id", "")).split("/")[-1]
    ver = str(entry.get("version") or "")
    name = "%s-%s" % (last, ver)
    return name if ver and SAFE_STORE.fullmatch(name) and ".." not in name else None


def sync_store(apply, peers, pool_cache, state):
    """Put every pair-only model's store folder on both Studios. -> number of failures."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import bloom_pair as bp
    cfg = bp.load_config(E("MPS_CLUSTER") or None)
    names = [cfg["leader"], cfg["follower"]]
    pair = [p for p in peers if p.name in names]
    say("store: pair %s, %d of 2 reachable" % (" + ".join(names), len(pair)))
    if len(pair) < 2:
        say("store: skipped, both Studios must answer")
        return 0
    pair_gb = sum(p.ram_gb for p in pair)
    try:
        local_gb = int(E("MPS_LOCAL_RAM_BYTES") or os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")) / 2 ** 30
    except (ValueError, OSError):
        local_gb = 0
    single_gb = max([p.ram_gb for p in pair] + [local_gb])
    cat = local_catalog_full()
    need = [e for e in cat if e["id"] in set(bp.pair_only_models(cat, single_gb, pair_gb))]
    say("store: %d model(s) need the pair (more than %.0f GB, up to %.0f GB)" % (len(need), single_gb, pair_gb))
    pool_store = os.path.join(os.path.dirname(pool_cache), STORE_NAME)
    failed = 0

    def peer_store(p):
        return os.path.join(os.path.dirname(p.cache), STORE_NAME)

    def listing(where, names_):
        note = note_seen(state, "store:" + where, names_)
        return note

    local_names = sorted(d for d in os.listdir(pool_store) if os.path.isfile(os.path.join(pool_store, d, "manifest.json"))) \
        if os.path.isdir(pool_store) else []
    removed_pool = listing("pool", local_names)
    for p in pair:
        rc, out, _ = p.sh("ls -1 %s 2>/dev/null\n" % shlex.quote(peer_store(p)))
        have = [d for d in out.split() if SAFE_STORE.fullmatch(d)] if rc == 0 else []
        ok = []
        for d in have:
            rc2, _, _ = p.sh("test -f %s\n" % shlex.quote(peer_store(p) + "/" + d + "/manifest.json"))
            if rc2 == 0:
                ok.append(d)
        p.store_have = set(ok)
        p.store_removed = listing(p.name, ok)
    for e in need:
        name = store_folder(e)
        size = float(e.get("size_gb") or 0)
        if not name:
            say("  store %s: skipped, no safe folder name (version missing?)" % e["id"])
            continue
        holders = [p for p in pair if name in p.store_have]
        in_pool = name in local_names
        missing = [p for p in pair if name not in p.store_have]
        if not missing:
            continue
        if not in_pool and not holders:
            say("  store %s: in no store (pool, %s): Darkbloom's own pairing must create it first (%s)"
                % (e["id"], ", ".join(p.name for p in pair), name))
            continue
        # a copy comes from the pool's store; a Studio's copy is pulled there first
        if not in_pool:
            if name in removed_pool:
                say("  store %s: skipped, removed from the pool store earlier" % name)
                continue
            if shutil.disk_usage(os.path.dirname(pool_cache)).free / GB - size < DISK_FLOOR_GB:
                say("  store pull %s: skipped, pool would drop under %.0f GB free" % (name, DISK_FLOOR_GB))
                continue
            src = ([h for h in holders if not h.lan_only()] or holders)[0]
            if src.lan_only():
                say("  store pull %s from %s: waits for Thunderbolt" % (name, src.name))
                continue
            if SETTLE_S > 0 and src.settling_path(peer_store(src) + "/" + name):
                say("  store pull %s from %s: skipped, still being written" % (name, src.name))
                continue
            act, plan = gate(src, "pull", "store:" + name, peer_store(src) + "/" + name, os.path.join(pool_store, name),
                             os.path.exists(os.path.join(pool_store, name)), state, dst_listed=False)
            if act == "skip":
                continue
            if not apply:
                say("  would %s store %s (%.1f GB) from %s" % ("repair" if plan else "pull", name, size, src.name))
            else:
                stage = os.path.join(os.path.dirname(pool_store), STORE_STAGING)
                os.makedirs(stage, exist_ok=True)
                os.makedirs(pool_store, exist_ok=True)
                s_src, s_dst = peer_store(src) + "/" + name, os.path.join(pool_store, name)
                if plan:
                    res = run_repair(src, name, "pull", s_src, s_dst, os.path.join(stage, name), plan)
                else:
                    rc, msg = copy_tree(src, "pull", s_src, os.path.join(stage, name))
                    if rc == 0:
                        rc, msg = (0, "") if verify_copy(src, "pull", s_src, os.path.join(stage, name))[0] else (1, "verification failed")
                    res = place_local(os.path.join(stage, name), s_dst) if rc == 0 else "copy failed (%s)" % msg
                say("  store pull %s from %s: %s" % (name, src.name, res))
                if res not in ("ok", "exists"):
                    failed += 1
                    continue
                state["seen"]["store:pool"] = sorted(set(state["seen"].get("store:pool", [])) | {name})
            in_pool = True
        if SETTLE_S > 0 and apply and settling(os.path.join(pool_store, name)):
            say("  store push %s: skipped, still being written in the pool store" % name)
            continue
        for p in missing:
            if name in p.store_removed:
                say("  store push %s to %s: skipped, removed there earlier" % (name, p.name))
                continue
            if p.free_gb - size < DISK_FLOOR_GB:
                say("  store push %s to %s: skipped, it would drop under %.0f GB free" % (name, p.name, DISK_FLOOR_GB))
                continue
            if p.lan_only():
                say("  store push %s to %s: waits for Thunderbolt" % (name, p.name))
                continue
            rc, _, _ = p.sh("test -e %s\n" % shlex.quote(peer_store(p) + "/" + name))
            act, plan = gate(p, "push", "store:" + name, os.path.join(pool_store, name), peer_store(p) + "/" + name,
                             rc == 0, state)
            if act == "skip":
                continue
            if not apply:
                say("  would %s store %s (%.1f GB) to %s" % ("repair" if plan else "push", name, size, p.name))
                continue
            stage = os.path.join(os.path.dirname(peer_store(p)), STORE_STAGING)
            rc, out, _ = p.sh("mkdir -p %s %s\n" % (shlex.quote(stage), shlex.quote(peer_store(p))))
            if rc != 0:
                say("  store push %s to %s: staging folder failed" % (name, p.name))
                failed += 1
                continue
            if plan:
                res = run_repair(p, name, "push", os.path.join(pool_store, name), peer_store(p) + "/" + name,
                                 stage + "/" + name, plan)
            else:
                rc, msg = copy_tree(p, "push", os.path.join(pool_store, name), stage + "/" + name)
                if rc == 0:
                    ok, why = verify_copy(p, "push", os.path.join(pool_store, name), stage + "/" + name)
                    rc, msg = (0, "") if ok else (1, why)
                res = place_remote(p, stage + "/" + name, peer_store(p) + "/" + name, name) if rc == 0 \
                    else "copy failed (%s)" % msg
            say("  store push %s to %s: %s" % (name, p.name, res))
            if res in ("ok", "exists"):
                p.free_gb -= size
                state["seen"]["store:" + p.name] = sorted(set(state["seen"].get("store:" + p.name, [])) | {name})
            else:
                failed += 1
    return failed

# ------------------------------------------------------------------------------------------------ state
def load_state():
    try:
        s = json.loads(STATE_FILE.read_text())
        if isinstance(s, dict):
            return {"seen": dict(s.get("seen") or {}), "removed": dict(s.get("removed") or {}),
                    "hashes": dict(s.get("hashes") or {}), "exists": list(s.get("exists") or [])}
    except (OSError, ValueError):
        pass
    return {"seen": {}, "removed": {}, "hashes": {}, "exists": []}


def note_seen(state, where, ids):
    """Update what `where` holds; a model seen there before and gone now joins its removed list."""
    ids = set(ids)
    before = set(state["seen"].get(where) or [])
    removed = set(state["removed"].get(where) or [])
    removed |= before - ids
    removed -= ids               # back again by other means: allowed again
    state["seen"][where] = sorted(ids)
    state["removed"][where] = sorted(removed)
    return removed


def save_state(state):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True) + "\n")
    os.replace(tmp, STATE_FILE)


# ------------------------------------------------------------------------------------------------ main
def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--apply", action="store_true", help="copy (default: dry run)")
    ap.add_argument("--store", action="store_true", help="also sync the cluster model store for pair-only models")
    ns = ap.parse_args(argv)
    apply = ns.apply

    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    lock = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        say("another model-pool-sync run is going: nothing done")
        return 0

    say("model-pool-sync %s %s" % ("APPLY" if apply else "DRY-RUN", time.strftime("%Y-%m-%d %H:%M:%S")))
    try:
        cfgs = json.loads(PEERS_FILE.read_text())
    except (OSError, ValueError) as e:
        say("no peers (%s): nothing done" % e)
        return 1
    catalog = local_catalog()
    pool, pool_cache = local_pool()
    state = load_state()
    HASHES.clear()
    HASHES.update(state["hashes"])
    state["hashes"] = HASHES
    pool_removed = note_seen(state, "pool", pool)
    say("catalog %d active, pool %d models at %s" % (len(catalog), len(pool), pool_cache))

    peers, failed = [], 0
    for cfg in cfgs:
        peer = Peer(cfg)
        try:
            host = peer.connect()
            peer.probe()
        except (Skip, subprocess.TimeoutExpired) as e:
            say("%s: skipped, %s" % (peer.name, e))
            continue
        peer.removed = note_seen(state, peer.name, peer.models)
        say("%s: via %s%s, %d models, %.0f GB RAM, %.0f GB free" % (
            peer.name, host, " (LAN only: copies wait for Thunderbolt)" if peer.lan_only() else "",
            len(peer.models), peer.ram_gb, peer.free_gb))
        peers.append(peer)

    def attempt(kind, mid, size, peer, fn, *args):
        """Copy one model; -> True when it landed. A peer that times out is dropped for the rest of the run."""
        nonlocal failed
        t0 = time.time()
        try:
            res = fn(peer, mid, *args)
        except subprocess.TimeoutExpired:
            res = "timed out"
            peer.dead = True
        except OSError as e:
            res = "failed: %s" % e
        ok = res == "ok"
        if res == "exists":       # the folder was there after all: don't copy this (model, peer, direction) again
            key = "%s|%s|%s" % (kind, peer.name, mid)
            if key not in state["exists"]:
                state["exists"].append(key)
        failed += 0 if ok or res == "exists" else 1
        say("  %s %s (%.1f GB) %s %s: %s%s" % (kind, mid, size, "from" if kind == "pull" else "to", peer.name,
                                              res, " in %.0fs" % (time.time() - t0) if ok else ""))
        return ok

    # pulls first, so a model one Studio has can go on to the others in the same run
    pool_free = shutil.disk_usage(pool_cache).free / GB
    pulled = []
    for peer in peers:
        for mid in sorted(peer.models):
            name = folder(mid)
            if peer.dead or mid in pool or mid not in catalog or not name:
                continue
            size = peer.models[mid] / GB
            if mid in pool_removed:
                say("  pull %s from %s: skipped, removed from the pool earlier" % (mid, peer.name))
                continue
            if pool_free - size < DISK_FLOOR_GB:
                say("  pull %s from %s: skipped, pool would drop under %.0f GB free" % (mid, peer.name, DISK_FLOOR_GB))
                continue
            try:
                busy = peer.settling(name)
            except subprocess.TimeoutExpired:
                peer.dead = True
                say("  %s: stopped answering, skipped" % peer.name)
                continue
            if busy:
                say("  pull %s from %s: skipped, still being written" % (mid, peer.name))
                continue
            if peer.lan_only():
                say("  pull %s from %s: waits for Thunderbolt" % (mid, peer.name))
                continue
            try:
                act, plan = gate(peer, "pull", mid, peer.cache + "/" + name, os.path.join(pool_cache, name),
                                 os.path.exists(os.path.join(pool_cache, name)), state)
            except subprocess.TimeoutExpired:
                peer.dead = True
                say("  %s: stopped answering, skipped" % peer.name)
                continue
            if act == "skip":
                continue
            if not apply:
                say("  would %s %s (%.1f GB) from %s" % ("repair" if plan else "pull", mid, size, peer.name))
                pool[mid] = peer.models[mid]     # so the plan shows it going on to the other Macs
                continue
            if attempt("pull", mid, size, peer, pull, name, pool_cache, plan):
                if plan:               # a repaired folder is not a new model: Darkbloom may still not list it here
                    continue
                pool[mid] = peer.models[mid]
                pool_free -= size
                pulled.append(mid)
                state["seen"]["pool"] = sorted(set(state["seen"]["pool"]) | {mid})
    if pulled:
        try:
            listed, _ = local_pool()
            missing = [m for m in pulled if m not in listed]
        except SystemExit:
            missing = pulled
        say("  pool: Darkbloom lists %s" % ("every pulled model" if not missing else "all but " + ", ".join(missing)))
        failed += len(missing)
        # not "seen" until Darkbloom lists it, so it is not taken for a removal next run
        state["seen"]["pool"] = sorted(set(state["seen"]["pool"]) - set(missing))

    for peer in peers:
        copied = []
        try:       # one ssh call: which candidate folders the peer already holds, whatever its Darkbloom lists
            held = peer.existing([folder(m) for m in pool if m not in peer.models and m in catalog and folder(m)]) \
                if not peer.dead else set()
        except (CopyError, subprocess.TimeoutExpired) as e:
            say("  %s: could not check which folders it holds (%s), no pushes" % (peer.name, e))
            continue
        for mid in sorted(pool):
            name = folder(mid)
            if peer.dead or mid in peer.models or mid not in catalog or not name:
                continue
            size = pool[mid] / GB
            if catalog[mid] > peer.ram_gb:
                continue
            if mid in peer.removed:
                say("  push %s to %s: skipped, removed there earlier" % (mid, peer.name))
                continue
            if peer.free_gb - size < DISK_FLOOR_GB:
                say("  push %s to %s: skipped, it would drop under %.0f GB free" % (mid, peer.name, DISK_FLOOR_GB))
                continue
            if SETTLE_S > 0 and settling(os.path.join(pool_cache, name)):
                say("  push %s to %s: skipped, still being written in the pool" % (mid, peer.name))
                continue
            if peer.lan_only():
                say("  push %s to %s: waits for Thunderbolt" % (mid, peer.name))
                continue
            try:
                act, plan = gate(peer, "push", mid, os.path.join(pool_cache, name), peer.cache + "/" + name,
                                 name in held, state)
            except subprocess.TimeoutExpired:
                peer.dead = True
                say("  %s: stopped answering, skipped" % peer.name)
                continue
            if act == "skip":
                continue
            if not apply:
                say("  would %s %s (%.1f GB) to %s" % ("repair" if plan else "push", mid, size, peer.name))
                continue
            if attempt("push", mid, size, peer, push, name, pool_cache, plan):
                if plan:
                    continue
                copied.append(mid)
                peer.free_gb -= size
                state["seen"][peer.name] = sorted(set(state["seen"][peer.name]) | {mid})
        if copied and not peer.dead:
            try:
                peer.probe()
                missing = [m for m in copied if m not in peer.models]
            except (Skip, subprocess.TimeoutExpired) as e:
                missing = copied
            say("  %s: Darkbloom lists %s" % (peer.name, "every copied model" if not missing
                                               else "all but " + ", ".join(missing)))
            failed += len(missing)
            state["seen"][peer.name] = sorted(set(state["seen"][peer.name]) - set(missing))

    do_store = ns.store
    if not do_store:
        try:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            import bloom_pair as _bp
            do_store = bool(_bp.load_config(E("MPS_CLUSTER") or None).get("store_sync"))
        except Exception:
            do_store = False
    if do_store:
        try:
            failed += sync_store(apply, peers, pool_cache, state)
        except (subprocess.TimeoutExpired, OSError, SystemExit) as e:
            say("store: stopped (%s)" % e)
            failed += 1

    if apply:
        save_state(state)
    say("done%s" % (", %d failed" % failed if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
