#!/usr/bin/env python3
"""mac-ci -- runs the macOS GitHub jobs of our private repos on this Mac, each in a throwaway VM.

launchd starts one pass a minute (launchd/com.example.mac-ci.plist). A pass looks for a queued job whose runs-on is
[self-hosted, macOS, ARM64, ingen] in the repos of MAC_CI_REPOS. None: it exits. Otherwise it pauses the Darkbloom
Sandbox (its running jobs finish first; Apple allows two macOS VMs per Mac), runs the jobs one at a time, and resumes
the Sandbox, but only if this script paused it. A pass that died is cleaned up by the next one.

Each VM is a copy-on-write clone of BASE with a one-job GitHub runner. Everything the job writes (checkout, tools,
caches, temp files) is on a RAM disk inside the VM. The VM can't reach the home network and the job has no sudo.

  mac-ci.py               one pass
  mac-ci.py --build-base  make BASE again from SOURCE
"""
import datetime
import hashlib
import json
import os
import pathlib
import plistlib
import re
import subprocess
import sys
import tempfile
import time

HOME = pathlib.Path.home()
STATE = HOME / ".mac-ci"
PAUSED = STATE / "sandbox-paused-by-us"
FAILED = STATE / "failed"
TART_HOME = pathlib.Path(os.environ.setdefault("TART_HOME", "/Volumes/NVMe-Models/tart"))
SOURCE, BASE, VM = "macos27-test", "mac-ci-base", "mac-ci-job"
LABELS = ["self-hosted", "macOS", "ARM64", "ingen"]
CPUS, MEM_GB, RAM_DISK_GB = 6, 16, 40      # the RAM disk takes memory only as it fills; BloomGauge's tests want 28 GB free
SPARE_GB = 6                 # memory that must stay free on the Mac next to the VM
JOB_MAX_S = 2 * 3600
START_MAX_S = 180            # a runner that gets no job in this time is stopped (the job was cancelled)
SANDBOX_WAIT_S = 3 * 3600
RETRY_AFTER_S = 1800         # after a failure of the lane itself, not of a test

SETUP = """set -e
d=$(hdiutil attach -nomount ram://%d 2>/dev/null | tr -d ' \\t')
diskutil erasevolume APFS ci "$d" >/dev/null
cd /Volumes/ci && mkdir runner tmp tools cache
tar xzf - -C runner
printf '%%s\\n' TMPDIR=$PWD/tmp RUNNER_TOOL_CACHE=$PWD/tools AGENT_TOOLSDIRECTORY=$PWD/tools \\
  npm_config_cache=$PWD/cache/npm PIP_CACHE_DIR=$PWD/cache/pip LANG=en_US.UTF-8 LC_ALL=en_US.UTF-8 > runner/.env
""" % (RAM_DISK_GB * 2097152)

# Added to the VM's boot script, which runs as root: no way into private networks (only DHCP at the VM's own
# gateway; DNS is public), and none of the image's proxy setting, which points at a program that isn't there.
BOOT = """; networksetup -setsecurewebproxystate Ethernet off; networksetup -setdnsservers Ethernet 1.1.1.1 9.9.9.9; \
printf '%s\\n' 'set skip on lo0' \
'pass in quick proto tcp to any port 22 keep state' \
'pass out quick inet proto udp to 192.0.2.182 port 67 keep state' \
'pass quick inet6 proto icmp6' \
'block return out quick inet to { 10/8 172.16/12 192.168/16 100.64/10 169.254/16 }' \
'block return out quick inet6 to { fc00::/7 fe80::/10 }' | pfctl -Ef -"""


def log(msg):
    print(time.strftime("%F %T"), msg, flush=True)


def run(*argv, **kw):
    r = subprocess.run([str(a) for a in argv], capture_output=True, text=True, timeout=kw.pop("timeout", 120), **kw)
    if r.returncode:
        raise RuntimeError("%s: exit %d: %s" % (" ".join(map(str, argv[:3])), r.returncode, r.stderr.strip()[-300:]))
    return r.stdout


def gh(path, body=None, method=None):
    argv = ["gh", "api", path] + (["-X", method] if method else [])
    out = run(*argv, "--input", "-", input=json.dumps(body)) if body else run(*argv)
    return json.loads(out) if out.strip() else None


# ------------------------------------------------------------------------------------------------- which jobs are ours
def ours(repo, run_, job):
    """Queued, asks for this lane and nothing else, and its code comes from the repo itself (never a fork)."""
    labels = {str(x).lower() for x in job.get("labels") or []}
    return (job.get("status") == "queued" and "ingen" in labels and labels <= {x.lower() for x in LABELS}
            and ((run_.get("head_repository") or {}).get("full_name") or "").lower() == repo.lower()
            and run_.get("event") != "pull_request_target")


def next_job(repos):
    found = []
    for repo in repos:
        if gh("repos/%s" % repo).get("private") is not True:
            log("%s is not private: skipped" % repo)
            continue
        for status in ("queued", "in_progress"):
            for r in gh("repos/%s/actions/runs?status=%s&per_page=50" % (repo, status))["workflow_runs"]:
                for j in gh("repos/%s/actions/runs/%d/jobs?per_page=100" % (repo, r["id"]))["jobs"]:
                    if ours(repo, r, j):
                        found.append((j["created_at"], repo, j["name"]))
    return min(found)[1:] if found else None


# ------------------------------------------------------------------------------------------------------------- Sandbox
def sandbox():
    """(mode, running jobs) of the Darkbloom Sandbox, or None when it isn't installed."""
    try:
        st = json.loads((HOME / "DarkbloomSandbox/agent/status.json").read_text())
    except FileNotFoundError:
        return None
    return st["mode"], st["jobs_running"]


def sandbox_pause():
    if sandbox() is None:
        return
    run(sys.executable, HOME / "bin/sandbox-watch.py", "--set-maintenance", SANDBOX_WAIT_S + JOB_MAX_S,
        "our own macOS tests", "--owner", "mac-ci")
    if sandbox()[0] != "paused":
        PAUSED.touch()
        run("darkbloom", "sandbox", "pause")
    end = time.time() + SANDBOX_WAIT_S
    while sandbox() != ("paused", 0):
        if time.time() > end:
            raise RuntimeError("the Sandbox still has a job after %d h" % (SANDBOX_WAIT_S // 3600))
        time.sleep(10)


def sandbox_resume():
    if PAUSED.exists():
        run("darkbloom", "sandbox", "resume")
        PAUSED.unlink()
        run(sys.executable, HOME / "bin/sandbox-watch.py", "--clear-maintenance", "--owner", "mac-ci")
        log("Sandbox resumed")


# ------------------------------------------------------------------------------------------------------------------ VM
def ssh(ip, script, **kw):
    return subprocess.Popen(["ssh", "-i", str(HOME / ".ssh/tart_macos27"), "-o", "StrictHostKeyChecking=no",
                             "-o", "UserKnownHostsFile=/dev/null", "-o", "LogLevel=ERROR", "-o", "ConnectTimeout=5",
                             "-o", "ServerAliveInterval=30", "runner@" + ip, script], **kw)


def drop_vm():
    """Stop and delete the clone, if there is one."""
    if (TART_HOME / "vms" / VM).exists():
        subprocess.run(["tart", "stop", VM], capture_output=True, timeout=120)
        run("tart", "delete", VM)


def runner_tar():
    """GitHub's current runner, downloaded once per version and checked against GitHub's own checksum."""
    rel = gh("repos/actions/runner/releases/latest")
    a = next(x for x in rel["assets"] if re.fullmatch(r"actions-runner-osx-arm64-[\d.]+\.tar\.gz", x["name"]))
    f = STATE / a["name"]
    if not f.exists():
        for old in STATE.glob("actions-runner-*"):
            old.unlink()
        run("curl", "-fsSL", "-o", str(f) + ".part", a["browser_download_url"], timeout=600)
        if "sha256:" + hashlib.sha256(pathlib.Path(str(f) + ".part").read_bytes()).hexdigest() != a["digest"]:
            raise RuntimeError("checksum of %s is wrong" % a["name"])
        os.rename(str(f) + ".part", f)
    return f


def memory_ok():
    free = int(re.search(r"free percentage: (\d+)%", run("memory_pressure", "-Q"))[1])
    total = int(run("sysctl", "-n", "hw.memsize")) / 2**30
    return free / 100 * total >= MEM_GB + SPARE_GB


def run_job(repo, name):
    tar = runner_tar()
    run("tart", "clone", BASE, VM)
    subprocess.Popen(["tart", "run", "--no-graphics", "--no-audio", "--no-clipboard", VM],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    runner = None
    try:
        ip = run("tart", "ip", VM, "--wait", "120", timeout=150).strip()
        for _ in range(40):
            if ssh(ip, "true", stderr=subprocess.DEVNULL).wait() == 0:
                break
            time.sleep(3)
        with open(tar, "rb") as fh:
            if ssh(ip, SETUP, stdin=fh).wait(300):
                raise RuntimeError("the VM's setup failed")
        jit = gh("repos/%s/actions/runners/generate-jitconfig" % repo,
                 {"name": "ingen-%d" % time.time(), "runner_group_id": 1, "labels": LABELS, "work_folder": "_work"})
        runner = jit["runner"]["id"]
        t0 = time.time()
        p = ssh(ip, 'cd /Volumes/ci/runner && read -r j && exec ./run.sh --jitconfig "$j"', stdin=subprocess.PIPE,
                text=True)
        p.stdin.write(jit["encoded_jit_config"] + "\n")
        p.stdin.close()
        try:
            p.wait(START_MAX_S)
        except subprocess.TimeoutExpired:
            if not gh("repos/%s/actions/runners/%d" % (repo, runner))["busy"]:
                log("%s: no job came, probably cancelled" % repo)
                return
            try:
                p.wait(JOB_MAX_S)
            except subprocess.TimeoutExpired:
                log("%s: %s stopped after %d h" % (repo, name, JOB_MAX_S // 3600))
                return
        log("%s: %s ended after %d s; see GitHub for the result" % (repo, name, time.time() - t0))
        ssh(ip, "df -h /Volumes/ci | tail -1").wait(20)
    finally:
        drop_vm()
        if runner:           # already gone after a finished job
            subprocess.run(["gh", "api", "-X", "DELETE", "repos/%s/actions/runners/%d" % (repo, runner)],
                           capture_output=True)


def build_base():
    subprocess.run(["tart", "delete", BASE], capture_output=True)
    run("tart", "clone", SOURCE, BASE)
    run("tart", "set", BASE, "--cpu", CPUS, "--memory", MEM_GB * 1024)
    out = run("hdiutil", "attach", "-plist", "-nomount", "-owners", "off", TART_HOME / "vms" / BASE / "disk.img")
    devs = [e["dev-entry"].removeprefix("/dev/") for e in plistlib.loads(out.encode())["system-entities"]]
    try:
        disks = plistlib.loads(run("diskutil", "list", "-plist").encode())["AllDisksAndPartitions"]
        data = next(v["DeviceIdentifier"] for d in disks if d["DeviceIdentifier"] in devs
                    for v in d.get("APFSVolumes", []) if v.get("VolumeName") == "Data")
        with tempfile.TemporaryDirectory() as mnt:
            run("diskutil", "mount", "nobrowse", "-mountPoint", mnt, data)
            try:
                f = pathlib.Path(mnt, "Library/LaunchDaemons/io.darkbloom.sandbox.guest-bootstrap.plist")
                boot = plistlib.loads(f.read_bytes())
                boot["ProgramArguments"][-1] += BOOT
                with open(f, "r+b") as fh:       # in place: a new file would not belong to root
                    fh.write(plistlib.dumps(boot))
                    fh.truncate()
            finally:
                run("diskutil", "unmount", mnt)
    finally:
        run("hdiutil", "detach", devs[0])


def main():
    if sys.argv[1:] == ["--build-base"]:
        return build_base()
    STATE.mkdir(exist_ok=True)
    repos = [r for r in os.environ.get("MAC_CI_REPOS", "").split(",") if r]
    drop_vm()
    started = False
    try:
        job = None if FAILED.exists() and time.time() - FAILED.stat().st_mtime < RETRY_AFTER_S else next_job(repos)
        if job and not memory_ok():
            log("%s waits: not enough free memory for the VM" % (job,))
            job = None
        while job:
            log("%s: starting %s" % job)
            started = True
            sandbox_pause()
            run_job(*job)
            job = next_job(repos)
    except Exception as e:
        log("FAILED: %r" % e)
        if started:          # not when only the look at GitHub failed
            FAILED.touch()
            run(sys.executable, HOME / "bin/notify-operator.py", "Mac tests can't run on Ingen",
                "%s\nIt tries again every 30 minutes. Log: ~/.mac-ci/mac-ci.log" % str(e)[:200],
                "--dedupe-key", "mac-ci-failed", "--dedupe-s", "86400")
    finally:
        drop_vm()
        sandbox_resume()


if __name__ == "__main__":
    main()
