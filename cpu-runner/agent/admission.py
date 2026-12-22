"""Resource-aware admission for CI VMs: may one more VM start now, and how many could?

Pure and stdlib only (no import from ci.py), so a GARM provider or a macOS overflow host can reuse it. Every input is
injected: a host `Source` (Linux /proc and cgroup v2 here, LinuxSource; another OS adds its own class with the same
methods), a clock, a config object (attributes read with getattr, see CFG_DEFAULTS) and an optional state store.

Nothing here knows how big the host is. The only numbers are ratios and minimums, named below:
  MIN_GB (1 GB, the least any need is rated and the container-memory slack), MIN_IDLE_CORES (2 cores: the default idle
  requirement and what a just-started VM is assumed to take), RAM_FLOOR_GB (2 GB, with RAM_FLOOR_FRAC the memory
  emergency line), CPUS_PER_VM (a VM needs 1.5 cores of container CPU), HEADROOM (+15 % on measured peaks),
  PARENT_CACHE_FRAC (10 % of a shared parent cgroup's limit is left as page cache for every container under it).
Admission never stops a VM; only the callers' emergency path does (memory_emergency)."""
import collections
import json
import math
import functools
import os
import threading
import time

MIN_GB = 1
MIN_IDLE_CORES = 2
UNSETTLED_CORES = 2             # cores a VM started less than SETTLE_VM_S ago is assumed to still need
RAM_FLOOR_GB, RAM_FLOOR_FRAC = 2, 0.03
# Optional read-only bind mount of the cgroup that caps this container together with its siblings (Docker's own cgroup
# when Docker has one memory limit for all containers). Not mounted: nothing reads it and admission is unchanged.
PARENT_CGROUP = "/host/parent-cgroup"
PARENT_CACHE_FRAC = 0.1         # page cache kept for all containers under that limit, so filling it never thrashes them
CPUS_PER_VM = 1.5
HEADROOM = 1.15
GUEST_RAM_FACTOR = 1.5          # guest RAM = p90 peak RSS x this
GUEST_RAM_MIN_GB = 4
FALLBACK_RAM_FRAC = 1 / 32      # guest RAM before 10 samples, when none is configured: this share of the host's RAM
FALLBACK_DISK_FRAC = 1 / 16     # disk reserve before 10 samples, when none is configured: this share of the host's RAM (<= guest disk)
MIN_SAMPLES, KEEP = 10, 50
SAMPLE_S = 10                   # per-VM measurement interval
SETTLE_VM_S = 90                # a started VM counts as busy this long
CPU_WINDOW_S = 60
CALM_S = 120                    # CPU / memory must stay calm this long before launches resume
EMERGENCY_PSI_FULL, EMERGENCY_PSI_S = 10.0, 20
LOAD_FREE_RATIO = 0.8           # without PSI: load per CPU above this counts as CPU pressure
CFG_DEFAULTS = {"scale": "auto", "max_vms": 1, "mem_share": 0.5, "min_idle_cores": MIN_IDLE_CORES, "cpu_psi_max": 20.0,
                "mem_psi_max": 5.0, "vm_cpus": 0, "vm_mem_gb": 0, "vm_disk_gb": 20, "vm_disk_reserve_gb": 0, "tmp": "/run/ci"}
GB = 1 << 30


def conf(cfg, name):
    return getattr(cfg, name, CFG_DEFAULTS[name])


def p90(values):
    v = sorted(values)
    return v[max(0, math.ceil(0.9 * len(v)) - 1)] if v else 0.0


# ------------------------------------------------------------------------------------------------------ host sources
class LinuxSource:
    """Reads a Linux host: /proc and cgroup v2. `root` prefixes every path (tests point it at a fake tree); `read`,
    `statvfs`, `cpu_count` and `clk_tck` can be replaced. Every reader returns None when its file is missing or odd:
    callers fall back. Nothing is cached: each call reads the file again."""

    def __init__(self, root="/", read=None, statvfs=None, cpu_count=None, clk_tck=None, lstat=None):
        self.root = root
        self._read = read
        self._statvfs = statvfs or os.statvfs
        self._cpu_count = cpu_count or os.cpu_count
        self._lstat = lstat or os.lstat
        try:
            self.clk = clk_tck or os.sysconf("SC_CLK_TCK")
        except (ValueError, OSError, AttributeError):
            self.clk = 100

    def read(self, path):
        full = os.path.join(self.root, path.lstrip("/")) if self.root != "/" else path
        try:
            if self._read:
                return self._read(full)
            with open(full) as f:
                return f.read()
        except (OSError, ValueError):
            return None

    def meminfo(self):
        out = {}
        for ln in (self.read("/proc/meminfo") or "").splitlines():
            p = ln.replace(":", " ").split()
            if len(p) >= 2 and p[1].isdigit():
                out[p[0]] = int(p[1]) * (1024 if len(p) > 2 and p[2].lower() == "kb" else 1)
        return out

    def mem_total(self):
        t = self.meminfo().get("MemTotal")
        if t:
            return t
        try:
            return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
        except (ValueError, OSError, AttributeError):
            return None

    def mem_available(self):
        m = self.meminfo()
        if "MemAvailable" in m:
            return m["MemAvailable"]
        if "MemFree" in m:                                  # an old kernel: free plus what is easy to drop
            return m["MemFree"] + m.get("Buffers", 0) + m.get("Cached", 0)
        return None

    def cpu_times(self):
        """(idle, total) jiffies of all CPUs, or None."""
        for ln in (self.read("/proc/stat") or "").splitlines():
            p = ln.split()
            if p and p[0] == "cpu" and len(p) >= 5:
                try:
                    v = [int(x) for x in p[1:9]]
                except ValueError:
                    return None
                return v[3] + (v[4] if len(v) > 4 else 0), sum(v)
        return None

    def ncpu(self):
        n = sum(1 for ln in (self.read("/proc/stat") or "").splitlines() if ln[:3] == "cpu" and ln[3:4].isdigit())
        return n or int(self._cpu_count() or 1)

    def psi(self, kind):
        """{"some_avg10", "some_avg60", "full_avg10", ...} of /proc/pressure/<kind>, or None (no PSI on this host)."""
        txt = self.read("/proc/pressure/" + kind)
        if not txt:
            return None
        out = {}
        for ln in txt.splitlines():
            p = ln.split()
            if p and p[0] in ("some", "full"):
                for kv in p[1:]:
                    k, _, v = kv.partition("=")
                    if k.startswith("avg"):
                        try:
                            out["%s_%s" % (p[0], k)] = float(v)
                        except ValueError:
                            pass
        return out or None

    def loadavg(self):
        try:
            return float((self.read("/proc/loadavg") or "").split()[0])
        except (ValueError, IndexError):
            return None

    def _cg_int(self, name, base="/sys/fs/cgroup/"):
        v = (self.read(base + name) or "").strip()
        return int(v) if v.isdigit() else None              # "max" = no limit = None

    def parent_mem(self):
        """(limit, held) bytes of the parent cgroup mounted at PARENT_CGROUP, or None (not mounted, or no limit).
        held = memory.current minus the page cache the kernel can drop (file pages that are not tmpfs/shmem)."""
        base = PARENT_CGROUP + "/"
        mx, cur = self._cg_int("memory.max", base), self._cg_int("memory.current", base)
        if mx is None or cur is None:
            return None
        st = {}
        for ln in (self.read(base + "memory.stat") or "").splitlines():
            k, _, v = ln.partition(" ")
            if v.strip().isdigit():
                st[k] = int(v)
        return mx, cur - max(0, st.get("file", 0) - st.get("shmem", 0))

    def cgroup_mem_max(self):
        return self._cg_int("memory.max")

    def cgroup_mem_current(self):
        return self._cg_int("memory.current")

    def cgroup_cpus(self):
        try:
            quota, period = (self.read("/sys/fs/cgroup/cpu.max") or "").split()[:2]
            return int(quota) / int(period) if quota != "max" else None
        except (ValueError, IndexError, ZeroDivisionError):
            return None

    def fs(self, path):
        """(free_bytes, total_bytes) of the filesystem at path, or None."""
        try:
            st = self._statvfs(path)
            return st.f_bavail * st.f_frsize, st.f_blocks * st.f_frsize
        except OSError:
            return None

    def proc_rss(self, pid):
        for ln in (self.read("/proc/%d/status" % pid) or "").splitlines():
            if ln.startswith("VmRSS:"):
                try:
                    return int(ln.split()[1]) * 1024
                except (ValueError, IndexError):
                    return None
        return None

    def proc_cpu_s(self, pid):
        """utime + stime of the process in seconds (the comm field may hold spaces: split after its closing paren)."""
        txt = self.read("/proc/%d/stat" % pid) or ""
        try:
            f = txt[txt.rindex(")") + 2:].split()
            return (int(f[11]) + int(f[12])) / float(self.clk)
        except (ValueError, IndexError):
            return None

    def disk_used(self, path):
        try:
            return self._lstat(path).st_blocks * 512
        except OSError:
            return None


def limits_exceed_host(src):
    """Plain-words warnings when the container's cgroup limits are larger than the host has (Docker refuses cpus above the
    host's, but memory / an old compose file can still be set too high). Empty list = fine."""
    out = []
    cpus, n = src.cgroup_cpus(), src.ncpu()
    if cpus is not None and cpus > n + 1e-9:
        out.append("the container CPU limit (%.1f) is above the host's CPU count (%d)" % (cpus, n))
    mm, tot = src.cgroup_mem_max(), src.mem_total()
    if mm is not None and tot and mm > tot:
        out.append("the container memory limit (%.1f GB) is above the host's memory (%.1f GB)" % (mm / GB, tot / GB))
    return out


# ------------------------------------------------------------------------------------------------ per-VM measurement
class Measure:
    """Peaks of each running VM and of the last KEEP finished ones. `store` = (load() -> dict, save(dict)) keeps the
    finished list across restarts; without one it lives in memory (or in `path` as plain JSON)."""

    def __init__(self, store=None, path=None, keep=KEEP, min_samples=MIN_SAMPLES):
        self.keep, self.min_samples = keep, min_samples
        self.live = {}
        self.store = store
        if store is None and path:
            self.store = (lambda: _load_json(path), lambda doc: _save_json(path, doc))
        self.done = []
        try:
            doc = self.store[0]() if self.store else {}
            for e in (doc.get("vms") or [])[-keep:]:
                if isinstance(e, dict) and all(isinstance(e.get(k), (int, float)) and not isinstance(e.get(k), bool)
                                               and math.isfinite(e[k]) and e[k] >= 0 for k in ("rss", "disk", "cores")):
                    self.done.append({k: float(e[k]) for k in ("rss", "disk", "cores")})
        except Exception:
            self.done = []

    def start(self, job, now):
        self.live[job] = {"rss": 0, "disk": 0, "cores": [], "last": None, "t": now}

    def sample(self, job, now, rss, cpu_s, disk):
        """One 10 s reading (any of them may be None: not readable now)."""
        v = self.live.get(job)
        if v is None:
            v = self.live[job] = {"rss": 0, "disk": 0, "cores": [], "last": None, "t": now}
        if rss:
            v["rss"] = max(v["rss"], rss)
        if disk:
            v["disk"] = max(v["disk"], disk)
        if cpu_s is not None:
            if v["last"] is not None and now > v["last"][0] and cpu_s >= v["last"][1]:
                v["cores"].append((cpu_s - v["last"][1]) / (now - v["last"][0]))
            v["last"] = (now, cpu_s)

    def finish(self, job, record=True):
        """record=False: a VM of another size class (a Windows guest) is not one of the samples guest RAM is derived from."""
        v = self.live.pop(job, None)
        if v is None or not v["rss"] or not record:
            return
        self.done.append({"rss": float(v["rss"]), "disk": float(v["disk"]), "cores": float(p90(v["cores"]))})
        self.done = self.done[-self.keep:]
        if self.store:
            try:
                self.store[1]({"vms": self.done})
            except Exception:
                pass

    def need(self, fallback_mem_bytes, fallback_disk_bytes):
        """-> {"mem", "disk" (bytes), "cores", "n", "measured"}: p90 of the finished peaks + 15 %, or the fallbacks until
        MIN_SAMPLES VMs have finished. Never below MIN_GB."""
        n = len(self.done)
        if n >= self.min_samples:
            mem = p90([d["rss"] for d in self.done]) * HEADROOM
            disk = p90([d["disk"] for d in self.done]) * HEADROOM
            cores = p90([d["cores"] for d in self.done]) * HEADROOM
        else:
            mem, disk, cores = fallback_mem_bytes, fallback_disk_bytes, float(MIN_IDLE_CORES)
        return {"mem": max(MIN_GB * GB, mem), "disk": max(MIN_GB * GB, disk), "cores": cores, "n": n,
                "measured": n >= self.min_samples}


def _load_json(path):
    try:
        with open(path) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_json(path, doc):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(doc, f)
    os.replace(tmp, path)


# ----------------------------------------------------------------------------------------------------- the decision
def _locked(fn):
    @functools.wraps(fn)
    def w(self, *a, **kw):
        with self._lk:
            return fn(self, *a, **kw)
    return w


class Decision(dict):
    """{"now", "ceiling", "reason", "expect", "settle", "ok"}; a dict so it can be reported as it is."""


class Admission:
    def __init__(self, src, cfg, measure=None, clock=time.time):
        self.src, self.cfg, self.measure, self.clock = src, cfg, measure or Measure(), clock
        self.cpu_win = collections.deque()
        self.starts = []                  # times of recent VM starts (for "not settled yet")
        self.last_start = None
        self.cpu_bad_t = None             # last time CPU pressure was over the limit
        self.mem_bad_t = None             # last time memory was in trouble (low MemAvailable or PSI full)
        self.full_since = None
        self._lk = threading.RLock()      # the loop, the monitor and the status report all call in

    # ---- inputs
    @_locked
    def sample_host(self, now=None):
        now = self.clock() if now is None else now
        t = self.src.cpu_times()
        if t:
            self.cpu_win.append((now, t[0], t[1]))
        while len(self.cpu_win) > 2 and self.cpu_win[1][0] <= now - CPU_WINDOW_S:
            self.cpu_win.popleft()

    @_locked
    def idle_cores(self, now):
        """Idle cores over the last 60 s: the /proc/stat window, else ncpu - loadavg, else None (unknown)."""
        self.sample_host(now)
        n = self.src.ncpu()
        if len(self.cpu_win) >= 2:
            (t0, i0, a0), (t1, i1, a1) = self.cpu_win[0], self.cpu_win[-1]
            if a1 > a0:
                return n * (i1 - i0) / (a1 - a0)
        la = self.src.loadavg()
        return max(0.0, n - la) if la is not None else None

    def cpu_pressure(self):
        """CPU PSI some avg60 in percent; without PSI the load per CPU above LOAD_FREE_RATIO, scaled the same way."""
        p = self.src.psi("cpu")
        if p and "some_avg60" in p:
            return p["some_avg60"]
        la = self.src.loadavg()
        if la is None:
            return 0.0
        return max(0.0, la / max(1, self.src.ncpu()) - LOAD_FREE_RATIO) * 100.0

    @_locked
    def note_cpu(self, now=None):
        """Remember that CPU pressure is over the limit (launches then wait CALM_S after it ends). Never stops anything."""
        now = self.clock() if now is None else now
        if self.cpu_pressure() >= conf(self.cfg, "cpu_psi_max"):
            self.cpu_bad_t = now

    def mem_pressure(self):
        p = self.src.psi("memory")
        return p.get("some_avg60") if p else None          # None: no PSI, the test is skipped

    # ---- measurement
    @_locked
    def vm_started(self, job, now=None):
        now = self.clock() if now is None else now
        self.starts = [t for t in self.starts if now - t < SETTLE_VM_S] + [now]
        self.last_start = now
        self.measure.start(job, now)

    @_locked
    def sample_vm(self, job, pid, disk_bytes=None, now=None):
        """One reading of a running VM's qemu: RSS and CPU time from /proc/<pid>, plus its disk file's size."""
        now = self.clock() if now is None else now
        self.measure.sample(job, now, self.src.proc_rss(pid) if pid else None, self.src.proc_cpu_s(pid) if pid else None,
                            disk_bytes)

    @_locked
    def cancel_start(self, job):
        """A launch that was undone before the VM ran: it does not count as busy."""
        self.measure.live.pop(job, None)
        if self.starts:
            self.starts.pop()
        self.last_start = self.starts[-1] if self.starts else None

    @_locked
    def vm_finished(self, job, record=True):
        self.measure.finish(job, record)

    # ---- sizes
    def fallback_guest_gb(self):
        v = conf(self.cfg, "vm_mem_gb")
        if v and v > 0:
            return v
        tot = self.src.mem_total() or 0
        return max(GUEST_RAM_MIN_GB, math.ceil(tot * FALLBACK_RAM_FRAC / GB))

    def disk_reserve_gb(self):
        """Disk (on the RAM disk) expected per VM before it is measured: ci_vm_disk_reserve_gb when set, else a share of the
        host's RAM up to the guest disk (fixed mode keeps the whole guest disk, as before)."""
        r, d = conf(self.cfg, "vm_disk_reserve_gb"), conf(self.cfg, "vm_disk_gb")
        if r > 0:
            return min(r, d)
        if conf(self.cfg, "scale") == "fixed":
            return d
        return min(d, max(MIN_GB, math.ceil((self.src.mem_total() or 0) * FALLBACK_DISK_FRAC / GB)))

    def expect(self):
        n = self.measure.need(self.fallback_guest_gb() * GB, self.disk_reserve_gb() * GB)
        return {"mem": n["mem"], "disk": n["disk"], "cores": n["cores"], "n": n["n"], "measured": n["measured"]}

    def guest_mem_gb(self):
        """Guest RAM for a new VM: the configured value when set, else max(4, p90 peak RSS x 1.5) rounded up once
        MIN_SAMPLES VMs have finished, else the fallback."""
        v = conf(self.cfg, "vm_mem_gb")
        if v and v > 0:
            return int(v)
        if len(self.measure.done) >= self.measure.min_samples:
            return max(GUEST_RAM_MIN_GB, math.ceil(p90([d["rss"] for d in self.measure.done]) * GUEST_RAM_FACTOR / GB))
        return self.fallback_guest_gb()

    def guest_cpus(self):
        """vCPUs per VM: every online CPU but one (at least 2) unless capped by ci_vm_cpus. A vCPU is not a reservation."""
        cap = conf(self.cfg, "vm_cpus")
        auto = max(2, self.src.ncpu() - 1)
        if conf(self.cfg, "scale") == "fixed":             # the old behaviour: the configured number as it is
            return int(cap) if cap and cap > 0 else auto
        return min(cap, auto) if cap and cap > 0 else auto

    def container_cpus(self):
        c = self.src.cgroup_cpus()
        n = self.src.ncpu()
        return min(c, n) if c is not None else float(n)

    # ---- memory emergency (the caller stops a VM; this only says whether it is time)
    @_locked
    def memory_emergency(self, now=None):
        now = self.clock() if now is None else now
        avail, tot = self.src.mem_available(), self.src.mem_total()
        low = avail is not None and tot and avail < max(RAM_FLOOR_GB * GB, RAM_FLOOR_FRAC * tot)
        par = getattr(self.src, "parent_mem", lambda: None)()
        low = low or bool(par and par[0] - par[1] < max(RAM_FLOOR_GB * GB, RAM_FLOOR_FRAC * par[0]))
        p = self.src.psi("memory")
        full = bool(p and p.get("full_avg10", 0) > EMERGENCY_PSI_FULL)
        self.full_since = (self.full_since if self.full_since is not None else now) if full else None
        sustained = full and now - self.full_since >= EMERGENCY_PSI_S
        if low or full:
            self.mem_bad_t = now
        return bool(low or sustained)

    # ---- the decision
    @_locked
    def evaluate(self, vms, now=None, disk_held=0, extra=0):
        """vms: [{"job", "pid", "started", "need"}] of the running VMs (need: this VM's own expected RAM + RAM-disk bytes
        when it is not the usual size, e.g. a Windows guest). disk_held: bytes of /run/ci already promised to running
        VMs but not yet written. extra: bytes by which the VM about to start is bigger than the expected one (a Windows
        guest: its RAM plus overlay minus the expectation). -> Decision."""
        now = self.clock() if now is None else now
        cfg = self.cfg
        active = len(vms)
        e = self.expect()
        exp = {"mem_gb": round(e["mem"] / GB, 2), "disk_gb": round(e["disk"] / GB, 2), "cores": round(e["cores"], 2),
               "guest_mem_gb": self.guest_mem_gb(), "vm_cpus": self.guest_cpus(), "samples": e["n"]}
        mx = int(conf(cfg, "max_vms"))
        if conf(cfg, "scale") == "fixed":
            exp["config_mem_gb"] = conf(cfg, "vm_mem_gb")
            more = max(0, mx - active)
            return Decision(ok=more > 0, now=active + more, ceiling=mx, reason="" if more else "VM limit", expect=exp,
                            settle={"cpu": 0, "memory": 0})
        exp["config_mem_gb"] = conf(cfg, "vm_mem_gb")
        src = self.src
        avail, tot = src.mem_available(), src.mem_total()
        cmax, ccur = src.cgroup_mem_max(), src.cgroup_mem_current()
        par = getattr(src, "parent_mem", lambda: None)()
        fs = src.fs(conf(cfg, "tmp"))
        tfree, ttotal = fs if fs else (None, None)
        tused = (ttotal - tfree) if fs else 0
        base = e["mem"] + e["disk"]
        need = base + max(0, extra)

        rss = {v.get("job"): (src.proc_rss(v["pid"]) if v.get("pid") else 0) or 0 for v in vms}
        ci_now = sum(rss.values()) + tused                   # what CI's VMs hold now (already out of `avail`)
        # a VM started under SETTLE_VM_S ago has not grown yet: it counts at its expected size against the share, so
        # starts with no gap between them cannot overshoot on readings taken before the new VMs grew
        young = [j for j in rss if (self.measure.live.get(j) or {}).get("t", -1e18) > now - SETTLE_VM_S]
        own = {v.get("job"): v.get("need", base) for v in vms}
        ci_ram = ci_now + sum(max(0, own.get(j, base) - rss[j]) for j in young)
        ceiling = 0
        if mx >= 1:
            # every VM at its expected RAM plus its RAM-disk use must fit at once
            by_mem = int((cmax if cmax is not None else (tot or 0)) // need)
            ceiling = max(1, min(mx, int(self.container_cpus() / CPUS_PER_VM), by_mem))
        share = float(conf(cfg, "mem_share"))
        idle = self.idle_cores(now)
        unsettled = len([t for t in self.starts if now - t < SETTLE_VM_S])
        cpu_p = self.cpu_pressure()
        if cpu_p >= conf(cfg, "cpu_psi_max"):
            self.cpu_bad_t = now
        cpu_hold = self.cpu_bad_t is not None and now - self.cpu_bad_t < CALM_S
        mem_hold = self.mem_bad_t is not None and now - self.mem_bad_t < CALM_S
        mp = self.mem_pressure()
        settle = {"cpu": int(max(0, CALM_S - (now - self.cpu_bad_t))) if cpu_hold else 0,
                  "memory": int(max(0, CALM_S - (now - self.mem_bad_t))) if mem_hold else 0}

        def first_failure(k):
            if active + k >= ceiling:
                return "at VM ceiling"
            if mem_hold:
                return "host memory (settling)"
            if avail is not None and ci_ram + (k + 1) * need > share * (avail + ci_now):
                return "host memory"
            if cmax is not None and ccur is not None and cmax - ccur < (k + 1) * need + MIN_GB * GB:
                return "container memory"
            # the shared parent limit: what it has left, minus young VMs' growth still to come and the cache kept for all
            if par and par[0] - par[1] - (ci_ram - ci_now) - PARENT_CACHE_FRAC * par[0] < (k + 1) * need + MIN_GB * GB:
                return "Docker memory"
            if tfree is not None and tfree - disk_held < (k + 1) * e["disk"]:
                return "VM disk space"
            if idle is not None and idle - (unsettled + k) * UNSETTLED_CORES < conf(cfg, "min_idle_cores"):
                return "CPU busy"
            if cpu_hold or cpu_p >= conf(cfg, "cpu_psi_max"):
                return "CPU busy"
            if mp is not None and mp >= conf(cfg, "mem_psi_max"):
                return "host memory pressure"
            return ""
        k = 0
        while first_failure(k) == "" and k < 64:
            k += 1
        reason = first_failure(0)
        return Decision(ok=reason == "", now=active + k, ceiling=ceiling, reason=reason, expect=exp, settle=settle)
