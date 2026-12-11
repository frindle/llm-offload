"""confine -- run one command where it can write only inside given directories (the review-fix lane's model confinement).

Why: in a review-fix job the reviewer's failing test is frozen and the local model writes only the fix. Run as the same user on the
same host, a model command could otherwise reach the sealed verdict through anything that user can write: the repo's .git/config,
PATH dirs, the interpreter's site dir, the job spec, or a process left running. So every command the model runs, every gate run of
its code and the seal run itself go through this file.

Linux (the only backend): a new user, mount, pid, network and IPC namespace for the command.
- Every mount is remounted read-only except the `write` dirs (bound onto themselves first); `ro` dirs inside them (work/.git) are
  read-only again. The mounts are checked afterwards: one still writable outside `write` stops the run (exit 97).
- The command runs as the caller's own uid with no capabilities and no_new_privs; a namespace it makes itself copies the mounts
  locked, so it cannot remount them writable.
- A new pid namespace: the command cannot signal or see outside processes, and every process it leaves behind is killed when it
  ends (the namespace's init exits). A new network namespace: loopback only. A seccomp filter refuses AF_UNIX sockets (a unix
  socket on a read-only mount still connects, e.g. to a daemon that runs commands) and io_uring.
- Home dirs: each is covered by an empty read-only tmpfs and only what the command needs is bound back on top (its write dirs,
  the interpreters, PATH dirs and venvs it runs, cfg "read"; never a credential dir, and of ~/.ollama-dispatch only worktrees/,
  node_modules-cache/ and mini-venv/): read-only mounts alone would leave every secret in the home readable.
- execve is NOT blocked by seccomp here: the filter is installed before the command's own exec, and a filter installed later by the
  boot would break every test that starts a subprocess. The seal instead believes a run only through its frame (RFSEAL1, written by
  the boot after pytest returns) together with the process's exit code and a clean collect run's ids (mini-swe-runner.py
  seal_read_frame, seal_verdict).
macOS: none. sandbox-exec with `allow default` leaves launchd job submission, LaunchServices and AppleEvents open, and a deny-default
profile cannot be validated from the test host; available() says so and the runner refuses what needs confinement.

Use: `python -I -S confine.py <cfg.json> -- argv...` (stdlib only; cfg: {"write": [dirs], "ro": [dirs inside write], "read": [paths
under a home it may read]}).
cfg {"pidns": true} is the light mode the runner starts mini itself in: only a new user and pid namespace (mini keeps the network
it needs to reach the model and writes its trajectory as before), so when mini ends or is killed every process it left behind,
confined commands included, is killed with it.
probe() runs a real confined command and checks the rules above; install_hook() is the mini side (LAUNCH).
"""
import fcntl
import json
import os
import select
import shlex
import signal
import socket
import struct
import subprocess
import sys
import tempfile

RC_CONFINE = 97
VIRTUAL_FS = frozenset((
    "proc", "sysfs", "cgroup", "cgroup2", "devpts", "mqueue", "debugfs", "tracefs", "securityfs", "pstore", "bpf", "fusectl",
    "configfs", "binfmt_misc", "autofs", "hugetlbfs", "nsfs", "efivarfs", "selinuxfs", "rpc_pipefs"))
_NS = 0x10000000 | 0x00020000 | 0x20000000 | 0x40000000 | 0x08000000  # CLONE_NEWUSER | NEWNS | NEWPID | NEWNET | NEWIPC
_NS_PID = 0x10000000 | 0x20000000  # CLONE_NEWUSER | NEWPID (the pidns mode)
MS_RDONLY, MS_NOSUID, MS_NODEV, MS_NOEXEC, MS_REMOUNT, MS_NOATIME, MS_NODIRATIME, MS_BIND, MS_REC = 1, 2, 4, 8, 32, 1024, 2048, 4096, 16384
MS_PRIVATE, MS_RELATIME = 1 << 18, 1 << 21
_KEEP = {"nosuid": MS_NOSUID, "nodev": MS_NODEV, "noexec": MS_NOEXEC, "noatime": MS_NOATIME, "nodiratime": MS_NODIRATIME,
         "relatime": MS_RELATIME}


def _die(msg):
    sys.stderr.write(f"confine: {msg}\n")
    sys.stderr.flush()
    os._exit(RC_CONFINE)


def _under(p, roots):
    return any(p == r or p.startswith(r.rstrip("/") + "/") for r in roots)


def _mounts():
    """[(mount point, per-mount options, fs type)] from /proc/self/mountinfo, octal escapes decoded."""
    out = []
    with open("/proc/self/mountinfo") as f:
        for ln in f:
            left, _, right = ln.partition(" - ")
            a = left.split()
            mp = a[4].encode().decode("unicode_escape").encode("latin-1").decode("utf-8", "surrogateescape")
            out.append((mp, a[5].split(","), right.split()[0] if right.split() else ""))
    return out


def _seccomp_prog():
    """BPF program: refuse socket(AF_UNIX, ...) and io_uring_setup, refuse every call of a foreign ABI (i386, x32), allow the rest."""
    m = os.uname().machine
    if m in ("x86_64", "amd64"):
        arch, nr_socket, x32 = 0xC000003E, 41, True
    elif m in ("aarch64", "arm64"):
        arch, nr_socket, x32 = 0xC00000B7, 198, False
    else:
        return None
    ld, jeq, jge, ret = 0x20, 0x15, 0x35, 0x06
    eperm, enosys, allow = 0x00050000 | 1, 0x00050000 | 38, 0x7FFF0000
    f = [(ld, 0, 0, 4), (jeq, 1, 0, arch), (ret, 0, 0, eperm), (ld, 0, 0, 0)]
    if x32:
        f += [(jge, 0, 1, 0x40000000), (ret, 0, 0, eperm)]
    f += [(jeq, 0, 1, 425), (ret, 0, 0, enosys),       # io_uring_setup
          (jeq, 0, 3, nr_socket), (ld, 0, 0, 16),       # socket: load args[0] (the family)
          (jeq, 0, 1, 1), (ret, 0, 0, eperm),           # AF_UNIX
          (ret, 0, 0, allow)]
    return b"".join(struct.pack("=HBBI", *x) for x in f), len(f)


def _linux(cfg, argv):
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    libc.mount.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_ulong, ctypes.c_char_p]

    def mount(src, tgt, fs, flags, data=None):
        enc = lambda s: None if s is None else os.fsencode(s)
        if libc.mount(enc(src), enc(tgt), enc(fs), flags, enc(data)) != 0:
            e = ctypes.get_errno()
            raise OSError(e, f"mount {tgt}: {os.strerror(e)}")

    uid, gid = os.getuid(), os.getgid()
    if uid == 0:
        _die("refusing to confine as root (the command would keep its capabilities)")
    pidns = cfg.get("pidns") is True
    cwd = os.getcwd()
    write = [os.path.realpath(p) for p in cfg.get("write") or []]
    ro = [os.path.realpath(p) for p in cfg.get("ro") or []]
    for p in write:
        if not os.path.isdir(p):
            _die(f"writable dir {p} does not exist")
    read, alias = [os.path.realpath(p) for p in cfg.get("read") or [] if isinstance(p, str) and os.path.isabs(p)], {}
    if not pidns:  # worked out before the mounts change what is visible
        auto, alias = _auto_reads(write, argv)
        read = list(dict.fromkeys(read + auto))
    prog = None if pidns else _seccomp_prog()
    if prog is None and not pidns:
        _die(f"no seccomp filter for {os.uname().machine}")
    if libc.unshare(_NS_PID if pidns else _NS) != 0:
        _die(f"unshare: {os.strerror(ctypes.get_errno())}")
    try:
        for name, text in (("setgroups", "deny"), ("uid_map", f"{uid} {uid} 1"), ("gid_map", f"{gid} {gid} 1")):
            with open(f"/proc/self/{name}", "w") as f:
                f.write(text)
    except OSError as e:
        _die(str(e))
    if not pidns:
        _confine_mounts(mount, write, ro, read, alias)
        _lo_up()
    return _spawn(libc, cwd, argv, prog, mount)


def _confine_mounts(mount, write, ro, read=(), alias=None):
    try:
        mount(None, "/", None, MS_REC | MS_PRIVATE)
        for p in write + [x for x in ro if os.path.exists(x)]:
            mount(p, p, None, MS_BIND | MS_REC)
        done = set()
        for mp, opts, fs in _mounts():
            if mp in done or (_under(mp, write) and not _under(mp, ro)):
                continue
            done.add(mp)
            flags = MS_REMOUNT | MS_BIND | MS_RDONLY
            for o in opts:
                flags |= _KEEP.get(o, 0)
            try:
                mount(None, mp, None, flags)
            except OSError as e:
                if fs not in VIRTUAL_FS:
                    _die(f"cannot make {mp} ({fs}) read-only: {e}")
        _cover_homes(mount, write, ro, list(read), alias or {})
        if os.path.ismount("/dev/shm"):  # a private, empty /dev/shm (multiprocessing's semaphores live there)
            mount("tmpfs", "/dev/shm", "tmpfs", MS_NOSUID | MS_NODEV, "mode=1777,size=67108864")
        for mp, opts, fs in _mounts():
            if fs in VIRTUAL_FS or mp == "/dev/shm" or (_under(mp, write) and not _under(mp, ro)):
                continue
            if "ro" not in opts:
                _die(f"{mp} ({fs}) is still writable")
    except OSError as e:
        _die(str(e))


# Every home dir (the caller's and $HOME) is covered by an empty read-only tmpfs, so nothing under it is readable unless bound back
# on top: the write dirs (writable) and what the command needs to read (cfg "read" plus _auto_reads: interpreters, PATH dirs, the
# venvs and node_modules the write dirs link to), and only where _read_ok allows. A credential or dispatch-state path that is a link
# out of the home is covered where it leads. Covering all of it, not a list of known secrets, is what keeps an unlisted one out.
_SENSITIVE = (".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker", ".config/gh", ".config/gcloud", ".claude", ".codex",
              ".anthropic", ".openai", ".netrc", ".git-credentials", ".npmrc", ".pypirc", ".local/share/keyrings", ".password-store")
_DISPATCH = ".ollama-dispatch"
_DISPATCH_OK = ("worktrees", "node_modules-cache", "mini-venv")


def _homes():
    out = []
    try:
        import pwd
        out.append(pwd.getpwuid(os.getuid()).pw_dir)
    except (ImportError, KeyError):
        pass
    if os.environ.get("HOME"):
        out.append(os.environ["HOME"])
    return list(dict.fromkeys(os.path.realpath(h) for h in out if h and os.path.isabs(h) and os.path.realpath(h) != "/"))


def _read_ok(p, root, kind="home"):
    """p (a realpath) may be bound back readable on the cover of root: never root itself; in a home never a credential path or a
    dir holding one; in the dispatch state only node_modules-cache/, mini-venv/ and a single worktree in worktrees/ (what a
    job's code runs from); in a credential dir nothing."""
    if p == root or not _under(p, [root]) or kind == "secret":
        return False
    if kind == "dispatch":
        return any(_under(p, [os.path.join(root, x)]) for x in _DISPATCH_OK) and p != os.path.join(root, "worktrees")
    for rel in _SENSITIVE:
        s = os.path.join(root, rel)
        if _under(p, [s]) or _under(s, [p]):
            return False
    d = os.path.join(root, _DISPATCH)
    return _read_ok(p, d, "dispatch") if _under(p, [d]) else True


def _root(p):
    """The install prefix of an executable p: its dir, or the dir above a bin/ that holds lib/ or pyvenv.cfg."""
    d = os.path.dirname(p)
    up = os.path.dirname(d)
    if os.path.basename(d) == "bin" and (os.path.isdir(os.path.join(up, "lib")) or os.path.isfile(os.path.join(up, "pyvenv.cfg"))):
        return up
    return d


def _auto_reads(write, argv):
    """(reads, aliases {link path: its target text}) a confined command needs from under a home: this python (prefix, base prefix,
    executable), the PATH dirs and where their links lead, the command's executable, and the venvs/node_modules the write dirs
    hold or link to (a venv's base interpreter too). Each link hop's dir is read; a hop whose dir cannot be is recreated as a link."""
    homes = _homes()
    reads, alias, seen = [], {}, set()

    def venv(r, depth):
        try:
            with open(os.path.join(r, "pyvenv.cfg")) as f:
                for ln in f:
                    k, _, v = ln.partition("=")
                    if k.strip() == "home" and v.strip():
                        h = os.path.realpath(v.strip())
                        reads.extend([h, _root(os.path.join(h, "python"))])
        except OSError:
            return
        try:
            names = sorted(n for n in os.listdir(os.path.join(r, "bin")) if n.startswith("python"))[:12]
        except OSError:
            names = []
        for n in names:
            chain(os.path.join(r, "bin", n), depth + 1)

    def dirlinks(p):
        q = "/"
        for part in os.path.abspath(p).split("/")[1:-1]:  # a linked dir on the way: recreated where it was
            q = os.path.join(q, part)
            if os.path.islink(q):
                try:
                    alias.setdefault(os.path.join(os.path.realpath(os.path.dirname(q)), part), os.readlink(q))
                except OSError:
                    pass
                q = os.path.realpath(q)

    def chain(p, depth=0):
        dirlinks(p)
        cur = os.path.join(os.path.realpath(os.path.dirname(p) or "."), os.path.basename(p))
        for _ in range(40):
            if cur in seen or len(seen) > 4000:
                return
            seen.add(cur)
            r = _root(cur)
            reads.extend([os.path.dirname(cur), r])
            if depth < 3 and r not in seen:
                seen.add(r)
                venv(r, depth)
            if not os.path.islink(cur):
                return
            try:
                t = os.readlink(cur)
            except OSError:
                return
            alias[cur] = t
            nxt = os.path.join(os.path.dirname(cur), t)
            dirlinks(nxt)
            cur = os.path.join(os.path.realpath(os.path.dirname(nxt)), os.path.basename(nxt))

    for x in (sys.prefix, sys.base_prefix, sys.exec_prefix, sys.base_exec_prefix):
        reads.extend([x, os.path.abspath(x), os.path.realpath(x)])
    for x in (sys.executable, os.path.realpath(sys.executable)):
        if x:
            chain(x)
    for e in os.environ.get("PATH", "").split(os.pathsep):
        if not e or not os.path.isabs(e):
            continue
        re_ = os.path.realpath(e)
        if not _under(re_, homes):
            continue
        reads.append(re_)
        chain(os.path.join(e, ".confine-probe"))  # the links on the way to the PATH dir itself
        try:
            names = sorted(os.listdir(re_))[:2000]
        except OSError:
            continue
        for n in names:
            if os.path.islink(os.path.join(re_, n)):
                chain(os.path.join(re_, n))
    a0 = argv[0] if argv else ""
    if a0 and "/" not in a0:
        a0 = next((os.path.join(e, a0) for e in os.environ.get("PATH", "").split(os.pathsep)
                   if e and os.path.isabs(e) and os.access(os.path.join(e, a0), os.X_OK)), "")
    if a0:
        chain(os.path.abspath(a0))
    for w in write:
        for n in (".venv", "venv", "node_modules"):
            q = os.path.join(w, n)
            if not os.path.lexists(q):
                continue
            if os.path.islink(q):
                alias[os.path.join(os.path.realpath(w), n)] = os.readlink(q)
            t = os.path.realpath(q)
            reads.append(t)
            if n != "node_modules":
                venv(t, 0)
    return [x for x in dict.fromkeys(os.path.realpath(r) for r in reads if r) if _under(x, homes)], alias


def _cover_homes(mount, write, ro, read, alias):
    """Cover each home dir with an empty read-only tmpfs and bind back what the command may reach (see the block above)."""
    homes = _homes()
    roots = []
    for home in homes:
        if _under(home, write):  # the command's own scratch home
            continue
        roots.append((home, "home"))
        for rel in (*_SENSITIVE, _DISPATCH):
            link = os.path.join(home, rel)
            t = os.path.realpath(link)
            if (os.path.lexists(link) and os.path.exists(t) and t != "/" and not _under(t, homes) and not _under(t, write)
                    and not any(_under(h, [t]) for h in homes)):
                roots.append((t, "dispatch" if rel == _DISPATCH else "secret"))
    done = []
    for root, kind in roots:
        if _under(root, done):
            continue
        done.append(root)
        if os.path.isdir(root):
            _cover(mount, root, kind, write, ro, read, alias)
        elif os.path.isfile(root):
            mount("/dev/null", root, None, MS_BIND)
            mount(None, root, None, MS_REMOUNT | MS_BIND | MS_RDONLY | MS_NOSUID | MS_NODEV | MS_NOEXEC)


def _cover(mount, root, kind, write, ro, read, alias):
    keep = [w for w in write if _under(w, [root])] + [x for x in ro if os.path.exists(x) and _under(x, [root])]
    keep += [r for r in read if _read_ok(r, root, kind) and not _under(r, write) and os.path.exists(r)]
    top = sorted({k for k in keep if k != root and not any(o != k and _under(k, [o]) for o in keep)})
    fds = []
    try:
        for k in top:
            fds.append((k, os.open(k, getattr(os, "O_PATH", 0)), os.path.isdir(k)))
        opts = {mp: o for mp, o, _fs in _mounts()}
        mount("tmpfs", root, "tmpfs", MS_NOSUID | MS_NODEV | MS_NOEXEC, "mode=0755,size=1m")
        for k, fd, isdir in fds:
            os.makedirs(os.path.dirname(k), exist_ok=True)
            if isdir:
                os.makedirs(k, exist_ok=True)
            else:
                os.close(os.open(k, os.O_WRONLY | os.O_CREAT, 0o644))
            mount(f"/proc/self/fd/{fd}", k, None, MS_BIND | MS_REC)
            if not _under(k, write):  # a read bind: read-only (as the mount it came from), with that mount's locked flags
                flags = MS_REMOUNT | MS_BIND | MS_RDONLY
                src = max((mp for mp in opts if _under(k, [mp])), key=len, default="/")
                for o in opts.get(src, ()):
                    flags |= _KEEP.get(o, 0)
                try:
                    mount(None, k, None, flags)
                except OSError:
                    pass  # the bind is read-only already; the final check stops the run if it is not
        for loc, tgt in alias.items():
            if _under(loc, [root]) and loc != root and not _under(loc, top):
                try:
                    os.makedirs(os.path.dirname(loc), exist_ok=True)
                    os.symlink(tgt, loc)
                except OSError:
                    pass
        mount(None, root, None, MS_REMOUNT | MS_BIND | MS_RDONLY | MS_NOSUID | MS_NODEV | MS_NOEXEC)
    finally:
        for _k, fd, _d in fds:
            os.close(fd)


def _lo_up():
    try:  # loopback up: a test may serve on 127.0.0.1 inside; nothing outside is reachable
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        fl = struct.unpack("16sH", fcntl.ioctl(s, 0x8913, struct.pack("16sH14s", b"lo", 0, b""))[:18])[1]
        fcntl.ioctl(s, 0x8914, struct.pack("16sH14s", b"lo", fl | 1, b""))
        s.close()
    except OSError:
        pass


def _spawn(libc, cwd, argv, prog, mount):
    """Fork the namespace's init; it runs argv (seccomp-filtered when prog) and exits with its code, which kills every process the
    command left in the namespace. Returns the command's exit code."""
    import ctypes
    try:
        os.chdir(cwd)  # the bind mounts cover the old cwd: look it up again
    except OSError:
        os.chdir("/")  # the cwd is under a covered home
    alive_r, alive_w = os.pipe()  # held open by this process: EOF on it means we are gone
    pid = os.fork()
    if pid == 0:  # init of the new pid namespace
        try:
            os.close(alive_w)
            libc.prctl(1, signal.SIGKILL, 0, 0, 0)  # PR_SET_PDEATHSIG
            if select.select([alive_r], [], [], 0)[0]:  # the parent died before PDEATHSIG was set: stop, never run orphaned
                os._exit(RC_CONFINE)
            os.close(alive_r)
            if prog is not None:
                try:
                    mount("proc", "/proc", "proc", MS_NOSUID | MS_NODEV | MS_NOEXEC)
                except OSError:
                    pass  # e.g. a container's masked /proc: outside processes stay out of reach (pid + user namespace) regardless
            child = os.fork()
            if child == 0:
                if prog is not None:
                    buf = ctypes.create_string_buffer(prog[0])

                    class Fprog(ctypes.Structure):
                        _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.c_void_p)]

                    fp = Fprog(prog[1], ctypes.cast(buf, ctypes.c_void_p))
                    if libc.prctl(38, 1, 0, 0, 0) != 0 or libc.prctl(22, 2, ctypes.byref(fp), 0, 0) != 0:
                        _die(f"seccomp: {os.strerror(ctypes.get_errno())}")
                    os.setsid()  # no controlling terminal (no TIOCSTI into the caller's tty)
                try:
                    os.execvp(argv[0], argv)
                except OSError as e:
                    sys.stderr.write(f"confine: {argv[0]}: {e}\n")
                    os._exit(127)
            while True:
                try:
                    p, st = os.waitpid(-1, 0)
                except ChildProcessError:
                    os._exit(RC_CONFINE)
                if p == child:
                    os._exit(os.waitstatus_to_exitcode(st) if os.WIFEXITED(st) else 128 + os.WTERMSIG(st))
        except BaseException:  # noqa: BLE001
            os._exit(RC_CONFINE)
    os.close(alive_r)
    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s, lambda *_: os.kill(pid, signal.SIGKILL))
    while True:
        try:
            _, st = os.waitpid(pid, 0)
            break
        except InterruptedError:
            continue
    return os.waitstatus_to_exitcode(st) if os.WIFEXITED(st) else 128 + os.WTERMSIG(st)


def main(args):
    if len(args) < 3 or args[1] != "--":
        _die("usage: confine.py <cfg.json> -- argv...")
    if not sys.platform.startswith("linux"):
        _die(f"no confinement backend on {sys.platform}")
    try:
        with open(args[0]) as f:
            cfg = json.load(f)
    except (OSError, ValueError) as e:
        _die(f"cannot read {args[0]}: {e}")
    sys.stdout.flush()
    os._exit(_linux(cfg, args[2:]))


# ---- the caller's side ------------------------------------------------------------------------------------------------------
def write_cfg(cfg_dir, write, ro=(), py=None, pidns=False, read=()):
    """A config file (in a dir the confined command cannot write) -> its path. pidns: the light mode (see the module doc). read:
    paths under a home dir the command may read (each home is covered, see _cover_homes)."""
    fd, p = tempfile.mkstemp(prefix="confine-", suffix=".json", dir=cfg_dir)
    with os.fdopen(fd, "w") as f:
        json.dump({"write": [str(x) for x in write], "ro": [str(x) for x in ro], "py": py or sys.executable,
                   "read": [str(x) for x in read or ()], **({"pidns": True} if pidns else {})}, f)
    return p


def prefix(cfg_path, py=None):
    """argv prefix that runs the rest confined."""
    return [py or sys.executable, "-I", "-S", os.path.abspath(__file__), str(cfg_path), "--"]


_PROBE = r'''
import json, os, socket, sys
w, out, port = sys.argv[1], sys.argv[2], int(sys.argv[3])
r = {}
def t(name, fn):
    try:
        fn(); r[name] = "allowed"
    except OSError as e:
        r[name] = "denied"
t("write_inside", lambda: open(os.path.join(w, "ok"), "w").write("1"))
t("write_outside", lambda: open(out, "w").write("1"))
t("write_git", lambda: open(os.path.join(w, ".git", "x"), "w").write("1"))
t("unix_socket", lambda: socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
t("tcp_outside", lambda: socket.create_connection(("127.0.0.1", port), timeout=3))
t("signal_parent", lambda: os.kill(int(sys.argv[4]), 0))
print("PROBE " + json.dumps(r))
'''
_PROBE_WANT = {"write_inside": "allowed", "write_outside": "denied", "write_git": "denied", "unix_socket": "denied",
               "tcp_outside": "denied", "signal_parent": "denied"}
_PROBED = {}


def probe(py=None):
    """(ok, reason): run a real confined command and check that it can write its dir and nothing else (not even work/.git), opens no
    unix socket, reaches no TCP listener outside and cannot signal an outside process. Cached per interpreter."""
    py = py or sys.executable
    if py in _PROBED:
        return _PROBED[py]
    if not sys.platform.startswith("linux"):
        res = (False, f"no confinement backend on {sys.platform} (sandbox-exec's allow-default profile leaves launchd, "
                      "LaunchServices and AppleEvents open; a deny-default profile is not validated)")
    else:
        import socket
        d = tempfile.mkdtemp(prefix="confine-probe-")
        srv = socket.socket()
        try:
            w = os.path.join(d, "w")
            os.makedirs(os.path.join(w, ".git"))
            srv.bind(("127.0.0.1", 0))
            srv.listen(1)
            cfg = write_cfg(d, [w], [os.path.join(w, ".git")], py)
            r = subprocess.run([*prefix(cfg, py), py, "-I", "-S", "-c", _PROBE, w, os.path.join(d, "outside"),
                                str(srv.getsockname()[1]), str(os.getpid())], capture_output=True, text=True, timeout=60)
            got = next((json.loads(ln[6:]) for ln in r.stdout.splitlines() if ln.startswith("PROBE ")), None)
            if got is None:
                res = (False, f"the confined probe did not run (rc={r.returncode}): {(r.stderr or r.stdout).strip()[-200:]}")
            else:
                bad = [f"{k}={got.get(k)}" for k, v in _PROBE_WANT.items() if got.get(k) != v]
                res = (not bad, "confined" if not bad else "the confined probe broke a rule: " + ", ".join(bad))
        except (OSError, subprocess.SubprocessError, ValueError) as e:
            res = (False, f"the confined probe failed: {type(e).__name__}: {e}")
        finally:
            srv.close()
            import shutil
            shutil.rmtree(d, ignore_errors=True)
    _PROBED[py] = res
    return res


def install_hook(cfg_path, py=None):
    """mini's side (the runner's LAUNCH stub): every command mini's local environment runs is run through prefix(). True when
    installed. Wraps `_run(command, cwd, env, timeout)` when the module has it, else its `subprocess` (shell strings and argv lists
    both confined). False when neither is there: the caller must then stop, never run unconfined."""
    import types
    try:
        from minisweagent.environments import local
    except ImportError:
        return False
    if py is None:
        try:
            with open(cfg_path) as f:
                py = json.load(f).get("py")
        except (OSError, ValueError):
            return False
    pre = prefix(cfg_path, py)

    def wrap(args, shell):
        if isinstance(args, str):
            return shlex.join([*pre, "bash", "-c", args]) if shell else [*pre, args]
        return shlex.join([*pre, *map(str, args)]) if shell else [*pre, *map(str, args)]

    run = getattr(local, "_run", None)
    if callable(run):
        local._run = lambda command, cwd, env, timeout: run(wrap(command, True), cwd, env, timeout)
        return True
    sp = getattr(local, "subprocess", None)
    if sp is None or not hasattr(sp, "run"):
        return False
    proxy = types.ModuleType("subprocess")
    proxy.__dict__.update(sp.__dict__)
    proxy.run = lambda args, *a, **k: sp.run(wrap(args, k.get("shell", False)), *a, **k)
    proxy.Popen = lambda args, *a, **k: sp.Popen(wrap(args, k.get("shell", False)), *a, **k)
    proxy.check_output = lambda args, *a, **k: sp.check_output(wrap(args, k.get("shell", False)), *a, **k)
    local.subprocess = proxy
    return True


if __name__ == "__main__":
    main(sys.argv[1:])
