"""scripts/host-limits.sh against fake hosts (a fake meminfo and CPU count), and the compose files' defaults."""
import os, re, shutil, subprocess, tempfile, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "host-limits.sh")
GIB = 1 << 20      # KiB per GiB

# (threads, RAM in GiB)
HOSTS = [(4, 16), (10, 96), (14, 96), (88, 251), (128, 512), (1024, 4096)]


def mib(text):
    """'83558m' / '40g' -> MiB."""
    m = re.fullmatch(r"(\d+)([mg])", text)
    return int(m.group(1)) * (1024 if m.group(2) == "g" else 1)


class Run:
    def __init__(self, tc, threads, gib, env_file=None, **env):
        d = tempfile.mkdtemp()
        tc.addCleanup(shutil.rmtree, d, True)
        mi = os.path.join(d, "meminfo")
        with open(mi, "w") as f:
            f.write("MemTotal:       %d kB\nMemFree:        1 kB\nMemAvailable:   1 kB\n" % (gib * GIB))
        e = {"PATH": os.environ["PATH"], "HOST_LIMITS_MEMINFO": mi, "HOST_LIMITS_NCPU": str(threads)}
        e.update(env)
        args = ["sh", SCRIPT]
        if env_file is not None:
            p = os.path.join(d, ".env")
            with open(p, "w") as f:
                f.write(env_file)
            args.append(p)
        r = subprocess.run(args, env=e, capture_output=True, text=True, timeout=30)
        self.rc, self.err = r.returncode, r.stderr
        self.out = {}
        for ln in r.stdout.splitlines():
            m = re.fullmatch(r"export (\w+)=(\S+)", ln)
            self.out[m.group(1)] = m.group(2)


class TestScript(unittest.TestCase):
    def test_no_cpu_limit_printed_when_none_is_set(self):
        for t, g in HOSTS:
            r = Run(self, t, g)
            self.assertEqual(r.rc, 0)
            self.assertNotIn("CPU_RUNNER_CPUS", r.out, (t, g))
        self.assertNotIn("CPU_RUNNER_CPUS", Run(self, 14, 96, CPU_RUNNER_CPUS="0").out)

    def test_explicit_cpus_are_clamped_to_the_host(self):
        self.assertEqual(Run(self, 14, 96, CPU_RUNNER_CPUS="32").out["CPU_RUNNER_CPUS"], "14")
        self.assertEqual(Run(self, 14, 96, env_file="CPU_RUNNER_CPUS=32\n").out["CPU_RUNNER_CPUS"], "14")
        self.assertEqual(Run(self, 88, 251, CPU_RUNNER_CPUS="16").out["CPU_RUNNER_CPUS"], "16")

    def test_shell_env_wins_over_env_file(self):
        r = Run(self, 14, 96, env_file="CPU_RUNNER_CPUS=4\n", CPU_RUNNER_CPUS="6")
        self.assertEqual(r.out["CPU_RUNNER_CPUS"], "6")

    def test_explicit_memory_is_clamped_under_the_host(self):
        r = Run(self, 14, 96, CPU_RUNNER_CI_MEM="136g")
        self.assertLess(mib(r.out["CPU_RUNNER_CI_MEM"]), 82 * 1024)
        self.assertGreater(mib(r.out["CPU_RUNNER_CI_MEM"]), 0)
        self.assertEqual(mib(Run(self, 14, 96, CPU_RUNNER_CI_MEM="40g").out["CPU_RUNNER_CI_MEM"]), 40 * 1024)
        r = Run(self, 14, 96, CPU_RUNNER_MEM="200g")
        self.assertLess(mib(r.out["CPU_RUNNER_MEM"]), 96 * 1024)

    def test_a_tiny_host_still_gets_a_usable_limit(self):
        for t, g in [(1, 1), (1, 2), (2, 4)]:
            r = Run(self, t, g, CPU_RUNNER_CPUS="64", CPU_RUNNER_CI_MEM="512g")
            self.assertEqual(r.out["CPU_RUNNER_CPUS"], str(t))
            self.assertTrue(0 < mib(r.out["CPU_RUNNER_CI_MEM"]) <= g * 1024, (t, g))

    def test_default_ci_mem_is_total_minus_the_larger_of_8gb_and_15_percent(self):
        for t, g in HOSTS:
            total = g * 1024
            want = total - max(8192, -(-total * 15 // 100))
            self.assertEqual(mib(Run(self, t, g).out["CPU_RUNNER_CI_MEM"]), want, (t, g))
        # 96 GB: 15 % = 14.4 GB beats 8 GB; 16 GB: 8 GB beats 15 % = 2.4 GB
        self.assertLess(mib(Run(self, 14, 96).out["CPU_RUNNER_CI_MEM"]), 82 * 1024)
        self.assertEqual(mib(Run(self, 4, 16).out["CPU_RUNNER_CI_MEM"]), 8 * 1024)

    def test_every_host_keeps_max_8gb_or_15_percent_free_for_the_rest(self):
        for t, g in HOSTS:
            total = g * 1024
            need = max(8192, total * 15 / 100)
            for env in ({}, {"CPU_RUNNER_CI_MEM": "%dg" % (g * 2)}, {"CPU_RUNNER_CI_MEM": "%dg" % g}):
                r = Run(self, t, g, **env)
                self.assertGreaterEqual(total - mib(r.out["CPU_RUNNER_CI_MEM"]), need, (t, g, env))
                r = Run(self, t, g, CPU_RUNNER_MEM="%dg" % g, CPU_RUNNER_CI_TMPFS="%dg" % g, **env)
                self.assertGreaterEqual(total - mib(r.out["CPU_RUNNER_MEM"]), need, (t, g, "mem"))
                self.assertLessEqual(mib(r.out["CPU_RUNNER_CI_TMPFS"]), mib(r.out["CPU_RUNNER_CI_MEM"]), (t, g, "tmpfs"))

    def test_tmpfs_is_printed_only_when_set_and_fits_in_memory(self):
        self.assertNotIn("CPU_RUNNER_CI_TMPFS", Run(self, 14, 96).out)
        self.assertEqual(mib(Run(self, 14, 96, CPU_RUNNER_CI_TMPFS="24g").out["CPU_RUNNER_CI_TMPFS"]), 24 * 1024)
        r = Run(self, 14, 96, CPU_RUNNER_CI_TMPFS="500g")
        self.assertLessEqual(mib(r.out["CPU_RUNNER_CI_TMPFS"]), mib(r.out["CPU_RUNNER_CI_MEM"]))

    def test_clamp_notes_go_to_stderr_only(self):
        r = Run(self, 14, 96, CPU_RUNNER_CPUS="32")
        self.assertIn("CPU_RUNNER_CPUS", r.err)

    def test_missing_meminfo_prints_nothing_and_succeeds(self):
        r = Run(self, 14, 96, HOST_LIMITS_MEMINFO="/nonexistent/meminfo")
        self.assertEqual((r.rc, r.out), (0, {}))


def interpolate(text, env):
    """docker compose's ${VAR:-default} / ${VAR:?msg} / ${VAR-default} for the files here."""
    def sub(m):
        name, op, arg = m.group(1), m.group(2), m.group(3)
        v = env.get(name)
        if op == ":-":
            return v if v else arg
        if op == ":?":
            if not v:
                return "REQUIRED"
            return v
        return v if v is not None else arg
    return re.sub(r"\$\{(\w+)(:-|:\?|-)?([^}]*)\}", sub, text)


def service(path, env):
    """Parse the one service's keys that matter, from the interpolated YAML (PyYAML when present)."""
    import yaml     # PyYAML: present on the test host, not needed to run the agent
    with open(path) as f:
        doc = yaml.safe_load(interpolate(f.read(), env))
    return next(iter(doc["services"].values()))


try:
    import yaml     # noqa: F401
    HAVE_YAML = True
except ImportError:
    HAVE_YAML = False


@unittest.skipUnless(HAVE_YAML, "PyYAML not installed")
class TestCompose(unittest.TestCase):
    BASE = os.path.join(ROOT, "docker-compose.yml")
    CI = os.path.join(ROOT, "docker-compose.ci.yml")
    REQ = {"CPU_RUNNER_CI_KEY_FILE": "/k", "CPU_RUNNER_CI_IMAGES_HOST": "/i"}

    @staticmethod
    def tmpfs_size(svc):
        for t in svc.get("tmpfs", []):
            if isinstance(t, dict) and t.get("target") == "/run/ci":
                return t["tmpfs"].get("size")
        return None

    def test_no_cpu_limit_and_no_tmpfs_size_by_default(self):
        for path in (self.BASE, self.CI):
            s = service(path, dict(self.REQ))
            self.assertIn(str(s.get("cpus", 0)), ("0", "0.0"), path)
            self.assertEqual(s["cpu_shares"], 128, path)
        self.assertIn(str(self.tmpfs_size(service(self.CI, dict(self.REQ)))), ("0", "None"))

    def test_no_hand_set_memory_and_oom_first_by_default(self):
        for path in (self.BASE, self.CI):
            s = service(path, dict(self.REQ))
            self.assertIn(str(s["mem_limit"]), ("0", "None"), path)         # the host ceiling comes from host-limits.sh
            self.assertEqual(s["oom_score_adj"], 1000, path)                # the OOM killer takes CI first
            self.assertGreater(int(s["pids_limit"]), 0, path)
        self.assertEqual(service(self.CI, dict(self.REQ, CPU_RUNNER_CI_MEM="80g"))["mem_limit"], "80g")
        with open(os.path.join(ROOT, "env.example")) as f:
            live = [l for l in f.read().splitlines() if re.match(r"(CPU_RUNNER_CPUS|CPU_RUNNER_CI_MEM|CPU_RUNNER_MEM|CPU_RUNNER_CI_TMPFS)=", l)]
        self.assertEqual(live, [])                                          # only as commented-out optional caps

    def test_env_vars_set_cpus_shares_and_tmpfs_size(self):
        env = dict(self.REQ, CPU_RUNNER_CPUS="6", CPU_RUNNER_CPU_SHARES="512", CPU_RUNNER_CI_TMPFS="24g")
        for path in (self.BASE, self.CI):
            s = service(path, env)
            if path == self.BASE:      # the override only layers memory/devices on top
                self.assertEqual(float(s["cpus"]), 6.0, path)
            self.assertEqual(s["cpu_shares"], 512, path)
        self.assertEqual(self.tmpfs_size(service(self.CI, env)), "24g")

    def test_no_hardcoded_size_or_cpu_count_is_left(self):
        for path in (self.BASE, self.CI):
            with open(path) as f:
                body = f.read()
            self.assertNotRegex(body, r"CPU_RUNNER_CPUS:-[1-9]")
            self.assertNotIn("size=24g", body)


if __name__ == "__main__":
    unittest.main()
