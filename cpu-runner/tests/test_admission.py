"""Resource-aware admission for CI VMs (agent/admission.py and its use in agent/ci.py): behaviour against fake hosts.
No network, no KVM, no real /proc: a FakeSource or a LinuxSource over a throwaway file tree."""
import json, os, shutil, sys, tempfile, threading, time, types, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "agent"))
sys.path.insert(0, os.path.join(ROOT, "tests"))
import admission     # noqa: E402
import ci            # noqa: E402
import agent as agent_mod   # noqa: E402
from test_ci import Base, FakeGh, FakeHost   # noqa: E402

GB = 1 << 30


class FakeSource:
    """A host with `ncpu` threads and `total_gb` RAM, mostly idle. Every field can be changed between decisions."""

    def __init__(self, ncpu=14, total_gb=96, avail_gb=None, busy=0.0, cpu_psi=0.0, mem_psi=0.0, mem_full=0.0, psi=True,
                 cg_mem_max=None, cg_mem_cur=0, cg_cpus=None, tmp_used_gb=0.0, tmp_total_gb=None, parent=None):
        self.n, self.total = ncpu, total_gb * GB
        self.avail = (avail_gb if avail_gb is not None else total_gb * 0.9) * GB
        self.busy, self.cpu_psi, self.mem_psi, self.mem_full, self.has_psi = busy, cpu_psi, mem_psi, mem_full, psi
        self.cg_max, self.cg_cur, self.cg_cpu = cg_mem_max, cg_mem_cur, cg_cpus
        self.parent = parent                                 # (limit, held) bytes of a shared parent cgroup, or None
        self.tmp_total = (tmp_total_gb if tmp_total_gb is not None else total_gb / 2) * GB
        self.tmp_used = tmp_used_gb * GB
        self.rss, self.cpu_s, self.disk = {}, {}, {}
        self.idle_j = self.all_j = 0

    def mem_total(self):
        return self.total

    def mem_available(self):
        return self.avail

    def cpu_times(self):
        self.all_j += 100 * self.n
        self.idle_j += int(100 * (self.n - self.busy))
        return self.idle_j, self.all_j

    def ncpu(self):
        return self.n

    def psi(self, kind):
        if not self.has_psi:
            return None
        if kind == "cpu":
            return {"some_avg60": self.cpu_psi, "some_avg10": self.cpu_psi}
        return {"some_avg60": self.mem_psi, "some_avg10": self.mem_psi, "full_avg10": self.mem_full}

    def loadavg(self):
        return self.busy

    def cgroup_mem_max(self):
        return self.cg_max

    def cgroup_mem_current(self):
        return self.cg_cur

    def cgroup_cpus(self):
        return self.cg_cpu

    def parent_mem(self):
        return self.parent

    def fs(self, path):
        return self.tmp_total - self.tmp_used, self.tmp_total

    def proc_rss(self, pid):
        return self.rss.get(pid)

    def proc_cpu_s(self, pid):
        return self.cpu_s.get(pid)

    def disk_used(self, path):
        return self.disk.get(path)


def cfg(**kw):
    d = dict(scale="auto", max_vms=32, vm_disk_gb=20, tmp="/run/ci")
    d.update(kw)
    return types.SimpleNamespace(**d)


class Clock:
    def __init__(self, t=10000.0):
        self.t = t

    def __call__(self):
        return self.t


def make(src=None, clk=None, **kw):
    clk = clk or Clock()
    return admission.Admission(src or FakeSource(), cfg(**kw), clock=clk), clk


def vm(job, pid=None):
    return {"job": job, "pid": pid or 1000 + job}


class TestDecision(unittest.TestCase):
    def test_idle_host_admits(self):
        a, _ = make()
        d = a.evaluate([])
        self.assertEqual((d["ok"], d["reason"]), (True, ""))
        self.assertGreaterEqual(d["now"], 1)

    def test_memory_short_holds_host_memory(self):
        src = FakeSource(total_gb=96, avail_gb=6)           # share 0.5 x 6 GB is less than one VM's expected need
        a, _ = make(src)
        d = a.evaluate([])
        self.assertEqual((d["ok"], d["reason"], d["now"]), (False, "host memory", 0))

    def test_ci_ram_counts_inside_the_share(self):
        # 40 GB free, 30 GB of it already in CI's VMs: CI may use half of (40 + 30) = 35 GB, so one more 10 GB need fits
        # only until the share is used up
        src = FakeSource(total_gb=96, avail_gb=40)
        src.rss = {1001: 15 * GB, 1002: 15 * GB}
        a, _ = make(src, max_vms=32)
        self.assertEqual(a.evaluate([vm(1), vm(2)])["reason"], "host memory")
        src.rss = {1001: 5 * GB, 1002: 5 * GB}
        a2, _ = make(src, max_vms=32)
        self.assertEqual(a2.evaluate([vm(1), vm(2)])["reason"], "")

    def test_idle_cores_short_holds_cpu_busy(self):
        a, _ = make(FakeSource(ncpu=14, busy=13.0))
        d = a.evaluate([])
        self.assertEqual((d["ok"], d["reason"]), (False, "CPU busy"))
        a, _ = make(FakeSource(ncpu=14, busy=11.0))          # 3 idle cores: enough for one
        self.assertEqual(a.evaluate([])["reason"], "")

    def test_cpu_psi_high_holds_and_settles_for_two_minutes(self):
        src = FakeSource(cpu_psi=35.0)
        a, clk = make(src)
        self.assertEqual((a.evaluate([])["ok"], a.evaluate([])["reason"]), (False, "CPU busy"))
        src.cpu_psi = 5.0
        clk.t += 60
        d = a.evaluate([])
        self.assertEqual((d["ok"], d["reason"], d["settle"]["cpu"] > 0), (False, "CPU busy", True))      # calm for 60 s only
        clk.t += 61
        d = a.evaluate([])
        self.assertEqual((d["ok"], d["settle"]["cpu"]), (True, 0))

    def test_memory_psi_high_holds(self):
        a, _ = make(FakeSource(mem_psi=7.0))
        d = a.evaluate([])
        self.assertEqual((d["ok"], d["reason"]), (False, "host memory pressure"))

    def test_no_gap_between_starts(self):
        a, clk = make(FakeSource(ncpu=64, total_gb=256))
        a.vm_started(1, clk.t)
        self.assertEqual(a.evaluate([vm(1)])["reason"], "")  # the next VM may start in the same second

    def test_new_vms_count_at_expected_size_until_they_settle(self):
        # VMs that just started read ~0 RSS and have not lowered `avail` yet: counted as they read, every start would
        # look free and a back-to-back burst would overshoot the share
        src = FakeSource(ncpu=64, total_gb=256, avail_gb=40)
        a, clk = make(src, max_vms=64, vm_mem_gb=4, vm_disk_reserve_gb=2)
        need = a.expect()["mem"] + a.expect()["disk"]
        self.assertLess(need, 10 * GB)                       # small VMs: several fit, so the burst is what is tested
        n = 0
        while a.evaluate([vm(j) for j in range(1, n + 1)])["reason"] == "" and n < 64:
            n += 1
            a.vm_started(n, clk.t)
        self.assertEqual(a.evaluate([vm(j) for j in range(1, n + 1)])["reason"], "host memory")
        self.assertEqual(n, int(0.5 * 40 * GB // need))      # share x free RAM, each new VM at its full expected size
        clk.t += admission.SETTLE_VM_S + 1                   # settled: what they really hold is in the readings now
        self.assertEqual(a.evaluate([vm(j) for j in range(1, n + 1)])["reason"], "")

    def test_recent_vms_count_as_busy_until_they_settle(self):
        src = FakeSource(ncpu=8, busy=3.0)                   # 5 idle cores
        a, clk = make(src)
        for j in (1, 2):
            a.vm_started(j, clk.t)
        clk.t += 40                                          # within 90 s
        self.assertEqual(a.evaluate([vm(1), vm(2)])["reason"], "CPU busy")      # 5 - 2 x 2 = 1 idle core left
        clk.t += 60                                          # settled: their CPU is in the measured idle time by now
        self.assertEqual(a.evaluate([vm(1), vm(2)])["reason"], "")

    def test_container_limit_binds_before_host(self):
        src = FakeSource(total_gb=251, ncpu=88, cg_mem_max=40 * GB, cg_mem_cur=36 * GB)     # host has plenty
        a, _ = make(src)
        d = a.evaluate([])
        self.assertEqual((d["ok"], d["reason"]), (False, "container memory"))
        src.cg_cur = 2 * GB
        self.assertEqual(a.evaluate([])["reason"], "")
        src2 = FakeSource(total_gb=251, ncpu=88, cg_cpus=3.0)
        self.assertEqual(make(src2)[0].evaluate([])["ceiling"], 2)           # floor(3 / 1.5)
        src3 = FakeSource(total_gb=251, ncpu=88, cg_mem_max=48 * GB)
        self.assertEqual(make(src3)[0].evaluate([])["ceiling"], 2)           # 48 GB / (8 GB guest + 16 GB disk fallback of a 251 GB host)

    def test_a_shared_parent_limit_binds_before_host(self):
        # Docker caps all containers at 54 GB and holds 30 GB: 24 left - 5.4 GB cache kept = 18.6 GB = one 8+8 GB VM
        src = FakeSource(total_gb=96, avail_gb=80, parent=(54 * GB, 30 * GB))
        a, clk = make(src, vm_mem_gb=8, vm_disk_reserve_gb=8)
        d = a.evaluate([])
        self.assertEqual((d["ok"], d["now"]), (True, 1))
        a.vm_started(1, clk.t)                               # young: its 16 GB are still to come out of the 18.6
        self.assertEqual(a.evaluate([vm(1)])["reason"], "Docker memory")
        src.parent = (54 * GB, 50 * GB)
        self.assertEqual(a.evaluate([])["reason"], "Docker memory")
        src.parent = None                                    # not mounted: the host decides alone
        self.assertEqual(a.evaluate([])["now"], make(FakeSource(total_gb=96, avail_gb=80), vm_mem_gb=8,
                                                     vm_disk_reserve_gb=8)[0].evaluate([])["now"])

    def test_the_ceiling_fits_every_vm_at_its_expected_ram_and_disk_in_the_container(self):
        # the live numbers: 6.9 GB RAM + 2.5 GB RAM disk per VM, a 213.8 GB container, ci_max_vms 24 = 224.9 GB: 22 fit
        src = FakeSource(total_gb=251, ncpu=88, cg_mem_max=int(213.8 * GB))
        a, _ = make(src, max_vms=24, vm_mem_gb=6.9, vm_disk_reserve_gb=2.5)
        self.assertEqual(a.evaluate([])["ceiling"], 22)

    def test_vm_disk_space(self):
        src = FakeSource(total_gb=96, tmp_total_gb=0.5)
        a, _ = make(src)
        self.assertEqual(a.evaluate([])["reason"], "VM disk space")

    def test_ceiling_holds_at_ceiling(self):
        a, _ = make(max_vms=2)
        d = a.evaluate([vm(1), vm(2)])
        self.assertEqual((d["ok"], d["now"], d["ceiling"]), (False, 2, 2))

    def test_max_vms_zero_means_off(self):
        a, _ = make(max_vms=0)
        d = a.evaluate([])
        self.assertEqual((d["ok"], d["ceiling"]), (False, 0))

    def test_no_pressure_files_falls_back_to_loadavg(self):
        tree = FakeTree(ncpu=8, total_kb=64 << 20, avail_kb=50 << 20, load=0.5, psi=False)
        a, _ = make(admission.LinuxSource(root=tree.root))
        d = a.evaluate([])
        self.assertEqual((d["ok"], d["reason"]), (True, ""))                 # no /proc/pressure: no memory PSI test either
        tree.write("proc/loadavg", "9.50 8.00 7.00 1/200 1\n")               # load above the CPU count
        self.assertEqual(a.evaluate([])["reason"], "CPU busy")
        # with the idle-core test out of the way, the load average alone still stands in for CPU pressure
        b, _ = make(admission.LinuxSource(root=tree.root), min_idle_cores=-100)
        self.assertEqual(b.evaluate([])["reason"], "CPU busy")

    def test_fixed_mode_is_the_old_count_check(self):
        src = FakeSource(total_gb=96, avail_gb=0.5, busy=14.0, cpu_psi=90.0, mem_psi=50.0)    # a host in trouble
        a, _ = make(src, scale="fixed", max_vms=2)
        self.assertEqual((a.evaluate([vm(1)])["ok"], a.evaluate([vm(1)])["now"]), (True, 2))
        d = a.evaluate([vm(1), vm(2)])
        self.assertEqual((d["ok"], d["reason"]), (False, "VM limit"))


class FakeTree:
    """A throwaway /proc and /sys/fs/cgroup."""

    def __init__(self, ncpu=8, total_kb=64 << 20, avail_kb=50 << 20, load=0.1, psi=True, with_meminfo=True):
        self.root = tempfile.mkdtemp(prefix="admtree-")
        for sub in ("proc", "proc/pressure", "sys/fs/cgroup"):
            os.makedirs(os.path.join(self.root, sub), exist_ok=True)
        if with_meminfo:
            self.write("proc/meminfo", "MemTotal: %d kB\nMemFree: 1000 kB\nMemAvailable: %d kB\n" % (total_kb, avail_kb))
        self.write("proc/stat", "cpu  100 0 100 800 0 0 0 0 0 0\n" + "".join("cpu%d 1 0 1 8 0 0 0 0 0 0\n" % i for i in range(ncpu)))
        self.write("proc/loadavg", "%.2f 0.1 0.1 1/100 1\n" % load)
        if psi:
            self.write("proc/pressure/cpu", "some avg10=1.00 avg60=2.50 avg300=0.00 total=1\n")
            self.write("proc/pressure/memory", "some avg10=0.10 avg60=0.20 avg300=0.00 total=1\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n")

    def write(self, rel, text):
        p = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text)

    def __del__(self):
        shutil.rmtree(getattr(self, "root", "/nonexistent"), ignore_errors=True)


class TestReaders(unittest.TestCase):
    def test_linux_source_reads_the_files(self):
        t = FakeTree(ncpu=6)
        t.write("sys/fs/cgroup/memory.max", "17179869184\n")
        t.write("sys/fs/cgroup/memory.current", "1073741824\n")
        t.write("sys/fs/cgroup/cpu.max", "300000 100000\n")
        t.write("proc/4242/status", "Name:\tqemu\nVmRSS:\t   2048 kB\n")
        t.write("proc/4242/stat", "4242 (qemu-system x86) S 1 1 1 0 0 0 0 0 0 0 150 50 0 0 20 0 1 0 1 1 1\n")
        s = admission.LinuxSource(root=t.root, clk_tck=100)
        self.assertEqual((s.mem_total(), s.mem_available(), s.ncpu()), (64 << 30, 50 << 30, 6))
        self.assertEqual(s.psi("cpu")["some_avg60"], 2.5)
        self.assertEqual(s.psi("memory")["full_avg10"], 0.0)
        self.assertEqual((s.cgroup_mem_max(), s.cgroup_mem_current(), s.cgroup_cpus()), (16 << 30, 1 << 30, 3.0))
        self.assertEqual((s.proc_rss(4242), s.proc_cpu_s(4242)), (2 << 20, 2.0))      # utime 150 + stime 50 ticks at 100 Hz
        self.assertEqual(s.cpu_times(), (800, 1000))
        self.assertIsNone(s.parent_mem())                    # not mounted
        p = admission.PARENT_CGROUP.lstrip("/") + "/"
        t.write(p + "memory.max", "max\n")
        t.write(p + "memory.current", "%d\n" % (40 << 30))
        self.assertIsNone(s.parent_mem())                    # no limit
        t.write(p + "memory.max", "%d\n" % (54 << 30))
        self.assertEqual(s.parent_mem(), (54 << 30, 40 << 30))   # no memory.stat: all of it counts as held
        t.write(p + "memory.stat", "anon %d\nfile %d\nshmem %d\n" % (20 << 30, 15 << 30, 5 << 30))
        self.assertEqual(s.parent_mem(), (54 << 30, 30 << 30))   # 10 GB of file cache can be dropped, tmpfs cannot

    def test_missing_files_fall_back(self):
        t = FakeTree(with_meminfo=False, psi=False)
        os.unlink(os.path.join(t.root, "proc/stat"))
        s = admission.LinuxSource(root=t.root, cpu_count=lambda: 12)
        self.assertEqual((s.mem_available(), s.psi("cpu"), s.cgroup_mem_max(), s.cgroup_cpus(), s.cpu_times()),
                         (None, None, None, None, None))
        self.assertEqual(s.ncpu(), 12)
        self.assertEqual(s.proc_rss(999), None)
        t.write("proc/meminfo", "MemTotal: 100 kB\nMemFree: 10 kB\nBuffers: 5 kB\nCached: 20 kB\n")   # an old kernel
        self.assertEqual(s.mem_available(), 35 * 1024)

    def test_memory_is_read_fresh_every_decision(self):
        t = FakeTree(total_kb=96 << 20, avail_kb=90 << 20)
        a, _ = make(admission.LinuxSource(root=t.root))
        many = a.evaluate([])["now"]
        t.write("proc/meminfo", "MemTotal: %d kB\nMemAvailable: %d kB\n" % (96 << 20, 20 << 20))   # other services took it
        fewer = a.evaluate([])["now"]
        self.assertGreater(many, fewer)
        t.write("proc/meminfo", "MemTotal: %d kB\nMemAvailable: %d kB\n" % (96 << 20, 90 << 20))
        self.assertEqual(a.evaluate([])["now"], many)

    def test_other_services_using_memory_admit_fewer(self):
        counts = []
        for avail in (80, 40, 20):
            counts.append(make(FakeSource(total_gb=96, avail_gb=avail))[0].evaluate([])["now"])
        self.assertTrue(counts[0] > counts[1] > counts[2] >= 0, counts)


class TestMeasure(unittest.TestCase):
    def finished(self, m, n, rss_gb=3.0, disk_gb=2.0, step=0.1):
        for i in range(n):
            m.start(i, 0)
            m.sample(i, 10, int((rss_gb + i * step) * GB), 0.0, int(disk_gb * GB))
            m.sample(i, 20, int((rss_gb + i * step) * GB), 18.0, int(disk_gb * GB))
            m.finish(i)

    def test_fewer_than_ten_samples_use_the_config(self):
        m = admission.Measure()
        self.finished(m, 9)
        n = m.need(6 * GB, 9 * GB)
        self.assertEqual((n["mem"], n["disk"], n["measured"]), (6 * GB, 9 * GB, False))

    def test_ten_or_more_follow_the_p90_plus_15_percent(self):
        m = admission.Measure()
        self.finished(m, 10)                      # peaks 3.0 .. 3.9 GB: p90 is the 9th = 3.8 GB
        n = m.need(6 * GB, 9 * GB)
        self.assertTrue(n["measured"])
        self.assertAlmostEqual(n["mem"] / GB, 3.8 * 1.15, places=2)
        self.assertAlmostEqual(n["disk"] / GB, 2.3, places=2)
        self.assertAlmostEqual(n["cores"], 1.8 * 1.15, places=2)               # 18 cpu-s in 10 s

    def test_never_below_one_gb(self):
        m = admission.Measure()
        self.finished(m, 12, rss_gb=0.1, disk_gb=0.01, step=0.0)
        n = m.need(6 * GB, 9 * GB)
        self.assertEqual((n["mem"], n["disk"]), (GB, GB))

    def test_keeps_the_last_fifty_and_survives_a_restart(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        path = os.path.join(d, "sub", "peaks.json")
        m = admission.Measure(path=path)
        self.finished(m, 60)
        again = admission.Measure(path=path)
        self.assertEqual(len(again.done), 50)
        self.assertEqual(again.need(0, 0)["mem"], m.need(0, 0)["mem"])
        with open(path, "w") as f:
            f.write("{junk")
        self.assertEqual(admission.Measure(path=path).done, [])

    def test_samples_come_from_proc_and_use_the_p90_of_the_bursts(self):
        t = FakeTree()
        s = admission.LinuxSource(root=t.root, clk_tck=100)
        a, clk = make(s)
        a.vm_started(7, clk.t)
        cpu = 0
        for i, (rss_kb, ticks) in enumerate([(1000, 0), (4000, 500), (3000, 600), (2000, 1100)]):
            cpu = ticks
            t.write("proc/77/status", "VmRSS:\t%d kB\n" % rss_kb)
            t.write("proc/77/stat", "77 (q) S 1 1 1 0 0 0 0 0 0 0 %d 0 0 0 0 0 1 0 1\n" % cpu)
            a.sample_vm(7, 77, disk_bytes=(i + 1) * GB, now=clk.t + 10 * i)
        v = a.measure.live[7]
        self.assertEqual((v["rss"], v["disk"]), (4000 * 1024, 4 * GB))
        self.assertEqual([round(c, 2) for c in v["cores"]], [0.5, 0.1, 0.5])
        a.vm_finished(7)
        self.assertEqual(a.measure.done[0]["cores"], 0.5)                      # p90 of 3 samples = the largest


class TestHostTable(unittest.TestCase):
    HOSTS = [(4, 16), (10, 96), (14, 96), (88, 251), (128, 512)]

    def test_same_code_sizes_itself_from_the_host(self):
        ceilings = []
        for threads, gb in self.HOSTS:
            src = FakeSource(ncpu=threads, total_gb=gb)
            a, _ = make(src)                                                    # no per-host config at all
            d = a.evaluate([])
            ceilings.append(d["ceiling"])
            self.assertGreaterEqual(d["ceiling"], 1, (threads, gb))
            self.assertTrue(d["ok"] and d["now"] >= 1, (threads, gb, d["reason"]))     # an idle host starts at least one
            self.assertEqual(a.guest_cpus(), max(2, threads - 1))
            busy = FakeSource(ncpu=threads, total_gb=gb, cpu_psi=40.0)
            hot = make(busy)[0].evaluate([])
            self.assertEqual((hot["ok"], hot["now"]), (False, 0), (threads, gb))      # no new VM while CPU pressure is high
        self.assertEqual(ceilings, sorted(ceilings))
        self.assertTrue(all(b > a for a, b in zip(ceilings[:-1], ceilings[1:])), ceilings)    # they grow with the host

    def test_cpu_cap_option(self):
        a, _ = make(FakeSource(ncpu=14), vm_cpus=4)
        self.assertEqual(a.guest_cpus(), 4)
        a, _ = make(FakeSource(ncpu=2))
        self.assertEqual(a.guest_cpus(), 2)

    def test_guest_ram_follows_measurements(self):
        a, _ = make(FakeSource(total_gb=96))
        self.assertEqual(a.guest_mem_gb(), 4)                                  # before 10 samples: the host-sized fallback
        a.measure.done = [{"rss": 5.0 * GB, "disk": GB, "cores": 1.0}] * 10
        self.assertEqual(a.guest_mem_gb(), 8)                                  # ceil(5 x 1.5)
        a.measure.done = [{"rss": 1.0 * GB, "disk": GB, "cores": 1.0}] * 10
        self.assertEqual(a.guest_mem_gb(), 4)                                  # never below 4
        a, _ = make(FakeSource(total_gb=96), vm_mem_gb=12)
        self.assertEqual(a.guest_mem_gb(), 12)                                 # an explicit value stands


# ----------------------------------------------------------------------------------------------- CiService wiring
class RerunGh(FakeGh):
    """FakeGh plus the run lookup and rerun-failed-jobs."""

    def __init__(self):
        FakeGh.__init__(self)
        self.run_state = {}                  # run id -> (status, conclusion)
        self.rerun_status = 201
        self.reruns = []

    def __call__(self, method, url, headers, data):
        from urllib.parse import urlparse
        p = urlparse(url).path
        parts = p.strip("/").split("/")
        if parts[0] == "repos" and len(parts) >= 6 and parts[4] == "runs":
            rid = int(parts[5])
            if len(parts) == 7 and parts[6] == "rerun-failed-jobs" and method == "POST":
                self.calls.append((method, p, dict(headers), json.loads(data) if data else None))
                self.reruns.append(rid)
                return self.rerun_status, {}, b"{}"
            if len(parts) == 6 and method == "GET" and rid in self.run_state:
                self.calls.append((method, p, dict(headers), None))
                st, concl = self.run_state[rid]
                return 200, {}, json.dumps({"id": rid, "status": st, "conclusion": concl}).encode()
        return FakeGh.__call__(self, method, url, headers, data)


class Vm:
    """Stands in for a running VmRun in svc.active."""
    seq = 0

    def __init__(self, job, run=None, repo="owner/proj"):
        Vm.seq += 1
        self.seq, self.job_id, self.run_id, self.repo = Vm.seq, job, run if run is not None else job * 10, repo
        self.proc = types.SimpleNamespace(pid=2000 + job, poll=lambda: None)
        self.abort, self.disk_released, self.bumped, self.dir = threading.Event(), False, False, "/nonexistent/job-%d" % job

    def unused(self):
        return 0


class AutoBase(Base):
    def setUp(self):
        Base.setUp(self)
        self.cfg.scale, self.cfg.vm_cpus, self.cfg.vm_mem_gb, self.cfg.max_vms = "auto", 0, 0, 8
        self.src = FakeSource()
        self.host.source = self.src
        self.clk = Clock(1_000_000.0)
        self.gh = RerunGh()

    def svc(self, host=None):
        client = ci.GitHub(self.cfg, http=self.gh)
        return ci.CiService(self.cfg, client, host or self.host, self.rows.append, self.cap,
                            lambda ev, **kw: self.logs.append(dict(event=ev, **kw)), clock=self.clk, source=self.src)

    def lines(self, ev):
        return [l for l in self.logs if l["event"] == ev]


class TestGateAndOverload(AutoBase):
    def test_gate_uses_admission_in_auto_and_the_count_in_fixed(self):
        s = self.svc()
        self.assertIsNone(s._gate())
        self.src.avail = 3 * GB
        self.assertEqual(s._gate(), "host memory")
        self.cfg.scale, self.cfg.max_vms = "fixed", 1
        self.assertIsNone(s._gate())                                           # fixed ignores the host
        s.active[1] = Vm(1)
        self.assertEqual(s._gate(), "max VMs")

    def test_cpu_pressure_never_stops_a_vm_but_holds_launches(self):
        s = self.svc()
        vms = [Vm(i) for i in (1, 2, 3)]
        s.active.update({v.job_id: v for v in vms})
        self.src.cpu_psi, self.src.busy = 90.0, 14.0
        for i in range(30):
            self.clk.t += 5
            s.monitor_step(self.clk.t)
        self.assertFalse(any(v.abort.is_set() or v.bumped for v in vms))
        self.assertEqual(s.bumped, [])
        self.assertEqual(s._gate(), "CPU busy")
        self.src.cpu_psi, self.src.busy = 1.0, 0.0
        self.clk.t += 100
        s.monitor_step(self.clk.t)
        self.assertEqual(s._gate(), "CPU busy")                                # not calm for two minutes yet
        self.clk.t += 30
        s.monitor_step(self.clk.t)
        self.assertIsNone(s._gate())

    def test_memory_emergency_stops_only_the_newest_one_per_minute(self):
        s = self.svc()
        vms = [Vm(i) for i in (1, 2, 3)]
        s.active.update({v.job_id: v for v in vms})
        self.src.avail = 1 * GB                                                # under max(2 GB, 3 %)
        s.monitor_step(self.clk.t)
        self.assertEqual([v.abort.is_set() for v in vms], [False, False, True])
        self.assertTrue(vms[2].bumped)
        self.assertEqual([(e["repo"], e["run_id"], e["job_id"]) for e in s.bumped], [("owner/proj", 30, 3)])
        self.clk.t += 30
        s.monitor_step(self.clk.t)
        self.assertEqual([v.abort.is_set() for v in vms], [False, False, True])     # still inside the minute
        self.clk.t += 31
        s.monitor_step(self.clk.t)
        self.assertEqual([v.abort.is_set() for v in vms], [False, True, True])      # the next newest
        self.assertEqual(len(s.bumped), 2)

    def test_launches_wait_for_two_calm_minutes_after_an_emergency(self):
        s = self.svc()
        s.active[1] = Vm(1)
        self.src.avail = 1 * GB
        s.monitor_step(self.clk.t)
        self.src.avail = 80 * GB
        for dt in (5, 60, 118):
            self.clk.t += dt if dt == 5 else dt - (self.clk.t - 1_000_000.0)
            s.monitor_step(self.clk.t)
            self.assertEqual(s._gate(), "host memory (settling)", dt)
        self.clk.t = 1_000_000.0 + 125
        s.monitor_step(self.clk.t)
        self.assertIsNone(s._gate())

    def test_a_full_shared_parent_limit_is_an_emergency(self):
        s = self.svc()
        s.active[1] = Vm(1)
        self.src.parent = (54 * GB, 53 * GB)                                   # 1 GB left, under max(2 GB, 3 %)
        s.monitor_step(self.clk.t)
        self.assertTrue(s.active[1].abort.is_set())

    def test_sustained_memory_psi_full_is_an_emergency_but_a_blip_is_not(self):
        s = self.svc()
        s.active[1] = Vm(1)
        self.src.mem_full = 25.0
        s.monitor_step(self.clk.t)
        self.assertFalse(s.active[1].abort.is_set())                           # 0 s: not yet
        self.clk.t += 10
        s.monitor_step(self.clk.t)
        self.assertFalse(s.active[1].abort.is_set())
        self.clk.t += 11
        s.monitor_step(self.clk.t)
        self.assertTrue(s.active[1].abort.is_set())

    def test_fixed_mode_never_bumps(self):
        self.cfg.scale = "fixed"
        s = self.svc()
        s.active[1] = Vm(1)
        self.src.avail = 0.1 * GB
        s.monitor_step(self.clk.t)
        self.assertFalse(s.active[1].abort.is_set())


class TestRerun(AutoBase):
    def bumped_svc(self, runs=(30,)):
        s = self.svc()
        for r in runs:
            s.bumped.append({"repo": "owner/proj", "run_id": r, "job_id": r * 10 + 1, "at": self.clk.t, "next_try": 0.0})
        return s

    def step(self, s, dt=5):
        self.clk.t += dt
        s.monitor_step(self.clk.t)

    def test_rerun_only_after_the_run_completes_and_admission_passes(self):
        s = self.bumped_svc()
        self.gh.run_state[30] = ("in_progress", None)
        self.step(s)
        self.assertEqual(self.gh.reruns, [])                                   # run still going
        self.gh.run_state[30] = ("completed", "failure")
        self.src.avail = 3 * GB                                                # admission fails
        self.step(s)
        self.assertEqual(self.gh.reruns, [])
        self.src.avail = 80 * GB
        self.step(s)
        self.assertEqual(self.gh.reruns, [30])
        post = [c for c in self.gh.calls if c[0] == "POST" and c[1].endswith("rerun-failed-jobs")][0]
        self.assertEqual(post[1], "/repos/owner/proj/actions/runs/30/rerun-failed-jobs")
        tok = [c for c in self.gh.calls if c[1].endswith("/access_tokens") and c[3] and c[3].get("permissions") == {"actions": "write"}]
        self.assertTrue(tok)                                                   # a token downscoped to Actions write
        self.assertEqual(s.bumped, [])

    def test_at_most_two_reruns_per_run(self):
        s = self.bumped_svc()
        self.gh.run_state[30] = ("completed", "failure")
        for _ in range(2):
            self.step(s)
            self.assertEqual(len(s.bumped), 0)
            s.bumped.append({"repo": "owner/proj", "run_id": 30, "job_id": 301, "at": self.clk.t, "next_try": 0.0})
        self.step(s)
        self.assertEqual(self.gh.reruns, [30, 30])
        self.assertEqual(s.bumped, [])                                         # given up, no third POST
        self.assertTrue(self.lines("ci_rerun_gave_up"))

    def test_a_run_that_succeeded_meanwhile_is_not_re_run(self):
        s = self.bumped_svc()
        self.gh.run_state[30] = ("completed", "success")
        self.step(s)
        self.assertEqual((self.gh.reruns, s.bumped), ([], []))

    def test_403_keeps_it_listed_reports_and_retries_hourly(self):
        s = self.bumped_svc()
        self.gh.run_state[30] = ("completed", "failure")
        self.gh.rerun_status = 403
        self.step(s)
        self.assertEqual((self.gh.reruns, len(s.bumped)), ([30], 1))
        rep = s.limit_report()
        self.assertEqual(rep["note"], "bumped jobs need the app's Actions write permission")
        self.assertEqual(rep["bumped"], 1)
        self.step(s, 1800)
        self.assertEqual(self.gh.reruns, [30])                                 # not within the hour
        self.gh.rerun_status = 201
        self.step(s, 1801)
        self.assertEqual((self.gh.reruns, s.bumped), ([30, 30], []))
        self.assertNotIn("note", s.limit_report())

    def test_bumped_list_survives_a_restart(self):
        s = self.svc()
        s.active[1] = Vm(1)
        self.src.avail = 1 * GB
        s.monitor_step(self.clk.t)
        again = self.svc()
        self.assertEqual([(e["repo"], e["run_id"]) for e in again.bumped], [("owner/proj", 10)])


class TestReportAndWiring(AutoBase):
    def test_limit_report_shape_and_no_paths(self):
        s = self.svc()
        s.active[1] = Vm(1)
        self.src.avail = 3 * GB
        r = s.limit_report()
        self.assertEqual(set(r) & {"now", "ceiling", "reason", "expect", "bumped", "settle"}, {"now", "ceiling", "reason", "expect", "bumped", "settle"})
        self.assertEqual(r["reason"], "host memory")
        self.assertEqual(r["now"], 1)
        self.assertTrue({"mem_gb", "disk_gb", "cores", "guest_mem_gb", "vm_cpus"} <= set(r["expect"]))
        blob = json.dumps(r)
        self.assertNotIn(self.d, blob)
        self.assertNotIn("/", blob)

    def test_claim_body_carries_ci_limit(self):
        a = agent_mod.Agent.__new__(agent_mod.Agent)
        a.cfg = types.SimpleNamespace(runner_id="box-1", lease_s=60, concurrency=2, lane_max=1)
        a.caps, a._caps_sent, a.disk, a._disk_sent, a._disk_sent_t = None, 0, None, None, 0
        a.ci = None
        self.assertNotIn("ci_limit", a.claim_body())
        a.ci = self.svc()
        self.assertEqual(a.claim_body()["ci_limit"]["ceiling"], a.ci.limit_report()["ceiling"])

    def test_measurements_are_kept_in_the_state_dir(self):
        s = self.svc()
        for i in range(10):
            s.adm.measure.start(i, 0)
            s.adm.measure.sample(i, 10, 5 * GB, 0.0, 3 * GB)
            s.adm.vm_finished(i)
        again = self.svc()
        self.assertEqual(len(again.adm.measure.done), 10)
        self.assertEqual(again.limit_report()["expect"]["samples"], 10)

    def test_tmpfs_warning_uses_expected_need_in_auto(self):
        s = self.svc()
        self.host.total = 90 << 30
        # configured numbers (16 GB x 8 VMs) would warn on a 40 GB container; the measured need (2 + 1 GB x 4 VMs) does not
        self.cfg.vm_mem_gb = 16
        self.assertIsNotNone(ci.tmpfs_memory_warning(self.cfg, self.host, mem_gb=40))
        self.assertIsNone(ci.tmpfs_memory_warning(self.cfg, self.host, mem_gb=40, expect={"vms": 4, "mem_gb": 2.0, "disk_gb": 1.0}))
        self.assertIsNotNone(ci.tmpfs_memory_warning(self.cfg, self.host, mem_gb=40, expect={"vms": 4, "mem_gb": 8.0, "disk_gb": 3.0}))

    def test_startup_warns_when_cgroup_limits_exceed_the_host(self):
        self.src.cg_cpu, self.src.cg_max = 32.0, 200 * GB          # a 14-thread, 96 GB host
        s = self.svc()
        s.startup_checks()
        self.assertEqual(len(self.lines("ci_limits_exceed_host")), 2)
        self.src.cg_cpu, self.src.cg_max = None, None
        self.logs.clear()
        s.startup_checks()
        self.assertEqual(self.lines("ci_limits_exceed_host"), [])

    def test_qemu_gets_the_balloon_only_when_supported(self):
        argv = ci.qemu_cmd(self.cfg, {"disk": 6, "seed": 7, "serial": 8}, cpus=13, mem_gb=6, balloon=True)
        self.assertIn("virtio-balloon-pci,free-page-reporting=on", argv)
        self.assertEqual(argv[argv.index("-smp") + 1], "13")
        self.assertNotIn("virtio-balloon-pci,free-page-reporting=on", ci.qemu_cmd(self.cfg, {"disk": 6, "seed": 7, "serial": 8}))
        h = ci.Host(self.cfg)
        for out, want in (("virtio-balloon-pci options:\n  free-page-reporting=<bool>\n", True), ("virtio-balloon-pci options:\n  deflate-on-oom=<bool>\n", False)):
            h._balloon = None
            h.run = lambda argv, **kw: types.SimpleNamespace(returncode=0, stdout=out, stderr="")
            self.assertEqual(h.balloon_supported(), want)

    def test_remote_keys_validated(self):
        c = ci.CiCfg("/x", "/y")
        c.apply_remote({"ci_scale": "fixed", "ci_mem_share": 5, "ci_min_idle_cores": 3, "ci_cpu_psi_max": "x", "ci_mem_psi_max": 7.5,
                        "ci_max_vms": 99999})
        self.assertEqual((c.scale, c.mem_share, c.min_idle_cores, c.cpu_psi_max, c.mem_psi_max, c.max_vms),
                         ("fixed", 0.9, 3, 20.0, 7.5, 1024))
        c.apply_remote({"ci_scale": "bogus", "ci_mem_share": 0.01})
        self.assertEqual((c.scale, c.mem_share), ("fixed", 0.1))

    def test_a_started_vm_gets_auto_cpus_and_ram_and_reserves_its_measured_disk(self):
        self.src.n = 14
        self.gh.add("owner/proj", 31, 311)
        s = self.svc()
        c = s.poll()[0]
        self.assertTrue(s.launch("owner/proj", c[1], c[2]))
        self.wait_idle(s)
        argv = self.host.cmds[0]
        self.assertEqual(argv[argv.index("-smp") + 1], "13")
        self.assertEqual(argv[argv.index("-m") + 1], "4G")
        self.assertEqual(self.cap.reserved, 0)                                 # a VM takes no job slot in auto mode
        self.assertEqual(s.adm.last_start, self.clk.t)

    def test_a_second_vm_may_start_right_after_the_first(self):
        self.gh.add("owner/proj", 31, 311)
        self.gh.add("owner/proj", 32, 321)
        self.host.mode = "hang"
        s = self.svc()
        picks = s.poll()
        self.assertTrue(s.launch("owner/proj", picks[0][1], picks[0][2]))
        self.assertIsNone(s._gate())                     # no gap: only the host's readings can hold the next start
        s.stop()

    def tick_with_fake_waits(self, s):
        main = threading.current_thread()           # the loop thread's waits move the fake clock; the VM threads really sleep
        s.sleep = lambda dt: setattr(self.clk, "t", self.clk.t + dt) if threading.current_thread() is main else time.sleep(dt)
        polls, poll = [], s._poll_state
        s._poll_state = lambda: polls.append(1) or poll()
        try:
            s.tick()
        finally:
            s.stop()
        return len(polls)

    def test_one_poll_starts_its_vms_back_to_back(self):
        # a poll of a long queue takes a minute or more: one VM per poll left 21 of 24 VMs idle with 123 jobs waiting
        for j in range(4):
            self.gh.add("owner/proj", 40 + j, 400 + j)
        self.host.mode, self.cfg.start_deadline_s = "hang", 10_000
        s = self.svc()
        self.assertEqual(self.tick_with_fake_waits(s), 1)
        self.assertEqual(sorted(s.launches), [400, 401, 402, 403])
        self.assertEqual([b - a for a, b in zip(s.adm.starts, s.adm.starts[1:])], [0] * 3)    # no waits between them

    def test_the_pass_ends_where_admission_holds(self):
        for j in range(3):
            self.gh.add("owner/proj", 40 + j, 400 + j)
        self.host.mode, self.cfg.start_deadline_s, self.cfg.max_vms = "hang", 10_000, 2
        s = self.svc()
        self.tick_with_fake_waits(s)
        self.assertEqual(sorted(s.launches), [400, 401])                      # at VM ceiling: the tick ends, no spin


class TestHostProfiles(unittest.TestCase):
    """The same code on hosts from tiny to huge: counts follow the host's ratios, nothing is pinned to one machine."""
    SIZE = dict(vm_mem_gb=16, vm_disk_reserve_gb=20)          # the default VM: 16 GB RAM + 20 GB overlay (both RAM)

    def count(self, threads, gb, **kw):
        a, _ = make(FakeSource(ncpu=threads, total_gb=gb), max_vms=1024, **dict(self.SIZE, **kw))
        return a.evaluate([])

    def test_memory_bounds_the_count_on_a_host_with_many_cores(self):
        d = self.count(88, 251)                      # 0.9 x 251 GB free, CI may take half: 3 x (16 + 20) GB
        self.assertEqual((d["ok"], d["now"]), (True, 3))
        self.assertLessEqual(d["now"] * 36, 0.5 * 0.9 * 251)

    def test_more_ram_more_vms_more_cores_more_vms(self):
        counts = [self.count(t, g)["now"] for t, g in [(12, 96), (88, 251), (256, 1024), (1024, 4096)]]
        self.assertEqual(counts, sorted(counts))
        self.assertGreater(counts[-1], counts[0] * 10)

    def test_a_huge_host_is_not_capped_by_a_small_constant(self):
        d = self.count(1024, 4096)
        self.assertGreater(d["now"], 32)
        self.assertGreater(d["ceiling"], 32)

    def test_tiny_hosts_hold_cleanly_and_never_admit_more_than_fits(self):
        for t, g in [(1, 1), (2, 2), (2, 8)]:
            d = self.count(t, g)
            self.assertLessEqual(d["now"] * 36, 0.5 * 0.9 * g + 36, (t, g))
            self.assertGreaterEqual(d["ceiling"], 1)
            if not d["ok"]:
                self.assertEqual(d["now"], 0)

    def test_cores_bound_the_count_when_ram_is_plentiful(self):
        d = self.count(12, 4096)                     # 12 idle cores, 2 kept free, 2 per just-started VM: 6
        self.assertEqual(d["now"], 6)
        self.assertEqual(self.count(1024, 4096)["now"] > self.count(12, 4096)["now"], True)

    def test_ci_max_vms_is_only_a_ceiling(self):
        a, _ = make(FakeSource(ncpu=1024, total_gb=4096), max_vms=3, **self.SIZE)
        self.assertEqual(a.evaluate([])["ceiling"], 3)
        a, _ = make(FakeSource(ncpu=1024, total_gb=4096), max_vms=1024, **self.SIZE)
        self.assertGreater(a.evaluate([])["ceiling"], 100)
        c = ci.CiCfg("/x", "/y")
        c.apply_remote({"ci_max_vms": 200})
        self.assertEqual(c.max_vms, 200)             # the remote range does not clip below what a big host allows

    def test_free_ram_is_read_again_on_every_decision(self):
        src = FakeSource(ncpu=88, total_gb=251)
        a, clk = make(src, max_vms=1024, **self.SIZE)
        first = a.evaluate([])["now"]
        src.avail = 40 * GB                          # something else took the RAM
        clk.t += 60
        self.assertLess(a.evaluate([])["now"], first)


if __name__ == "__main__":
    unittest.main()
