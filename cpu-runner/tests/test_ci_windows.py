"""Windows one-off VMs in the CI runner (agent/ci.py, agent/winimage.py): label routing, qemu argv, seed, image lifecycle
and admission math. Fakes only: no KVM, no network."""
import json, os, sys, time, types, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "agent"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ci            # noqa: E402
import admission     # noqa: E402
import winimage      # noqa: E402
import test_ci       # noqa: E402
import test_admission as ta   # noqa: E402

WIN = ["self-hosted", "windows", "x64", "unraid"]
GB = 1 << 30


class TestWindowsLabels(unittest.TestCase):
    def test_routing(self):
        L, G = ci.labels_ours, ci.job_guest
        self.assertTrue(L(WIN, "unraid"))
        self.assertEqual(G(WIN), "windows")
        self.assertEqual(G(["self-hosted", "linux", "x64", "unraid"]), "linux")
        self.assertEqual(G(["unraid"]), "linux")                                   # today's behaviour

    def test_ambiguous_and_foreign_refused(self):
        L = ci.labels_ours
        self.assertFalse(L(WIN + ["linux"], "unraid"))                              # both OSes: nobody's
        self.assertIsNone(ci.job_guest(WIN + ["linux"]))
        self.assertFalse(L(["self-hosted", "windows", "x64"], "unraid"))            # not asking for us
        self.assertFalse(L(WIN + ["gpu"], "unraid"))
        self.assertFalse(L(["self-hosted", "windows", "arm64", "unraid"], "unraid"))

    def test_job_label_and_base_sets(self):
        good = "job-123456789-1-win-0"
        self.assertTrue(ci.labels_ours(WIN + [good], "unraid"))
        self.assertEqual(ci.job_label(WIN + [good], "unraid"), good)
        self.assertFalse(ci.labels_ours(WIN + [good, "job-1-1-x-0"], "unraid"))     # at most one extra
        cfg = ci.CiCfg("/nonexistent-cache", "/nonexistent-state")
        self.assertEqual(cfg.labels_for("windows")[:3], ["self-hosted", "windows", "x64"])
        self.assertEqual(cfg.labels_for("linux")[:3], ["self-hosted", "linux", "x64"])


class TestWindowsQemu(unittest.TestCase):
    def setUp(self):
        self.cfg = ci.CiCfg("/nonexistent-cache", "/nonexistent-state")
        self.fds = {"base": 5, "disk": 6, "seed": 7, "serial": 8}

    def cmd(self, **kw):
        return ci.qemu_cmd(self.cfg, self.fds, guest="windows", **kw)

    def test_devices_need_no_drivers(self):
        s = " ".join(self.cmd())
        for want in ("ich9-ahci", "ide-hd", "e1000e", "VGA", "-display none", "-no-reboot", "-serial chardev:ser0",
                     "-m 6G", "-smp 4", "hv_relaxed"):
            self.assertIn(want, s)
        for bad in ("virtio", "virtfs", "-usb", "-vnc", "-spice", "balloon", "hostfwd", "-drive"):
            self.assertNotIn(bad, s)
        self.assertEqual(sorted(test_ci.add_fds(self.cmd())), ["base", "disk", "seed", "serial"])

    def test_linux_argv_is_unchanged(self):
        s = " ".join(ci.qemu_cmd(self.cfg, self.fds))
        self.assertIn("virtio-blk-pci", s)
        self.assertNotIn("ich9-ahci", s)

    def test_sizes_follow_the_windows_settings(self):
        self.cfg.win_vm_cpus, self.cfg.win_vm_mem_gb = 2, 8
        s = " ".join(ci.qemu_cmd(self.cfg, self.fds, guest="windows", cpus=2, mem_gb=8))
        self.assertIn("-smp 2", s)
        self.assertIn("-m 8G", s)

    def test_build_allows_reboots_and_boots_the_installer(self):
        fds = dict(self.fds, install=9)
        fds.pop("base")
        s = ci.qemu_cmd(self.cfg, fds, guest="windows", build=True)
        self.assertNotIn("-no-reboot", s)
        self.assertEqual(sorted(test_ci.add_fds(s)), ["disk", "install", "seed", "serial"])
        j = " ".join(s)
        self.assertIn("bootindex=0", j)                       # the disk first: after the install it boots itself
        self.assertIn("bootindex=1", j)


class TestWindowsSeed(unittest.TestCase):
    def test_contents(self):
        f = ci.seed_files("JITSECRET", "ci-1", "o/r", "http://x:1/", "windows")
        self.assertEqual(sorted(f), ["expect", "jit"])                                # no cloud-init, no npm cache
        self.assertEqual(f["jit"], "JITSECRET")
        self.assertEqual(json.loads(f["expect"]), {"repo": "o/r"})
        self.assertIn("user-data", ci.seed_files("J", "ci-1", "o/r"))                 # Linux unchanged

    def test_jit_is_never_logged_by_the_guest_scripts(self):
        files = winimage.build_files("2.338.2", "pw-Example1!")
        self.assertEqual(sorted(files), ["autounattend.xml", "job-started.ps1", "logon.ps1", "provision.ps1"])
        logon = files["logon.ps1"]
        self.assertIn("COM1", logon)
        self.assertIn("--jitconfig", logon)
        for line in logon.splitlines():                                               # nothing that prints the jit value
            if "$jit" in line.lower():
                self.assertNotRegex(line, r"(?i)(write-host|out-file|add-content|\.WriteLine|Log\s)")

    def test_unattend_and_provision(self):
        files = winimage.build_files("2.338.2", "pw-Example1!")
        self.assertIn("AutoLogon", files["autounattend.xml"])
        self.assertIn(winimage.BUILD_LABEL, files["autounattend.xml"])
        p = files["provision.ps1"]
        self.assertNotIn("@@", p)
        for pin in winimage.PINS.values():
            self.assertIn(pin[2], p)
        self.assertIn(winimage.RUNNER_SHA256_WIN, p)
        self.assertIn(winimage.BUILD_MARKER, p)


class WinBase(test_ci.Base):
    def make_win_image(self, stamp, built=None, vsize=40 << 30):
        name = "win-%s.qcow2" % stamp
        data = test_ci.qcow2_bytes(vsize)
        path = os.path.join(self.cfg.img_dir, name)
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
            f.write(data)
        import hashlib
        man = ci.read_manifest(self.cfg)
        man[name] = {"stamp": stamp, "built": built or time.time(), "guest": "windows", "runner_version": "2.0.0",
                     "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
        ci.write_manifest(self.cfg, man)
        return path


class TestWindowsImages(WinBase):
    def test_guest_is_in_the_name(self):
        self.assertEqual(ci.image_guest("win-20260101T000000Z.qcow2"), "windows")
        self.assertEqual(ci.image_guest("base-20260101T000000Z.qcow2"), "linux")
        self.assertTrue(ci.IMG_NAME_RE.fullmatch("win-20260101T000000Z.qcow2"))

    def test_each_guest_gets_only_its_own_image(self):
        win = self.make_win_image("20260102T000000Z")
        s = self.svc()
        h = s.current_image("windows")
        self.assertIsNotNone(h)
        h.close()
        self.assertEqual(os.path.basename(win), "win-20260102T000000Z.qcow2")
        h = s.current_image()                                                         # linux still gets the base image
        self.assertIsNotNone(h)
        h.close()
        self.assertEqual(len(ci.list_images(self.cfg, "windows")), 1)

    def test_no_windows_image_means_none(self):
        self.assertIsNone(self.svc().current_image("windows"))

    def test_prune_only_touches_its_guest(self):
        self.make_win_image("20260102T000000Z")
        self.make_win_image("20260103T000000Z")
        ci.prune_images(self.cfg, 1, "windows")
        self.assertEqual(len(ci.list_images(self.cfg, "windows")), 1)
        self.assertEqual(len(ci.list_images(self.cfg, "linux")), 1)

    def test_a_windows_disk_is_allowed_to_be_bigger_than_a_linux_one(self):
        self.make_win_image("20260102T000000Z", vsize=(self.cfg.vm_disk_gb + 20) << 30)
        h = self.svc().current_image("windows")
        self.assertIsNotNone(h)
        h.close()

    def test_stale_at_150_days_not_a_week(self):
        now = 10 ** 9
        self.assertFalse(ci.image_stale({"guest": "windows", "built": now - 30 * 86400}, now))
        self.assertFalse(ci.image_stale({"guest": "windows", "built": now - 149 * 86400}, now, 99 * 86400))
        self.assertTrue(ci.image_stale({"guest": "windows", "built": now - 151 * 86400}, now))
        self.assertLess(ci.WIN_IMAGE_MAX_AGE_S, 180 * 86400)                          # well before the eval ends
        self.assertTrue(ci.image_stale({"built": now - 30 * 86400}, now))             # a Linux image still goes stale in a week

    def test_windows_rebuild_only_when_an_image_exists(self):
        s = self.svc()
        now = time.time()
        self.assertFalse(s.windows_stale(now))                                        # never built: not built unasked
        self.make_win_image("20260102T000000Z", built=now - 151 * 86400)
        self.assertTrue(s.windows_stale(now))

    def test_build_request_carries_the_guest(self):
        rid = ci.request_build(self.cfg, "windows")
        self.assertEqual(ci.take_build_request(self.cfg, with_guest=True), (rid, "windows"))
        rid = ci.request_build(self.cfg)
        self.assertEqual(ci.take_build_request(self.cfg), rid)

    def test_a_windows_build_waits_for_no_queued_linux_job_and_never_drains_ci(self):
        built = []
        old = ci.build_windows_image
        ci.build_windows_image = lambda svc, *a: built.append(a) or "win-x.qcow2"
        self.addCleanup(setattr, ci, "build_windows_image", old)
        s = self.svc()
        ci.request_build(self.cfg, "windows")
        s.build_request, s.build_guest = ci.take_build_request(self.cfg, with_guest=True)
        self.gh.add("owner/proj", 31, 311)                                            # a Linux job waits
        self.gh.add("owner/proj", 32, 321, labels=("self-hosted", "windows", "x64", "unraid"))
        s.poll()
        self.assertEqual(s.queued_linux, 1)                                           # the Windows job does not count
        s.ensure_image(force=True)
        self.assertIsNone(s.building)
        self.assertFalse(s.build_wanted)                                              # launches go on
        self.assertIsNone(s._gate())
        self.assertTrue([l for l in self.logs if l["event"] == "ci_image_build_deferred" and l.get("guest") == "windows"])
        self.gh.runs.clear()
        self.gh.jobs.clear()
        s.poll()
        self.assertEqual(s.queued_linux, 0)
        s.ensure_image(force=True)
        self.assertIsNotNone(s.building)
        self.wait_idle(s)
        self.assertEqual(len(built), 1)


class WinBuildHost(test_ci.BuildHost):
    """The Windows build VM: /run/ci and the share have separate free space; it notes where its disk fd lives."""

    def __init__(self, cfg, tmp_free=2 << 30, share_free=100 << 30, marker=True, hang=False, screen=b""):
        super().__init__(cfg, marker)
        self.tmp_free, self.share_free, self.disk_names = tmp_free, share_free, []
        self.mode, self.screen = "hang" if hang else self.mode, screen

    def free_bytes(self, path):
        return self.tmp_free if path == self.cfg.tmp else self.share_free

    def run(self, argv, **kw):
        if argv[:2] == ["qemu-img", "create"]:
            open(argv[-2], "wb").write(test_ci.qcow2_bytes(ci.WIN_DISK_GB << 30, b"empty"))
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    def build_iso(self, src, out, label="cidata"):
        open(out, "w").write("cd")

    def popen(self, argv, stderr_path, env=None, pass_fds=()):
        st = os.fstat(test_ci.add_fds(argv)["disk"])
        self.disk_names = [n for n in os.listdir(self.cfg.img_dir)
                           if (os.stat(os.path.join(self.cfg.img_dir, n)).st_ino, os.stat(os.path.join(self.cfg.img_dir, n)).st_dev)
                           == (st.st_ino, st.st_dev)]
        os.write(test_ci.add_fds(argv)["screen"], self.screen)          # stands in for qemu's screendump
        return super().popen(argv, stderr_path, env, pass_fds)


class TestWindowsBuild(WinBase):
    def build(self, host, svc=None):
        iso = os.path.join(self.d, "win.iso")
        open(iso, "wb").write(b"iso")
        old = ci.fetch_windows_iso
        ci.fetch_windows_iso = lambda svc, dfd: os.open(iso, os.O_RDONLY)
        self.addCleanup(setattr, ci, "fetch_windows_iso", old)
        return ci.build_windows_image(svc or self.svc(host), "2.338.2")

    def stalled(self, host):
        """Build with a qemu that never exits and never writes: a clock that runs 30 s per reading finds the stall."""
        s, t = self.svc(host), [0.0]
        s.clock = lambda: t.__setitem__(0, t[0] + 30) or t[0]
        s.sleep = lambda x: time.sleep(0.001)
        with self.assertRaisesRegex(RuntimeError, "stall"):
            self.build(host, s)
        self.assertEqual([e["event"] for e in self.logs if e["event"].startswith("ci_image_build_s")][-2:],
                         ["ci_image_build_stalled", "ci_image_build_screen"])
        return [n for n in os.listdir(self.cfg.img_dir) if n.startswith("diag-")]

    def leftovers(self):
        return [n for n in os.listdir(self.cfg.img_dir) if n.startswith(".")] + os.listdir(self.cfg.tmp)

    def test_install_disk_is_on_the_share_not_the_ram_disk(self):
        host = WinBuildHost(self.cfg, tmp_free=2 << 30)                    # far below the 24 GB the RAM-disk build needed
        name = self.build(host)
        self.assertEqual(len(host.disk_names), 1)
        self.assertTrue(host.disk_names[0].startswith(".tmp-win-build-"))  # the fd qemu wrote was a file in the images folder
        man = ci.read_manifest(self.cfg)
        self.assertEqual(man[name]["sha256"], host.staged_sha)             # exactly the bytes the build VM left behind
        self.assertEqual(man[name]["vsize"], ci.WIN_DISK_GB << 30)
        self.assertEqual(self.leftovers(), [])

    def test_failed_build_leaves_nothing_on_the_share(self):
        with self.assertRaises(RuntimeError):
            self.build(WinBuildHost(self.cfg, marker=False))
        self.assertEqual(self.leftovers(), [])
        self.assertEqual(ci.list_images(self.cfg, "windows"), [])

    def test_refused_without_room_on_the_share(self):
        with self.assertRaisesRegex(RuntimeError, "images share"):
            self.build(WinBuildHost(self.cfg, share_free=20 << 30))
        self.assertEqual(self.leftovers(), [])

    def test_stalled_build_is_stopped_and_keeps_its_screenshot(self):
        shots = self.stalled(WinBuildHost(self.cfg, marker=False, hang=True, screen=b"P6 640 480 255\n"))
        self.assertEqual(len(shots), 1)
        self.assertEqual(ci.sweep_img_dir(self.cfg), [])                   # the sweep leaves the screenshot
        self.assertEqual(self.leftovers(), [])
        self.assertEqual(len(self.stalled(WinBuildHost(self.cfg, marker=False, hang=True, screen=b"P6 1 1 255\n"))), 1)

    def test_empty_screenshot_is_removed(self):
        self.assertEqual(self.stalled(WinBuildHost(self.cfg, marker=False, hang=True)), [])

    def test_successful_build_removes_its_screenshot(self):
        self.build(WinBuildHost(self.cfg, screen=b"P6 1 1 255\n"))
        self.assertEqual([n for n in os.listdir(self.cfg.img_dir) if n.startswith("diag-")], [])

    def test_crash_leftover_is_swept(self):
        open(os.path.join(self.cfg.img_dir, ".tmp-win-build-20260101T000000Z-0000.qcow2"), "w").write("x")
        self.assertEqual(ci.sweep_img_dir(self.cfg), [".tmp-win-build-20260101T000000Z-0000.qcow2"])


class TestProvisionScript(unittest.TestCase):
    def test_policy_never_recreates_an_existing_key(self):
        # Windows PowerShell's New-Item -Force deletes an existing registry key first (lost values, and the 12-21 build failed)
        for line in winimage.PROVISION_PS1.splitlines():
            if "New-Item" in line and "-ItemType Directory" not in line and not line.strip().startswith("#"):
                self.assertIn("if (-not (Test-Path $path))", line)


class TestWindowsAdmission(unittest.TestCase):
    def test_extra_counts_before_a_vm_starts(self):
        probe, _ = ta.make(ta.FakeSource())
        e = probe.expect()
        need = e["mem"] + e["disk"]
        avail = (need * 2 * 1.3) / GB                      # the share (half of it) fits one expected VM, but not +12 GB
        a, _ = ta.make(ta.FakeSource(total_gb=96, avail_gb=avail))
        self.assertEqual(a.evaluate([])["reason"], "")
        a, _ = ta.make(ta.FakeSource(total_gb=96, avail_gb=avail))
        self.assertEqual(a.evaluate([], extra=12 * GB)["reason"], "host memory")

    def test_negative_extra_is_ignored(self):
        a, _ = ta.make(ta.FakeSource())
        self.assertEqual(a.evaluate([], extra=-5 * GB)["reason"], "")

    def test_a_young_windows_vm_counts_at_its_own_size(self):
        src = ta.FakeSource(total_gb=96, avail_gb=30)
        src.rss = {1001: 1 * GB}
        a, _ = ta.make(src)
        lin = a.evaluate([ta.vm(1)])
        a2, _ = ta.make(src)
        win = a2.evaluate([dict(ta.vm(1), need=12 * GB)])
        self.assertLessEqual(win["now"], lin["now"] + 1)
        self.assertFalse(win["ok"] and not lin["ok"])

    def test_windows_is_not_a_linux_sample(self):
        a, _ = ta.make(ta.FakeSource())
        a.vm_started(9, 1009)
        a.vm_finished(9, record=False)
        self.assertNotIn(9, a.measure.live)


class TestWindowsService(WinBase):
    def test_win_extra_is_ram_plus_overlay_minus_expectation(self):
        s = self.svc()
        self.cfg.scale = "auto"
        e = s.adm.expect()
        want = max(0, ((self.cfg.win_vm_mem_gb + ci.WIN_OVERLAY_GB) << 30) - int(e["mem"] + e["disk"]))
        self.assertEqual(s.win_extra(), want)

    def test_defaults(self):
        self.assertEqual((ci.WIN_VM_MEM_GB, ci.WIN_VM_CPUS, ci.WIN_OVERLAY_GB), (6, 4, 6))

    def test_vm_list_marks_windows_vms(self):
        s = self.svc()
        s.active = {1: type("V", (), {"proc": None, "guest": "windows"})(), 2: type("V", (), {"proc": None, "guest": "linux"})()}
        by = {v["job"]: v for v in s._vm_list()}
        self.assertEqual(by[1]["need"], (self.cfg.win_vm_mem_gb + ci.WIN_OVERLAY_GB) << 30)
        self.assertNotIn("need", by[2])


if __name__ == "__main__":
    unittest.main()
