#!/usr/bin/env python3
"""Live CI VM check on a machine with /dev/kvm (run as root; NOT part of the unit test run).

  sudo python3 tests/live_kvm.py [--build] [--workdir DIR] [--private-addr IP]

--build runs `agent.py ci-image` (a few GB, 5-15 min) first when there is no base image in DIR/ci-images. It then runs ONE
job through the real VmRun path (real qemu-img, ISO tool, qemu under setpriv as the VM user, KVM) with a fake GitHub:
the seed carries a self-test script instead of a runner, which prints facts to the serial log, then the guest powers off.
Checks: the guest booted under KVM, read the seed, ran the script, reached the internet, saw a root disk of ci_vm_disk_gb,
powered off, and every per-job file is gone. Right before qemu starts, the verified base image is renamed away and a junk
file put at its name (the swap of HIGH-1): the guest must still boot, because qemu only gets the fd that was verified. If nft cannot run here (no NET_ADMIN), a stand-in `nft` loads the rules into a throwaway namespace (so the
readback still checks a real nft listing) but nothing is enforced on this host: the private address check is then
reported as informational, not as proof of the block (the live block is proven in a namespace by the nft probes)."""
import argparse, json, os, pwd, shutil, subprocess, sys, tempfile, time, types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "agent"))
sys.path.insert(0, os.path.join(ROOT, "tests"))
import ci  # noqa: E402

SELFTEST = r'''
echo "SELFTEST user=$(id -un) docker=$(docker --version 2>&1 | cut -c1-40)"
echo "SELFTEST kvm_cpu=$(grep -c . /proc/cpuinfo) hypervisor=$(grep -m1 -o hypervisor /proc/cpuinfo)"
echo "SELFTEST public=$(curl -s -o /dev/null -w '%%{http_code}' --max-time 20 https://api.github.com/zen)"
echo "SELFTEST disk_gb=$(df -BG --output=size / | tail -1 | tr -dc 0-9)"
echo "SELFTEST dns=$(getent hosts github.com | head -1 | cut -c1-30)"
echo "SELFTEST private=$(curl -s -o /dev/null -w '%%{http_code}' --max-time 6 http://%(priv)s:22/ ; echo rc=$?)"
echo "SELFTEST host_loopback=$(curl -s -o /dev/null -w '%%{http_code}' --max-time 6 http://198.51.100.85:22/ ; echo rc=$?)"
echo "SELFTEST done"
'''


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--build", action="store_true")
    ap.add_argument("--workdir", default=None)
    ap.add_argument("--private-addr", default="198.51.100.210")
    ap.add_argument("--disk-gb", type=int, default=20)
    a = ap.parse_args()
    if os.geteuid() != 0:
        sys.exit("run as root (sudo)")
    work = a.workdir or tempfile.mkdtemp(prefix="civm-live-")
    cache, state, tmp = [os.path.join(work, x) for x in ("cache", "state", "run")]
    imgs = os.path.join(work, "ci-images")
    for d in (cache, state, tmp, imgs):
        os.makedirs(d, exist_ok=True)
    os.chmod(tmp, 0o700)                                   # root-only, like the compose tmpfs: qemu gets fds, never paths
    os.chmod(cache, 0o755)
    os.chmod(imgs, 0o755)
    try:
        pwd.getpwnam("civm")
    except KeyError:
        subprocess.run(["useradd", "-M", "-s", "/usr/sbin/nologin", "-u", "10002", "civm"], check=True)
    shim = os.path.join(work, "shim")
    os.makedirs(shim, exist_ok=True)
    real_nft = False
    probe = subprocess.run(["nft", "list", "tables"], capture_output=True, text=True) if shutil.which("nft") else None
    if probe is not None and probe.returncode == 0:
        real_nft = True
    else:
        # The stand-in loads the exact ruleset into the real nft inside a throwaway user+net namespace and serves that
        # listing back, so the agent's readback check runs on what nft really made of the rules (for this host's resolvers).
        real = shutil.which("nft") or "/usr/sbin/nft"
        rules, listing = os.path.join(work, "rules.txt"), os.path.join(work, "listing.json")
        open(os.path.join(shim, "nft"), "w").write(
            '#!/bin/sh\nif [ "$1" = "-f" ]; then cat > %s || exit 1\n'
            '  exec unshare -Urn sh -c \'"$1" -f "$2" && "$1" -j list table inet %s\' sh %s %s > %s\nfi\n'
            '[ "$1" = "-j" ] && cat %s && exit 0\n[ "$1" = list ] && cat %s && exit 0\nexit 0\n'
            % (rules, ci.NFT_TABLE, real, rules, listing, listing, rules))
        os.chmod(os.path.join(shim, "nft"), 0o755)
        os.environ["PATH"] = shim + ":" + os.environ["PATH"]
    print("nft: %s" % ("REAL (rules enforced)" if real_nft else "NOT AVAILABLE here (no NET_ADMIN): stand-in reads the rules back from a throwaway namespace, nothing enforced"))
    env = dict(os.environ, CPU_RUNNER_CACHE=cache, CPU_RUNNER_STATE_DIR=state, CPU_RUNNER_CI_TMP=tmp, CPU_RUNNER_CI_IMAGES=imgs,
               CPU_RUNNER_API="http://127.0.0.1:9", CPU_RUNNER_TOKEN="fake-not-a-token", CPU_RUNNER_WORK=os.path.join(work, "w"))
    os.environ.update({k: env[k] for k in ("CPU_RUNNER_CACHE", "CPU_RUNNER_STATE_DIR", "CPU_RUNNER_CI_TMP", "CPU_RUNNER_CI_IMAGES")})
    cfg = ci.CiCfg(cache, state)
    os.close(ci.open_img_dir(cfg))
    if not ci.list_images(cfg):
        if not a.build:
            sys.exit("no base image in %s; pass --build" % cfg.img_dir)
        t0 = time.time()
        r = subprocess.run([sys.executable, os.path.join(ROOT, "agent", "agent.py"), "ci-image"], env=env)
        print("ci-image exit %s after %ds" % (r.returncode, time.time() - t0))
        if r.returncode:
            sys.exit(1)
    image = ci.list_images(cfg)[0][1]
    print("base image:", image, "%d MB" % (os.path.getsize(image) >> 20))

    # one job through the real VmRun, with a fake GitHub and the self-test seed
    import test_ci as T
    cfg.app_id, cfg.installation_id, cfg.key = "424242", "737373", os.path.join(work, "app.pem")
    T.make_key(cfg.key)
    cfg.repos, cfg.vm_cpus, cfg.vm_mem_gb = ["owner/proj"], 4, 4
    cfg.tick_s, cfg.runner_poll_s, cfg.start_deadline_s, cfg.timeout_min = 1, 5, 600, 15
    cfg.vm_disk_gb = a.disk_gb
    gh = T.FakeGh()
    gh.add("owner/proj", 31, 311)
    logs, rows = [], []
    host = ci.Host(cfg)
    orig_iso = host.build_iso

    def iso_with_selftest(src, out):
        open(os.path.join(src, "selftest.sh"), "w").write(SELFTEST % {"priv": a.private_addr})
        orig_iso(src, out)
    host.build_iso = iso_with_selftest
    orig_popen = host.popen
    swapped = {}

    def popen_after_a_swap(argv, stderr_path, env=None, pass_fds=()):
        # the image was verified through an fd that is open now; swap the file at its name for junk before qemu starts
        swapped["argv"] = list(argv)
        os.rename(image, image + ".orig")
        with open(image, "wb") as f:
            f.write(b"QFI\xfb" + b"\0" * 4096 + b"junk swapped in after the check")
        os.chmod(image, 0o600)
        swapped["done"] = True
        p = orig_popen(argv, stderr_path, env=env, pass_fds=pass_fds)
        time.sleep(3)
        try:
            swapped["cmdline"] = open("/proc/%d/cmdline" % p.pid, "rb").read().decode(errors="replace").split("\0")
            swapped["fds"] = []
            for n in os.listdir("/proc/%d/fd" % p.pid):
                try:
                    swapped["fds"].append(os.readlink("/proc/%d/fd/%s" % (p.pid, n)))
                except OSError:
                    pass
        except OSError as e:
            swapped["proc_error"] = str(e)
        return p
    host.popen = popen_after_a_swap
    cap = types.SimpleNamespace(reserve=lambda n: True, release=lambda n: None, slots=lambda c, m: 1)
    ci._HASH_CACHE.clear()
    svc = ci.CiService(cfg, ci.GitHub(cfg, http=gh), host, rows.append, cap, lambda ev, **kw: logs.append(dict(event=ev, **kw)))
    keep = {}
    orig_cleanup = ci.VmRun._cleanup

    def cleanup_keeping_serial(self):                    # the serial log is deleted with the job dir: keep a copy first
        try:
            keep["serial"] = open(os.path.join(self.dir, "serial.log"), errors="replace").read()
        except OSError:
            pass
        return orig_cleanup(self)
    ci.VmRun._cleanup = cleanup_keeping_serial
    cand = svc.poll()[0]
    t0 = time.time()
    svc.launch("owner/proj", cand[1], cand[2])
    serial_copy = []
    seen = set()
    while not svc.idle() and time.time() - t0 < 900:
        jd = os.path.join(tmp, "job-311")
        try:
            txt = open(os.path.join(jd, "serial.log"), errors="replace").read()
            serial_copy = [ln.split("login: ")[-1] for ln in txt.splitlines()]      # a login prompt can share the line
            seen = {ln for ln in serial_copy if ln.startswith("SELFTEST") or ln.startswith("CI-")}
            if "CI-JOB-START" in serial_copy:                     # everything the job script printed (errors included)
                i0 = serial_copy.index("CI-JOB-START")
                seen |= {ln for ln in serial_copy[i0 + 1:] if ln.strip() and not ln.startswith("[")}
        except OSError:
            pass
        time.sleep(1)
    for t in svc.threads:
        t.join(10)
    serial_copy = [ln.split("login: ")[-1] for ln in keep.get("serial", "").splitlines()] or serial_copy
    seen = {ln for ln in serial_copy if ln.startswith("SELFTEST") or ln.startswith("CI-")}
    if "CI-JOB-START" in serial_copy:
        i0 = serial_copy.index("CI-JOB-START")
        seen |= {ln for ln in serial_copy[i0 + 1:] if ln.strip() and not ln.startswith("[")}
    if swapped.get("done"):                              # put the real image back for the next run
        os.replace(image + ".orig", image)
    print("job took %ds" % (time.time() - t0))
    print("qemu argv mentions the images share:", [x for x in swapped.get("argv", []) if imgs in x])
    print("qemu /proc cmdline mentions the images share:", [x for x in swapped.get("cmdline", []) if imgs in x])
    print("qemu open files on the images share:", [x for x in swapped.get("fds", []) if x.startswith(imgs)],
          swapped.get("proc_error", ""))
    for ln in sorted(seen):
        print("  guest:", ln)
    row = [r for r in rows if r["job_id"] == 311][-1]
    print("row:", json.dumps({k: row.get(k) for k in ("state", "vm_seconds", "reason")})[:600])
    left = os.listdir(tmp)
    print("per-job files left in %s: %s" % (tmp, left))
    ok = True

    def check(name, good, why=""):
        nonlocal ok
        ok = ok and good
        print("%s %s %s" % ("PASS" if good else "FAIL", name, why))
    sel = " ".join(seen)
    check("booted under KVM (guest saw a hypervisor)", "hypervisor=hypervisor" in sel)
    check("guest read the seed and ran the job script", "CI-JOB-START" in sel and "SELFTEST done" in sel)
    check("guest has docker", "docker=Docker version" in sel)
    check("guest reached the internet", "public=200" in sel)
    check("qemu was started after the image was swapped for junk", bool(swapped.get("done")))
    check("qemu argv and cmdline name no file on the images share",
          not [x for x in swapped.get("argv", []) + swapped.get("cmdline", []) if imgs in x])
    dg = [ln for ln in seen if ln.startswith("SELFTEST disk_gb=")]
    gb = int(dg[0].split("=", 1)[1] or 0) if dg else 0
    check("guest root disk is about ci_vm_disk_gb (%d GB), not the base image's size" % cfg.vm_disk_gb,
          cfg.vm_disk_gb - 3 <= gb <= cfg.vm_disk_gb, "guest saw %s GB" % gb)
    check("guest powered itself off (qemu exited 0, job done)", row["state"] == "done", row.get("reason", "")[:200])
    check("overlay, seed and serial log deleted", left == [])
    check("runner registration deleted", gh.runner_alive == {})
    priv = [ln for ln in seen if ln.startswith("SELFTEST private=")]
    loop = [ln for ln in seen if ln.startswith("SELFTEST host_loopback=")]
    print("INFO private address %s: %s | slirp host gateway: %s" % (a.private_addr, priv, loop))
    if real_nft:
        check("guest cannot reach the private address", priv and "rc=0" not in priv[0] and "000" in priv[0])
        check("guest cannot reach the host's loopback via the slirp gateway", loop and "000" in loop[0])
    else:
        print("SKIP private-address block: nft cannot enforce on this machine; the rules were read back from a throwaway namespace only")
    print("RESULT", "PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
