"""GitHub Actions jobs in throwaway KVM virtual machines (README "CI jobs in a throwaway VM").

The agent (root) polls the configured repos for queued Actions jobs that ask for this runner's label, mints a
just-in-time runner registration with the owner's GitHub App, boots one VM per job (a qcow2 overlay on tmpfs over a
prebuilt Ubuntu base image), hands the registration to the guest on a seed ISO, waits for the guest to power off and
deletes everything. Stdlib only. Design rules this file keeps:

  * The App private key is read only by `openssl dgst -sign` run by the root agent; python never holds it, it is never
    logged, copied, passed through env, put in a seed or shown to a job (the key file is root 0600; ci-check proves the
    job user and the VM user cannot open it).
  * Installation tokens are downscoped (`repositories` + `permissions` in the mint request), live in memory only and are
    cut from every log line and report row.
  * A job from a fork (or a pull_request_target run) is refused before anything is minted; the guest has a second layer.
  * The VM reaches the internet but not the LAN: qemu user-mode networking from the agent's namespace plus nftables rules
    matching the VM user's uid. If the rules cannot be installed the VM is not booted.
"""
import itertools, calendar, errno, fcntl, hashlib, ipaddress, json, math, os, pwd, re, secrets, shlex, shutil, signal, socket, stat
import subprocess, sys, tempfile, threading, time, urllib.error, urllib.parse, urllib.request
import npmcache
import admission
import winimage

POLL_S = 20
IDLE_GRACE_S = 90                 # a VM whose own job another runner took, and that has not started a job, is stopped after this
START_DEADLINE_S = 600            # no job started on the guest runner within this: kill the VM
SAFE_BASE_LABELS = ("self-hosted", "linux", "x64")
WIN_BASE_LABELS = ("self-hosted", "windows", "x64")          # a Windows job asks for these plus the runner's label
# Windows guest (agent/winimage.py). RAM and vCPUs are their own settings; the overlay is tmpfs, so what the guest writes
# (a .NET build plus the NuGet cache is a few GB) is RAM too: admission counts VM RAM + WIN_OVERLAY_GB before it starts one.
WIN_VM_MEM_GB, WIN_VM_CPUS = 6, 4
WIN_OVERLAY_GB = 6                # most a Windows job may write to its overlay on /run/ci (the VM is stopped past it)
WIN_DISK_GB = 64                  # virtual size of the Windows image and of every overlay of it
WIN_IMAGE_MAX_AGE_S = 150 * 86400 # the eval expires after 180 days: rebuilt well before
WIN_IMAGE_KEEP = 1                # a Windows image is big; the newest one only (a new one is published before the old is pruned)
WIN_BUILD_TMP_GB = 1              # free /run/ci a Windows build needs: CD, serial log, empty qcow2 (the disk is on the share)
WIN_BUILD_SHARE_GB = 48           # free images share it needs: the install disk (~20 GB) while it runs plus its published copy
WIN_BUILD_TIMEOUT_S = 7200        # Windows Setup plus provisioning
WIN_BUILD_STALL_S = 1500          # neither the install disk nor the serial log grew this long: the build is stuck
WIN_ISO_FILE = "win-install.iso"  # the eval ISO, cached in the agent's own images folder (6 GB: never on the tmpfs)
FORK_EVENTS = ("pull_request", "pull_request_review", "pull_request_review_comment", "workflow_run")
REFUSED_EVENTS = ("pull_request_target", "workflow_run")     # workflow_run: its head_repository is the base repo even
                                                              # when a fork triggered it, so the poller cannot tell: never run
ATTEMPTS_MAX = 3                  # failed VMs per job when GitHub still shows it queued after our VM ended
LAUNCHES_MAX = 10                 # VMs per job in total; a VM refunded because it ran another job does not count
SIBLING_REFUNDS_MAX = 256         # refunds per job for VMs that ran a matrix sibling when the run's job count is unknown
BOUNCES_MAX = 200                 # such refunded VMs per repo per hour; past it CI pauses for that repo until the hour is up.
                                  # A repo-scoped JIT VM that bounced still ran a queued job of the same repo, so in a burst
                                  # nearly every VM bounces: 30 paused a 40-run burst for an hour. 200 is above any real hourly throughput.
HEARTBEAT_S = 600                 # a running / queued row is posted again this often (the dashboard drops a silent row as stale)
BOUNCE_WINDOW_S = 3600
GONE_TICKS = 3                    # an image file missing on this many ticks in a row is treated as gone (rebuilt); one
                                  # unreadable (EIO, EACCES, EMFILE) this many ticks in a row is passed over for an older one
TROUBLE_FILE = "image-trouble.json"   # state dir: those streaks, so a restart neither resets nor inflates them
BOUNCE_FILE = "bounces.json"          # state dir: the bounce times and pauses per repo
RESTART_TICK_S = 0.9 * POLL_S     # after a restart a streak's first look counts as a new tick only this long after the
                                  # last counted one (its stamp is kept in the state dir; one in the future counts as now)
FLAP_WINDOW_S = 3600              # an image that starts being unreadable again this soon after it ended: no new line;
                                  # one ci_image_flapping line per window with the count instead
DELETE_BACKOFF_S = (2, 4, 8, 16, 30, 30, 30)    # runner DELETE answers 422 while GitHub thinks the job still runs (~2 min)
RUNNER_SWEEP_S = 3600
IMG_SUBDIR = "dispatch-cpu-runner-ci"           # the agent's own folder on the images share (a fresh -<hex> name if taken)
IMG_DIR_RE = re.compile(r"dispatch-cpu-runner-ci(-[0-9a-f]{8})?")
IMG_NAME_RE = re.compile(r"(base|win)-\d{8}T\d{6}Z\.qcow2")
SWEEP_NAME_RE = re.compile(r"(job|build)-[0-9A-Za-z]+(-[0-9a-f]{8})?")
HANDLED_MAX = 2000
RUNNER_NAME_PREFIX = "unraid-ci-"
VM_MAC = "52:54:00:12:34:56"
BASE_DISK_GB = 10                 # virtual size of the base image; each job's overlay is grown to ci_vm_disk_gb (>= this)
DISK_SLACK = 256 << 20            # per VM on /run/ci beyond the guest disk: qcow2 metadata, seed, serial log, qemu.err
SERIAL_CAP = 64 << 20             # a guest that writes more serial output than this is stopped
# With a disk reserve below the guest disk, a nearly full /run/ci is expected. Guest disks use werror=report, so guests
# get EIO well before the 16 MiB floor; at this much free space ONE VM (the biggest over its reserve) is stopped for the rest.
OVERCOMMIT_HEADROOM = 1 << 30
PEAKS_FILE, BUMPED_FILE = "vm-peaks.json", "bumped.json"
# run states whose jobs may be queued: a run that waited on its concurrency group can stay "pending" with its jobs queued
LIVE_RUN = ("queued", "in_progress", "pending")
HOSTED_FILE = "hosted-rows.json"  # state dir: GitHub-hosted rows posted as queued/running, so one that ends across a restart is cleared
MONITOR_S = 5                     # the overload loop
BUMP_GAP_S = 60                   # at most one VM stopped for memory per this
RERUNS_MAX = 2                    # automatic re-runs per workflow run
RERUN_RETRY_S = 3600              # after a 403
TMPFS_FLOOR = 16 << 20            # /run/ci this close to full: stop the VM as failed instead of letting it pause
FDSET = {"base": 1, "disk": 2, "seed": 3, "serial": 4, "install": 5, "screen": 6}      # qemu -add-fd sets: qemu never opens an image by path
IMAGE_KEEP = 2
IMAGE_MAX_AGE_S = 7 * 86400
RUNNER_STALE_S = 21 * 86400

# Pinned inputs of the base image build. Bump together; the runner tarball and the Ubuntu image are sha256-checked.
UBUNTU_RELEASE = "release-20261017"
UBUNTU_BASE = "https://cloud-images.ubuntu.com/releases/noble/"
UBUNTU_IMG = "ubuntu-24.04-server-cloudimg-amd64.img"
RUNNER_VERSION = "2.338.2"
RUNNER_SHA256 = "baebf204307bac6193480852732f0aba2ae97b6c5597c244f4d5558390147c40"
DOCKER_KEY_FPR = "9DC858229FC7DD38854AE2D88D81803C0EBFCD88"

BLOCK_V4 = ("0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12",
            "192.168.0.0/16", "224.0.0.0/3")
BLOCK_V6 = ("::1/128", "::ffff:0.0.0.0/96", "64:ff9b::/96", "fc00::/7", "fe80::/10", "fec0::/10", "ff00::/8")
NFT_TABLE = "ci_vm"

_SECRET_RE = re.compile(
    r"(gh[pousr]_[A-Za-z0-9_]{16,}|github_pat_[A-Za-z0-9_]{20,}"
    r"|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}(\.[A-Za-z0-9_-]*)?"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(-----END [A-Z ]*PRIVATE KEY-----|$)"
    r"|(?i:(token|secret|password|jitconfig|authorization|bearer)[\"'\s:=]+)[A-Za-z0-9+/=_.-]{16,}"
    r"|[A-Za-z0-9+/_-]{60,}={0,2})")


def scrub(text, cap=4000):
    """Cut anything token-shaped (installation tokens, JWTs, PEM blocks, long base64 such as a JIT config)."""
    return _SECRET_RE.sub("[cut]", str(text))[:cap]


def scrub_kw(kw):
    return {k: (scrub(v, 600) if isinstance(v, str) else v) for k, v in kw.items()}


def b64u(data):
    import base64
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def parse_iso(s):
    try:
        return calendar.timegm(time.strptime(s, "%Y-%m-%dT%H:%M:%SZ"))
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------------------------------------ configuration
def _env(name, default=None):
    v = os.environ.get(name)
    return default if v is None or v == "" else v


REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}/[A-Za-z0-9._-]{1,100}$")
LABEL_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,30}$")
PRIORITY_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]{0,99}/[A-Za-z0-9._-]{1,100})@([0-9a-f]{7,40})$")
PRIORITY_MAX = 20
REMOTE_KEYS = {"ci_max_vms": ("CPU_RUNNER_CI_MAX_VMS", int, 0, 1024), "ci_vm_cpus": ("CPU_RUNNER_CI_VM_CPUS", int, 0, 64),
               "ci_vm_mem_gb": ("CPU_RUNNER_CI_VM_MEM_GB", int, 0, 256),
               "ci_win_vm_cpus": ("CPU_RUNNER_CI_WIN_VM_CPUS", int, 1, 64),
               "ci_win_vm_mem_gb": ("CPU_RUNNER_CI_WIN_VM_MEM_GB", int, 2, 256),
               "ci_mem_share": ("CPU_RUNNER_CI_MEM_SHARE", float, 0.1, 0.9),
               "ci_min_idle_cores": ("CPU_RUNNER_CI_MIN_IDLE_CORES", float, 0, 1024),
               "ci_cpu_psi_max": ("CPU_RUNNER_CI_CPU_PSI_MAX", float, 0.1, 100),
               "ci_mem_psi_max": ("CPU_RUNNER_CI_MEM_PSI_MAX", float, 0.1, 100),
               "ci_vm_disk_gb": ("CPU_RUNNER_CI_VM_DISK_GB", int, BASE_DISK_GB, 500),
               "ci_vm_disk_reserve_gb": ("CPU_RUNNER_CI_VM_DISK_RESERVE_GB", int, 0, 500),
               "ci_job_timeout_min": ("CPU_RUNNER_CI_JOB_TIMEOUT_MIN", int, 5, 720)}


class CiCfg:
    """CI settings: queue-served tunables (ci_*; an env var of the same name in caps wins) plus fixed env wiring."""

    def __init__(self, cache_dir="/cache", state_dir="/state"):
        self.repos = []
        self.priority = []                 # "owner/repo@<sha prefix>", front = run first (queue key ci_priority)
        self.max_vms, self.timeout_min, self.label = 1, 180, "unraid"
        # 0 = auto: vCPUs = online CPUs - 1 (a cap when set), guest RAM from what finished VMs really used (agent/admission.py)
        self.vm_cpus, self.vm_mem_gb = 0, 0
        self.win_vm_cpus, self.win_vm_mem_gb = WIN_VM_CPUS, WIN_VM_MEM_GB      # Windows guests: fixed sizes, not measured
        self.scale = "auto"                # "fixed" = start a VM whenever fewer than max_vms run (the old behaviour)
        self.mem_share, self.min_idle_cores = 0.5, admission.MIN_IDLE_CORES
        self.cpu_psi_max, self.mem_psi_max = 20.0, 5.0
        self.vm_disk_gb = 20
        self.vm_disk_reserve_gb = 0        # 0 = reserve the whole guest disk per VM (see disk_reserve_gb)
        self.key = _env("CPU_RUNNER_CI_KEY", "/run/ci-app/app.pem")
        self.app_id = _env("CPU_RUNNER_CI_APP_ID", "")
        self.installation_id = _env("CPU_RUNNER_CI_INSTALLATION_ID", "")
        self.api = (_env("CPU_RUNNER_CI_API", "https://api.github.com")).rstrip("/")
        self.tmp = _env("CPU_RUNNER_CI_TMP", "/run/ci")
        # Base images live on their own mount (an owner-set array share), NEVER under the job user's cache. Nothing on it is
        # trusted: the sha256 manifest is in the agent's root-only state dir, the image is verified through the fd that is
        # then handed to qemu, and the agent only uses a folder there that it created itself (see open_img_dir).
        self.img_root = _env("CPU_RUNNER_CI_IMAGES", "/ci-images")
        self.state_dir = os.path.join(state_dir, "ci")
        # Extra destinations the VM may not reach (CIDRs or host names resolved at every rule install, e.g. the owner's own
        # dynamic-DNS name for the home WAN address: hairpin NAT would otherwise make the VM look local to forwarded services).
        self.block_extra = [x.strip() for x in (_env("CPU_RUNNER_CI_BLOCK_EXTRA", "") or "").split(",") if x.strip()]
        self.manifest = os.path.join(self.state_dir, "manifest.json")
        self.delete_backoff = DELETE_BACKOFF_S
        self.vm_user = _env("CPU_RUNNER_CI_USER", "civm")
        self.job_user = _env("CPU_RUNNER_JOB_USER", "runner")
        self.qemu = _env("CPU_RUNNER_CI_QEMU", "qemu-system-x86_64")
        self.tick_s = float(_env("CPU_RUNNER_CI_TICK_S", 1.0))
        self.runner_poll_s = float(_env("CPU_RUNNER_CI_RUNNER_POLL_S", 15.0))
        self.start_deadline_s = float(_env("CPU_RUNNER_CI_START_DEADLINE_S", START_DEADLINE_S))
        self.build_timeout_s = float(_env("CPU_RUNNER_CI_BUILD_TIMEOUT_S", 2400))
        self.sandbox_flag = _env("CPU_RUNNER_CI_QEMU_SANDBOX", "on,obsolete=deny,elevateprivileges=deny,spawn=deny")
        self.release = _env("CPU_RUNNER_CI_IMAGE_RELEASE", UBUNTU_RELEASE)
        # Cancel a queued run nobody needs any more (PR closed or moved on, branch moved) instead of giving it a VM.
        # Shared npm registry cache (agent/npmcache.py): 127.0.0.1:port in the container, reached by guests as 10.0.2.2:port.
        # port 0 = off. The store is in the root-only state dir (never the job user's cache dir: it would be poisonable).
        self.npm_port = int(_env("CPU_RUNNER_CI_NPM_PORT", 4873))
        self.npm_cap_bytes = int(float(_env("CPU_RUNNER_CI_NPM_CACHE_GB", 10)) * (1 << 30))
        self.npm_dir = os.path.join(self.state_dir, "npm")
        self.skip_superseded = str(_env("CPU_RUNNER_CI_SKIP_SUPERSEDED", "1")).strip().lower() not in ("0", "off", "no", "false")
        self.apply_remote({})

    def apply_remote(self, conf):
        """Take the queue's ci_* tunables; bad values are ignored, an env var of the same name wins. Returns what changed."""
        applied = {}
        if not isinstance(conf, dict):
            return applied
        env_repos, env_label = _env("CPU_RUNNER_CI_REPOS"), _env("CPU_RUNNER_CI_LABEL")
        repos = [r.strip() for r in env_repos.split(",")] if env_repos is not None else conf.get("ci_repos")
        if isinstance(repos, list):
            good = [r.strip() for r in repos if isinstance(r, str) and REPO_RE.match(r.strip())]
            if good != self.repos:
                self.repos = good
                applied["ci_repos"] = good
        prio = conf.get("ci_priority")
        if isinstance(prio, list):
            good = [x.strip().lower() for x in prio if isinstance(x, str) and PRIORITY_RE.match(x.strip().lower())][:PRIORITY_MAX]
            if good != self.priority:
                self.priority = good
                applied["ci_priority"] = good
        label = env_label if env_label is not None else conf.get("ci_label")
        if isinstance(label, str) and LABEL_RE.match(label.strip().lower()) and label.strip().lower() != self.label:
            self.label = label.strip().lower()
            applied["ci_label"] = self.label
        attr = {"ci_max_vms": "max_vms", "ci_vm_cpus": "vm_cpus", "ci_vm_mem_gb": "vm_mem_gb",
                "ci_win_vm_cpus": "win_vm_cpus", "ci_win_vm_mem_gb": "win_vm_mem_gb",
                "ci_job_timeout_min": "timeout_min", "ci_vm_disk_gb": "vm_disk_gb",
                "ci_vm_disk_reserve_gb": "vm_disk_reserve_gb", "ci_mem_share": "mem_share",
                "ci_min_idle_cores": "min_idle_cores", "ci_cpu_psi_max": "cpu_psi_max", "ci_mem_psi_max": "mem_psi_max"}
        scale = _env("CPU_RUNNER_CI_SCALE") if _env("CPU_RUNNER_CI_SCALE") is not None else conf.get("ci_scale")
        if isinstance(scale, str) and scale.strip().lower() in ("auto", "fixed") and scale.strip().lower() != self.scale:
            self.scale = scale.strip().lower()
            applied["ci_scale"] = self.scale
        for key, (envname, cast, lo, hi) in REMOTE_KEYS.items():
            if _env(envname) is not None:
                try:
                    setattr(self, attr[key], min(hi, max(lo, cast(_env(envname)))))
                except (ValueError, OverflowError):
                    pass
                continue
            if key in conf:
                try:
                    if isinstance(conf[key], bool):
                        continue
                    v = min(hi, max(lo, cast(conf[key])))
                    if v != v:                   # NaN
                        continue
                except (TypeError, ValueError, OverflowError):
                    continue
                if v != getattr(self, attr[key]):
                    setattr(self, attr[key], v)
                    applied[key] = v
        return applied

    @property
    def img_dir(self):
        """Path of the agent's own images folder (for messages; every access goes through open_img_dir's fd)."""
        return os.path.join(self.img_root, manifest_dir(self))

    @property
    def wired(self):
        return bool(self.app_id and self.installation_id and os.path.exists(self.key))

    @property
    def labels(self):
        return list(SAFE_BASE_LABELS) + [self.label]

    def labels_for(self, guest):
        """Labels of the JIT runner minted for a job of this guest OS ("linux" or "windows")."""
        return list(WIN_BASE_LABELS if guest == "windows" else SAFE_BASE_LABELS) + [self.label]


# ------------------------------------------------------------------------------------------ job classification
# the per-job label a workflow may add: job-<run_id>-<run_attempt>-<job key>-<matrix index>. GitHub gives a job only to a
# runner whose labels cover all of its labels, so a VM minted with this label can run that one job and no other.
# The tail after run_id/attempt is only checked for safe characters: a context that comes out empty must not strand a job.
JOB_LABEL_RE = re.compile(r"job-[0-9]{1,20}-[0-9]{1,6}-[a-z0-9_-]{1,80}")


def job_guest(labels):
    """"windows" when the job asks for the windows label, "linux" otherwise, None when it asks for both (ambiguous)."""
    ls = {str(x).lower() for x in (labels or [])}
    return None if {"windows", "linux"} <= ls else ("windows" if "windows" in ls else "linux")


def job_label(labels, label):
    """The one per-job label of a job that is ours (as GitHub spelled it), or None. Call after labels_ours."""
    base = set(WIN_BASE_LABELS if job_guest(labels) == "windows" else SAFE_BASE_LABELS)
    extra = [str(x) for x in (labels or []) if str(x).lower() not in base | {label}]
    return extra[0] if len(extra) == 1 and JOB_LABEL_RE.fullmatch(extra[0].lower()) else None


def labels_ours(labels, label):
    """A job is ours only if it asks for `label` and every label is one of self-hosted/linux/x64/<label> (a Windows job:
    self-hosted/windows/x64/<label>), plus at most one well-formed per-job label (JOB_LABEL_RE). One that asks for both
    linux and windows is nobody's."""
    guest = job_guest(labels)
    if guest is None:
        return False
    ls = {str(x).lower() for x in (labels or [])}
    extra = ls - (set(WIN_BASE_LABELS if guest == "windows" else SAFE_BASE_LABELS) | {label})
    return label in ls and (not extra or (len(extra) == 1 and JOB_LABEL_RE.fullmatch(next(iter(extra))) is not None))


def run_refusal(repo, run):
    """Why a run must never reach this runner (None = fine): pull_request_target, or any code from a fork."""
    ev = str(run.get("event") or "")
    if ev in REFUSED_EVENTS:
        return "event %s is never run here" % ev
    hr = (run.get("head_repository") or {}).get("full_name") or ""
    if hr:
        if hr.lower() != repo.lower():
            return "head repository %s is not %s (fork)" % (hr, repo)
    elif ev in FORK_EVENTS:
        return "event %s without a head repository (fork or deleted)" % ev
    for pr in run.get("pull_requests") or []:
        try:
            if pr["head"]["repo"]["id"] != pr["base"]["repo"]["id"]:
                return "pull request head repository differs from its base (fork)"
        except (KeyError, TypeError):
            return "pull request with an unreadable head repository"
    return None


# --------------------------------------------------------------------------------------------- GitHub client
class GhError(Exception):
    def __init__(self, status, msg):
        Exception.__init__(self, "HTTP %s: %s" % (status, msg))
        self.status, self.msg = status, msg


def default_http(method, url, headers, data, timeout=30):
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read()


def openssl_signer(key_path):
    """RS256 signer: only openssl (run by the root agent) reads the key; python never sees it."""
    def sign(data):
        r = subprocess.run(["openssl", "dgst", "-sha256", "-sign", key_path], input=data, capture_output=True, timeout=20)
        if r.returncode != 0 or not r.stdout:
            raise GhError(0, "cannot sign with the App key (openssl exit %d)" % r.returncode)
        return r.stdout
    return sign


class GitHub:
    def __init__(self, cfg, http=None, signer=None, clock=time.time):
        self.cfg, self.clock = cfg, clock
        self.http = http or default_http
        self.signer = signer or openssl_signer(cfg.key)
        self._tok = {}                    # (repo, permissions) -> (token, expires_epoch): memory only
        self._lock = threading.Lock()

    def jwt(self):
        now = int(self.clock())
        head = b64u(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
        body = b64u(json.dumps({"iat": now - 60, "exp": now + 540, "iss": str(self.cfg.app_id)}, separators=(",", ":")).encode())
        signing = ("%s.%s" % (head, body)).encode()
        return "%s.%s" % (signing.decode(), b64u(self.signer(signing)))

    def _do(self, method, path, bearer, body=None, etag=None):
        url = path if path.startswith("http") else self.cfg.api + path
        h = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
             "User-Agent": "dispatch-cpu-runner-ci"}
        if bearer:
            h["Authorization"] = "Bearer " + bearer
        if etag:
            h["If-None-Match"] = etag
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        try:
            st, hd, raw = self.http(method, url, h, data)
        except GhError:
            raise
        except Exception as e:                     # network error
            raise GhError(0, "request failed (%s)" % type(e).__name__)
        parsed = None
        if raw:
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = None
        return st, hd, parsed

    def token(self, repo, perms):
        """An installation token for ONE repo with ONLY `perms` (cached in memory until shortly before it expires)."""
        key = (repo, json.dumps(perms, sort_keys=True))
        with self._lock:
            hit = self._tok.get(key)
            if hit and hit[1] - self.clock() > 120:
                return hit[0]
        st, _, d = self._do("POST", "/app/installations/%s/access_tokens" % self.cfg.installation_id, self.jwt(),
                            {"repositories": [repo.split("/", 1)[1]], "permissions": perms})
        if st != 201 or not isinstance(d, dict) or not d.get("token"):
            raise GhError(st, ((d or {}).get("message") if isinstance(d, dict) else "") or "token request refused")
        exp = parse_iso(d.get("expires_at")) or (self.clock() + 3000)
        with self._lock:
            self._tok[key] = (d["token"], exp)
        return d["token"]

    def forget(self, repo=None):
        with self._lock:
            for k in [k for k in self._tok if repo is None or k[0] == repo]:
                del self._tok[k]

    def get(self, repo, perms, path, etag=None):
        """GET with a downscoped token -> (status, headers, json). One retry with a fresh token on 401."""
        for attempt in (0, 1):
            tok = self.token(repo, perms)
            st, hd, d = self._do("GET", path, tok, etag=etag)
            if st == 401 and attempt == 0:
                self.forget(repo)
                continue
            return st, hd, d

    def call(self, repo, perms, method, path, body=None):
        for attempt in (0, 1):
            tok = self.token(repo, perms)
            st, hd, d = self._do(method, path, tok, body)
            if st == 401 and attempt == 0:
                self.forget(repo)
                continue
            return st, hd, d

    def jit(self, repo, name, labels):
        """generate-jitconfig -> (runner_id, encoded_jit_config). The config is returned to the caller only."""
        st, _, d = self.call(repo, {"administration": "write"}, "POST", "/repos/%s/actions/runners/generate-jitconfig" % repo,
                             {"name": name, "runner_group_id": 1, "labels": list(labels), "work_folder": "_work"})
        if st != 201 or not isinstance(d, dict) or not d.get("encoded_jit_config"):
            raise GhError(st, ((d or {}).get("message") if isinstance(d, dict) else "") or "jit config refused")
        return int((d.get("runner") or {}).get("id")), d["encoded_jit_config"]

    def runner(self, repo, rid):
        """-> runner dict, or None when it no longer exists (an ephemeral runner leaves after its job)."""
        st, _, d = self.call(repo, {"administration": "write"}, "GET", "/repos/%s/actions/runners/%d" % (repo, rid))
        if st == 404:
            return None
        if st != 200 or not isinstance(d, dict):
            raise GhError(st, "runner lookup refused")
        return d

    def delete_runner(self, repo, rid):
        st, _, _ = self.call(repo, {"administration": "write"}, "DELETE", "/repos/%s/actions/runners/%d" % (repo, rid))
        if st not in (204, 404):
            raise GhError(st, "runner delete refused")

    def list_runners(self, repo):
        st, _, d = self.call(repo, {"administration": "write"}, "GET", "/repos/%s/actions/runners?per_page=100" % repo)
        if st != 200 or not isinstance(d, dict):
            raise GhError(st, "runner list refused")
        return d.get("runners") or []

    def job_on_runner(self, repo, runner_name):
        """-> (run, job) of the in-progress job that runs on the runner of that name, or None (not found yet)."""
        perms = {"actions": "read"}
        st, _, d = self.get(repo, perms, "/repos/%s/actions/runs?status=in_progress&per_page=30" % repo)
        if st != 200 or not isinstance(d, dict):
            raise GhError(st, "run list refused")
        for run in d.get("workflow_runs") or []:
            st, _, jd = self.get(repo, perms, "/repos/%s/actions/runs/%d/jobs?filter=latest&per_page=100" % (repo, run["id"]))
            if st != 200 or not isinstance(jd, dict):
                raise GhError(st, "job list refused")
            for j in jd.get("jobs") or []:
                # a relaunch for the same job reuses the runner name: the earlier VM's finished job is not this one's
                if isinstance(j, dict) and j.get("runner_name") == runner_name and j.get("status") != "completed":
                    return run, j
        return None

    def job(self, repo, job_id):
        st, _, d = self.get(repo, {"actions": "read"}, "/repos/%s/actions/jobs/%d" % (repo, job_id))
        if st != 200 or not isinstance(d, dict):
            raise GhError(st, "job lookup refused")
        return d

    def public(self, path):
        """Unauthenticated read of public data (latest runner release)."""
        st, _, d = self._do("GET", path, None)
        if st != 200:
            raise GhError(st, "public lookup refused")
        return d


# ------------------------------------------------------------------------------------------------- state
class Handled:
    """Job ids already handled (started, refused or failed): a bounded list persisted in the state dir."""

    def __init__(self, state_dir, clock=time.time, log=None):
        self.path = os.path.join(state_dir, "handled.json")
        self.clock = clock
        self.ids = {}
        try:
            with open(self.path) as f:
                self.ids = {int(k): float(v) for k, v in json.load(f).items()}
        except Exception as e:                  # missing, or junk of any kind: start empty, never stop the runner
            self.ids = {}
            if log is not None and not (isinstance(e, OSError) and e.errno == errno.ENOENT):
                log("ci_state_unreadable", file="handled.json", error=type(e).__name__, hint="treated as empty")
        self.mem = set()
        self.lock = threading.Lock()

    def has(self, job_id):
        return job_id in self.ids or job_id in self.mem

    def add(self, job_id, persist=True):
        """persist=False: remembered until a restart only (a launched job: after a restart it is relaunched if GitHub
        still shows it queued; refusals are persisted)."""
        if not persist:
            with self.lock:
                self.mem.add(job_id)
                if len(self.mem) > HANDLED_MAX:
                    self.mem.clear()
                    self.mem.add(job_id)
            return
        with self.lock:
            self.ids[job_id] = self.clock()
            if len(self.ids) > HANDLED_MAX:
                for k, _ in sorted(self.ids.items(), key=lambda kv: kv[1])[:len(self.ids) - HANDLED_MAX]:
                    del self.ids[k]
            self._save()

    def discard(self, job_id):
        with self.lock:
            self.mem.discard(job_id)
            if self.ids.pop(job_id, None) is not None:
                self._save()

    def _save(self):
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump({str(k): v for k, v in self.ids.items()}, f)
            os.replace(tmp, self.path)
        except OSError:
            pass


# ------------------------------------------------------------------------------------------ pure builders
def block_sets(extra=()):
    """(v4, v6) destination lists the VM may not reach: the fixed private/special ranges plus `extra` (ip_network objects,
    e.g. the owner's WAN address), merged so nft never sees overlapping elements."""
    v4, v6 = list(BLOCK_V4), list(BLOCK_V6)
    ex4 = [n for n in extra if n.version == 4]
    ex6 = [n for n in extra if n.version == 6]
    if ex4:
        v4 = [str(n) for n in ipaddress.collapse_addresses([ipaddress.ip_network(x) for x in BLOCK_V4] + ex4)]
    if ex6:
        v6 = [str(n) for n in ipaddress.collapse_addresses([ipaddress.ip_network(x) for x in BLOCK_V6] + ex6)]
    return v4, v6


def nft_ruleset(vm_uid, resolvers, extra=(), npm_port=None):
    """nftables script (one atomic transaction): packets created by the VM user's uid may not reach private, shared,
    link-local, loopback or multicast space (nor `extra`), except DNS (port 53, udp and tcp) to the container's own
    resolvers. Everything else passes. A loopback resolver (Docker's embedded 127.0.0.11) is DNATed to a random port before
    this hook, so it is matched on the port the guest asked for (`ct original proto-dst`), still port 53 only.
    With `npm_port`, one more accept: tcp to 127.0.0.1 on that port only (the npm cache; QEMU user-net maps 10.0.2.2 to it)."""
    v4 = [str(r) for r in resolvers if isinstance(r, ipaddress.IPv4Address) and not r.is_loopback]
    v6 = [str(r) for r in resolvers if isinstance(r, ipaddress.IPv6Address)]
    lo = [str(r) for r in resolvers if isinstance(r, ipaddress.IPv4Address) and r.is_loopback]
    b4, b6 = block_sets(extra)
    rules = []
    if v4:
        rules.append("ip daddr { %s } udp dport 53 accept" % ", ".join(v4))
        rules.append("ip daddr { %s } tcp dport 53 accept" % ", ".join(v4))
    if v6:
        rules.append("ip6 daddr { %s } udp dport 53 accept" % ", ".join(v6))
        rules.append("ip6 daddr { %s } tcp dport 53 accept" % ", ".join(v6))
    if lo:
        rules.append("ip daddr { %s } meta l4proto { tcp, udp } ct original proto-dst 53 accept" % ", ".join(lo))
    if npm_port:
        rules.append("ip daddr 127.0.0.1 tcp dport %d accept" % int(npm_port))
    rules.append("ip daddr { %s } drop" % ", ".join(b4))
    rules.append("ip6 daddr { %s } drop" % ", ".join(b6))
    body = "\n    ".join(rules)
    return ("add table inet %(t)s\ndelete table inet %(t)s\n"
            "table inet %(t)s {\n  chain out {\n    type filter hook output priority 0; policy accept;\n"
            "    meta skuid %(uid)d jump vm\n  }\n  chain vm {\n    %(body)s\n  }\n}\n"
            % {"t": NFT_TABLE, "uid": int(vm_uid), "body": body})


def _nft_elems(right, version):
    """Address intervals [(lo, hi)] of one nft JSON right-hand side (a set, a single address, a prefix or a range); every
    element must be of IP `version`."""
    items = right["set"] if isinstance(right, dict) and "set" in right else [right]
    out = []
    for e in items:
        if isinstance(e, str):
            a = ipaddress.ip_address(e)
            lo, hi = a, a
        elif isinstance(e, dict) and set(e) == {"prefix"}:
            n = ipaddress.ip_network("%s/%d" % (e["prefix"]["addr"], e["prefix"]["len"]), strict=False)
            lo, hi = n.network_address, n.broadcast_address
        elif isinstance(e, dict) and set(e) == {"range"}:
            lo, hi = ipaddress.ip_address(e["range"][0]), ipaddress.ip_address(e["range"][1])
        else:
            raise ValueError("unknown set element")
        if lo.version != version or hi.version != version:
            raise ValueError("address family mismatch")
        out.append((int(lo), int(hi)))
    return out


def _covered(intervals, net):
    """True when every address of `net` lies inside the union of `intervals` (nft merges adjacent prefixes into ranges)."""
    n = ipaddress.ip_network(net)
    need_lo, need_hi = int(n.network_address), int(n.broadcast_address)
    pos = need_lo
    for lo, hi in sorted(intervals):
        if lo > pos:
            break
        pos = max(pos, hi + 1)
        if pos > need_hi:
            return True
    return pos > need_hi


def _eq(e):
    """(left, right) of a bare `==` match expression, else None."""
    if not isinstance(e, dict) or set(e) != {"match"} or not isinstance(e["match"], dict) or e["match"].get("op") != "==":
        return None
    return e["match"].get("left"), e["match"].get("right")


def _payload(left, proto, field):
    return left == {"payload": {"protocol": proto, "field": field}}


def _is53(v):
    return (v == 53 and not isinstance(v, bool)) or bool(re.fullmatch(r"0x0*35( \[invalid type\])?", str(v)))


def _dns_accept_ok(ex, resolvers):
    """One accept rule of chain vm, without its verdict: `ip|ip6 daddr <resolvers> udp|tcp dport 53`, or (a loopback
    resolver) `ip daddr <resolvers> meta l4proto {tcp, udp} ct original proto-dst 53`. Nothing else may be accepted."""
    lr = _eq(ex[0]) if ex else None
    if not lr:
        return False
    proto = "ip" if _payload(lr[0], "ip", "daddr") else "ip6" if _payload(lr[0], "ip6", "daddr") else None
    if proto is None:
        return False
    cls = ipaddress.IPv4Address if proto == "ip" else ipaddress.IPv6Address
    for lo, hi in _nft_elems(lr[1], 4 if proto == "ip" else 6):
        if lo != hi or cls(lo) not in resolvers:
            return False
    if len(ex) == 2:
        m = _eq(ex[1])
        return bool(m) and (_payload(m[0], "udp", "dport") or _payload(m[0], "tcp", "dport")) and _is53(m[1])
    if len(ex) == 3:
        m1, m2 = _eq(ex[1]), _eq(ex[2])
        if not m1 or not m2 or m1[0] != {"meta": {"key": "l4proto"}}:
            return False
        protos = m1[1]["set"] if isinstance(m1[1], dict) and set(m1[1]) == {"set"} else [m1[1]]
        return (bool(protos) and all(p in ("tcp", "udp", 6, 17) for p in protos)
                and m2[0] == {"ct": {"key": "proto-dst", "dir": "original"}} and _is53(m2[1]))
    return False


def _npm_accept_ok(ex, port):
    """The cache's accept, without its verdict: `ip daddr 127.0.0.1 tcp dport <port>`, a single address and a single port."""
    if len(ex) != 2 or not port:
        return False
    a, p = _eq(ex[0]), _eq(ex[1])
    return (bool(a) and _payload(a[0], "ip", "daddr") and a[1] == "127.0.0.1" and bool(p) and _payload(p[0], "tcp", "dport")
            and p[1] == int(port) and not isinstance(p[1], bool))


def nft_listing_ok(text, vm_uid, resolvers=(), extra=(), npm_port=None):
    """Check `nft -j list table inet ci_vm` for EXACTLY the shape nft_ruleset writes (nft may rewrite set elements, e.g.
    merge fe80::/10 + fec0::/10 + ff00::/8 into one range, so addresses are compared as intervals):
      * chains `out` (filter, hook output) and `vm` (no hook), nothing else;
      * `out` has one rule: `meta skuid == uid` then `jump vm`;
      * `vm` is: accepts of DNS to the given resolvers only (plus, when npm_port is set, exactly one accept of tcp to
        127.0.0.1 on that port, and no such accept otherwise), then `ip daddr {...} drop`, then `ip6 daddr {...} drop`, whose
        sets cover every blocked range. Any other match, verdict, statement or order is refused."""
    try:
        res = {ipaddress.ip_address(str(r)) for r in resolvers}
        items = json.loads(text)["nftables"]
        chains = {c["chain"]["name"]: c["chain"] for c in items if "chain" in c}
        if sorted(chains) != ["out", "vm"]:
            return False
        out = chains["out"]
        if out.get("type") != "filter" or out.get("hook") != "output" or "hook" in chains["vm"]:
            return False
        rules = [r["rule"] for r in items if "rule" in r]
        out_rules = [r.get("expr") or [] for r in rules if r.get("chain") == "out"]
        vm_rules = [r.get("expr") or [] for r in rules if r.get("chain") == "vm"]
        if len(out_rules) + len(vm_rules) != len(rules) or len(out_rules) != 1:
            return False
        ex = out_rules[0]
        if (len(ex) != 2 or _eq(ex[0]) != ({"meta": {"key": "skuid"}}, int(vm_uid)) or isinstance(_eq(ex[0])[1], bool)
                or ex[1] != {"jump": {"target": "vm"}}):
            return False
        i, npm_seen = 0, 0
        while i < len(vm_rules) and vm_rules[i] and vm_rules[i][-1] == {"accept": None}:
            if _npm_accept_ok(vm_rules[i][:-1], npm_port):
                npm_seen += 1
            elif not _dns_accept_ok(vm_rules[i][:-1], res):
                return False
            i += 1
        if npm_seen != (1 if npm_port else 0):
            return False
        drops = vm_rules[i:]
        if len(drops) != 2:
            return False
        cov = {}
        for proto, version, ex in (("ip", 4, drops[0]), ("ip6", 6, drops[1])):
            lr = _eq(ex[0]) if len(ex) == 2 else None
            if not lr or ex[1] != {"drop": None} or not _payload(lr[0], proto, "daddr"):
                return False
            cov[proto] = _nft_elems(lr[1], version)
        b4, b6 = block_sets(extra)
        return all(_covered(cov["ip"], n) for n in b4) and all(_covered(cov["ip6"], n) for n in b6)
    except (ValueError, KeyError, TypeError, AttributeError, IndexError):
        return False


def drop_prefix(ids, kvm_gid=None):
    """setpriv argv that becomes the VM user with only /dev/kvm's group and no capabilities (also used by the key check)."""
    uid, gid = ids
    return ["setpriv", "--reuid=%d" % uid, "--regid=%d" % gid, "--groups=%d" % (kvm_gid if kvm_gid is not None else gid),
            "--bounding-set=-all", "--inh-caps=-all", "--no-new-privs"]


def _blockdev(node):
    return ["-blockdev", json.dumps(node, separators=(",", ":"))]


def qemu_cmd_windows(cfg, fds, ids=None, cpus=None, mem_gb=None, kvm_gid=None, mac=VM_MAC, build=False):
    """qemu argv of a Windows VM; the same fd rules as qemu_cmd. Devices Windows has inbox drivers for, so no driver CD:
    AHCI disk and CD, e1000e NIC, a std VGA adapter (the desktop steps need a display adapter; `-display none` keeps it
    headless), COM1 on the serial log. fds as qemu_cmd; "seed" is the cidata CD of a job (the CIBUILD CD of a build) and a
    build adds "install", the Windows ISO. A job VM keeps -no-reboot; a build allows the reboots Windows Setup needs
    (the disk boots first, the installer CD only while the disk is still empty)."""
    cmd = drop_prefix(ids, kvm_gid) if ids is not None else []
    cmd += [cfg.qemu, "-enable-kvm", "-machine", "q35,accel=kvm", "-cpu", "host,hv_relaxed,hv_vapic,hv_spinlocks=0x1fff,hv_time",
            "-smp", str(cpus or cfg.win_vm_cpus), "-m", "%dG" % (mem_gb or cfg.win_vm_mem_gb),
            "-nodefaults", "-no-user-config", "-display", "none", "-device", "VGA,vgamem_mb=64"]
    if build and fds.get("monitor") is not None:      # the agent presses a key for the installer's "press any key" prompt
        cmd += ["-chardev", "socket,id=mon0,fd=%d" % fds["monitor"], "-mon", "chardev=mon0,mode=readline"]
    else:
        cmd += ["-monitor", "none"]
    if not build:
        cmd += ["-no-reboot"]
    for name in ("base", "disk", "seed", "serial", "install", "screen"):
        if fds.get(name) is not None:
            cmd += ["-add-fd", "fd=%d,set=%d,opaque=%s" % (fds[name], FDSET[name], name)]
    backing = None
    if fds.get("base") is not None:
        cmd += _blockdev({"driver": "file", "node-name": "basefile", "filename": "/dev/fdset/%d" % FDSET["base"],
                          "read-only": True})
        cmd += _blockdev({"driver": "qcow2", "node-name": "base", "file": "basefile", "read-only": True, "backing": None})
        backing = "base"
    cmd += _blockdev({"driver": "file", "node-name": "rootfile", "filename": "/dev/fdset/%d" % FDSET["disk"],
                      "discard": "unmap"})
    cmd += _blockdev({"driver": "qcow2", "node-name": "root", "file": "rootfile", "backing": backing, "discard": "unmap"})
    cmd += ["-device", "ich9-ahci,id=ahci", "-device", "ide-hd,drive=root,bus=ahci.0,bootindex=0,werror=report,rerror=report"]
    cds = [("seed", 1, None)] + ([("install", 2, 1)] if fds.get("install") is not None else [])
    for name, unit, boot in cds:
        cmd += _blockdev({"driver": "file", "node-name": name + "file", "filename": "/dev/fdset/%d" % FDSET[name],
                          "read-only": True})
        cmd += _blockdev({"driver": "raw", "node-name": name, "file": name + "file", "read-only": True})
        cmd += ["-device", "ide-cd,drive=%s,bus=ahci.%d%s" % (name, unit, ",bootindex=%d" % boot if boot is not None else "")]
    cmd += ["-chardev", "file,id=ser0,path=/dev/fdset/%d" % FDSET["serial"], "-serial", "chardev:ser0",
            "-netdev", "user,id=n0,ipv6=off", "-device", "e1000e,netdev=n0,mac=%s" % mac]
    if cfg.sandbox_flag and cfg.sandbox_flag != "off":
        cmd += ["-sandbox", cfg.sandbox_flag]
    return cmd


def qemu_cmd(cfg, fds, ids=None, cpus=None, mem_gb=None, kvm_gid=None, mac=VM_MAC, balloon=False, guest="linux", build=False):
    """qemu argv for one VM, wrapped by setpriv when root: the VM user with the /dev/kvm group, no capabilities.

    Every file reaches qemu as an fd the root agent opened (`-add-fd`, /dev/fdset/N), never as a path: fds = {"base": the
    verified base image (read-only; None for an image build), "disk": the overlay (or the image being built), "seed": the
    seed ISO, "serial": the serial log}. The overlay's backing is the explicit "base" node, so the backing name written in
    the overlay is never opened either. Disk errors (a full tmpfs) are reported to the guest instead of pausing the VM.
    No host shares (no virtfs/9p), no USB, no display; user-mode networking only. guest="windows": qemu_cmd_windows."""
    if guest == "windows":
        return qemu_cmd_windows(cfg, fds, ids, cpus, mem_gb, kvm_gid, mac, build)
    cmd = drop_prefix(ids, kvm_gid) if ids is not None else []
    cmd += [cfg.qemu, "-enable-kvm", "-machine", "q35,accel=kvm", "-cpu", "host",
            "-smp", str(cpus or cfg.vm_cpus or max(2, (os.cpu_count() or 2) - 1)), "-m", "%dG" % (mem_gb or cfg.vm_mem_gb or 4),
            "-nodefaults", "-no-user-config", "-display", "none", "-monitor", "none", "-no-reboot"]
    for name in ("base", "disk", "seed", "serial"):
        if fds.get(name) is not None:
            cmd += ["-add-fd", "fd=%d,set=%d,opaque=%s" % (fds[name], FDSET[name], name)]
    backing = None
    if fds.get("base") is not None:
        cmd += _blockdev({"driver": "file", "node-name": "basefile", "filename": "/dev/fdset/%d" % FDSET["base"],
                          "read-only": True})
        cmd += _blockdev({"driver": "qcow2", "node-name": "base", "file": "basefile", "read-only": True, "backing": None})
        backing = "base"
    cmd += _blockdev({"driver": "file", "node-name": "rootfile", "filename": "/dev/fdset/%d" % FDSET["disk"],
                      "discard": "unmap"})
    cmd += _blockdev({"driver": "qcow2", "node-name": "root", "file": "rootfile", "backing": backing, "discard": "unmap"})
    cmd += ["-device", "virtio-blk-pci,drive=root,bootindex=0,werror=report,rerror=report"]
    cmd += _blockdev({"driver": "file", "node-name": "seedfile", "filename": "/dev/fdset/%d" % FDSET["seed"],
                      "read-only": True})
    cmd += _blockdev({"driver": "raw", "node-name": "seed", "file": "seedfile", "read-only": True})
    cmd += ["-device", "virtio-blk-pci,drive=seed,serial=cijob",
            "-chardev", "file,id=ser0,path=/dev/fdset/%d" % FDSET["serial"], "-serial", "chardev:ser0",
            "-netdev", "user,id=n0,ipv6=off", "-device", "virtio-net-pci,netdev=n0,mac=%s" % mac,
            "-object", "rng-random,id=rng0,filename=/dev/urandom", "-device", "virtio-rng-pci,rng=rng0"]
    if balloon:                      # RAM the guest frees goes back to the host (only when this qemu can report free pages)
        cmd += ["-device", "virtio-balloon-pci,free-page-reporting=on"]
    if cfg.sandbox_flag and cfg.sandbox_flag != "off":
        cmd += ["-sandbox", cfg.sandbox_flag]
    return cmd


def seed_files(jit, instance, repo="", npm_registry=None, guest="linux"):
    """Files of the NoCloud seed ISO. The JIT config is in `jit` only; `expect` names the repo the VM was booted for (not
    secret; the guest's job-started hook refuses any other repo, a fork's code and pull_request_target). user-data is empty
    (the base image's own unit reads `jit`, cloud-init is disabled in the base image)."""
    if guest == "windows":              # the logon task reads jit and expect; no cloud-init, no npm cache
        return {"jit": jit, "expect": json.dumps({"repo": repo})}
    files = {"meta-data": "instance-id: %s\nlocal-hostname: ci\n" % instance, "user-data": "#cloud-config\n{}\n",
             "jit": jit, "expect": json.dumps({"repo": repo})}
    if npm_registry:                    # only when the host's npm cache answered at launch; absent = the public registry
        files["npm-registry"] = npm_registry
    return files


def container_cpus(read=None):
    """CPUs the container may use (cgroup v2 cpu.max), else the host count."""
    read = read or (lambda p: open(p).read())
    try:
        quota, period = read("/sys/fs/cgroup/cpu.max").split()[:2]
        if quota != "max":
            return max(1.0, int(quota) / int(period))
    except (OSError, ValueError, IndexError):
        pass
    return float(os.cpu_count() or 1)


def container_mem_gb(read=None):
    read = read or (lambda p: open(p).read())
    try:
        v = read("/sys/fs/cgroup/memory.max").strip()
        if v != "max":
            return int(v) / (1 << 30)
    except (OSError, ValueError):
        pass
    try:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / (1 << 30)
    except (ValueError, OSError):
        return 16.0


def disk_reserve_gb(cfg):
    """GB reserved on /run/ci per VM: the guest disk, or ci_vm_disk_reserve_gb when set (never above the guest disk)."""
    r = getattr(cfg, "vm_disk_reserve_gb", 0)
    return min(r, cfg.vm_disk_gb) if r > 0 else cfg.vm_disk_gb


def tmpfs_memory_warning(cfg, host, mem_gb=None, expect=None):
    """A line when the tmpfs plus every VM's RAM could outgrow the container's memory (its pages count against it), else None.
    expect = {"vms", "mem_gb", "disk_gb"}: in auto mode what the VMs are measured to need (and how many the ceiling lets
    run) instead of the configured maximum; the tmpfs counts as its use by those VMs, not its size (it has none)."""
    mem = container_mem_gb() if mem_gb is None else mem_gb
    if expect is not None:
        need = expect["vms"] * (expect["mem_gb"] + expect["disk_gb"])
        if need > mem:
            return "%d VMs x (%.1f GB RAM + %.1f GB disk on %s) = %.1f GB is more than the container memory (%.1f GB)" % (
                expect["vms"], expect["mem_gb"], expect["disk_gb"], cfg.tmp, need, mem)
        return None
    tmpfs = host.total_bytes(cfg.tmp) / (1 << 30)
    need = tmpfs + cfg.max_vms * cfg.vm_mem_gb
    if need > mem:
        return "%s (%.1f GB) + %d VMs x %d GB RAM = %.1f GB is more than the container memory (%.1f GB)" % (
            cfg.tmp, tmpfs, cfg.max_vms, cfg.vm_mem_gb, need, mem)
    return None


def slots_for(concurrency, cpus, mem_gb, vm_cpus, vm_mem_gb):
    """How many of the agent's job slots one VM occupies: its share of the container's CPUs or memory, whichever is
    larger, rounded up (a slot is 1/concurrency of the container). 0 slots is never returned."""
    by_cpu = math.ceil(vm_cpus * concurrency / max(cpus, 1e-9))
    by_mem = math.ceil(vm_mem_gb * concurrency / max(mem_gb, 1e-9))
    return max(1, by_cpu, by_mem)


# ---------------------------------------------------------------------------------------------- guest files
HOOK_JOB_STARTED = r'''#!/bin/bash
# Second layer behind the host poller. This VM was booted for one repo (/opt/ci/expect, from the seed). GitHub may hand the
# runner ANY queued job of that repo whose labels it covers (a JIT runner is not bound to one job), which is fine; but a
# workflow_run, a pull_request_target run or a pull request from a fork never executes here. Fails closed: no expect = refuse.
# (First, and never able to fail: when the host's npm cache is in use, job containers get it too. The runner's own env is not
# inherited by a `container:` job, but its $HOME (/github/home) is this folder, which npm reads as the user config.)
if [ -n "${NPM_CONFIG_REGISTRY:-}" ]; then
  H="${RUNNER_TEMP:-/opt/actions-runner/_work/_temp}/_github_home"
  { mkdir -p "$H" && printf 'registry=%s\n' "$NPM_CONFIG_REGISTRY" > "$H/.npmrc"; } 2>/dev/null || true
fi
python3 - <<'PY'
import json, os, sys
ev = os.environ.get("GITHUB_EVENT_NAME", "")
repo = (os.environ.get("GITHUB_REPOSITORY") or "").lower()
if ev in ("pull_request_target", "workflow_run"):
    sys.exit("refused: event %s is never run here" % ev)
try:
    want = json.load(open(os.environ.get("CI_EXPECT_FILE") or "/opt/ci/expect"))
except Exception:
    sys.exit("refused: no expected run recorded for this VM")
if not repo or (want.get("repo") or "").lower() != repo:
    sys.exit("refused: this VM was booted for another repository")
try:
    d = json.load(open(os.environ["GITHUB_EVENT_PATH"]))
except Exception:
    d = {}
head = None
if ev in ("pull_request", "pull_request_review", "pull_request_review_comment"):
    head = ((d.get("pull_request") or {}).get("head") or {}).get("repo") or {}
if head is not None and (head.get("full_name") or "").lower() != repo:
    sys.exit("refused: head repository is not %s" % repo)
PY
'''

GUEST_RUN_JOB = r'''#!/bin/bash
# Runs once per VM: grow the root file system to the overlay's size, read the JIT config from the seed disk, run the one
# job, power off.
ROOT=$(findmnt -n -o SOURCE /)
PART=$(cat "/sys/class/block/$(basename "$ROOT")/partition" 2>/dev/null)
DISK=$(lsblk -no PKNAME "$ROOT" 2>/dev/null | head -n1)
if [ -n "$PART" ] && [ -n "$DISK" ]; then
  growpart "/dev/$DISK" "$PART" >/dev/null 2>&1
  resize2fs "$ROOT" >/dev/null 2>&1
fi
mkdir -p /mnt/seed
if ! mount -o ro -L cidata /mnt/seed 2>/dev/null; then mount -o ro /dev/vdb /mnt/seed 2>/dev/null; fi
if [ -r /mnt/seed/jit ]; then
  JIT=$(cat /mnt/seed/jit)
  [ -r /mnt/seed/expect ] && install -m 0444 -o root /mnt/seed/expect /opt/ci/expect
  # A host-made seed may carry selftest.sh (agent.py ci-check, live tests): it runs instead of the runner. Real job seeds never do.
  [ -r /mnt/seed/selftest.sh ] && cp /mnt/seed/selftest.sh /tmp/selftest.sh
  NPMR=""
  [ -r /mnt/seed/npm-registry ] && NPMR=$(head -c 100 /mnt/seed/npm-registry | tr -cd 'A-Za-z0-9:/.-')
  umount /mnt/seed 2>/dev/null
  echo "CI-JOB-START" > /dev/ttyS0
  if [ -r /tmp/selftest.sh ]; then
    runuser -u runner -- bash /tmp/selftest.sh > /dev/ttyS0 2>&1
    echo "CI-JOB-END rc=$?" > /dev/ttyS0
    systemctl poweroff --no-block
    exit 0
  fi
  cd /opt/actions-runner && runuser -u runner -- env HOME=/home/runner USER=runner ${NPMR:+NPM_CONFIG_REGISTRY="$NPMR"} ./run.sh --jitconfig "$JIT"
  echo "CI-JOB-END rc=$?" > /dev/ttyS0
else
  echo "CI-NO-SEED" > /dev/ttyS0
fi
systemctl poweroff --no-block
'''

GUEST_UNIT = '''[Unit]
Description=CI job runner (one job, then power off)
After=network-online.target docker.service
Wants=network-online.target

[Service]
Type=simple
ExecStart=/opt/ci/run-job.sh
TimeoutStopSec=30

[Install]
WantedBy=multi-user.target
'''

GUEST_BUILD = '''#!/bin/bash
set -euxo pipefail
export DEBIAN_FRONTEND=noninteractive
install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
fpr=$(gpg --show-keys --with-colons /etc/apt/keyrings/docker.asc | awk -F: '/^fpr:/ {print $10; exit}')
[ "$fpr" = "%(docker_fpr)s" ] || { echo "docker key fingerprint mismatch: $fpr"; exit 1; }
echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu noble stable" \\
  > /etc/apt/sources.list.d/docker.list
apt-get update
# gh: hosted runners ship it and workflows call it bare (Dependabot auto-merge runs `gh pr merge`); Ubuntu universe package
apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin gh
id runner >/dev/null 2>&1 || useradd -m -s /bin/bash -G docker runner
usermod -aG docker runner
echo 'runner ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/90-runner
mkdir -p /opt/actions-runner
cd /opt/actions-runner
curl -fsSL -o runner.tgz "https://github.com/actions/runner/releases/download/v%(rver)s/actions-runner-linux-x64-%(rver)s.tar.gz"
echo "%(rsha)s  runner.tgz" | sha256sum -c -
tar xzf runner.tgz && rm runner.tgz
./bin/installdependencies.sh
chown -R runner:runner /opt/actions-runner
%(hook_step)s%(cache_step)ssystemctl enable docker ci-job.service
systemctl mask apt-daily.timer apt-daily-upgrade.timer unattended-upgrades.service snapd.service snapd.socket || true
rm -f /etc/netplan/50-cloud-init.yaml
touch /etc/cloud/cloud-init.disabled
echo "%(marker)s" > /dev/ttyS0
'''
# Installs the job-started hook and checks it (CI_ROOT is a test-only prefix). The build prints its OK marker only after this
# passes, so an image without an executable hook that the runner is told to run is never published.
GUEST_HOOK_STEP = r'''R="${CI_ROOT:-}"
mkdir -p "$R/opt/actions-runner"
echo "ACTIONS_RUNNER_HOOK_JOB_STARTED=/opt/ci/job-started.sh" > "$R/opt/actions-runner/.env"
chmod 0755 "$R/opt/ci/job-started.sh" "$R/opt/ci/run-job.sh"
[ -x "$R/opt/ci/job-started.sh" ] || { echo "hook missing or not executable"; exit 1; }
grep -qx "ACTIONS_RUNNER_HOOK_JOB_STARTED=/opt/ci/job-started.sh" "$R/opt/actions-runner/.env" || { echo "hook not wired"; exit 1; }
'''
# Downloads every fresh VM would repeat per job, baked into the image instead (jobs stay isolated: each VM boots its own
# overlay of this read-only base). Pinned by version + sha256 like the runner. Layout is the actions' tool cache:
# $AGENT_TOOLSDIRECTORY/<tool>/<version>/x64 plus an x64.complete marker, which setup-node and codeql-action look up first
# (a version not baked here still downloads, as before). Bump these with the runner; a stale entry only costs bytes.
TOOL_CACHE = "/opt/hostedtoolcache"
NODE_TOOLS = (("22.24.0", "d97f6cf3dcda8aac8401ffc168b0e6b6debb387a10816752e40e4bc88de33fa2"),
              ("26.15.0", "8cca2e7a67e8e7d21ba7929638b18c5ad1c77a3229c1105b687dd1522b7c3fc6"))
# the bundle codeql-action v4.39.x ships (src/defaults.json); the toolcache version is the CLI version
CODEQL_TOOL = ("2.27.6", "codeql-bundle-v2.27.6", "89824352b54c92eaff54dfcd27cfada6cb579a4c09d6668eba01a32d5a63745d")
# images a workflow's `container:` pulls on every job (resell-tracker typecheck); `docker pull` later fetches only changed layers
PREPULL_IMAGES = ("node:26",)


def cache_step():
    """Build-script text (CI_ROOT is a test-only prefix) that bakes the tool cache and the pre-pulled images. Any failed
    checksum or missing marker fails the build, so the OK marker is never printed for a half-baked cache."""
    out = ['R="${CI_ROOT:-}"', 'T="$R%s"' % TOOL_CACHE, 'mkdir -p "$T"',
           'echo "AGENT_TOOLSDIRECTORY=%s" >> "$R/opt/actions-runner/.env"' % TOOL_CACHE]
    for ver, sha in NODE_TOOLS:
        out += ['curl -fsSL -o /tmp/tool.tar.xz "https://nodejs.org/dist/v%s/node-v%s-linux-x64.tar.xz"' % (ver, ver),
                'echo "%s  /tmp/tool.tar.xz" | sha256sum -c -' % sha,
                'mkdir -p "$T/node/%s/x64" && tar xJf /tmp/tool.tar.xz -C "$T/node/%s/x64" --strip-components=1' % (ver, ver),
                'touch "$T/node/%s/x64.complete"' % ver]
    cli, tag, sha = CODEQL_TOOL
    out += ['curl -fsSL -o /tmp/tool.tgz "https://github.com/github/codeql-action/releases/download/%s/codeql-bundle-linux64.tar.gz"' % tag,
            'echo "%s  /tmp/tool.tgz" | sha256sum -c -' % sha,
            'mkdir -p "$T/CodeQL/%s/x64" && tar xzf /tmp/tool.tgz -C "$T/CodeQL/%s/x64"' % (cli, cli),
            'touch "$T/CodeQL/%s/x64.complete"' % cli, 'rm -f /tmp/tool.tar.xz /tmp/tool.tgz',
            '[ -x "$T/node/%s/x64/bin/node" ] && [ -d "$T/CodeQL/%s/x64/codeql" ] || { echo "tool cache incomplete"; exit 1; }'
            % (NODE_TOOLS[0][0], cli),
            'chown -R runner:runner "$T" 2>/dev/null || [ -n "${CI_ROOT:-}" ]']
    if PREPULL_IMAGES:
        out += ["systemctl start docker"] + ["docker pull %s" % i for i in PREPULL_IMAGES] + ["systemctl stop docker.socket docker"]
    return "\n".join(out) + "\n"


BUILD_MARKER = "CI-BUILD-OK"
NETPLAN = 'network:\n  version: 2\n  ethernets:\n    nic:\n      match:\n        name: "en*"\n      dhcp4: true\n'


def build_user_data(rver, rsha):
    def indent(text):
        return "\n".join("      " + ln if ln else "" for ln in text.splitlines())
    script = GUEST_BUILD % {"docker_fpr": DOCKER_KEY_FPR, "rver": rver, "rsha": rsha, "marker": BUILD_MARKER,
                            "hook_step": GUEST_HOOK_STEP, "cache_step": cache_step()}
    files = [("/opt/ci/build.sh", "0755", script), ("/opt/ci/job-started.sh", "0755", HOOK_JOB_STARTED),
             ("/opt/ci/run-job.sh", "0755", GUEST_RUN_JOB), ("/etc/systemd/system/ci-job.service", "0644", GUEST_UNIT),
             ("/etc/netplan/60-ci.yaml", "0600", NETPLAN)]
    out = ["#cloud-config", "package_update: true", "packages: [ca-certificates, curl, gnupg, python3, git, jq, unzip]",
           "write_files:"]
    for path, mode, content in files:
        out += ["  - path: %s" % path, "    permissions: '%s'" % mode, "    content: |", indent(content)]
    out += ["runcmd:", "  - [bash, /opt/ci/build.sh]", "power_state:", "  mode: poweroff", "  timeout: 30", "  condition: true"]
    return "\n".join(out) + "\n"


def image_stale(meta, now, runner_age_s=None):
    """meta: the sidecar of the newest image. Stale when built over a week ago, or its runner version trails the
    latest release by more than 21 days (runner_age_s: how much older it is, or None when unknown). A Windows image
    (meta guest = windows) is stale only at WIN_IMAGE_MAX_AGE_S: its eval licence expires after 180 days, and a rebuild
    takes most of an hour; its runner updates itself in the guest."""
    if not meta:
        return True
    if meta.get("guest") == "windows":
        return now - float(meta.get("built") or 0) > WIN_IMAGE_MAX_AGE_S
    if now - float(meta.get("built") or 0) > IMAGE_MAX_AGE_S:
        return True
    return runner_age_s is not None and runner_age_s > RUNNER_STALE_S


# ------------------------------------------------------------------------------------------------- host ops
class NetRulesError(Exception):
    """str() is a fixed first line (it may reach the public feed); the detail (nft's own words, which can name the
    resolver addresses) is on the following line only."""

    def __init__(self, what, detail=""):
        Exception.__init__(self, what + ("\n" + detail if detail else ""))
        self.what, self.detail = what, detail


class Host:
    """Everything that touches the machine (processes, nft, files); tests replace it."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.root = os.geteuid() == 0

    def ids(self):
        pw = pwd.getpwnam(self.cfg.vm_user)
        return pw.pw_uid, pw.pw_gid

    def run(self, argv, **kw):
        return subprocess.run(argv, capture_output=True, text=True, **kw)

    def popen(self, argv, stderr_path, env=None, pass_fds=()):
        """Start argv in its own session; only `pass_fds` (the VM's disk, seed and serial fds) are inherited."""
        err = os.open(stderr_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            return subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err,
                                    env=env if env is not None else {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C"},
                                    start_new_session=True, close_fds=True, pass_fds=tuple(pass_fds))
        finally:
            os.close(err)

    def kvm_gid(self):
        try:
            return os.stat("/dev/kvm").st_gid
        except OSError:
            return None

    def balloon_supported(self):
        """Does this qemu have virtio-balloon free-page-reporting? Asked once (`-device virtio-balloon-pci,help`)."""
        if getattr(self, "_balloon", None) is None:
            try:
                r = self.run([self.cfg.qemu, "-device", "virtio-balloon-pci,help"], timeout=20)
                self._balloon = "free-page-reporting" in ((r.stdout or "") + (r.stderr or ""))
            except Exception:
                self._balloon = False
        return self._balloon

    def resolvers(self):
        out = []
        try:
            for ln in open("/etc/resolv.conf"):
                p = ln.split()
                if len(p) >= 2 and p[0] == "nameserver":
                    try:
                        out.append(ipaddress.ip_address(p[1].split("%")[0]))
                    except ValueError:
                        pass
        except OSError:
            pass
        return out

    def free_bytes(self, path):
        try:
            st = os.statvfs(path)
            return st.f_bavail * st.f_frsize
        except OSError:
            return 0

    def total_bytes(self, path):
        try:
            st = os.statvfs(path)
            return st.f_blocks * st.f_frsize
        except OSError:
            return 0

    def used_bytes(self, path):
        """Bytes a file really occupies (a qcow2 overlay is sparse until the guest writes)."""
        try:
            return os.lstat(path).st_blocks * 512
        except OSError:
            return 0

    def block_extra(self):
        """CPU_RUNNER_CI_BLOCK_EXTRA as networks; host names are resolved now (fail closed: NetRulesError)."""
        out = []
        for item in self.cfg.block_extra:
            try:
                out.append(ipaddress.ip_network(item, strict=False))
                continue
            except ValueError:
                pass
            try:
                infos = socket.getaddrinfo(item, None, proto=socket.IPPROTO_TCP)
            except (OSError, UnicodeError) as e:
                raise NetRulesError("an extra blocked host does not resolve", "%s: %s" % (item, type(e).__name__))
            addrs = {ipaddress.ip_address(i[4][0].split("%")[0]) for i in infos}
            if not addrs:
                raise NetRulesError("an extra blocked host does not resolve", item)
            out += [ipaddress.ip_network(a) for a in sorted(addrs, key=lambda a: (a.version, int(a)))]
        return out

    def iso_tool(self, label="cidata"):
        for t in ("genisoimage", "mkisofs"):
            if shutil.which(t):
                return [t, "-quiet", "-output", "{out}", "-volid", label, "-joliet", "-rock", "{src}"]
        if shutil.which("xorriso"):
            return ["xorriso", "-as", "mkisofs", "-quiet", "-o", "{out}", "-V", label, "-J", "-r", "{src}"]
        return None

    def build_iso(self, src_dir, out, label="cidata"):
        tool = self.iso_tool(label)
        if not tool:
            raise RuntimeError("no ISO tool (genisoimage, mkisofs or xorriso) in the image")
        argv = [a.replace("{out}", out).replace("{src}", src_dir) for a in tool]
        r = self.run(argv, timeout=60)
        if r.returncode != 0:
            raise RuntimeError("seed ISO build failed: " + scrub(r.stderr[-200:]))

    def install_rules(self, vm_uid):
        """Install and read back the LAN block for the VM user's uid; NetRulesError when anything is off (fail closed)."""
        if not shutil.which("nft"):
            raise NetRulesError("nft is not installed")
        resolvers, extra = self.resolvers(), self.block_extra()
        port = getattr(self.cfg, "npm_port", 0) or None
        script = nft_ruleset(vm_uid, resolvers, extra, port)
        try:
            r = subprocess.run(["nft", "-f", "-"], input=script, capture_output=True, text=True, timeout=20)
            if r.returncode != 0:
                raise NetRulesError("nft refused the rules", scrub(r.stderr.strip()[-200:], 200))
            v = subprocess.run(["nft", "-j", "list", "table", "inet", NFT_TABLE], capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise NetRulesError("nft could not run", type(e).__name__)
        if v.returncode != 0 or not nft_listing_ok(v.stdout, vm_uid, resolvers, extra, port):
            raise NetRulesError("the installed rules do not read back as expected")

    def stray_vm_pids(self, uid):
        out = []
        for p in os.listdir("/proc"):
            if not p.isdigit():
                continue
            try:
                with open("/proc/%s/status" % p) as f:
                    st = f.read()
                m = re.search(r"^Uid:\s+(\d+)", st, re.M)
                with open("/proc/%s/comm" % p) as f:
                    comm = f.read().strip()
            except OSError:
                continue
            if m and int(m.group(1)) == uid and comm.startswith("qemu-system"):
                out.append(int(p))
        return out


# ----------------------------------------------------------------------------------------------- images
# The images sit on an owner-set array share (possibly exported over SMB/NFS) that other users may be able to write: its
# integrity must not depend on who can write it. So:
#   * the agent only uses a folder there that it created itself (root-owned, 0700); a folder at that name that is not
#     root-owned or that others may write is never chowned into shape: it is left alone and a fresh folder is made under a
#     new name (recorded in the root-only manifest);
#   * every file is opened relative to that folder's fd, without following symlinks;
#   * the sha256 manifest lives in the agent's root-only state dir; an image is hashed through an fd and THAT fd is handed to
#     qemu (-add-fd), so qemu never opens the image by path and a file swapped in after the check is never read;
#   * a build happens in a root-only staging folder on /run/ci; its hash is taken from the fd it was written to, then it is
#     copied into the folder by fd and renamed into place there.
class ImageError(Exception):
    pass


def trusted_uids():
    return {0} if os.geteuid() == 0 else {0, os.geteuid()}


def open_nofollow(path, want_dir, owner_ok=None, mode_forbid=0o022):
    """Open `path` component by component with O_NOFOLLOW (a symlink anywhere on the way is an error). The LAST component
    must be owned by a trusted uid and not have `mode_forbid` bits set. Returns an fd."""
    if not os.path.isabs(path):
        raise ImageError("not an absolute path: %s" % path)
    parts = [p for p in path.split("/") if p]
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for n, name in enumerate(parts):
            last = n == len(parts) - 1
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | (os.O_DIRECTORY if (not last or want_dir) else 0)
            try:
                nfd = os.open(name, flags, dir_fd=fd)
            except OSError as e:
                raise ImageError("%s: %s" % (path, os.strerror(e.errno or 0)))
            os.close(fd)
            fd = nfd
        st = os.fstat(fd)
        if want_dir != stat_isdir(st):
            raise ImageError("%s: not a %s" % (path, "directory" if want_dir else "regular file"))
        if not want_dir and not stat_isreg(st):
            raise ImageError("%s: not a regular file" % path)
        if owner_ok != "any" and st.st_uid not in (owner_ok or trusted_uids()):
            raise ImageError("%s: owned by uid %d" % (path, st.st_uid))
        if st.st_mode & mode_forbid:
            raise ImageError("%s: mode %o lets group/other write" % (path, st.st_mode & 0o7777))
        out, fd = fd, None
        return out
    finally:
        if fd is not None:
            os.close(fd)


def stat_isdir(st):
    return stat.S_ISDIR(st.st_mode)


def stat_isreg(st):
    return stat.S_ISREG(st.st_mode)


_MANIFEST_LOCK = threading.RLock()        # one writer of manifest.json per process (ci.lock covers other processes)


def _state_json(cfg, name, log=None):
    """The JSON object in state file `name`, or {} when it is missing, not an object or cannot be read or parsed at all
    (junk such as 1e999, a 400-digit number or nesting 100k deep included: CI must never stop the runner over its own
    state). `log`: one line (file and error type only) for anything but a missing file."""
    try:
        fd = open_nofollow(os.path.join(cfg.state_dir, name), False, mode_forbid=0o077)
        with os.fdopen(fd) as f:
            d = json.load(f)
        if not isinstance(d, dict):
            raise ValueError("not a JSON object")
        return d
    except Exception as e:
        cause = e if isinstance(e, OSError) else e.__context__      # open_nofollow wraps the OSError in an ImageError
        if log is not None and not (isinstance(cause, OSError) and cause.errno == errno.ENOENT):
            log("ci_state_unreadable", file=name, error=type(e).__name__, hint="treated as empty")
        return {}


def _write_state_json(cfg, name, doc):
    """Write state file `name` atomically: a fresh temp file (O_EXCL|O_NOFOLLOW, so a link or file planted at the temp
    name is never written through) renamed over the old one, which stays whole if anything fails before the rename."""
    os.makedirs(cfg.state_dir, mode=0o700, exist_ok=True)
    if os.geteuid() == 0:
        os.chmod(cfg.state_dir, 0o700)
    path = os.path.join(cfg.state_dir, name)
    tmp = path + ".tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        fd = os.open(tmp, flags, 0o600)
    except FileExistsError:                     # left by a crash, or planted: removed (a link itself, never its target)
        os.unlink(tmp)
        fd = os.open(tmp, flags, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(doc, f)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def manifest_dir(cfg):
    """Name of the agent's own folder on the images share (recorded in the root-only manifest)."""
    n = _state_json(cfg, os.path.basename(cfg.manifest)).get("dir")
    return n if isinstance(n, str) and IMG_DIR_RE.fullmatch(n) else IMG_SUBDIR


def read_manifest(cfg):
    """{image file name: {sha256, size, stamp, built, ...}} from the root-only state dir; {} when absent or unreadable."""
    d = _state_json(cfg, os.path.basename(cfg.manifest)).get("images")
    if not isinstance(d, dict):
        return {}
    return {k: v for k, v in d.items() if isinstance(v, dict) and IMG_NAME_RE.fullmatch(k)}


def write_manifest(cfg, images, dirname=None):
    with _MANIFEST_LOCK:
        _write_state_json(cfg, os.path.basename(cfg.manifest),
                          {"dir": dirname if dirname is not None else manifest_dir(cfg), "images": images})


def share_root_warning(cfg):
    """One line of advice when the images share root lets group/other write (fd passing makes that a denial-of-service
    risk only: another user can rename the agent's folder away, never swap an image under a check)."""
    try:
        st = os.stat(cfg.img_root)
    except OSError:
        return None
    if st.st_mode & 0o022:
        return ("the images share %s is writable by group/other (mode %o, owner uid %d): another user could rename the "
                "agent's folder away and stop CI until a new one is made. The owner should run, on the host folder mounted at "
                "%s: chown root:root <folder> && chmod 0755 <folder>" % (cfg.img_root, st.st_mode & 0o7777, st.st_uid,
                                                                          cfg.img_root))
    return None


def _trusted_dir(st):
    return stat_isdir(st) and st.st_uid in trusted_uids() and not st.st_mode & 0o022


def _openat_dir(dfd, name):
    """fd of directory `name` inside dfd (no symlink followed), None when nothing is there; ImageError for anything else."""
    try:
        return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dfd)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise ImageError("%s is not a directory (%s)" % (name, os.strerror(e.errno or 0)))


def _make_own_dir(rfd, name):
    """mkdir `name` (0700) in the share root and open it; it must then be ours (a swap in between is refused)."""
    try:
        os.mkdir(name, 0o700, dir_fd=rfd)
    except OSError as e:
        raise ImageError("cannot create %s on the images share: %s" % (name, os.strerror(e.errno or 0)))
    fd = _openat_dir(rfd, name)
    if fd is None:
        raise ImageError("%s vanished right after it was created" % name)
    st = os.fstat(fd)
    if st.st_uid != os.geteuid() or not _trusted_dir(st):
        os.close(fd)
        raise ImageError("%s was replaced right after it was created" % name)
    return fd


def _forget_old_dir(rfd, name, images):
    """Best effort: delete the images this agent recorded in a folder it no longer trusts (by fd, no symlink followed; the
    folder itself and anything else in it are left to the owner)."""
    try:
        fd = _openat_dir(rfd, name)
    except ImageError:
        return
    if fd is None:
        return
    try:
        for n in images:
            try:
                os.unlink(n, dir_fd=fd)
            except OSError:
                pass
    finally:
        os.close(fd)


def open_img_dir(cfg, log=None, create=True):
    """fd of the agent's own folder on the images share, which it created itself and nobody else may write.

    Missing: made (when `create`). Present but not trusted (not root-owned, group/other writable, a symlink or not a folder,
    e.g. after the array's permission reset or a swap by another share user): never chowned into shape; with `create` a
    fresh folder is made under a new name and recorded in the manifest (the old images are dropped), else ImageError.
    ImageError also when the share is missing or nothing safe can be made (the CI lane is then refused)."""
    root = cfg.img_root
    try:
        rfd = open_nofollow(root, True, owner_ok="any", mode_forbid=0)
    except ImageError as e:
        raise ImageError("images share %s is not mounted (%s)" % (root, e))
    try:
        with _MANIFEST_LOCK:
            name = manifest_dir(cfg)
            why = None
            try:
                fd = _openat_dir(rfd, name)
            except ImageError as e:
                fd, why = None, str(e)
            if fd is not None:
                st = os.fstat(fd)
                if _trusted_dir(st):
                    return fd
                os.close(fd)
                why = "owned by uid %d, mode %o" % (st.st_uid, st.st_mode & 0o7777)
            if why is None:                                   # nothing there yet: make it under the recorded name
                if not create:
                    raise ImageError("%s does not exist yet" % os.path.join(root, name))
                fd = _make_own_dir(rfd, name)
                if read_manifest(cfg):
                    write_manifest(cfg, {}, name)             # its images went with the old folder
                return fd
            if not create:
                raise ImageError("%s is not trusted (%s)" % (os.path.join(root, name), why))
            new = "%s-%s" % (IMG_SUBDIR, secrets.token_hex(4))
            fd = _make_own_dir(rfd, new)
            old = read_manifest(cfg)
            write_manifest(cfg, {}, new)
            _forget_old_dir(rfd, name, old)
            if log:
                log("ci_image_dir_replaced", old=name, new=new, reason=why,
                    hint="the agent's images folder was changed by someone else; it is left alone (the owner may delete it) "
                         "and the images are rebuilt in the new folder")
            return fd
    finally:
        os.close(rfd)


def image_guest(name):
    """"windows" for win-<stamp>.qcow2, else "linux" (base-<stamp>.qcow2)."""
    return "windows" if str(name).startswith("win-") else "linux"


def _images_at(cfg, dfd, all_entries=False, guest="linux"):
    """[(stamp, name, meta)] newest first: the images of that guest OS the manifest names that exist in the folder (nothing
    is believed yet). all_entries: every manifest entry, present or not (the caller's open tells a missing file from a
    broken one)."""
    out = []
    for name, meta in read_manifest(cfg).items():
        if image_guest(name) != guest:
            continue
        if not all_entries:
            try:
                os.stat(name, dir_fd=dfd, follow_symlinks=False)
            except OSError:
                continue
        out.append((str(meta.get("stamp") or name.split("-", 1)[1][:16]), name, meta))
    return sorted(out, key=lambda x: x[0], reverse=True)


def list_images(cfg, guest="linux"):
    """[(stamp, path, meta)] newest first (the path is for messages only; nothing is opened by it)."""
    try:
        dfd = open_img_dir(cfg, create=False)
    except ImageError:
        return []
    try:
        base = os.path.join(cfg.img_root, manifest_dir(cfg))
        return [(st, os.path.join(base, n), m) for st, n, m in _images_at(cfg, dfd, guest=guest)]
    finally:
        os.close(dfd)


def drop_image(cfg, dfd, name):
    """Forget an image (manifest entry) and delete it from the folder (by fd)."""
    with _MANIFEST_LOCK:
        man = read_manifest(cfg)
        if man.pop(name, None) is not None:
            write_manifest(cfg, man)
    try:
        os.unlink(name, dir_fd=dfd)
    except OSError:
        pass


def prune_images(cfg, keep=IMAGE_KEEP, guest="linux"):
    """Keep the newest `keep` manifest entries of that guest OS (the other OS's images are not touched); delete the rest by
    fd and forget them. An entry among the newest whose file
    is missing just now (the Unraid mover) is kept: only the GONE_TICKS rule of the service forgets a missing file."""
    with _MANIFEST_LOCK:
        dfd = open_img_dir(cfg, create=False)
        try:
            man = read_manifest(cfg)
            entries = _images_at(cfg, dfd, all_entries=True, guest=guest)
            keep_names = {n for _, n, _ in entries[:keep]}
            for name in list(man):
                if image_guest(name) == guest and name not in keep_names:
                    man.pop(name)
                    try:
                        os.unlink(name, dir_fd=dfd)
                    except OSError:
                        pass
            write_manifest(cfg, man)
        finally:
            os.close(dfd)


def hash_fd(fd):
    h = hashlib.sha256()
    off = 0
    while True:
        chunk = os.pread(fd, 8 << 20, off)
        if not chunk:
            return h.hexdigest()
        h.update(chunk)
        off += len(chunk)


def qcow2_vsize(fd):
    head = os.pread(fd, 32, 0)
    if len(head) < 32 or head[:4] != b"QFI\xfb":
        raise ImageError("not a qcow2 image")
    return int.from_bytes(head[24:32], "big")


class ImageTransient(ImageError):
    """The image could not be checked right now (EMFILE, EIO, ENOENT while the Unraid mover relocates it ...). That says
    nothing about its integrity: the image and its manifest entry stay, the launch is refused uncounted and retried.
    `gone`: the file was not there (ENOENT)."""

    def __init__(self, msg, gone=False):
        super().__init__(msg)
        self.gone = gone


class ImageHandle:
    """A verified base image: the open read-only fd that was hashed (and is handed to qemu), its name, manifest entry and
    virtual size. close() is idempotent."""

    def __init__(self, fd, name, meta, vsize):
        self.fd, self.name, self.meta, self.vsize = fd, name, meta, vsize

    def close(self):
        fd, self.fd = self.fd, None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


_HASH_CACHE = {}
_HASH_LOCK = threading.Lock()


def verify_image(dfd, name, meta):
    """Open image `name` in the agent's folder (fd `dfd`) without following links, require a root-owned regular file nobody
    else may write, and check its sha256 against the manifest entry `meta` (cached while device, inode, size, mtime and
    ctime are unchanged). -> ImageHandle holding that fd. ImageError (one line) when an integrity check fails (not a
    regular file, wrong owner, writable by others, wrong size, hash differs); ImageTransient (an ImageError) for any
    other OSError on the open or the read: that says nothing about the image."""
    if not IMG_NAME_RE.fullmatch(str(name)):
        raise ImageError("%r is not an image name" % (name,))
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dfd)
    except OSError as e:
        if e.errno in (errno.ELOOP, errno.ENOTDIR):            # a link or something else planted at the name
            raise ImageError("%s: %s" % (name, os.strerror(e.errno)))
        raise ImageTransient("%s: %s" % (name, os.strerror(e.errno or 0)), gone=e.errno == errno.ENOENT)
    try:
        st = os.fstat(fd)
        if not stat_isreg(st):
            raise ImageError("%s: not a regular file" % name)
        if st.st_uid not in trusted_uids():
            raise ImageError("%s: owned by uid %d" % (name, st.st_uid))
        if st.st_mode & 0o022:
            raise ImageError("%s: mode %o lets group/other write" % (name, st.st_mode & 0o7777))
        want = meta.get("sha256")
        if not want or st.st_size != meta.get("size"):
            raise ImageError("%s: size or hash not in the manifest" % name)
        key = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        with _HASH_LOCK:
            hit = _HASH_CACHE.get(name) == (key, want)
        if not hit:
            got = hash_fd(fd)
            if got != want:
                with _HASH_LOCK:
                    _HASH_CACHE.pop(name, None)
                raise ImageError("%s: sha256 differs from the manifest" % name)
            st2 = os.fstat(fd)
            if (st2.st_dev, st2.st_ino, st2.st_size, st2.st_mtime_ns, st2.st_ctime_ns) == key:
                with _HASH_LOCK:
                    _HASH_CACHE[name] = (key, want)
        out = ImageHandle(fd, name, meta, qcow2_vsize(fd))
        fd = None
        return out
    except OSError as e:                                       # EIO and the like while reading: not an integrity failure
        raise ImageTransient("%s: %s" % (name, os.strerror(e.errno or 0)))
    finally:
        if fd is not None:
            os.close(fd)


def publish_image(cfg, src_fd, name, log=None):
    """Copy a finished image (src_fd, in the root-only staging folder) into the agent's folder on the share: a fresh
    O_EXCL temp file there (by dir fd, no symlink followed), fsync, rename into place by dir fd. -> (sha256, size, folder
    name) of the bytes written (hashed as they were read from src_fd: the manifest is recorded from this)."""
    with _MANIFEST_LOCK:
        dfd = open_img_dir(cfg, log)
        dirname = manifest_dir(cfg)
    tmp = ".tmp-%s-%s" % (name, secrets.token_hex(4))
    try:
        out = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dfd)
        h, size = hashlib.sha256(), 0
        try:
            while True:
                chunk = os.pread(src_fd, 8 << 20, size)
                if not chunk:
                    break
                h.update(chunk)
                view = memoryview(chunk)
                while view:
                    view = view[os.write(out, view):]
                size += len(chunk)
            os.fsync(out)
        finally:
            os.close(out)
        os.rename(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
        tmp = None
        try:
            os.fsync(dfd)
        except OSError:
            pass
        return h.hexdigest(), size, dirname
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp, dir_fd=dfd)
            except OSError:
                pass
        os.close(dfd)


def sweep_img_dir(cfg):
    """Remove the agent's own half-copied temp files from its images folder (by fd). -> names removed."""
    try:
        dfd = open_img_dir(cfg, create=False)
    except ImageError:
        return []
    gone = []
    try:
        for n in os.listdir(dfd):
            if n.startswith((".tmp-base-", ".tmp-win-")):
                try:
                    os.unlink(n, dir_fd=dfd)
                    gone.append(n)
                except OSError:
                    pass
    finally:
        os.close(dfd)
    return gone


# ---- the CI lock and the build request of `agent.py ci-image` ------------------------------------------------------
def take_lock(cfg):
    """The CI lock (state dir, flock): one holder at a time boots VMs, builds images and rewrites the manifest. -> fd (keep
    it open while holding the lock) or None when another process holds it."""
    os.makedirs(cfg.state_dir, mode=0o700, exist_ok=True)
    fd = os.open(os.path.join(cfg.state_dir, "ci.lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except OSError:
        os.close(fd)
        return None


def request_build(cfg, guest="linux"):
    """Ask the running agent (the lock holder) to build an image now. -> request id (watch build_status)."""
    rid = secrets.token_hex(8)
    _write_state_json(cfg, "build-request.json", {"id": rid, "guest": guest})
    return rid


def take_build_request(cfg, with_guest=False):
    """The id of a pending `agent.py ci-image` request (and consume it), or None. with_guest: (id, guest) instead."""
    d = _state_json(cfg, "build-request.json")
    if not d:
        return (None, "linux") if with_guest else None
    try:
        os.unlink(os.path.join(cfg.state_dir, "build-request.json"))
    except OSError:
        pass
    rid = d.get("id")
    rid = rid if isinstance(rid, str) and re.fullmatch(r"[0-9a-f]{16}", rid) else None
    return (rid, "windows" if d.get("guest") == "windows" else "linux") if with_guest else rid


def build_status(cfg):
    return _state_json(cfg, "build-status.json")


def set_build_status(cfg, rid, state, **kw):
    try:
        _write_state_json(cfg, "build-status.json", dict(id=rid, state=state, **kw))
    except OSError:
        pass


def tail_lines(path, n=40):
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 16384))
            data = f.read().decode("utf-8", "replace")
    except OSError:
        return ""
    return "\n".join(data.splitlines()[-n:])


class Once:
    """Calls fn on the first call only (thread-safe): a launch's slots are released exactly once, by its VM thread or by
    the launch undo, whichever gets there first. -> True when this call ran fn."""

    def __init__(self, fn):
        self._fn, self._lock, self.done = fn, threading.Lock(), False

    def __call__(self):
        with self._lock:
            if self.done:
                return False
            self.done = True
        self._fn()
        return True


class CiBusy(Exception):
    pass


# --------------------------------------------------------------------------------------------- one VM run
def _open_for_qemu(path, write=False):
    """Open a file the root agent just made in its own root-only job folder, for handing to qemu as an fd; 0600 root."""
    fd = os.open(path, (os.O_RDWR if write else os.O_RDONLY) | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        os.fchmod(fd, 0o600)
    except OSError:
        os.close(fd)
        raise
    return fd


def _open_serial(path):
    return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)


def _close_all(fds):
    for fd in fds:
        try:
            os.close(fd)
        except OSError:
            pass


def tmp_problem(cfg):
    """None when cfg.tmp (/run/ci) is a directory owned by a trusted uid that nobody else can enter, else one line saying
    why not. The job user must not be able to create or swap names there: the tmpfs needs mode=0700 (see CI.md)."""
    try:
        fd = os.open(cfg.tmp, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as e:
        return "%s: %s" % (cfg.tmp, os.strerror(e.errno or 0))
    try:
        st = os.fstat(fd)
    finally:
        os.close(fd)
    if st.st_uid not in trusted_uids():
        return "%s is owned by uid %d" % (cfg.tmp, st.st_uid)
    if st.st_mode & 0o077:
        return "%s has mode %o: group/other bits are set" % (cfg.tmp, st.st_mode & 0o7777)
    return None


def make_private_dir(root, base, log=None):
    """Create folder `base` (0700) in `root` with mkdir and no exist_ok: a name that is already taken is refused (never
    adopted) and a fresh `base-<hex8>` is used. -> (path, fd): the fd of the folder made here, checked by fstat, with which
    (and only which) it is removed again."""
    for i in range(8):
        name = base if i == 0 else "%s-%s" % (base, secrets.token_hex(4))
        path = os.path.join(root, name)
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            if log:
                log("ci_dir_name_taken", name=name, hint="not made by this run: left alone, a fresh name is used")
            continue
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        st = os.fstat(fd)
        if st.st_uid not in trusted_uids() or st.st_mode & 0o077:
            os.close(fd)
            raise RuntimeError("%s was replaced right after it was made" % path)
        return path, fd
    raise RuntimeError("no free folder name %s-* under %s" % (base, root))


def write_seed_dir(dfd, name, files):
    """Make folder `name` (0700, never adopted) in the folder open as dfd and write `files` ({name: text}) into it, all by
    fd: nothing is created by path."""
    os.mkdir(name, 0o700, dir_fd=dfd)
    sfd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dfd)
    try:
        for fname, content in files.items():
            fd = os.open(fname, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=sfd)
            with os.fdopen(fd, "w") as f:
                f.write(content)
    finally:
        os.close(sfd)


def _rm_at(dfd, name):
    """Delete entry `name` of the folder open as dfd: a link is unlinked, never followed."""
    try:
        if stat.S_ISDIR(os.stat(name, dir_fd=dfd, follow_symlinks=False).st_mode):
            shutil.rmtree(name, dir_fd=dfd)
        else:
            os.unlink(name, dir_fd=dfd)
    except OSError:
        pass


def remove_made_dir(path, fd, log=None):
    """Remove a folder this process made with make_private_dir, through its fd: emptied through `fd`, then removed by
    name from its parent's fd (opened first), never by path. Skipped (and logged) when `fd` is None or the name no
    longer names that folder."""
    if fd is None:
        if log and os.path.lexists(path):
            log("ci_dir_not_removed", path=path, hint="not made by this run: left alone")
        return False
    pfd = None
    try:
        try:
            parent, base = os.path.split(path)
            pfd = os.open(parent or ".", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            cur, mine = os.stat(base, dir_fd=pfd, follow_symlinks=False), os.fstat(fd)
            if (cur.st_dev, cur.st_ino) != (mine.st_dev, mine.st_ino):
                if log:
                    log("ci_dir_not_removed", path=path, hint="the name no longer points at the folder this run made")
                return False
            lfd = os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=fd)   # a fresh fd: listing `fd` itself can be stale
            try:
                names = os.listdir(lfd)
            finally:
                os.close(lfd)
            for n in names:
                _rm_at(fd, n)
            os.rmdir(base, dir_fd=pfd)
        finally:
            os.close(fd)
            if pfd is not None:
                os.close(pfd)
    except OSError:
        return False
    return True


_VM_SEQ = itertools.count()


def job_meta(run, job):
    """{branch, workflow, job} for the dashboard feed, from the run and job objects the poller already read ("" when
    GitHub's answer does not carry one). Each is cut to 100 characters; the queue scrubs them again."""
    run, job = run if isinstance(run, dict) else {}, job if isinstance(job, dict) else {}

    def pick(*vals):
        for v in vals:
            if isinstance(v, str) and v:
                return v[:100]
        return ""
    meta = {"branch": pick(job.get("head_branch"), run.get("head_branch")),
            "workflow": pick(job.get("workflow_name"), run.get("name")),
            "job": pick(job.get("name"))}
    sha = run.get("head_sha")
    if isinstance(sha, str) and re.fullmatch(r"[0-9a-fA-F]{7,40}", sha):   # the dashboard groups one push's jobs by it
        meta["sha"] = sha[:12].lower()
    return meta


class VmRun:
    """One CI job: JIT registration -> VM -> wait -> cleanup. Always cleans up (finally) and always reports.

    launch() has already checked the image (`image`, an ImageHandle whose fd qemu gets), the nft rules and the room on
    /run/ci (`allow` bytes are this VM's share: the guest disk is ci_vm_disk_gb, plus metadata, seed and logs)."""

    FILES = ("disk.qcow2", "seed.iso", "serial.log", "qemu.err")

    def __init__(self, svc, repo, run_id, job_id, image=None, allow=0, reserve=None, meta=None, job_label=None,
                 guest="linux"):
        self.svc, self.repo, self.run_id, self.job_id = svc, repo, run_id, job_id
        self.guest = guest                             # "linux" or "windows": picks the image, runner labels, devices and sizes
        self.job_label = job_label                     # set: the runner is minted with it, so it can only take this job
        self.meta = dict(meta or {})                   # branch / workflow / job name for the feed
        # the feed row this VM reports on: the job it was booted for until its runner is seen running another one
        # (GitHub hands a JIT runner ANY queued job of the repo); job_id stays the internal key (folder, runner name, active)
        self.row_run_id, self.row_job_id, self.row_meta = run_id, job_id, self.meta
        self.switched, self.switch_tries = False, 0
        self.seq = next(_VM_SEQ)                       # launch order (a tie for eviction goes to the newest)
        self.evicted = False                           # chosen to be stopped for space
        self.bumped = False                            # stopped because the host ran short of memory (see CiService.relief_step)
        self.disk_released = False                     # its folder on /run/ci is gone (torn down, maybe still in active)
        self.image, self.allow = image, allow          # allow: the most it may write (guest disk + slack)
        self.reserve = allow if reserve is None else reserve   # what the launch gate holds back for it on /run/ci
        self.abort = threading.Event()
        self.proc = None
        self.runner_id = None
        self.state = None
        self.dir = os.path.join(svc.cfg.tmp, "job-%d" % job_id)
        self.dir_fd = None                 # set once this run has made its own folder
        self.hb = None                     # the heartbeat post in flight (a thread): never two at once, joined before the end row
        self.hb_at = None                  # when the next `running` heartbeat is due (None until the job has started)

    def report(self, state, **kw):
        if not self.switched:                          # another VM runs the job this one was booted for: never overwrite its row
            with self.svc.lock:
                c = self.svc.claims.get(self.job_id)
            if c is not None and c is not self:
                return
        self.svc.report(dict(repo=self.repo, run_id=self.row_run_id, job_id=self.row_job_id, state=state,
                             **dict(self.row_meta, **kw)))

    def _try_switch(self, t0):
        """The runner is busy: find which job it runs. If that is not the one this VM was booted for, move the feed row to
        it (and put the booted-for job back to queued when nobody has it). Called up to 5 times until GitHub answers."""
        svc = self.svc
        self.switch_tries += 1
        try:
            hit = svc.gh.job_on_runner(self.repo, "%s%d" % (RUNNER_NAME_PREFIX, self.job_id))
        except GhError:
            hit = None
        if hit is None:
            return
        self.switch_tries = 99                           # answered: no more tries
        run, job = hit
        jid = job.get("id")
        if not isinstance(jid, int) or jid == self.job_id:
            return
        with svc.lock:
            svc.claims[jid] = self
            other = svc.claims.get(self.job_id)
            self.row_run_id, self.row_job_id, self.row_meta, self.switched = run.get("id"), jid, job_meta(run, job), True
        svc.log("ci_vm_job_switch", job=self.job_id, ran=jid)
        self.report("running", started=t0)
        if other is not None and other is not self:
            return
        svc._watch(self.repo, self.run_id, self.job_id, self.meta)    # whoever runs A, its row is finished from GitHub
        try:
            st = svc.gh.job(self.repo, self.job_id).get("status")
        except GhError:
            return
        if st == "queued":
            svc.report(dict(repo=self.repo, run_id=self.run_id, job_id=self.job_id, state="queued", **self.meta))

    def heartbeat(self, now, t0):
        """Post `running` again every HEARTBEAT_S while the job runs. The post goes out on its own thread: a slow
        dashboard never holds up the VM's limit / timeout checks."""
        if self.hb_at is None or now < self.hb_at or (self.hb is not None and self.hb.is_alive()):
            return
        self.hb_at = now + HEARTBEAT_S
        self.hb = threading.Thread(target=self.report, args=("running",), kwargs={"started": t0}, daemon=True)
        self.hb.start()

    def used(self):
        return sum(self.svc.host.used_bytes(os.path.join(self.dir, n)) for n in self.FILES)

    def unused(self):
        """Bytes of this VM's reserve on /run/ci it has not written yet (still held back for it)."""
        return max(0, self.reserve - self.used())

    def kill(self):
        p = self.proc
        if p is None or p.poll() is not None:
            return
        for sig, wait in ((signal.SIGTERM, 5), (signal.SIGKILL, 10)):
            try:
                os.killpg(p.pid, sig)
            except (OSError, AttributeError):
                try:
                    p.send_signal(sig)
                except Exception:
                    pass
            end = time.time() + wait
            while time.time() < end:
                if p.poll() is not None:
                    return
                time.sleep(0.05)

    def _limits(self):
        """Why the running VM must be stopped now (None = fine): its disk allowance, the serial cap, a full /run/ci."""
        host, cfg = self.svc.host, self.svc.cfg
        if self.used() > self.allow:
            return "the VM outgrew its disk allowance (%d GB) on %s" % (self.allow >> 30, cfg.tmp)
        if host.used_bytes(os.path.join(self.dir, "serial.log")) > SERIAL_CAP:
            return "the guest wrote more than %d MB of serial output" % (SERIAL_CAP >> 20)
        # the mode this VM launched in, not today's setting: turning the reserve off must not stop every VM that was
        # launched overcommitted at once (they would all meet the 16 MiB floor together)
        overcommitted = self.reserve < self.allow
        if self.evicted or overcommitted:
            free = host.free_bytes(cfg.tmp)
            # once chosen it is stopped even if space came back meanwhile: the choice is logged, and a chosen VM left
            # running would block every later pick
            if self.evicted or (free < OVERCOMMIT_HEADROOM and self.svc.space_victim(free) == self.job_id):
                return "stopped to free %s for the other VMs (it had written %.1f GB, %.1f GB free)" % (
                    cfg.tmp, self.used() / (1 << 30), free / (1 << 30))
        if not overcommitted and host.free_bytes(cfg.tmp) < TMPFS_FLOOR:
            return "%s is full" % cfg.tmp
        return None

    def run(self):
        svc, cfg, host = self.svc, self.svc.cfg, self.svc.host
        t0 = svc.clock()
        state, reason, vm_t0, started = "failed", "", None, False
        fds = []
        try:
            self.report("booting", started=t0)
            if self.image is None or self.image.fd is None:
                raise RuntimeError("no verified base image handed over")
            ids = host.ids() if host.root else None
            win = self.guest == "windows"
            self.runner_id, jit = svc.gh.jit(self.repo, "%s%d" % (RUNNER_NAME_PREFIX, self.job_id),
                                       cfg.labels_for(self.guest) + ([self.job_label] if self.job_label else []))
            svc.log("ci_jit", job=self.job_id, repo=self.repo, runner=self.runner_id)
            # root-only: qemu reaches its files through fds, never by path. A name already taken is never adopted.
            self.dir, self.dir_fd = make_private_dir(cfg.tmp, "job-%d" % self.job_id, svc.log)
            disk, seed = os.path.join(self.dir, "disk.qcow2"), os.path.join(self.dir, "seed.iso")
            # -u: the backing (the verified fd, set 1) is not opened here; the overlay is the guest disk, ci_vm_disk_gb.
            r = host.run(["qemu-img", "create", "-q", "-f", "qcow2", "-u", "-F", "qcow2", "-b",
                          "/dev/fdset/%d" % FDSET["base"], disk, str((WIN_DISK_GB if win else cfg.vm_disk_gb) << 30)], timeout=60)
            if r.returncode != 0:
                raise RuntimeError("qemu-img failed: " + scrub(r.stderr[-200:]))
            src = os.path.join(self.dir, "seed")
            write_seed_dir(self.dir_fd, "seed", seed_files(jit, "ci-%d" % self.job_id, self.repo, svc.npm_registry(), self.guest))
            host.build_iso(src, seed)
            jit = None
            _rm_at(self.dir_fd, "seed")            # through the job folder's fd, never by path
            fds = [_open_for_qemu(disk, write=True), _open_for_qemu(seed), _open_serial(os.path.join(self.dir, "serial.log"))]
            vmfds = {"base": self.image.fd, "disk": fds[0], "seed": fds[1], "serial": fds[2]}
            cpus, mem_gb = (cfg.win_vm_cpus, cfg.win_vm_mem_gb) if win else (svc.vm_cpus(), svc.vm_mem_gb())
            cmd = qemu_cmd(cfg, vmfds, ids, kvm_gid=host.kvm_gid(), cpus=cpus, mem_gb=mem_gb,
                           balloon=False if win else svc.balloon(), guest=self.guest)
            self.proc = host.popen(cmd, os.path.join(self.dir, "qemu.err"), pass_fds=list(vmfds.values()))
            _close_all(fds)
            fds = []
            vm_t0 = svc.clock()
            svc.log("ci_vm_started", job=self.job_id, repo=self.repo, cpus=cpus, mem_gb=mem_gb,
                    disk_gb=WIN_DISK_GB if win else cfg.vm_disk_gb, guest=self.guest)
            next_poll, deadline = vm_t0 + cfg.runner_poll_s, vm_t0 + cfg.timeout_min * 60
            stopped = False
            while self.proc.poll() is None:
                now = svc.clock()
                why = None
                if self.abort.is_set():
                    why = ("failed", "stopped: the host ran short of memory" if self.bumped else "agent stopping")
                elif now >= deadline:
                    why = ("timeout", "job timeout (%d min)" % cfg.timeout_min)
                elif not started and now - vm_t0 >= cfg.start_deadline_s:
                    why = ("timeout", "no job started within %d s" % cfg.start_deadline_s)
                else:
                    lim = self._limits()
                    if lim:
                        why = ("failed", lim)
                if why:
                    state, reason = why
                    stopped = True
                    break
                if now >= next_poll:
                    next_poll = now + cfg.runner_poll_s
                    try:
                        rn = svc.gh.runner(self.repo, self.runner_id)
                        if rn is not None and rn.get("busy"):
                            if self.switch_tries < 5:
                                self._try_switch(t0)
                            if not started:
                                started = True
                                self.hb_at = now + HEARTBEAT_S
                                if not self.switched:
                                    self.report("running", started=t0)
                        elif not started and now - vm_t0 >= IDLE_GRACE_S and self._job_taken_elsewhere():
                            state, reason, stopped = "timeout", "idle: its job ran on another runner and this one got none", True
                            break
                    except GhError as e:
                        svc.log("ci_runner_poll_error", job=self.job_id, error=str(e))
                self.heartbeat(now, t0)
                svc.sleep(cfg.tick_s)
            if not stopped:                        # a stopped VM is killed in the finally below
                rc = self.proc.poll()
                gone = False
                try:
                    gone = svc.gh.runner(self.repo, self.runner_id) is None
                except GhError:
                    pass
                if rc == 0 and (started or gone):
                    state, reason = "done", ""
                else:
                    state = "failed"
                    reason = ("guest powered off before the runner took a job" if rc == 0 else "qemu exited %s" % rc)
                    reason += "\n" + self._tail()
        except Exception as e:
            state, reason = "failed", "%s: %s" % (type(e).__name__, e)
            if os.path.exists(os.path.join(self.dir, "serial.log")):
                reason += "\n" + self._tail()
        finally:
            _close_all(fds)
            self.kill()
            self.hb_at = None
            if self.hb is not None:
                self.hb.join(10)                  # the end row must be the last one the dashboard gets
            if state in ("timeout", "failed"):
                reason = (reason + ("\n" + self._tail() if "\n" not in reason and self.proc is not None else "")).strip()
            ended = svc.clock()
            self._cleanup()
            with svc.lock:
                for k in [k for k, v in svc.claims.items() if v is self]:
                    del svc.claims[k]
                svc.watch.pop(self.row_job_id, None)       # its own end row below covers the job it ran
            vm_s = round(ended - vm_t0, 1) if vm_t0 else 0.0
            self.state = state
            svc.log("ci_vm_end", job=self.job_id, repo=self.repo, state=state, vm_seconds=vm_s, reason=scrub(reason, 200))
            self.report(state, started=t0, ended=ended, vm_seconds=vm_s, reason=reason)    # svc.report scrubs every row

    def _job_taken_elsewhere(self):
        """True only when GitHub shows this VM's own job started or finished on a runner that is not ours (so no queued job
        is left for this VM). Anything unclear (still queued, no runner name yet) keeps the VM. Raises GhError."""
        j = self.svc.gh.job(self.repo, self.job_id)
        name = j.get("runner_name")
        return j.get("status") != "queued" and bool(name) and name != "%s%d" % (RUNNER_NAME_PREFIX, self.job_id)

    def _tail(self):
        out = tail_lines(os.path.join(self.dir, "serial.log"), 40)
        err = tail_lines(os.path.join(self.dir, "qemu.err"), 10)
        return scrub((err + "\n" + out).strip(), 3000)

    def _cleanup(self):
        svc = self.svc
        # the folder first: a VM stopped for space gives its disk back now, not after the runner delete's retries
        fd, self.dir_fd = self.dir_fd, None
        try:
            remove_made_dir(self.dir, fd, svc.log)
        except Exception as e:
            # logged, not raised: _cleanup runs in run()'s finally, and the runner delete and ci_vm_end must still happen
            svc.log("ci_dir_remove_error", job=self.job_id, error=scrub("%s: %s" % (type(e).__name__, e), 200))
        finally:
            # a folder that could not be removed does not come back by waiting on this VM (it leaves `active` right after)
            self.disk_released = True
        self._delete_runner()

    def _delete_runner(self):
        svc = self.svc
        if self.runner_id is not None:
            # GitHub answers 422 while it still thinks the runner is running a job: retry with backoff (about 2 minutes);
            # whatever is left is removed by the hourly offline-runner sweep.
            for wait in list(svc.cfg.delete_backoff) + [None]:
                try:
                    svc.gh.delete_runner(self.repo, self.runner_id)
                    break
                except GhError as e:
                    if e.status != 422 or wait is None:
                        svc.log("ci_runner_delete_error", job=self.job_id, repo=self.repo, error=str(e))
                        break
                    svc.sleep(wait)


# ----------------------------------------------------------------------------------------------- service
def fair_order(cands, priority=()):
    """priority ("owner/repo@sha prefix", front first) puts the matching pushes ahead, in list order. Push-FIFO: every repo's queued jobs in one list, oldest push (the run's created_at) first, then run id, then job id,
    so one push is run through before the next one starts. A candidate that cannot start for its own reason is skipped by
    the caller; only a shared shortage (slots, disk, image) ends the tick."""
    def rank(c):
        for i, e in enumerate(priority):
            repo, _, sha = e.partition("@")
            if c[0].lower() == repo and str(c[1].get("head_sha") or "").lower().startswith(sha):
                return i
        return len(priority)
    return sorted(cands, key=lambda c: (rank(c), parse_iso(c[1].get("created_at")) or 0, c[1].get("id") or 0, c[2]["id"]))


class CiService:
    """The poller + launcher. cap: object with reserve(slots)->bool, release(slots), slots(cpus, mem_gb)->int.

    Shared state and its lock: `active` (job id -> VmRun), `attempts`/`launches`, `building`/`build_wanted` are guarded by
    self.lock; launches, sweeps and build starts happen on the loop thread only; the manifest by _MANIFEST_LOCK (and,
    across processes, the CI flock that loop() holds); the slots by the agent's own gate (cap)."""

    def __init__(self, cfg, gh, host, report, cap, log, fetch_conf=None, clock=time.time, sleep=time.sleep, source=None):
        self.cfg, self.gh, self.host, self.cap = cfg, gh, host, cap
        self._report, self._log, self.fetch_conf = report, log, fetch_conf
        self.clock, self.sleep = clock, sleep
        self.handled = Handled(cfg.state_dir, clock, self._log)
        self.active = {}                  # job id -> VmRun
        self.lock = threading.Lock()
        self.draining = False
        self.etags = {}                   # url -> (etag, json)
        self.skip_until, self.logged = {}, {}
        self.claims = {}                  # job id -> the VM whose runner took it though it was booted for another (memory only)
        self.served = {}                  # repo -> sequence number of its latest VM launch (memory only)
        self.serve_seq = 0
        self.watch = {}                     # job id -> a queued/running row we posted that no VM of ours holds (settled from GitHub)
        self.reported_queued = {}           # queued job id -> when its row was last posted (re-posted every HEARTBEAT_S)
        self.hosted_seen = self._load_hosted()  # GitHub-hosted job id -> {repo, run_id, state, at, meta}: display rows only, never a VM
        self.conf_at = 0.0                # last pull of the queue's CI settings
        self.reported_unlisted = set()    # run ids found only by the unfiltered list (logged once each)
        self.cycle = {}                   # lookups of the current poll cycle (PR heads, branch tips): reset by _poll_state
        self.verdicts = {}                # run id -> "cancelled" / "denied" / None for the current poll cycle
        self.building = None
        self.build_wanted = False         # a build is due but waits for the running VMs to end (no launches meanwhile)
        self.build_request = None         # id of an `agent.py ci-image` request being served
        self.build_guest = "linux"        # the guest OS that request (or the deferred build) is for
        self.queued_linux = 0             # Linux jobs the last poll found waiting: a Windows build waits for 0
        self.build_after = 0.0
        self.latest_check = 0.0
        self.threads = []
        self.attempts = {}                # job id -> failed VMs so far (a VM that ran some other job is refunded)
        self.launches = {}                # job id -> VMs booted in total (a refunded VM is taken off again)
        self.sibling_refunds = {}         # job id -> VMs refunded because they ran a matrix sibling (capped per job)
        self.bounces = {}                 # repo -> times of VMs refunded because they ran a job of another run
        self.bounce_paused = {}           # repo -> until when CI waits for it (too many bounces); both kept in the state dir
        self._load_bounces()
        self.tick_n = 0                   # ticks so far (an image's streaks count ticks in a row)
        self.img_lock = threading.RLock()     # guards `trouble` (the loop thread and a build thread both check images)
        self.trouble = self._load_trouble()   # image name -> {"gone", "stuck", "tick", "at"}: ticks in a row missing /
                                              # unreadable (kept in the state dir)
        self.flaps = {}                   # image name -> {"at": window start, "n": quiet restarts}: see _flap_summaries
        self.tmp_ok = True               # False: the /run/ci mount is not root-only, CI is off for this run
        self.runner_sweep_at = 0.0
        self.runners_swept = False
        self.lock_fd = None
        self.npm = None                   # the shared npm cache (started by loop(), None = off)
        # resource-aware admission (agent/admission.py); `source` reads the host (tests pass a fake)
        self.adm = admission.Admission(source or getattr(host, "source", None) or admission.LinuxSource(), cfg,
                                       admission.Measure(store=(lambda: _state_json(cfg, PEAKS_FILE, self._log),
                                                                lambda d: _write_state_json(cfg, PEAKS_FILE, d))),
                                       clock=clock)
        self.sample_at = None             # last per-VM measurement (every admission.SAMPLE_S)
        self.last_bump = None             # when a VM was last stopped for memory (one per BUMP_GAP_S)
        self.bumped, self.reruns = [], {}  # jobs stopped for memory (repo, run id, job id, ...) and re-runs per run; kept in the state dir
        self.actions_denied = False       # the App may not re-run (403)
        self._load_bumped()

    # logging and reporting never carry secrets
    def log(self, event, **kw):
        self._log(event, **scrub_kw(kw))

    def report(self, row):
        row = dict(row)
        row["reason"] = scrub(row.get("reason") or "", 2000)
        try:
            self._report(row)
        except Exception as e:
            self._log("ci_report_error", error=scrub(str(e), 200))

    def space_victim(self, free):
        """Job id of the one VM to stop for space now, or None. Only a VM that wrote more than its reserve is picked (the
        launch gate promised the others that much), the most over it first, a tie to the newest; only below the 16 MiB
        floor is the biggest writer picked even under its reserve. Chosen once under the lock: while a chosen VM still
        holds its folder, nobody else is picked; once its folder is gone (its runner delete may still be retrying) the
        next low-space check picks again."""
        with self.lock:
            vms = [v for v in self.active.values() if not v.disk_released]
            for vm in vms:
                if vm.evicted:
                    return vm.job_id
            over = [v for v in vms if v.used() > v.reserve]
            if over:
                vm = max(over, key=lambda v: (v.used() - v.reserve, v.seq))
            else:
                # below the floor: the biggest writer, whatever its reserve; a VM that wrote nothing frees nothing
                wrote = [v for v in vms if v.used() > 0] if free < TMPFS_FLOOR else []
                if not wrote:
                    return None
                vm = max(wrote, key=lambda v: (v.used(), v.seq))
            vm.evicted = True
            self.log("ci_vm_stopped_for_space", job=vm.job_id, used_gb=round(vm.used() / (1 << 30), 1),
                     free_gb=round(free / (1 << 30), 1), running=len(vms))
            return vm.job_id

    def once(self, key, event, every=3600, **kw):
        now = self.clock()
        if now - self.logged.get(key, -1e18) >= every:
            self.logged[key] = now
            self.log(event, **kw)

    # ---- startup sweep (after a crash or a reload), run once the CI lock is held --------------------------------
    def sweep(self):
        if self.host.root:
            try:
                for pid in self.host.stray_vm_pids(self.host.ids()[0]):
                    try:
                        os.kill(pid, signal.SIGKILL)
                        self.log("ci_sweep_killed_vm", pid=pid)
                    except OSError:
                        pass
            except (KeyError, OSError):
                pass
        try:                                          # leftovers of a crashed run: removed through the folder's fd,
            tfd = os.open(self.cfg.tmp, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            tfd = None
        if tfd is not None:
            try:
                for n in os.listdir(tfd):
                    try:
                        st = os.stat(n, dir_fd=tfd, follow_symlinks=False)
                    except OSError:
                        continue
                    if not SWEEP_NAME_RE.fullmatch(n) or st.st_uid not in trusted_uids():
                        self.log("ci_sweep_skipped", name=n, hint="not a folder of this agent: left alone")
                        continue
                    _rm_at(tfd, n)
                    self.log("ci_sweep_removed", name=n)
            except OSError:
                pass
            finally:
                os.close(tfd)
        for n in sweep_img_dir(self.cfg):
            self.log("ci_sweep_removed", name=n)
        warn = share_root_warning(self.cfg)
        if warn:
            self.log("ci_images_share_writable", advice=warn)

    def sweep_runners(self, everything=False):
        """Delete leftover unraid-ci-* runners: all of them at startup, only offline ones later; never one of a VM in
        `active` (checked per runner under the lock: a VM is in `active` before its runner is minted)."""
        self.runner_sweep_at = self.clock()
        for repo in list(self.cfg.repos):
            try:
                for rn in self.gh.list_runners(repo):
                    name = str(rn.get("name", ""))
                    if not name.startswith(RUNNER_NAME_PREFIX) or not (everything or rn.get("status") == "offline"):
                        continue
                    with self.lock:
                        live = {vm.runner_id for vm in self.active.values()}
                        live_names = {"%s%d" % (RUNNER_NAME_PREFIX, j) for j in self.active}
                    if rn.get("id") in live or name in live_names:
                        continue
                    self.gh.delete_runner(repo, rn["id"])
                    self.log("ci_sweep_runner_deleted", repo=repo, runner=rn.get("id"))
            except GhError as e:
                self.log("ci_sweep_runners_skipped", repo=repo, error=str(e))

    def after_vm(self, repo, job_id, ran_job=False, run_id=None, runner_id=None):
        """A VM we booted for `job_id` has ended (and is out of `active`). GitHub gives a job to ANY runner whose labels
        cover it (the guest hook does not pin the run: see the README), so our VM may have run some other job and left
        this one queued. A matrix sibling (a job of the same run) is that run's own work, done by a VM we booted: the
        attempt AND the launch are refunded, so no number of siblings can use up this job's budget; no bounce. The refunds
        per job are capped (SIBLING_REFUNDS_MAX when the run's job count is unknown, else that count, from the jobs API
        total_count): past the cap a sibling counts as an ordinary launch, so LAUNCHES_MAX still bounds a job whose VMs keep
        landing elsewhere. A job of another run (or repo) is a bounce: the attempt and launch are refunded and the bounce
        counts towards BOUNCES_MAX. When the lookup fails the job is treated as foreign but nothing is refunded: a bounce,
        and the attempt stands. Forget the job (the next poll launches again if it is still queued) unless it failed
        ATTEMPTS_MAX times or had LAUNCHES_MAX VMs; such a give-up is kept in memory only (a restart tries again)."""
        try:
            status = self.gh.job(repo, job_id).get("status")
        except GhError:
            status = None                 # unknown: the poller only picks it up again if it is still queued
        if status not in ("queued", None):
            return
        other = ran_job and status == "queued"          # our VM ran a job and ours is still queued: it ran another one
        sibling, total = self._sibling_lookup(repo, run_id, job_id, runner_id) if other else (False, None)
        cap = total if isinstance(total, int) and not isinstance(total, bool) and total > 0 else SIBLING_REFUNDS_MAX
        refunded = False
        with self.lock:
            if other and sibling is not None and self.attempts.get(job_id, 0) > 0:
                if sibling is False:
                    refunded = True
                elif self.sibling_refunds.get(job_id, 0) < cap:
                    self.sibling_refunds[job_id] = self.sibling_refunds.get(job_id, 0) + 1
                    refunded = True
                if refunded:
                    self.attempts[job_id] -= 1          # a sibling or a foreign job: not a failure of ours
                    if self.launches.get(job_id, 0) > 0:
                        self.launches[job_id] -= 1      # and the VM that ran it does not use up this job's launches
            a, n = self.attempts.get(job_id, 0), self.launches.get(job_id, 0)
        bounced = other and sibling is not True
        if bounced:
            self._note_bounce(repo)
        if a < ATTEMPTS_MAX and n < LAUNCHES_MAX:
            self.handled.discard(job_id)
            if status == "queued":
                self.log("ci_job_still_queued", repo=repo, job=job_id, failed=a, launches=n,
                         **({"ran_sibling": True} if sibling else {"sibling_unknown": True} if other and sibling is None
                            else {}))
        elif status == "queued":
            self.log("ci_job_gave_up", repo=repo, job=job_id, failed=a, launches=n)

    def _ran_sibling(self, repo, run_id, job_id, runner_id):
        """True / False / None, see _sibling_lookup."""
        return self._sibling_lookup(repo, run_id, job_id, runner_id)[0]

    def _sibling_lookup(self, repo, run_id, job_id, runner_id):
        """Did our VM (runner `runner_id`, booted for `job_id`) run another job of the SAME run, a matrix sibling? Looked up
        in the run's job list (a job keeps the id of the runner that ran it; the runner id cannot be forged, so a hit ran a
        real job of this run). -> (True (a sibling), False (not in this run: a job of another run or repo) or None
        (unknown: no run or runner id, or the lookup failed), the run's job count from the API or None)."""
        if run_id is None or runner_id is None:
            return None, None
        total = None
        for page in (1, 2, 3):                                  # a matrix has at most 256 jobs
            try:
                st, _, d = self.gh.get(repo, {"actions": "read"}, "/repos/%s/actions/runs/%d/jobs?filter=latest&per_page=100"
                                       "&page=%d" % (repo, int(run_id), page))
            except Exception:
                return None, None
            if st != 200 or not isinstance(d, dict):
                return None, None
            if page == 1:
                total = d.get("total_count")
            jobs = d.get("jobs") or []
            if any(isinstance(j, dict) and j.get("id") != job_id and j.get("runner_id") == runner_id for j in jobs):
                return True, total
            if len(jobs) < 100:
                return False, total
        return False, total

    def _load_bounces(self):
        """Read back the bounce times and pauses (state dir): a restart does not reset the guard. At most BOUNCES_MAX
        times per repo (the newest), finite ones only, and no pause longer than BOUNCE_WINDOW_S from now; anything the
        file holds that cannot be read so (junk of any kind) leaves the guard empty, with one line."""
        d = _state_json(self.cfg, BOUNCE_FILE, self._log)
        now = self.clock()
        try:
            for repo, ts in (d.get("bounces") or {}).items():
                if isinstance(repo, str) and isinstance(ts, list):
                    ok = (float(t) for t in ts if isinstance(t, (int, float)) and not isinstance(t, bool))
                    self.bounces[repo] = sorted(t for t in ok if math.isfinite(t))[-BOUNCES_MAX:]
            for repo, until in (d.get("paused") or {}).items():
                if isinstance(repo, str) and isinstance(until, (int, float)) and math.isfinite(float(until)):
                    until = min(float(until), now + BOUNCE_WINDOW_S)
                    self.bounce_paused[repo] = until
                    self.skip_until[repo] = max(self.skip_until.get(repo, 0), until)
        except Exception as e:
            self.bounces, self.bounce_paused, self.skip_until = {}, {}, {}
            self._log("ci_state_unreadable", file=BOUNCE_FILE, error=type(e).__name__, hint="treated as empty")

    def _save_bounces(self, now):
        """Write the bounce times still in the window and the pauses still running. Call with self.lock held."""
        doc = {"bounces": {r: [t for t in b if 0 <= now - t < BOUNCE_WINDOW_S] for r, b in self.bounces.items()},
               "paused": {r: u for r, u in self.bounce_paused.items() if u > now}}
        doc["bounces"] = {r: b for r, b in doc["bounces"].items() if b}
        try:
            _write_state_json(self.cfg, BOUNCE_FILE, doc)
        except OSError as e:
            self._log("ci_state_write_error", file=BOUNCE_FILE, error=scrub(str(e), 200))

    def _note_bounce(self, repo):
        """A VM of ours ran a job of another run of `repo`. At most BOUNCES_MAX of those per hour per repo, else CI pauses
        for that repo (only that one) until the hour is up (one log line). Kept in the state dir across restarts."""
        now = self.clock()
        with self.lock:
            b = [t for t in self.bounces.get(repo, []) if 0 <= now - t < BOUNCE_WINDOW_S] + [now]   # a stamp from the future (clock set back) goes
            self.bounces[repo] = b
            over = len(b) >= BOUNCES_MAX
            if over:
                self.skip_until[repo] = max(self.skip_until.get(repo, 0), b[0] + BOUNCE_WINDOW_S)
                self.bounce_paused[repo] = self.skip_until[repo]
            self._save_bounces(now)
        if over:
            self.once(("bounce", repo), "ci_repo_bounce_paused", every=BOUNCE_WINDOW_S, repo=repo, bounces=len(b),
                      resume_s=int(b[0] + BOUNCE_WINDOW_S - now),
                      hint="%d VMs in an hour ran another job of this repo: CI waits for this repo until the hour is up" % len(b))

    # ---- polling -----------------------------------------------------------------------------------------------
    def _get_etagged(self, repo, path):
        et, cached = self.etags.get(path, (None, None))
        st, hd, d = self.gh.get(repo, {"actions": "read"}, path, etag=et)
        if st == 304 and cached is not None:
            return cached
        if st != 200 or not isinstance(d, dict):
            msg = (d or {}).get("message", "") if isinstance(d, dict) else "refused"
            raise GhError(429 if "rate limit" in msg.lower() else st, msg)
        if hd.get("etag"):
            self.etags[path] = (hd["etag"], d)
        return d

    # ---- superseded runs: cancelled instead of given a VM ---------------------------------------------------------
    def _lookup(self, key, repo, perms, path):
        """One GET per poll cycle for `key` -> (status, json); raises GhError when it cannot be asked."""
        if key not in self.cycle:
            st, _, d = self.gh.get(repo, perms, path)
            self.cycle[key] = (st, d)
        return self.cycle[key]

    def _default_branch(self, repo):
        st, d = self._lookup(("repo", repo), repo, {"metadata": "read"}, "/repos/%s" % repo)
        if st == 200 and isinstance(d, dict) and d.get("default_branch"):
            return d["default_branch"]
        return None

    @staticmethod
    def _newer_run(run, recent, event):
        """True when `recent` holds a run that replaces `run`: same workflow, event and branch, a different head sha, created
        later, and not one that never ran (cancelled, skipped, startup_failure)."""
        when = parse_iso(run.get("created_at"))
        branch = run.get("head_branch")
        if not (branch and when and run.get("workflow_id") is not None):
            return False
        for o in recent:
            if (o.get("id") != run.get("id") and o.get("event") == event and o.get("workflow_id") == run.get("workflow_id")
                    and o.get("head_branch") == branch and o.get("head_sha") and o.get("head_sha") != run.get("head_sha")
                    and o.get("conclusion") not in ("cancelled", "skipped", "startup_failure")
                    and (parse_iso(o.get("created_at")) or 0) > when):
                return True
        return False

    def _why_superseded(self, repo, run, recent):
        """-> why the run is not needed any more ("closed", "head moved", "newer run", "branch moved"), else None.
        Anything unclear (missing data, API error) is None: the run is served as before."""
        ev, sha, branch = run.get("event"), run.get("head_sha"), run.get("head_branch")
        if not sha:
            return None
        if (run.get("run_attempt") or 1) > 1:                   # a manual re-run of an older run: somebody asked for it
            return None
        if ev == "pull_request":
            reasons = []
            for pr in run.get("pull_requests") or []:
                num = pr.get("number") if isinstance(pr, dict) else None
                if not isinstance(num, int):
                    continue
                st, d = self._lookup(("pr", repo, num), repo, {"pull_requests": "read"}, "/repos/%s/pulls/%d" % (repo, num))
                if st != 200 or not isinstance(d, dict):
                    return None
                if d.get("state") == "closed" or d.get("merged"):
                    reasons.append("closed")
                    continue
                cur = (d.get("head") or {}).get("sha")
                if not (cur and cur != sha):
                    return None                              # this PR is open and current: somebody needs the run
                reasons.append("head moved")
            if reasons:
                if "head moved" in reasons and not self._newer_run(run, recent, "pull_request"):
                    return None
                return "head moved" if "head moved" in reasons else "closed"
            return "newer run" if self._newer_run(run, recent, "pull_request") else None
        if ev == "push" and branch:
            default = self._default_branch(repo)
            if not default or branch == default:
                return None
            ref = urllib.parse.quote(branch, safe="/")
            st, d = self._lookup(("ref", repo, branch), repo, {"contents": "read"}, "/repos/%s/git/ref/heads/%s" % (repo, ref))
            if st == 200 and isinstance(d, dict):
                cur = (d.get("object") or {}).get("sha")
                return "branch moved" if cur and cur != sha and self._newer_run(run, recent, "push") else None
            if st == 404:                                    # no such branch; a tag push carries its name here too
                st2, _ = self._lookup(("tag", repo, branch), repo, {"contents": "read"}, "/repos/%s/git/ref/tags/%s" % (repo, ref))
                return "branch moved" if st2 == 404 and self._newer_run(run, recent, "push") else None
        return None

    def superseded(self, repo, run, recent):
        """-> "cancelled" (cancelled now), "denied" (needed to cancel, GitHub said 403) or None (serve it). One lookup and
        one cancel per run per poll cycle."""
        if not self.cfg.skip_superseded:
            return None
        rid = run["id"]
        if rid not in self.verdicts:
            res = None
            try:
                why = self._why_superseded(repo, run, recent)
            except GhError:
                why = None
            if why:
                try:
                    st, _, _ = self.gh.call(repo, {"actions": "write"}, "POST", "/repos/%s/actions/runs/%d/cancel" % (repo, rid))
                except GhError as e:
                    st = e.status
                if st in (202, 409):                         # 409: it already ended or is ending
                    self.log("ci_run_superseded", repo=repo, run=rid, reason=why, http=st)
                    res = "cancelled"
                elif st == 403:
                    self.once(("cancel403", repo), "ci_cancel_refused", every=1e18, repo=repo, run=rid, http=403, reason=why,
                              hint="the App needs Actions: Read and write to cancel superseded runs (or set "
                                   "CPU_RUNNER_CI_SKIP_SUPERSEDED=0); such runs are skipped, not given a VM")
                    res = "denied"
            self.verdicts[rid] = res
        return self.verdicts[rid]

    def scan_repo(self, repo):
        """-> list of (run, job) candidates ours to run; refusals are handled here (logged, reported, remembered)."""
        out = []
        keep, seen, listed = set(), set(), []
        for status in LIVE_RUN:                          # a run turns in_progress as soon as ANY of its jobs starts
            lp = "/repos/%s/actions/runs?status=%s&per_page=30" % (repo, status)
            keep.add(lp)
            for run in (self._get_etagged(repo, lp).get("workflow_runs") or []):
                if run.get("status") in LIVE_RUN and run["id"] not in seen:
                    seen.add(run["id"])
                    listed.append(run)
        # GitHub's status filter can leave out a run whose own status is still queued: also read the newest runs unfiltered
        up = "/repos/%s/actions/runs?per_page=30" % repo
        keep.add(up)
        recent = list(self._get_etagged(repo, up).get("workflow_runs") or [])      # newest runs of any status
        for run in recent:
            if run.get("status") in LIVE_RUN and run["id"] not in seen:
                seen.add(run["id"])
                listed.append(run)
                if run["id"] not in self.reported_unlisted:
                    self.reported_unlisted.add(run["id"])
                    if len(self.reported_unlisted) > 2000:
                        self.reported_unlisted.clear()
                    self.log("ci_run_unlisted", repo=repo, run=run["id"],
                             hint="found only by the unfiltered run list; GitHub's status filter left it out")
        hosted_live = set()
        for run in listed:
            path = "/repos/%s/actions/runs/%d/jobs?filter=latest&per_page=100" % (repo, run["id"])
            keep.add(path)
            jobs = self._get_etagged(repo, path)
            for job in (jobs.get("jobs") or []):
                if self._is_hosted(job) and run_refusal(repo, run) is None:
                    if job.get("status") in ("queued", "in_progress"):
                        hosted_live.add(job["id"])
                        self._report_hosted(repo, run, job)
                    continue
                if job.get("status") != "queued" or self.handled.has(job["id"]):
                    continue
                if not labels_ours(job.get("labels"), self.cfg.label):
                    continue
                why = run_refusal(repo, run)
                if why:
                    self.handled.add(job["id"])
                    self.log("ci_refused", repo=repo, run=run["id"], job=job["id"], run_event=run.get("event"), reason=why)
                    self.report(dict(repo=repo, run_id=run["id"], job_id=job["id"], state="refused", reason=why, **job_meta(run, job)))
                    continue
                sup = self.superseded(repo, run, recent)
                if sup:                                  # cancelled: never retried; denied: not retried until a restart
                    self.handled.add(job["id"], persist=(sup == "cancelled"))
                    continue
                with self.lock:
                    seen = self.reported_queued.get(job["id"])
                    mine = job["id"] in self.active        # a VM of ours holds it: its own rows say where it is
                self._watch(repo, run["id"], job["id"], job_meta(run, job))
                now = self.clock()
                if seen is None or (not mine and now - seen >= HEARTBEAT_S) or now < seen:
                    if len(self.reported_queued) > 2000:
                        self.reported_queued.clear()
                    self.reported_queued[job["id"]] = now
                    self.report(dict(repo=repo, run_id=run["id"], job_id=job["id"], state="queued", **job_meta(run, job)))
                out.append((run, job))
        for jid in [j for j, h in self.hosted_seen.items() if h["repo"] == repo and j not in hosted_live]:
            h = self.hosted_seen.pop(jid)             # finished (or its run left the lists): one last row so it clears
            self.report(dict(repo=repo, run_id=h["run_id"], job_id=jid, state="done", hosted=True, ended=self.clock(), **h["meta"]))
            self._save_hosted()
        for p in [p for p in self.etags if "/repos/%s/" % repo in p and p not in keep]:
            del self.etags[p]
        return out

    def _is_hosted(self, job):
        """A job for a GitHub-hosted runner: not ours and not any self-hosted runner."""
        ls = {str(x).lower() for x in (job.get("labels") or [])}
        return isinstance(job.get("id"), int) and "self-hosted" not in ls and not labels_ours(job.get("labels"), self.cfg.label)

    def _report_hosted(self, repo, run, job):
        """Display only (hosted=1 rows): no VM, no runner, no handled/attempt state. Re-posted on a state change and every
        HEARTBEAT_S. Adds no GitHub call: the job lists are the ones scan_repo already reads."""
        state = "queued" if job["status"] == "queued" else "running"
        now = self.clock()
        h = self.hosted_seen.get(job["id"])
        if h and h["state"] == state and h["at"] <= now < h["at"] + HEARTBEAT_S:
            return
        if h is None and len(self.hosted_seen) >= 2000:
            return
        meta = job_meta(run, job)
        self.hosted_seen[job["id"]] = {"repo": repo, "run_id": run["id"], "state": state, "at": now, "meta": meta}
        self._save_hosted()
        kw = {"started": parse_iso(job.get("started_at"))} if state == "running" and parse_iso(job.get("started_at")) else {}
        self.report(dict(repo=repo, run_id=run["id"], job_id=job["id"], state=state, hosted=True, **dict(meta, **kw)))

    def _load_hosted(self):
        """The hosted rows the last run left queued/running (state dir); an entry that does not read back cleanly is dropped."""
        out = {}
        for jid, h in list(_state_json(self.cfg, HOSTED_FILE, self._log).items())[:2000]:
            if (str(jid).isdigit() and isinstance(h, dict) and isinstance(h.get("repo"), str) and REPO_RE.match(h["repo"])
                    and isinstance(h.get("run_id"), int) and isinstance(h.get("at"), (int, float))
                    and h.get("state") in ("queued", "running") and isinstance(h.get("meta"), dict)):
                meta = {k: v for k, v in h["meta"].items() if k in ("branch", "workflow", "job", "sha") and isinstance(v, str)}
                out[int(jid)] = dict(repo=h["repo"], run_id=h["run_id"], state=h["state"], at=float(h["at"]), meta=meta)
        return out

    def _save_hosted(self):
        try:
            _write_state_json(self.cfg, HOSTED_FILE, {str(j): h for j, h in self.hosted_seen.items()})
        except OSError as e:
            self.once("hosted-save", "ci_state_write_error", every=600, file=HOSTED_FILE, error=scrub(str(e), 200))

    def _watch(self, repo, run_id, jid, meta):
        """Remember a row we posted as queued/running; settle_rows finishes it if its job ends up on a runner that is not ours."""
        now = self.clock()
        with self.lock:
            w = self.watch.get(jid)
            if w is None and len(self.watch) < 2000:
                w = self.watch[jid] = dict(repo=repo, run_id=run_id, meta=meta, next=0, deadline=now + self.cfg.timeout_min * 60)
            if w is not None:
                w["seen"] = self.tick_n                # still in the queued list this tick: nothing to settle

    def settle_rows(self):
        """Finish the rows of jobs that left the queue without a VM of ours holding them (a runner of ours was handed another
        job, so this one ran elsewhere): ask GitHub at most once a minute per job until it is completed, give up at the job
        timeout. Runs on the loop thread, no new thread."""
        now = self.clock()
        with self.lock:
            items = list(self.watch.items())
            live = set(self.active) | set(self.claims)
        for jid, w in items:
            if now > w["deadline"]:
                self.watch.pop(jid, None)
                continue
            if jid in live or w.get("seen", -9) >= self.tick_n - 1 or now < w["next"]:
                continue
            w["next"] = now + 60
            try:
                j = self.gh.job(w["repo"], jid)
            except GhError:
                continue
            if j.get("status") != "completed":
                continue
            self.watch.pop(jid, None)
            ok = j.get("conclusion") in ("success", "neutral", "skipped")
            kw = {"started": parse_iso(j.get("started_at"))} if parse_iso(j.get("started_at")) else {}
            self.report(dict(repo=w["repo"], run_id=w["run_id"], job_id=jid, state="done" if ok else "failed",
                             ended=parse_iso(j.get("completed_at")) or now,
                             reason="" if ok else "GitHub: %s" % str(j.get("conclusion"))[:40], **dict(w["meta"], **kw)))

    def poll(self):
        return fair_order(self._poll_state(), self.cfg.priority)

    def _poll_state(self):
        cands = []
        now = self.clock()
        self.cycle, self.verdicts = {}, {}
        with self.lock:                   # a clock set back while running: no wait is ever longer than the window from now
            cap = now + BOUNCE_WINDOW_S
            for d in (self.skip_until, self.bounce_paused):
                for r in [r for r, u in d.items() if u > cap]:
                    d[r] = cap
        for repo in list(self.cfg.repos):
            if self.skip_until.get(repo, 0) > now:
                continue
            try:
                cands += [(repo, r, j) for r, j in self.scan_repo(repo)]
            except GhError as e:
                if e.status in (401, 403, 404, 422):
                    self.skip_until[repo] = now + 600
                    self.once(("skip", repo), "ci_repo_skipped", repo=repo, http=e.status,
                              reason="cannot read this repo's Actions (a private repo needs the App's Actions: Read permission, "
                                     "or the App is not installed on it); skipped for 10 minutes")
                else:
                    self.once(("err", repo), "ci_poll_error", every=60, repo=repo, error=str(e))
        self.queued_linux = sum(1 for _, _, j in cands if job_guest(j.get("labels")) != "windows")
        return cands

    # ---- launching ---------------------------------------------------------------------------------------------
    def share_usable(self):
        """The agent's images folder can be opened (made if missing); else one line every 5 minutes and the lane waits."""
        try:
            os.close(open_img_dir(self.cfg, self.log))
            return True
        except ImageError as e:
            self.once("imgdir", "ci_lane_refused", every=300, error=str(e),
                      hint="the CI images folder is not usable: mount the owner-set array path at %s (see README); "
                           "never /cache" % self.cfg.img_root)
            return False

    def current_image(self, guest="linux"):
        """The newest base image that passes the integrity check, as an ImageHandle holding the verified fd (the caller
        closes it), else None. See _check_images for what an unusable image means."""
        return self._check_images(guest)[0]

    def _check_images(self, guest="linux"):
        """-> (ImageHandle or None, transient). Newest first. An image that FAILS the integrity check (wrong owner, mode or
        size, hash mismatch, not a plain file, a link at its name) is dropped (manifest entry and file); one larger than
        the guest disk (ci_vm_disk_gb) is skipped. Any other trouble opening or reading it (EMFILE, EIO, EACCES, ENOENT
        while the Unraid mover relocates the file) is transient: nothing is dropped and, for the first GONE_TICKS - 1
        ticks of it, `transient` is True and the caller refuses this launch (no attempt counted) and looks again next
        tick. On GONE_TICKS ticks in a row such an image is passed over for the newest older one that checks out (none:
        (None, False), so ensure_image builds one under its usual rate limit); a file MISSING on GONE_TICKS ticks in a row
        is forgotten. The streaks are kept by _trouble_seen and re-checked every tick by recheck_images."""
        with self.img_lock:                     # the loop thread and a build thread both look
            return self._check_images_locked(guest)

    def _check_images_locked(self, guest="linux"):
        try:
            dfd = open_img_dir(self.cfg, self.log)
        except ImageError as e:
            self.once("imgdir", "ci_lane_refused", every=300, error=str(e),
                      hint="the CI images folder is not usable: mount the owner-set array path at %s (see README); "
                           "never /cache" % self.cfg.img_root)
            return None, False
        try:
            disk_gb = WIN_DISK_GB if guest == "windows" else self.cfg.vm_disk_gb
            for _, name, meta in _images_at(self.cfg, dfd, all_entries=True, guest=guest):
                rec = self.trouble.get(name)
                if rec is not None and rec["tick"] == self.tick_n:     # found in trouble this tick already: not read again
                    if rec["stuck"] >= GONE_TICKS:
                        continue
                    return None, True
                try:
                    h = verify_image(dfd, name, meta)
                except ImageTransient as e:
                    if self._on_transient(dfd, name, e) == "wait":
                        return None, True
                    continue                            # dropped, or unreadable for GONE_TICKS ticks: try an older one
                except ImageError as e:
                    self._drop_bad(dfd, name, e)
                    continue
                self._trouble_seen(name)                # it checks out: any streak ends here
                if h.vsize > disk_gb << 30:
                    h.close()
                    self.once(("big", name), "ci_image_too_large", image=name, size_gb=h.vsize >> 30,
                              disk_gb=disk_gb)
                    continue
                return h, False
            return None, False
        finally:
            os.close(dfd)

    def recheck_images(self):
        """Once per tick, whether or not a launch is due: check again every image that has a streak, so that a streak
        only ever counts ticks in a row (a tick with another outcome resets or ends it)."""
        with self.img_lock:
            self._flap_summaries()
            if not self.trouble:
                return
            try:
                dfd = open_img_dir(self.cfg, create=False)
            except ImageError:
                return                                  # nothing seen this tick: the streaks neither grow nor reset
            try:
                man = read_manifest(self.cfg)
                for name in list(self.trouble):
                    if name not in man:
                        self._trouble_end(name, "no longer in the manifest")
                        continue
                    try:
                        verify_image(dfd, name, man[name]).close()
                    except ImageTransient as e:
                        self._on_transient(dfd, name, e)
                        continue
                    except ImageError as e:
                        self._drop_bad(dfd, name, e)
                        continue
                    self._trouble_seen(name)
            finally:
                os.close(dfd)

    def _on_transient(self, dfd, name, e):
        """Count this tick's transient error of image `name`. -> "dropped" (missing GONE_TICKS ticks in a row: forgotten,
        so one is built), "skip" (unreadable GONE_TICKS ticks in a row: an older image is used) or "wait"."""
        gone, stuck = self._trouble_seen(name, e)
        if e.gone and gone >= GONE_TICKS:
            self._trouble_end(name, "dropped: missing %d ticks in a row" % GONE_TICKS)
            self.log("ci_image_dropped", error=str(e), ticks=GONE_TICKS,
                     hint="the file has been missing for %d ticks in a row: forgotten, a new one is built" % GONE_TICKS)
            drop_image(self.cfg, dfd, name)
            return "dropped"
        return "skip" if stuck >= GONE_TICKS else "wait"

    def _drop_bad(self, dfd, name, e):
        self._trouble_end(name, "dropped: integrity check failed")
        self.log("ci_image_dropped", error=str(e), hint="failed the integrity check: deleted, a new one is built")
        drop_image(self.cfg, dfd, name)

    def _trouble_seen(self, name, e=None):
        """Record this tick's outcome for image `name`: e None = it checked out, else its ImageTransient (e.gone: ENOENT).
        A tick counts once however often the image is checked in it; a tick whose outcome is not ENOENT resets the
        missing streak; a clean check ends both streaks. One line when the trouble starts (ci_image_unreadable) and one
        when it ends (ci_image_unreadable_ended), never one every few minutes. A streak read back after a restart goes on
        (an observation within half a poll interval of the last one counted is the same tick, so a restart loop cannot
        inflate it). -> (ticks missing in a row, ticks unreadable in a row).
        After a restart the first look counts as a new tick only RESTART_TICK_S (0.9 x POLL_S) or more after the last
        counted one, by the stamp kept in the state dir (a stamp in the future, from a clock set back, is taken as now),
        so a restart loop cannot inflate it. Trouble that starts again within FLAP_WINDOW_S of a logged end is quiet:
        no start or end line, counted for the hourly ci_image_flapping line instead."""
        rec = self.trouble.get(name)
        if e is None:
            if rec is not None:
                self._trouble_end(name, "it checks out again")
            return 0, 0
        now = self.clock()
        changed = False
        if rec is None:
            rec = self.trouble[name] = {"gone": 0, "stuck": 0, "tick": None, "at": now}
            f = self.flaps.get(name)
            if f is not None and 0 <= now - f["at"] < FLAP_WINDOW_S:
                rec["quiet"] = True                     # flapping: counted, no line (see _flap_summaries)
                f["n"] += 1
            else:
                self.log("ci_image_unreadable", image=name, error=str(e),
                         hint="not an integrity failure: kept, no launch from it for now; after %d ticks in a row an "
                              "older verified image is used (none: one is built)%s"
                              % (GONE_TICKS, ", and a file still missing then is forgotten" if e.gone else ""))
        elif rec.pop("restored", False):
            if not rec["at"] <= now:
                rec["at"], changed = now, True          # a stamp in the future (the clock was set back): taken as now
            if now - rec["at"] < RESTART_TICK_S:
                rec["tick"] = self.tick_n               # counted just before a restart: this is still that tick
        if rec["tick"] != self.tick_n:
            rec["stuck"] += 1
            rec["gone"] = rec["gone"] + 1 if e.gone else 0
            rec["tick"], rec["at"] = self.tick_n, now
            changed = True
        elif not e.gone and rec["gone"]:
            rec["gone"] = 0                             # the same tick saw another error too: not missing in a row
            changed = True
        if changed:
            self._save_trouble()
        return rec["gone"], rec["stuck"]

    def _trouble_end(self, name, how):
        rec = self.trouble.pop(name, None)
        if rec is not None:
            self._save_trouble()
            if not rec.get("quiet"):
                self.log("ci_image_unreadable_ended", image=name, ticks=rec["stuck"], how=how)
                self.flaps[name] = {"at": self.clock(), "n": 0}

    def _flap_summaries(self):
        """Once per tick: for each image whose trouble ended less than FLAP_WINDOW_S ago (and so starts again quietly),
        at the end of the window one ci_image_flapping line with how often it started again, and a new window; a window
        with none ends the quiet (the next start and end are logged again). Call with img_lock held."""
        now = self.clock()
        for name, f in list(self.flaps.items()):
            if 0 <= now - f["at"] < FLAP_WINDOW_S:
                continue
            if f["n"]:
                self.log("ci_image_flapping", image=name, flaps=f["n"], unreadable_now=name in self.trouble,
                         hint="it keeps becoming unreadable and readable again: one line per hour while it does")
                f["at"], f["n"] = now, 0
            else:
                del self.flaps[name]
                rec = self.trouble.get(name)
                if rec is not None:
                    rec.pop("quiet", None)              # still unreadable: its end is logged again

    def _load_trouble(self):
        """The streaks kept in the state dir. A file that cannot be read whole (junk of any kind, such as 1e999 where a
        count belongs) is treated as empty, with one line."""
        out = {}
        try:
            for name, r in _state_json(self.cfg, TROUBLE_FILE, self._log).items():
                if not (IMG_NAME_RE.fullmatch(str(name)) and isinstance(r, dict)):
                    continue
                at = float(r.get("at", 0))
                out[name] = {"gone": max(0, int(r.get("gone", 0))), "stuck": max(0, int(r.get("stuck", 0))),
                             "at": at if math.isfinite(at) else 0.0, "tick": None, "restored": True}
        except Exception as e:
            self._log("ci_state_unreadable", file=TROUBLE_FILE, error=type(e).__name__, hint="treated as empty")
            return {}
        return out

    def _save_trouble(self):
        try:
            _write_state_json(self.cfg, TROUBLE_FILE, {n: {"gone": r["gone"], "stuck": r["stuck"], "at": r["at"]}
                                                       for n, r in self.trouble.items()})
        except OSError as e:
            self.once("trouble-save", "ci_state_write_error", every=600, file=TROUBLE_FILE, error=scrub(str(e), 200))

    def _gate(self, extra=0):
        """Why no VM may start now (None = may start). Call with self.lock held. extra: see admit."""
        if self.draining:
            return "draining"
        if self.building is not None or self.build_wanted:
            return "image build"                 # never a job VM beside a build (LOW-13)
        if self.cfg.scale == "fixed":
            if len(self.active) >= self.cfg.max_vms:
                return "max VMs"
            return None
        why = self.admit(extra=extra)["reason"]
        if why:
            self.once(("held", why), "ci_launch_held", every=300, reason=why, running=len(self.active))
        return why or None

    def win_extra(self):
        """Bytes by which one Windows VM (its RAM plus the overlay it may write to the RAM disk) exceeds the expected size
        of a Linux one: what admission must find room for on top of the usual guards."""
        e = self.adm.expect()
        return max(0, ((self.cfg.win_vm_mem_gb + WIN_OVERLAY_GB) << 30) - int(e["mem"] + e["disk"]))

    def vm_cpus(self):
        return self.adm.guest_cpus()

    def vm_mem_gb(self):
        return self.adm.guest_mem_gb()

    def balloon(self):
        """True when VMs are booted with free-page-reporting (asked of qemu once; one line says which)."""
        fn = getattr(self.host, "balloon_supported", None)
        ok = bool(fn()) if fn else False
        self.once("balloon", "ci_balloon", every=1e18, free_page_reporting=ok,
                  hint="guest RAM is returned to the host as the guest frees it" if ok else
                       "this qemu has no virtio-balloon free-page-reporting: skipped, measured RAM may stay high")
        return ok

    def _vm_list(self):
        win = (self.cfg.win_vm_mem_gb + WIN_OVERLAY_GB) << 30
        return [dict({"job": j, "pid": getattr(v.proc, "pid", None)}, **({"need": win} if getattr(v, "guest", "linux") == "windows" else {}))
                for j, v in self.active.items()]

    def admit(self, now=None, extra=0):
        """The admission decision for one more VM, from fresh readings. Call with self.lock held or not (it only reads).
        extra: bytes the new VM needs beyond the expected size (win_extra for a Windows guest)."""
        vms = self._vm_list()
        held = sum(v.unused() for v in list(self.active.values()))
        return self.adm.evaluate(vms, self.clock() if now is None else now, disk_held=held, extra=extra)

    def limit_report(self):
        """ci_limit of the status body: how many VMs may run now and why not more. No paths, no host names."""
        with self.lock:
            d = self.admit()
        out = {"now": d["now"], "ceiling": d["ceiling"], "reason": d["reason"], "expect": dict(d["expect"]),
               "scale": self.cfg.scale, "bumped": len(self.bumped), "settle": dict(d["settle"])}
        out["expect"]["config_mem_gb"] = self.cfg.vm_mem_gb
        if self.bumped and self.actions_denied:
            out["note"] = "bumped jobs need the app's Actions write permission"
        return out

    def launch(self, repo, run, job):
        """Start one VM for the job if everything it needs is in place. -> True when the job is dealt with (started or
        already taken), False to stop this tick. Image, rules, disk room and slots are checked BEFORE the job is counted:
        a local shortage never uses up one of its attempts, it is simply tried again next tick."""
        cfg, jid = self.cfg, job["id"]
        guest = job_guest(job.get("labels")) or "linux"
        win = guest == "windows"
        # A Windows job that cannot start now (no image, no room) is passed over, not a reason to hold the Linux jobs behind
        # it: True = go on to the next pick, this job is looked at again next tick. It is never marked handled.
        held = True if win else False
        extra = self.win_extra() if win and cfg.scale != "fixed" else 0
        with self.lock:
            if self._gate(extra):
                return held
        try:                                     # the runner of an earlier VM may already have taken this job
            if self.gh.job(repo, jid).get("status") != "queued":
                self.handled.add(jid, persist=False)
                self.log("ci_job_already_taken", repo=repo, job=jid)
                return True
        except GhError:
            pass
        image, transient = self._check_images(guest)
        if image is None:
            if not transient:                            # (a transient trouble has logged its own line)
                self.once("noimg-" + guest, "ci_waiting_for_image", every=300, guest=guest,
                          hint="build it: agent.py ci-image-windows" if win else "")
            return held
        try:
            try:
                uid = self.host.ids()[0] if self.host.root else os.geteuid()
                self.host.install_rules(uid)
            except (NetRulesError, KeyError) as e:
                self.once("netrules", "ci_no_netrules", every=300, error=getattr(e, "what", str(e)),
                          detail=getattr(e, "detail", ""),
                          hint="no VM is booted: the LAN-block rules could not be installed (needs NET_ADMIN and nft)")
                return held
            allow = (cfg.vm_disk_gb << 30) + DISK_SLACK
            if win:                                      # the overlay may grow this far: that is its reserve and its limit
                allow = (WIN_OVERLAY_GB << 30) + DISK_SLACK
                rgb, need = WIN_OVERLAY_GB, allow
            elif cfg.scale == "fixed":
                rgb = disk_reserve_gb(cfg)
                need = (rgb << 30) + DISK_SLACK
            else:                                        # the measured disk use (the tmpfs floor stop stays the safety net)
                rgb = None
                need = min(int(self.adm.expect()["disk"]), cfg.vm_disk_gb << 30) + DISK_SLACK
            with self.lock:
                if self._gate(extra):
                    return held
                room = self.host.free_bytes(cfg.tmp) - sum(vm.unused() for vm in self.active.values())
                if room < need:
                    self.once("disk", "ci_waiting_for_disk", every=300, path=cfg.tmp, room_gb=round(room / (1 << 30), 1),
                              need_gb=round(need / (1 << 30), 1), running=len(self.active))
                    return held
                # fixed: the VM's share of the container; auto: admission decides, a VM takes no job slot
                vcpus, vmem = (cfg.win_vm_cpus, cfg.win_vm_mem_gb) if win else (self.vm_cpus(), self.vm_mem_gb())
                slots = self.cap.slots(vcpus, vmem + rgb) if cfg.scale == "fixed" else 0   # the overlay is tmpfs: RAM
                if not self.cap.reserve(slots):
                    self.once(("cap", jid), "ci_waiting_for_slots", every=300, job=jid, slots=slots)
                    return held
                free = Once(lambda: self.cap.release(slots))     # the slots go back exactly once, whoever gets there first
                vm = None
                try:                                             # from here a failure must give everything back
                    vm = VmRun(self, repo, run["id"], jid, image, allow, need, meta=job_meta(run, job),
                               job_label=job_label(job.get("labels"), self.cfg.label), guest=guest)
                    image = None                                 # the VM owns it now
                    self.active[jid] = vm
                    self.adm.vm_started(jid, self.clock())
                    self.attempts[jid] = self.attempts.get(jid, 0) + 1
                    self.launches[jid] = self.launches.get(jid, 0) + 1
                    if len(self.launches) > 2000:
                        for d in (self.attempts, self.launches, self.sibling_refunds):
                            for k in [k for k in d if k not in self.active]:
                                del d[k]
                except Exception as e:
                    self._undo_launch(jid, vm, free, image, locked=True)
                    self.log("ci_launch_failed", repo=repo, job=jid, error=scrub(str(e) or type(e).__name__, 300),
                             hint="no attempt counted: tried again next tick")
                    return False
        finally:
            if image is not None:
                image.close()
        started = False
        try:
            self.handled.add(jid, persist=False)

            def body():
                try:
                    vm.run()
                except Exception as e:
                    self.log("ci_vm_thread_error", job=jid, error=scrub(str(e), 300))
                finally:
                    with self.lock:
                        if self.active.get(jid) is vm:
                            del self.active[jid]
                    self.adm.vm_finished(jid, record=not win)
                    free()
                    vm.image.close()
                try:
                    self.after_vm(repo, jid, ran_job=vm.state == "done", run_id=run.get("id"), runner_id=vm.runner_id)
                except Exception as e:
                    self.log("ci_recheck_error", job=jid, error=scrub(str(e), 200))

            t = threading.Thread(target=body, name="ci-%d" % jid, daemon=True)
            t.start()
            started = True                       # from here the thread owns the VM, its slots and its counts
            with self.lock:                      # served only once the VM really runs: a launch undone leaves it unchanged
                self.serve_seq += 1
                self.served[repo] = self.serve_seq
            self.threads = [x for x in self.threads if x.is_alive()] + [t]
        except Exception as e:
            if started:
                self.log("ci_launch_bookkeeping_error", job=jid, error=scrub(str(e) or type(e).__name__, 300),
                         hint="the VM runs; its thread gives everything back when it ends")
                return True
            self._undo_launch(jid, vm, free, None)
            self.handled.discard(jid)
            self.log("ci_launch_failed", repo=repo, job=jid, error=scrub(str(e) or type(e).__name__, 300),
                     hint="no attempt counted: tried again next tick")
            return False
        return True

    def _undo_launch(self, jid, vm, free, image, locked=False):
        """A launch failed after the slots were reserved and before the VM's thread started: give the slots back (`free`,
        a Once: never twice), take the VM out of `active`, close the image fd and take back the attempt and launch this
        launch counted, never the counts of earlier VMs (the job is retried next tick as if nothing had happened).
        `locked`: the caller already holds self.lock."""
        def undo():
            if vm is not None and self.active.get(jid) is vm:
                del self.active[jid]
                self.adm.cancel_start(jid)
                for d in (self.attempts, self.launches):
                    if d.get(jid, 0) > 1:
                        d[jid] -= 1
                    else:
                        d.pop(jid, None)
        if locked:
            undo()
        else:
            with self.lock:
                undo()
        free()
        if vm is not None and vm.image is not None:
            vm.image.close()
        if image is not None:
            image.close()

    def tick(self):
        cfg = self.cfg
        if not self.tmp_ok:
            return
        self.tick_n += 1
        try:
            self.recheck_images()                    # every tick, whether or not a launch is due
        except Exception as e:
            self.once("recheck", "ci_error", every=60, error=scrub(str(e), 300))
        rid, guest = take_build_request(cfg, with_guest=True)
        if rid:
            self.build_request, self.build_guest = rid, guest
            set_build_status(cfg, rid, "waiting")
            self.log("ci_image_build_requested", request=rid)
        if self.build_request:
            self.ensure_image(force=True)
        if not cfg.repos or cfg.max_vms < 1:
            return
        if not cfg.wired:
            self.once("unwired", "ci_not_configured", repos=cfg.repos,
                      hint="CI repos are set on the queue but the App id / installation id / key file are missing on this runner")
            return
        self.settle_rows()
        if not self.share_usable():
            return                                   # no polling while the images share is missing
        self.ensure_image()
        try:
            if cfg.scale == "fixed":
                warn = tmpfs_memory_warning(cfg, self.host)
            else:
                d = self.admit()
                warn = tmpfs_memory_warning(cfg, self.host, expect={"vms": d["ceiling"], "mem_gb": d["expect"]["mem_gb"],
                                                                    "disk_gb": d["expect"]["disk_gb"]})
        except Exception:
            warn = None
        if warn:
            self.once("tmpfs_mem", "ci_tmpfs_may_exceed_memory", every=1e18, detail=warn,
                      hint="lower the tmpfs size, ci_max_vms or ci_vm_mem_gb, or give the container more memory")
        with self.lock:
            if self._gate() == "image build":
                return
        # no gap between starts: VMs go up back to back until admission (fresh host readings each launch) holds
        for pick in fair_order(self._poll_state(), self.cfg.priority):
            if not self.launch(*pick):
                return

    def pull_conf(self):
        """The queue's CI settings, at most once a minute (the loop, and a tick between launches)."""
        if not self.fetch_conf or self.clock() - self.conf_at < 60:
            return
        self.conf_at = self.clock()
        try:
            changed = self.cfg.apply_remote(self.fetch_conf() or {})
            if changed:
                self.log("ci_config", **{k: v for k, v in changed.items()})
        except Exception as e:
            self.once("conf", "ci_config_error", every=300, error=str(e))

    # ---- overload relief and recovery (every MONITOR_S; auto mode) -----------------------------------------------
    def _load_bumped(self):
        d = _state_json(self.cfg, BUMPED_FILE, self._log)
        try:
            for e in (d.get("bumped") or [])[-200:]:
                if (isinstance(e, dict) and isinstance(e.get("repo"), str) and REPO_RE.match(e["repo"])
                        and all(isinstance(e.get(k), int) and not isinstance(e.get(k), bool) for k in ("run_id", "job_id"))):
                    nt = e.get("next_try", 0)
                    self.bumped.append({"repo": e["repo"], "run_id": e["run_id"], "job_id": e["job_id"],
                                        "at": float(e.get("at", 0)), "next_try": float(nt) if isinstance(nt, (int, float)) else 0.0})
            for k, n in (d.get("reruns") or {}).items():
                if isinstance(k, str) and isinstance(n, int) and not isinstance(n, bool):
                    self.reruns[k] = n
        except (TypeError, ValueError, AttributeError):
            self.bumped, self.reruns = [], {}

    def _save_bumped(self):
        try:
            self.reruns = dict(list(self.reruns.items())[-500:])         # the newest runs only (a run's count outlives its entry)
            _write_state_json(self.cfg, BUMPED_FILE, {"bumped": self.bumped, "reruns": self.reruns})
        except OSError as e:
            self.once("bumped-save", "ci_state_write_error", every=600, file=BUMPED_FILE, error=scrub(str(e), 200))

    def startup_checks(self):
        for w in admission.limits_exceed_host(self.adm.src):
            self.log("ci_limits_exceed_host", detail=w, hint="the container limit is above what the host has: lower it "
                     "(scripts/host-limits.sh clamps it at deploy); CI keeps running")

    def monitor_step(self, now=None):
        """One pass: sample the host and every running VM (every SAMPLE_S), then in auto mode the memory emergency and the
        re-run of bumped jobs. Never pauses or stops a VM for CPU."""
        now = self.clock() if now is None else now
        adm = self.adm
        adm.sample_host(now)
        if self.sample_at is None or now - self.sample_at >= admission.SAMPLE_S:
            self.sample_at = now
            with self.lock:
                vms = list(self.active.items())
            for jid, vm in vms:
                pid = getattr(vm.proc, "pid", None)
                if pid:
                    adm.sample_vm(jid, pid, self.host.used_bytes(os.path.join(vm.dir, "disk.qcow2")), now)
        if self.cfg.scale == "fixed":
            return
        self.relief_step(now)
        self.restart_step(now)

    def relief_step(self, now):
        self.adm.note_cpu(now)                    # CPU: launches wait, nothing is stopped
        if not self.adm.memory_emergency(now):
            return
        if self.last_bump is not None and now - self.last_bump < BUMP_GAP_S:
            return
        with self.lock:
            cand = [v for v in self.active.values() if v.proc is not None and not v.abort.is_set() and not v.disk_released]
        if cand:
            self.bump(max(cand, key=lambda v: v.seq), now)

    def bump(self, vm, now):
        """Stop the newest VM (the least work lost) because the host is out of memory; the job is listed to be re-run."""
        self.last_bump = now
        vm.bumped = True
        if vm.run_id is not None:
            self.bumped.append({"repo": vm.repo, "run_id": int(vm.run_id), "job_id": int(vm.job_id), "at": now, "next_try": 0.0})
            self.bumped = self.bumped[-200:]
            self._save_bumped()
        self.log("ci_vm_bumped", job=vm.job_id, repo=vm.repo, run=vm.run_id, running=len(self.active),
                 hint="host memory ran short: the newest VM was stopped; launches wait for 2 calm minutes, its run is re-run after it ends")
        vm.abort.set()

    def restart_step(self, now):
        """Re-run bumped jobs whose run has completed, only while admission passes, at most RERUNS_MAX per run."""
        if not self.bumped or not self.cfg.wired or self.draining:
            return
        if not self.admit(now)["ok"]:
            return
        for e in list(self.bumped):
            if now < e.get("next_try", 0):
                continue
            repo, rid = e["repo"], e["run_id"]
            key = "%s#%d" % (repo, rid)
            if self.reruns.get(key, 0) >= RERUNS_MAX:
                self._unbump(key, "ci_rerun_gave_up", reruns=self.reruns.get(key, 0))
                continue
            try:
                st, _, run = self.gh.get(repo, {"actions": "read"}, "/repos/%s/actions/runs/%d" % (repo, rid))
            except GhError:
                continue
            if st in (404, 410):
                self._unbump(key, "ci_rerun_run_gone", http=st)
                continue
            if st != 200 or not isinstance(run, dict) or run.get("status") != "completed":
                continue                                  # not over yet: GitHub refuses a re-run of a running run
            if run.get("conclusion") not in ("failure", "timed_out"):
                self._unbump(key, "ci_rerun_not_needed", conclusion=str(run.get("conclusion"))[:20])
                continue
            try:
                st, _, _ = self.gh.call(repo, {"actions": "write"}, "POST", "/repos/%s/actions/runs/%d/rerun-failed-jobs" % (repo, rid))
            except GhError as ex:
                st = 403 if ex.status in (403, 422) else ex.status      # a token request for a permission the App lacks
            if st in (200, 201, 204):
                self.reruns[key] = self.reruns.get(key, 0) + 1
                self.actions_denied = False
                self._unbump(key, "ci_rerun", run=rid, repo=repo, reruns=self.reruns[key])
                return                                    # one per pass
            if st == 403:
                e["next_try"] = now + RERUN_RETRY_S
                self.actions_denied = True
                self._save_bumped()
                self.once("rerun403", "ci_rerun_refused", every=RERUN_RETRY_S, http=403,
                          hint="bumped jobs need the app's Actions write permission; kept listed, retried hourly")
            elif st in (404, 410, 422):
                self._unbump(key, "ci_rerun_run_gone", http=st)
            else:
                e["next_try"] = now + 300
                self._save_bumped()

    def _unbump(self, key, event, **kw):
        self.bumped = [e for e in self.bumped if "%s#%d" % (e["repo"], e["run_id"]) != key]
        if not self.bumped:
            self.actions_denied = False
        self._save_bumped()
        self.log(event, **kw)

    def monitor_loop(self, stop):
        while not stop.is_set():
            try:
                self.monitor_step()
            except Exception as e:
                self.once("monitor", "ci_error", every=60, error=scrub(str(e), 300))
            stop.wait(MONITOR_S)

    # ---- base image --------------------------------------------------------------------------------------------
    def ensure_image(self, force=False):
        """Build a base image when there is no verifiable one (now, at most every 30 min after a failure), when the newest is
        a week old or its runner trails the latest release by 21 days, or on request. A build never runs beside a job VM:
        it waits (and launches stop) until they end."""
        if self.building is not None or self.draining:
            return
        now = self.clock()
        force = force or bool(self.build_request)
        if not force and now < self.build_after:
            return
        need = force or self.build_wanted
        guest = self.build_guest if need else "linux"
        if not need:
            cur, transient = self._check_images()
            if cur is None and transient:
                return                                        # could not be read just now: no rebuild over a good image
            if cur is None:
                need = True
                self.once("rebuild", "ci_image_missing", every=1800, hint="no image passes the integrity check: building one")
            else:
                meta = cur.meta
                cur.close()
                need = image_stale(meta, now)
                if not need and now - self.latest_check >= 86400:
                    self.latest_check = now
                    need = image_stale(meta, now, self.runner_age(meta))
        if not need and self.windows_stale(now):             # only a Windows image that exists is rebuilt unasked
            need, guest = True, "windows"
        if not need:
            return
        with self.lock:
            if guest == "windows" and (self.active or self.queued_linux):
                # most of an hour with no job VM: wait for an idle CI rather than drain it (build_wanted would stop launches)
                self.once("win-build-deferred", "ci_image_build_deferred", every=600, guest="windows",
                          active=len(self.active), queued=self.queued_linux)
                return
            if self.active:
                self.build_wanted, self.build_guest = True, guest
                self.once("build-deferred", "ci_image_build_deferred", every=600, active=len(self.active))
                return
            self.build_wanted = False
            args = (self.build_request,) if guest == "linux" else (self.build_request, guest)
            t = threading.Thread(target=self._build_thread, args=args, name="ci-image", daemon=True)
            self.building = t
            self.threads = [x for x in self.threads if x.is_alive()] + [t]
        t.start()

    def windows_stale(self, now):
        """True when a Windows image exists and its eval licence is close to its end (image_stale). One that was never built
        is not built on its own: it is 6 GB of download and most of an hour, so `agent.py ci-image-windows` asks for it."""
        try:
            dfd = open_img_dir(self.cfg, create=False)
        except ImageError:
            return False
        try:
            imgs = _images_at(self.cfg, dfd, guest="windows")
        finally:
            os.close(dfd)
        return bool(imgs) and image_stale(imgs[0][2], now)

    def runner_age(self, meta):
        """Seconds the image's runner version trails the latest release (None when unknown)."""
        if self.gh is None:
            return None
        try:
            latest = self.gh.public("/repos/actions/runner/releases/latest")
            mine = self.gh.public("/repos/actions/runner/releases/tags/v%s" % meta.get("runner_version"))
            a, b = parse_iso(latest.get("published_at")), parse_iso(mine.get("published_at"))
            if a is None or b is None:
                return None
            if str(latest.get("tag_name", "")).lstrip("v") != str(meta.get("runner_version")):
                return a - b
            return 0
        except GhError:
            return None

    def latest_runner(self):
        """(version, sha256) of the newest runner release from its release notes, else the pinned pair."""
        if self.gh is None:
            return RUNNER_VERSION, RUNNER_SHA256
        try:
            d = self.gh.public("/repos/actions/runner/releases/latest")
            ver = str(d.get("tag_name", "")).lstrip("v")
            m = re.search(r"BEGIN SHA linux-x64 -->([0-9a-f]{64})<!--", d.get("body") or "")
            if re.fullmatch(r"\d+\.\d+\.\d+", ver) and m:
                return ver, m.group(1)
        except GhError:
            pass
        return RUNNER_VERSION, RUNNER_SHA256

    def _build_thread(self, rid=None, guest="linux"):
        cfg = self.cfg
        win = guest == "windows"
        slots = (self.cap.slots(cfg.win_vm_cpus, cfg.win_vm_mem_gb + WIN_BUILD_TMP_GB) if win
                 else self.cap.slots(self.vm_cpus(), self.vm_mem_gb() + BASE_DISK_GB))
        reserved = False
        try:
            if not self.cap.reserve(slots):
                self.once("buildcap", "ci_image_build_waiting", every=600, slots=slots)
                return                                    # tried again next tick
            reserved = True
            if rid:
                set_build_status(cfg, rid, "building")
            if win:
                name = build_windows_image(self, RUNNER_VERSION)
            else:
                cur = self.current_image()
                if cur is not None:
                    cur.close()
                ver, sha = self.latest_runner() if cur is not None else (RUNNER_VERSION, RUNNER_SHA256)
                name = build_image(self, ver, sha)
            self.build_after = self.clock() + 3600
            if rid:
                set_build_status(cfg, rid, "done", image=name)
        except Exception as e:
            self.build_after = self.clock() + 1800
            self.log("ci_image_build_failed", error=scrub(str(e), 600), retry_s=1800)
            if rid:
                set_build_status(cfg, rid, "failed", error=scrub((str(e) or type(e).__name__).splitlines()[0], 300))
        finally:
            if reserved:
                self.cap.release(slots)
                if rid and self.build_request == rid:
                    self.build_request = None
            with self.lock:
                self.building = None

    # ---- run loop / shutdown -----------------------------------------------------------------------------------
    def loop(self, stop):
        self.start_npm()
        try:
            self.startup_checks()
        except Exception as e:
            self.once("startup", "ci_error", every=60, error=scrub(str(e), 300))
        threading.Thread(target=self.monitor_loop, args=(stop,), name="ci-monitor", daemon=True).start()
        while not stop.is_set():
            if self.lock_fd is None:
                try:
                    self.lock_fd = take_lock(self.cfg)
                except OSError as e:
                    self.once("lockerr", "ci_lock_error", every=600, error=str(e))
                if self.lock_fd is None:
                    self.once("lock", "ci_lock_busy", every=600,
                              hint="another agent.py process (a manual ci-image build) holds the CI lock; waiting")
                    stop.wait(POLL_S)
                    continue
                why = tmp_problem(self.cfg)
                if why:
                    self.tmp_ok = False
                    self.log("ci_disabled_tmp_not_private", error=why,
                             hint="CI is off for this run: the %s tmpfs must be root-owned with mode=0700 "
                                  "(docker-compose.ci.yml, unraid/CI.md); other work is not affected" % self.cfg.tmp)
                else:
                    try:
                        self.sweep()
                    except Exception as e:
                        self.once("sweep", "ci_error", every=60, error=scrub(str(e), 300))
            self.pull_conf()
            if not self.tmp_ok:
                stop.wait(POLL_S)
                continue
            try:
                if self.cfg.repos and self.cfg.wired and self.cfg.max_vms >= 1:
                    if not self.runners_swept:
                        self.runners_swept = True
                        self.sweep_runners(everything=True)
                    elif self.clock() - self.runner_sweep_at >= RUNNER_SWEEP_S:
                        self.sweep_runners()
                self.tick()
            except Exception as e:
                self.once("tick", "ci_error", every=60, error=scrub(str(e), 300))
            stop.wait(POLL_S)

    def drain(self):
        self.draining = True

    def start_npm(self):
        """Start the shared npm cache; any failure only turns it off (guests then use the public registry)."""
        if not self.cfg.npm_port or self.npm is not None:
            return
        try:
            c = npmcache.NpmCache(self.cfg.npm_dir, self.cfg.npm_port, self.cfg.npm_cap_bytes, log=self.log)
            c.start()
            self.npm = c
            self.log("npm_cache_started", port=self.cfg.npm_port, cap_gb=round(self.cfg.npm_cap_bytes / (1 << 30), 1))
        except Exception as e:
            self.log("npm_cache_off", error=type(e).__name__, hint="guests use the public npm registry")

    def npm_registry(self):
        """Registry URL for one VM's seed: the cache when it is healthy right now, else None (public registry)."""
        if self.npm is not None and self.npm.healthy():
            return "http://10.0.2.2:%d/" % self.cfg.npm_port
        return None

    def idle(self):
        with self.lock:
            return not self.active and self.building is None

    def stop(self):
        self.draining = True
        with self.lock:
            vms = list(self.active.values())
        for vm in vms:
            vm.abort.set()
        for t in list(self.threads):
            t.join(30)
        if self.npm is not None:
            self.npm.stop()
        fd, self.lock_fd = self.lock_fd, None
        if fd is not None:
            os.close(fd)


# -------------------------------------------------------------------------------------------------- image build
def _boot_build(svc, cmd, pass_fds, work, serial, timeout_s, tick=None, extra_close=(), on_stop=None):
    """Run the build VM until it powers off (or the timeout, the agent stopping, a full /run/ci, a runaway serial log) and
    check that the guest printed BUILD_MARKER. pass_fds are closed here once qemu has them. tick(elapsed_s): called each
    second while it runs (the Windows build presses a key for the installer's boot prompt); a true result stops the build.
    on_stop(): called while a stopped build's qemu still runs, just before it is killed."""
    cfg, host = svc.cfg, svc.host
    proc = host.popen(cmd, os.path.join(work, "qemu.err"), pass_fds=list(pass_fds) + list(extra_close))
    _close_all(pass_fds)
    t0 = svc.clock()
    t_end = t0 + timeout_s
    while proc.poll() is None and svc.clock() < t_end and not svc.draining:
        if host.free_bytes(cfg.tmp) < TMPFS_FLOOR or host.used_bytes(serial) > SERIAL_CAP:
            break
        if tick and tick(svc.clock() - t0):
            break
        svc.sleep(cfg.tick_s)
    if proc.poll() is None:
        if on_stop:
            on_stop()
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        proc.wait()
        raise RuntimeError("image build stopped (timeout, stall, agent stopping or %s full)" % cfg.tmp)
    tail = tail_lines(serial, 400)
    if proc.returncode != 0 or winimage.BUILD_MARKER not in tail and BUILD_MARKER not in tail:
        raise RuntimeError("image build did not finish (qemu %s); serial tail: %s" % (proc.returncode, scrub(tail[-1500:])))


def _publish_build(svc, disk, name, meta, dir_fd=None):
    """qemu is gone and only root can reach the staging folder: copy the image to the share through one fd, record the
    hash of exactly the bytes copied (meta gains sha256, size, vsize). dir_fd: `disk` is a name in that folder."""
    cfg = svc.cfg
    fd = os.open(disk, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
    try:
        vsize = qcow2_vsize(fd)
        digest, size, dirname = publish_image(cfg, fd, name, svc.log)
    finally:
        os.close(fd)
    meta = dict(meta, sha256=digest, size=size, vsize=vsize)
    with _MANIFEST_LOCK:
        if manifest_dir(cfg) != dirname:
            raise RuntimeError("the images folder was replaced during the copy")
        man = read_manifest(cfg)
        man[name] = meta
        write_manifest(cfg, man, dirname)


def fetch_windows_iso(svc, dfd):
    """Download Microsoft's Windows Server eval ISO once into the agent's images folder (dfd; win-install.iso, reused by
    later builds) and return an fd of it opened read-only. Microsoft publishes no hash: the size must match the pin and the
    sha256 recorded on the first download must match on every reuse (trust on first use), unless winimage.WIN_ISO_SHA256
    pins it."""
    cfg = svc.cfg
    rec = os.path.join(cfg.state_dir, "win-iso.sha256")
    want = winimage.WIN_ISO_SHA256 or (open(rec).read().strip() if os.path.exists(rec) else "")

    def opened():
        try:
            return os.open(WIN_ISO_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dfd)
        except OSError:
            return None

    fd = opened()
    if fd is not None:
        if os.fstat(fd).st_size == winimage.WIN_ISO_SIZE and (not want or hash_fd(fd) == want):
            return fd
        os.close(fd)
        os.unlink(WIN_ISO_FILE, dir_fd=dfd)               # wrong size or hash: fetch it again
    svc.log("ci_windows_iso_download", size=winimage.WIN_ISO_SIZE)
    part = WIN_ISO_FILE + ".part"
    h = hashlib.sha256()
    out = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dfd)
    with urllib.request.urlopen(winimage.WIN_ISO_URL, timeout=120) as r, os.fdopen(out, "wb") as f:
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            h.update(chunk)
            f.write(chunk)
        size = f.tell()
    if size != winimage.WIN_ISO_SIZE or (winimage.WIN_ISO_SHA256 and h.hexdigest() != winimage.WIN_ISO_SHA256):
        os.unlink(part, dir_fd=dfd)
        raise RuntimeError("the downloaded Windows ISO does not match the pinned size or checksum")
    os.rename(part, WIN_ISO_FILE, src_dir_fd=dfd, dst_dir_fd=dfd)
    if not want:
        with open(rec, "w") as f:
            f.write(h.hexdigest() + "\n")
    return opened()


def build_windows_image(svc, rver):
    """Build the Windows base image: Windows Server 2025 Evaluation installed unattended from the ISO (autounattend.xml on
    the CIBUILD CD), provisioned by FirstLogonCommands, then powered off; the marker must appear on COM1. Reboots are
    allowed here (job VMs use -no-reboot). CD and serial log stage on /run/ci like build_image, but the ~20 GB install
    disk is written in the agent's own images folder (disk, not RAM), then published like build_image. -> file name."""
    cfg, host = svc.cfg, svc.host
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(svc.clock()))
    name = "win-%s.qcow2" % stamp
    dfd = open_img_dir(cfg, svc.log)                     # ImageError: the share is unusable, nothing is built
    if not os.path.isdir(cfg.tmp):
        os.close(dfd)
        raise RuntimeError("%s is missing (the compose tmpfs mount of docker-compose.ci.yml)" % cfg.tmp)
    why = (host.free_bytes(cfg.tmp) < WIN_BUILD_TMP_GB << 30
           and "less than %d GB free on %s for the Windows build" % (WIN_BUILD_TMP_GB, cfg.tmp)
           or host.free_bytes(cfg.img_root) < WIN_BUILD_SHARE_GB << 30
           and "less than %d GB free on the images share for the Windows build" % WIN_BUILD_SHARE_GB)
    if why:
        os.close(dfd)
        raise RuntimeError(why)
    why = tmp_problem(cfg)
    if why:
        os.close(dfd)
        raise RuntimeError("%s: the tmpfs needs mode=0700 and root as owner (docker-compose.ci.yml), nothing is built" % why)
    work, wfd = make_private_dir(cfg.tmp, "build-%s" % stamp, svc.log)
    ids = host.ids() if host.root else None
    svc.log("ci_image_build_start", stamp=stamp, runner=rver, guest="windows")
    fds, mon, stage, shot, built = [], None, None, None, False
    try:
        iso_fd = fetch_windows_iso(svc, dfd)
        fds = [iso_fd]
        password = secrets.token_urlsafe(18) + "Aa1!"        # the throwaway guest's local account; lives in this image only
        src = os.path.join(work, "cd")
        write_seed_dir(wfd, "cd", winimage.build_files(rver, password))
        cd = os.path.join(work, "build.iso")
        host.build_iso(src, cd, winimage.BUILD_LABEL)
        empty = os.path.join(work, "empty.qcow2")
        r = host.run(["qemu-img", "create", "-f", "qcow2", empty, "%dG" % WIN_DISK_GB], timeout=300)
        if r.returncode != 0:
            raise RuntimeError("qemu-img failed: " + scrub(r.stderr[-200:]))
        # The ~20 GB install goes to the agent's own folder on the share (disk, not RAM); qemu still gets only an fd.
        # A crash leaves .tmp-win-*, which sweep_img_dir removes.
        stage = ".tmp-win-build-%s-%s.qcow2" % (stamp, secrets.token_hex(4))
        disk_fd = os.open(stage, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dfd)
        fds.append(disk_fd)
        with open(empty, "rb") as f:
            os.write(disk_fd, f.read())                       # an empty qcow2 is a few hundred KB
        host.install_rules(ids[0] if ids else os.geteuid())
        serial = os.path.join(work, "serial.log")
        mon, mon_child = socket.socketpair()
        mon.setblocking(False)
        fds += [_open_for_qemu(cd), _open_serial(serial)]
        # A failed build keeps a screenshot of the VM here (qemu writes it through this fd); an empty one is removed.
        for n in os.listdir(dfd):                             # only the newest failed build's screenshot is kept
            if n.startswith("diag-win-build-"):
                os.unlink(n, dir_fd=dfd)
        shot = "diag-win-build-%s.ppm" % stamp
        fds.append(os.open(shot, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dfd))
        cmd = qemu_cmd(cfg, {"install": fds[0], "disk": fds[1], "seed": fds[2], "serial": fds[3], "screen": fds[4],
                             "monitor": mon_child.fileno()}, ids, kvm_gid=host.kvm_gid(), cpus=cfg.win_vm_cpus,
                       mem_gb=cfg.win_vm_mem_gb, guest="windows", build=True)
        watch = {"at": 0.0, "sig": None, "since": 0.0}

        def tick(elapsed):
            try:
                mon.recv(65536)
            except OSError:
                pass
            if elapsed < 90:                                  # the ISO's "press any key to boot" prompt lasts a few seconds
                try:
                    mon.send(b"sendkey ret\n")
                except OSError:
                    pass
            if elapsed - watch["at"] < 60:
                return False
            watch["at"] = elapsed
            sig = (os.stat(stage, dir_fd=dfd).st_size, host.used_bytes(serial))
            if sig != watch["sig"]:
                watch["sig"], watch["since"] = sig, elapsed
                return False
            if elapsed - watch["since"] < WIN_BUILD_STALL_S:
                return False
            svc.log("ci_image_build_stalled", stamp=stamp, minutes=int(elapsed // 60), disk_bytes=sig[0])
            return True

        def grab_screen():                                    # what Setup shows when it is stuck: VM state and a screenshot
            for c in (b"info status\n", b"screendump /dev/fdset/%d\n" % FDSET["screen"]):
                try:
                    mon.send(c)
                except OSError:
                    pass
            out = b""
            for _ in range(10):
                svc.sleep(0.5)
                try:
                    out += mon.recv(65536)
                except OSError:
                    pass
            text = re.sub(r"\x1b\[[0-9;]*[A-Za-z]|[^\x20-\x7e\n]", "", out.decode("utf-8", "replace"))
            svc.log("ci_image_build_screen", stamp=stamp, file=shot, monitor=scrub(text[-600:]))

        mon_child_fd = mon_child.fileno()
        try:
            _boot_build(svc, cmd, fds, work, serial, WIN_BUILD_TIMEOUT_S, tick=tick, extra_close=[mon_child_fd],
                        on_stop=grab_screen)
        finally:
            mon_child.close()
        fds = []
        _publish_build(svc, stage, name, {"stamp": stamp, "built": svc.clock(), "guest": "windows", "runner_version": rver,
                                         "runner_sha256": winimage.RUNNER_SHA256_WIN}, dir_fd=dfd)
        prune_images(cfg, WIN_IMAGE_KEEP, "windows")
        svc.log("ci_image_built", stamp=stamp, runner=rver, guest="windows")
        built = True
        return name
    finally:
        _close_all(fds)
        if mon is not None:
            mon.close()
        if shot:
            try:
                if built or os.stat(shot, dir_fd=dfd).st_size == 0:
                    os.unlink(shot, dir_fd=dfd)
            except OSError:
                pass
        if stage:
            try:
                os.unlink(stage, dir_fd=dfd)
            except OSError:
                pass
        os.close(dfd)
        remove_made_dir(work, wfd, svc.log)


def build_image(svc, rver, rsha):
    """Build a base image: Ubuntu cloud image -> boot once with a cloud-config that installs Docker CE, the pinned Actions
    runner and the job unit -> power off; the marker must appear on the serial log. All of it happens in a root-only
    staging folder on /run/ci (qemu gets fds only); the finished image is then copied into the agent's folder on the
    images share by dir fd, and the manifest records the sha256 of the bytes copied. -> the image's file name."""
    cfg, host = svc.cfg, svc.host
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(svc.clock()))
    name = "base-%s.qcow2" % stamp
    os.close(open_img_dir(cfg, svc.log))                 # ImageError: the share is unusable, nothing is built
    if not os.path.isdir(cfg.tmp):
        raise RuntimeError("%s is missing (the compose tmpfs mount of docker-compose.ci.yml)" % cfg.tmp)
    need = (BASE_DISK_GB + 2) << 30
    if host.free_bytes(cfg.tmp) < need:
        raise RuntimeError("less than %d GB free on %s for the build" % (need >> 30, cfg.tmp))
    why = tmp_problem(cfg)
    if why:
        raise RuntimeError("%s: the tmpfs needs mode=0700 and root as owner (docker-compose.ci.yml), nothing is built" % why)
    work, wfd = make_private_dir(cfg.tmp, "build-%s" % stamp, svc.log)         # a planted name is never adopted
    ids = host.ids() if host.root else None
    svc.log("ci_image_build_start", stamp=stamp, runner=rver, release=cfg.release)
    fds = []
    try:
        base_url = "%s%s/" % (UBUNTU_BASE, cfg.release)
        sums = urllib.request.urlopen(base_url + "SHA256SUMS", timeout=60).read().decode()
        want = None
        for ln in sums.splitlines():
            h, _, fname = ln.partition(" ")
            if fname.strip().lstrip("*") == UBUNTU_IMG:
                want = h
        if not want or not re.fullmatch(r"[0-9a-f]{64}", want):
            raise RuntimeError("no checksum for %s in Canonical's SHA256SUMS" % UBUNTU_IMG)
        src = os.path.join(work, "src.img")
        h = hashlib.sha256()
        out = os.open("src.img", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=wfd)
        with urllib.request.urlopen(base_url + UBUNTU_IMG, timeout=120) as r, os.fdopen(out, "wb") as f:
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                h.update(chunk)
                f.write(chunk)
        if h.hexdigest() != want:
            raise RuntimeError("Ubuntu image checksum mismatch")
        disk = os.path.join(work, "base.qcow2")
        for argv in (["qemu-img", "convert", "-f", "qcow2", "-O", "qcow2", src, disk],
                     ["qemu-img", "resize", "-f", "qcow2", "-q", disk, "%dG" % BASE_DISK_GB]):
            r = host.run(argv, timeout=900)
            if r.returncode != 0:
                raise RuntimeError("qemu-img failed: " + scrub(r.stderr[-200:]))
        os.unlink("src.img", dir_fd=wfd)                  # through the staging folder's fd, never by path
        seed_src = os.path.join(work, "seed")
        write_seed_dir(wfd, "seed", {"user-data": build_user_data(rver, rsha),
                                     "meta-data": "instance-id: build-%s\nlocal-hostname: ci-build\n" % stamp})
        seed = os.path.join(work, "seed.iso")
        host.build_iso(seed_src, seed)
        host.install_rules(ids[0] if ids else os.geteuid())
        serial = os.path.join(work, "serial.log")
        fds = [_open_for_qemu(disk, write=True), _open_for_qemu(seed), _open_serial(serial)]
        cmd = qemu_cmd(cfg, {"disk": fds[0], "seed": fds[1], "serial": fds[2]}, ids, kvm_gid=host.kvm_gid(),
                       cpus=min(svc.vm_cpus(), 8), mem_gb=svc.vm_mem_gb())
        _boot_build(svc, cmd, fds, work, serial, cfg.build_timeout_s)
        fds = []
        _publish_build(svc, disk, name, {"stamp": stamp, "built": svc.clock(), "runner_version": rver, "runner_sha256": rsha,
                                         "image_release": cfg.release, "image_sha256": want})
        prune_images(cfg)
        svc.log("ci_image_built", stamp=stamp, runner=rver)
        return name
    finally:
        _close_all(fds)
        remove_made_dir(work, wfd, svc.log)


# ----------------------------------------------------------------------------------------------- self checks
def key_checks(cfg, run=subprocess.run):
    """-> list of problems (empty = ok): the App key must exist and neither the job user nor the VM user may open it."""
    bad = []
    if not os.path.exists(cfg.key):
        return ["App key file %s not found" % cfg.key]
    if not os.path.isfile(cfg.key):
        return ["App key %s is not a regular file (docker makes a directory for a missing host path)" % cfg.key]
    if os.geteuid() != 0:
        return bad
    for user in (cfg.job_user, cfg.vm_user):
        try:
            pw = pwd.getpwnam(user)
        except KeyError:
            continue
        # exactly the groups the VM gets at boot (drop_prefix): the vm user is tested WITH its kvm group, not with none
        if user == cfg.vm_user:
            kvm = None
            try:
                kvm = os.stat("/dev/kvm").st_gid
            except OSError:
                pass
            argv = drop_prefix((pw.pw_uid, pw.pw_gid), kvm)
        else:
            argv = ["setpriv", "--reuid=%d" % pw.pw_uid, "--regid=%d" % pw.pw_gid, "--clear-groups", "--no-new-privs"]
        r = run(argv + ["sh", "-c", 'head -c1 "$1" >/dev/null 2>&1', "sh", cfg.key], capture_output=True)
        if r.returncode == 0:
            bad.append("user %s can read the App key file" % user)
    return bad


def svc_current_image(cfg):
    """Name of the newest image that passes the integrity check (read-only: nothing is created, dropped or renamed)."""
    try:
        dfd = open_img_dir(cfg, create=False)
    except ImageError:
        return None
    try:
        for _, name, meta in _images_at(cfg, dfd):
            try:
                verify_image(dfd, name, meta).close()
                return name
            except ImageError:
                continue
        return None
    finally:
        os.close(dfd)


def ci_check(cfg, host=None):
    """`agent.py ci-check`: print what the CI side needs and whether it is in place. Exit 0 = all pass."""
    host = host or Host(cfg)
    ok = True

    def line(name, good, detail=""):
        nonlocal ok
        ok = ok and good
        print("%s %s%s" % ("PASS" if good else "FAIL", name, (": " + detail) if detail else ""))
    probs = key_checks(cfg)
    line("App key present and unreadable by the job and VM users", not probs, "; ".join(probs))
    line("App id and installation id set", bool(cfg.app_id and cfg.installation_id))
    line("/dev/kvm usable", os.access("/dev/kvm", os.R_OK | os.W_OK) or host.kvm_gid() is not None, "gid %s" % host.kvm_gid())
    line("qemu present", bool(shutil.which(cfg.qemu)))
    line("seed ISO tool present", host.iso_tool() is not None)
    try:
        uid = host.ids()[0] if host.root else os.geteuid()
        host.install_rules(uid)
        line("LAN-block nft rules install and read back", True)
    except (NetRulesError, KeyError) as e:
        line("LAN-block nft rules install and read back", False, str(e).splitlines()[0] if str(e) else "")
    why = tmp_problem(cfg)
    line("%s is root-owned with no group/other access (tmpfs mode=0700)" % cfg.tmp, not why, why or "")
    line("tmpfs for VM disks", os.path.isdir(cfg.tmp) and host.free_bytes(cfg.tmp) >= (disk_reserve_gb(cfg) << 30) + DISK_SLACK,
         cfg.tmp)
    warn = tmpfs_memory_warning(cfg, host) if os.path.isdir(cfg.tmp) else None
    if warn:
        print("WARN ci_tmpfs_may_exceed_memory: " + warn)
    try:
        os.close(open_nofollow(cfg.img_root, True, owner_ok="any", mode_forbid=0))
        line("images share %s mounted" % cfg.img_root, True)
    except ImageError as e:
        line("images share %s mounted" % cfg.img_root, False, str(e))
    warn = share_root_warning(cfg)
    if warn:
        print("WARN " + warn)
    good = svc_current_image(cfg)
    line("base image (hash matches the manifest)", bool(good), good or "run: agent.py ci-image")
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1
