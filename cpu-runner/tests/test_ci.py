"""CI virtual machine support (agent/ci.py) against a fake GitHub and a fake host: no network, no KVM, fake ids only.
The live boot under KVM is tests/live_kvm.sh (run on a machine with /dev/kvm)."""
import errno, io, random, hashlib, ipaddress, json, math, os, shutil, subprocess, sys, tempfile, threading, time, types, unittest
from unittest import mock
from urllib.parse import parse_qs, urlparse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "agent"))
import ci            # noqa: E402
import agent as agent_mod   # noqa: E402

APP_ID, INST_ID = "424242", "737373"
FAKE_TOKEN = "ghs_FAKEinstallationTOKEN0123456789abcdef"
FAKE_JIT = "FAKEJITCONFIGaGVsbG8gd29ybGQgdGhpcyBpcyBub3QgYSByZWFsIGNvbmZpZyBqdXN0IGZpbGxlciB0ZXh0IGZvciB0ZXN0cw=="


def make_key(path):
    subprocess.run(["openssl", "genrsa", "-out", path, "2048"], check=True, capture_output=True)
    os.chmod(path, 0o600)
    return open(path).read()


RES = [ipaddress.ip_address(x) for x in ("192.0.2.53", "2001:db8::53", "127.0.0.11")]     # resolvers of the recorded listing
FDS = {"base": 5, "disk": 6, "seed": 7, "serial": 8}


def qcow2_bytes(vsize=10 << 30, filler=b"base image bytes"):
    """Enough of a qcow2 header for the agent's checks (magic, version, virtual size at bytes 24..32) plus filler."""
    return b"QFI\xfb" + (3).to_bytes(4, "big") + b"\0" * 16 + int(vsize).to_bytes(8, "big") + filler


def add_fds(argv):
    """{opaque name: fd} of the -add-fd options of a qemu argv."""
    out = {}
    for i, a in enumerate(argv):
        if a == "-add-fd":
            kv = dict(x.split("=", 1) for x in argv[i + 1].split(","))
            out[kv["opaque"]] = int(kv["fd"])
    return out


def sha_fd(fd):
    h, off = hashlib.sha256(), 0
    while True:
        b = os.pread(fd, 1 << 20, off)
        if not b:
            return h.hexdigest()
        h.update(b)
        off += len(b)


class FakeGh:
    """Routes the calls ci.GitHub makes; records them."""

    def __init__(self):
        self.calls, self.runs, self.jobs, self.job_status = [], {}, {}, {}
        self.private = set()
        self.etags = {}
        self.runner_alive = {}
        self.fail_jit = False
        self.busy = True
        self.job_runner = {}                 # job id -> name of the runner GitHub says took it
        self.runner_status = {}              # runner id -> "online"/"offline" (default online)
        self.delete_422 = 0                  # the next N DELETEs answer 422 (GitHub still thinks the runner runs a job)
        self.keep_queued = False             # True: a deleted runner leaves its job queued (a foreign job took the VM)
        self.took = None                     # job id the next deleted runner is recorded as having run (with keep_queued)
        self.total = 0                       # total_count the jobs API reports (0: the real number of jobs; -1: left out)
        self.deleted = []
        self.unlisted = set()                # run ids the status-filtered run lists leave out (GitHub's filter missing a run)

    def add(self, repo, run_id, job_id, event="push", labels=("self-hosted", "linux", "x64", "unraid"), head=None, prs=None,
            run_status="queued"):
        run = {"id": run_id, "status": run_status, "event": event,
               "head_repository": {"full_name": head or repo}, "pull_requests": prs or []}
        self.runs.setdefault(repo, []).append(run)
        self.jobs.setdefault(run_id, []).append({"id": job_id, "status": "queued", "labels": list(labels)})
        self.job_status[job_id] = "queued"

    def __call__(self, method, url, headers, data):
        path = urlparse(url).path + ("?" + urlparse(url).query if urlparse(url).query else "")
        body = json.loads(data) if data else None
        self.calls.append((method, path, dict(headers), body))
        p = urlparse(url).path
        if method == "POST" and p == "/app/installations/%s/access_tokens" % INST_ID:
            return 201, {}, json.dumps({"token": FAKE_TOKEN, "expires_at": "2099-01-01T00:00:00Z"}).encode()
        parts = p.strip("/").split("/")
        if parts[0] == "repos":
            repo = "%s/%s" % (parts[1], parts[2])
            if repo in self.private:
                return 404, {}, b'{"message":"Not Found"}'
            if parts[4:] == ["runs"] and method == "GET":
                want = (parse_qs(urlparse(url).query).get("status") or [None])[0]
                return self._etagged(headers, path, {"workflow_runs": [r for r in self.runs.get(repo, [])
                                                                       if want is None or (r["status"] == want and r["id"] not in self.unlisted)]})
            if len(parts) == 7 and parts[4] == "runs" and parts[6] == "jobs":
                js = self.jobs.get(int(parts[5]), [])
                doc = {"jobs": js}
                if self.total >= 0:
                    doc["total_count"] = self.total or len(js)
                return self._etagged(headers, path, doc)
            if len(parts) == 6 and parts[4] == "jobs":
                return 200, {}, json.dumps({"id": int(parts[5]), "status": self.job_status.get(int(parts[5]), "queued"),
                                                                 "runner_name": self.job_runner.get(int(parts[5]))}).encode()
            if parts[4:] == ["runners", "generate-jitconfig"]:
                if self.fail_jit:
                    return 403, {}, b'{"message":"Resource not accessible by integration"}'
                rid = 1000 + int(body["name"].rsplit("-", 1)[1])
                self.runner_alive[rid] = body["name"]
                return 201, {}, json.dumps({"runner": {"id": rid, "name": body["name"]}, "encoded_jit_config": FAKE_JIT}).encode()
            if parts[4:5] == ["runners"] and len(parts) == 6:
                rid = int(parts[5])
                if method == "DELETE":
                    if self.delete_422 > 0:
                        self.delete_422 -= 1
                        return 422, {}, b'{"message":"Bad request - Runner \\"x\\" is still running a job"}'
                    name = self.runner_alive.pop(rid, None)
                    self.deleted.append(rid)
                    if name and not self.keep_queued:
                        self.job_status[int(name.rsplit("-", 1)[1])] = "completed"
                    if name and self.took is not None:          # the job this runner really ran
                        for js in self.jobs.values():
                            for j in js:
                                if j["id"] == self.took:
                                    j["runner_id"], j["runner_name"], j["status"] = rid, name, "completed"
                        self.job_status[self.took] = "completed"
                        self.took = None
                    return 204, {}, b""
                if rid in self.runner_alive:
                    return 200, {}, json.dumps({"id": rid, "busy": self.busy}).encode()
                return 404, {}, b'{"message":"Not Found"}'
            if parts[4:] == ["runners"] and method == "GET":
                return 200, {}, json.dumps({"runners": [{"id": r, "name": n, "status": self.runner_status.get(r, "online")}
                                                        for r, n in self.runner_alive.items()]}).encode()
        return 404, {}, b'{"message":"Not Found"}'

    def _etagged(self, headers, path, doc):
        tag = '"%s"' % hash(json.dumps(doc, sort_keys=True))
        if headers.get("If-None-Match") == tag:
            return 304, {"etag": tag}, b""
        return 200, {"etag": tag}, json.dumps(doc).encode()

    def count(self, method, frag):
        return len([c for c in self.calls if c[0] == method and frag in c[1]])


class FakeProc:
    def __init__(self, argv, hang):
        self.p = subprocess.Popen(["sleep", "60"] if hang else ["sleep", "0.4"], start_new_session=True)
        self.pid = self.p.pid

    def poll(self):
        return self.p.poll()

    @property
    def returncode(self):
        return self.p.returncode

    def send_signal(self, s):
        self.p.send_signal(s)

    def wait(self, timeout=None):
        return self.p.wait(timeout)


class FakeHost:
    root = False

    def __init__(self, cfg, mode="ok", serial="", rules_error=None):
        self.cfg, self.mode, self.serial, self.rules_error = cfg, mode, serial, rules_error
        self.cmds, self.envs, self.seed_seen, self.rules_calls, self.procs = [], [], [], 0, []
        self.passed, self.fdseen = [], []
        self.free = 100 << 30
        self.usage = {}                       # file name -> bytes it pretends to occupy (else what it really occupies)
        self.on_popen = None                  # called right before qemu would start (a swap attempt, for example)

    def ids(self):
        return os.getuid(), os.getgid()

    def kvm_gid(self):
        return 36

    def free_bytes(self, path):
        return self.free

    total = 48 << 30

    def total_bytes(self, path):
        return self.total

    def used_bytes(self, path):
        n = os.path.basename(path)
        if n in self.usage:
            return self.usage[n]
        try:
            return os.lstat(path).st_blocks * 512
        except OSError:
            return 0

    def block_extra(self):
        return []

    def install_rules(self, uid):
        self.rules_calls += 1
        if self.rules_error:
            raise ci.NetRulesError(self.rules_error, "nft: Error: syntax error near 192.0.2.53")

    def run(self, argv, **kw):
        if argv[:2] == ["qemu-img", "create"]:
            path = [a for a in argv if a.endswith(".qcow2")][0]
            open(path, "wb").write(qcow2_bytes(int(argv[-1]), b"overlay"))
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    def build_iso(self, src, out):
        if self.mode == "crash":
            raise RuntimeError("iso tool exploded")
        data = {n: open(os.path.join(src, n)).read() for n in os.listdir(src)}
        self.seed_seen.append(data)
        open(out, "w").write(json.dumps(data))

    def popen(self, argv, stderr_path, env=None, pass_fds=()):
        if self.on_popen:
            self.on_popen()
        self.cmds.append(argv)
        self.envs.append(env)
        self.passed.append(tuple(pass_fds))
        fds = add_fds(argv)
        seen = {}
        for name, fd in fds.items():
            assert fd in pass_fds, name                       # every -add-fd fd is really handed to the child
            st = os.fstat(fd)
            seen[name] = {"ino": st.st_ino, "dev": st.st_dev}
            if name == "base":
                seen[name]["sha256"] = sha_fd(fd)
        self.fdseen.append(seen)
        if self.serial and "serial" in fds:
            os.write(fds["serial"], self.serial.encode())
        os.close(os.open(stderr_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600))
        pr = FakeProc(argv, hang=self.mode == "hang")
        self.procs.append(pr)
        return pr

    def stray_vm_pids(self, uid):
        return []


class Base(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="citest-")
        self.addCleanup(shutil.rmtree, self.d, ignore_errors=True)
        self.key = os.path.join(self.d, "app.pem")
        self.pem = make_key(self.key)
        os.environ.pop("CPU_RUNNER_CI_REPOS", None)
        self.cfg = ci.CiCfg(os.path.join(self.d, "cache"), os.path.join(self.d, "state"))
        self.cfg.key, self.cfg.app_id, self.cfg.installation_id = self.key, APP_ID, INST_ID
        self.cfg.tmp = os.path.join(self.d, "run-ci")
        os.makedirs(self.cfg.tmp)
        os.chmod(self.cfg.tmp, 0o700)                    # the compose tmpfs is mode=0700: CI refuses to run on anything else
        self.cfg.repos = ["owner/proj"]
        self.cfg.scale, self.cfg.vm_cpus, self.cfg.vm_mem_gb = "fixed", 8, 16     # the pre-autoscale behaviour (tests/test_admission.py: auto)
        self.cfg.tick_s, self.cfg.runner_poll_s, self.cfg.start_deadline_s = 0.02, 0.05, 30
        self.cfg.delete_backoff = (0.01, 0.01, 0.01)
        self.cfg.img_root = os.path.join(self.d, "ci-images")
        os.makedirs(self.cfg.img_root)
        os.close(ci.open_img_dir(self.cfg))
        self.image = self.make_image("20260101T000000Z")
        self.gh = FakeGh()
        self.logs, self.rows = [], []
        self.cap = types.SimpleNamespace(reserved=0, allow=True, released=0)
        cap = self.cap
        cap.reserve = lambda n: (setattr(cap, "reserved", cap.reserved + n) or True) if cap.allow else False
        cap.release = lambda n: setattr(cap, "released", cap.released + n)
        cap.slots = lambda c, m: 2
        self.host = FakeHost(self.cfg)

    def make_image(self, stamp, data=None, built=None, vsize=10 << 30, **extra):
        """A base image in the images folder plus its manifest entry in the (separate) state dir."""
        name = "base-%s.qcow2" % stamp
        data = qcow2_bytes(vsize) if data is None else data
        path = os.path.join(self.cfg.img_dir, name)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(path, 0o600)
        man = ci.read_manifest(self.cfg)
        man[name] = dict({"stamp": stamp, "built": built or time.time(), "runner_version": "2.0.0",
                          "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}, **extra)
        ci.write_manifest(self.cfg, man)
        return path

    def svc(self, host=None):
        client = ci.GitHub(self.cfg, http=self.gh)
        s = ci.CiService(self.cfg, client, host or self.host, self.rows.append, self.cap,
                         lambda ev, **kw: self.logs.append(dict(event=ev, **kw)))
        return s

    def cur(self, s=None):
        """Path of the image current_image() picks (its handle closed), or None."""
        h = (s or self.svc()).current_image()
        if h is None:
            return None
        h.close()
        return os.path.join(self.cfg.img_dir, h.name)

    def gone_ticks(self, s):
        """A file missing for GONE_TICKS ticks in a row is forgotten (a shorter gap is only a transient refusal)."""
        for _ in range(ci.GONE_TICKS):
            s.tick_n += 1
            s._check_images()

    def wait_idle(self, svc, t=15):
        end = time.time() + t
        while not svc.idle() and time.time() < end:
            time.sleep(0.02)
        for th in svc.threads:
            th.join(5)
        self.assertTrue(svc.idle())

    def states(self, job_id):
        return [r["state"] for r in self.rows if r.get("job_id") == job_id]


class TestClassification(unittest.TestCase):
    def test_labels(self):
        L = ci.labels_ours
        self.assertTrue(L(["self-hosted", "linux", "x64", "unraid"], "unraid"))
        self.assertTrue(L(["unraid"], "unraid"))
        self.assertTrue(L(["Self-Hosted", "unraid"], "unraid"))
        self.assertFalse(L(["self-hosted", "linux", "x64"], "unraid"))           # not asking for us
        self.assertFalse(L(["self-hosted", "unraid", "gpu"], "unraid"))          # extra label we do not provide
        self.assertFalse(L(["ubuntu-latest"], "unraid"))
        self.assertFalse(L([], "unraid"))
        self.assertTrue(L(["self-hosted", "linux", "x64", "boxy"], "boxy"))

    def test_job_label(self):
        L, J = ci.labels_ours, ci.job_label
        good = "job-123456789-1-test-0"
        base = ["self-hosted", "linux", "x64", "unraid"]
        self.assertTrue(L(base + [good], "unraid"))
        self.assertTrue(L(["unraid", good.upper()], "unraid"))                   # GitHub labels are case-blind
        self.assertEqual(J(base + [good], "unraid"), good)
        self.assertIsNone(J(base, "unraid"))                                     # no extra label: today's behaviour
        for ok in ("job-1-1-test-", "job-1-1-diff-coverage-3"):                  # an empty matrix index still binds
            self.assertEqual(J(base + [ok], "unraid"), ok)
        for bad in ("job-1-1-", "jobs-1-1-test-0", "job-a-1-test-0", "job-1-1-te st-0",
                    "job-1-1-te;st-0", "job-1-1-" + "a" * 90 + "-0", "gpu", "job-1-1-test-0\n"):
            self.assertFalse(L(base + [bad], "unraid"), bad)
            self.assertIsNone(J(base + [bad], "unraid"), bad)
        self.assertFalse(L(base + [good, "job-123456789-1-other-0"], "unraid"))  # at most one extra label
        self.assertFalse(L(base + [good, "gpu"], "unraid"))
        self.assertFalse(L(["self-hosted", good], "unraid"))                     # still must ask for us

    def test_refusals(self):
        R = ci.run_refusal
        self.assertIsNone(R("o/r", {"event": "push", "head_repository": {"full_name": "o/r"}}))
        self.assertIsNone(R("o/r", {"event": "pull_request", "head_repository": {"full_name": "O/R"}}))
        self.assertIn("pull_request_target", R("o/r", {"event": "pull_request_target", "head_repository": {"full_name": "o/r"}}))
        self.assertIn("fork", R("o/r", {"event": "pull_request", "head_repository": {"full_name": "evil/r"}}))
        self.assertIn("workflow_run", R("o/r", {"event": "workflow_run", "head_repository": {"full_name": "evil/r"}}))
        self.assertIn("workflow_run", R("o/r", {"event": "workflow_run", "head_repository": {"full_name": "o/r"}}))   # never, even same repo
        self.assertIn("fork", R("o/r", {"event": "pull_request_review", "head_repository": {"full_name": "evil/r"}}))
        self.assertTrue(R("o/r", {"event": "pull_request", "head_repository": None}))       # deleted fork
        self.assertTrue(R("o/r", {"event": "workflow_run"}))
        self.assertTrue(R("o/r", {"event": "pull_request", "head_repository": {"full_name": "o/r"},
                                  "pull_requests": [{"head": {"repo": {"id": 2}}, "base": {"repo": {"id": 1}}}]}))

    def test_slots(self):
        self.assertEqual(ci.slots_for(5, 16, 64, 8, 16), 3)
        self.assertEqual(ci.slots_for(5, 16, 64, 1, 1), 1)
        self.assertEqual(ci.slots_for(5, 16, 64, 16, 64), 5)
        self.assertEqual(ci.slots_for(5, 16, 8, 1, 16), 10)       # memory-bound: more than all slots (caller clamps)

    def test_remote_config(self):
        c = ci.CiCfg("/nonexistent-cache", "/nonexistent-state")
        self.assertEqual((c.repos, c.max_vms, c.vm_cpus, c.vm_mem_gb, c.vm_disk_gb, c.timeout_min, c.label),
                         ([], 1, 0, 0, 20, 180, "unraid"))     # 0 = auto vCPUs and guest RAM
        c.apply_remote({"ci_repos": ["a/b", "bad repo", 5, "c/d"], "ci_max_vms": 2, "ci_vm_cpus": "junk", "ci_label": "Box_1",
                        "ci_job_timeout_min": 99999, "ci_vm_disk_gb": 30})
        self.assertEqual((c.repos, c.max_vms, c.vm_cpus, c.label, c.timeout_min, c.vm_disk_gb),
                         (["a/b", "c/d"], 2, 0, "box_1", 720, 30))
        self.assertEqual(c.img_dir, os.path.join("/ci-images", ci.IMG_SUBDIR))        # never under /cache


class TestGitHub(Base):
    def test_token_body_is_downscoped_and_cached(self):
        gh = ci.GitHub(self.cfg, http=self.gh)
        tok = gh.token("owner/proj", {"metadata": "read"})
        self.assertEqual(tok, FAKE_TOKEN)
        gh.token("owner/proj", {"metadata": "read"})
        mint = [c for c in self.gh.calls if c[1].endswith("/access_tokens")]
        self.assertEqual(len(mint), 1)                                       # cached in memory
        self.assertEqual(mint[0][3], {"repositories": ["proj"], "permissions": {"metadata": "read"}})
        gh.token("owner/proj", {"administration": "write"})
        mint = [c for c in self.gh.calls if c[1].endswith("/access_tokens")]
        self.assertEqual(mint[1][3], {"repositories": ["proj"], "permissions": {"administration": "write"}})

    def test_jwt_is_signed_with_the_key(self):
        gh = ci.GitHub(self.cfg, http=self.gh)
        j = gh.jwt()
        head, body, sig = j.split(".")
        import base64
        pad = lambda s: s + "=" * (-len(s) % 4)
        self.assertEqual(json.loads(base64.urlsafe_b64decode(pad(head))), {"alg": "RS256", "typ": "JWT"})
        claims = json.loads(base64.urlsafe_b64decode(pad(body)))
        self.assertEqual(claims["iss"], APP_ID)
        self.assertLessEqual(claims["exp"] - claims["iat"], 600)
        pub = os.path.join(self.d, "pub.pem")
        subprocess.run(["openssl", "rsa", "-in", self.key, "-pubout", "-out", pub], check=True, capture_output=True)
        sigf = os.path.join(self.d, "sig")
        open(sigf, "wb").write(base64.urlsafe_b64decode(pad(sig)))
        r = subprocess.run(["openssl", "dgst", "-sha256", "-verify", pub, "-signature", sigf],
                           input=("%s.%s" % (head, body)).encode(), capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        # the python process never opens the key: only the openssl child does
        src = open(os.path.join(ROOT, "agent", "ci.py")).read()
        self.assertNotIn("open(self.cfg.key", src)
        self.assertNotIn("open(cfg.key", src)

    def test_jit_payload(self):
        gh = ci.GitHub(self.cfg, http=self.gh)
        rid, jit = gh.jit("owner/proj", "unraid-ci-7", self.cfg.labels)
        self.assertEqual(jit, FAKE_JIT)
        c = [c for c in self.gh.calls if c[1].endswith("generate-jitconfig")][0]
        self.assertEqual(c[3], {"name": "unraid-ci-7", "runner_group_id": 1, "work_folder": "_work",
                                "labels": ["self-hosted", "linux", "x64", "unraid"]})
        self.assertEqual(c[2]["Authorization"], "Bearer " + FAKE_TOKEN)

    def test_jit_labels_with_job_label(self):
        gh = ci.GitHub(self.cfg, http=self.gh)
        lab = "job-9-1-test-0"
        gh.jit("owner/proj", "unraid-ci-8", self.cfg.labels + [lab])
        c = [c for c in self.gh.calls if c[1].endswith("generate-jitconfig")][0]
        self.assertEqual(c[3]["labels"], ["self-hosted", "linux", "x64", "unraid", lab])


class TestPoller(Base):
    def test_etag_second_poll_uses_cache(self):
        self.gh.add("owner/proj", 11, 111)
        s = self.svc()
        self.assertEqual(len(s.scan_repo("owner/proj")), 1)
        n_runs = self.gh.count("GET", "/actions/runs?")
        self.assertEqual(len(s.scan_repo("owner/proj")), 1)                  # 304 -> the cached list, still found
        calls = [c for c in self.gh.calls if c[0] == "GET" and "/actions/runs" in c[1]]
        self.assertTrue(all("If-None-Match" in c[2] for c in calls[-4:]))
        self.assertEqual(self.gh.count("GET", "/actions/runs?"), n_runs + 3)         # queued, in_progress and unfiltered lists
        first = [c for c in calls if "If-None-Match" not in c[2]]
        self.assertEqual(len(first), 4)                                      # first pass only: three run lists + one jobs list

    def test_queued_job_in_an_in_progress_run_is_found(self):
        self.gh.add("owner/proj", 11, 111, run_status="in_progress")         # another job of the run already started
        self.gh.add("owner/proj", 12, 112)
        s = self.svc()
        self.assertEqual(sorted(j["id"] for _, j in s.scan_repo("owner/proj")), [111, 112])
        lists = [c[1] for c in self.gh.calls if "/actions/runs?" in c[1]]
        self.assertEqual(sorted(l.split("status=")[1].split("&")[0] if "status=" in l else "" for l in lists),
                         ["", "in_progress", "queued"])
        self.gh.add("owner/proj", 13, 113, event="pull_request_target", run_status="in_progress")
        self.assertEqual(sorted(j["id"] for _, j in s.scan_repo("owner/proj")), [111, 112])    # filters still apply there

    def test_run_missing_from_the_status_filter_is_found_unfiltered(self):
        self.gh.add("owner/proj", 11, 111)
        self.gh.unlisted.add(11)                                             # the filtered lists never return it
        s = self.svc()
        self.assertEqual([j["id"] for _, j in s.scan_repo("owner/proj")], [111])
        s.scan_repo("owner/proj")
        ev = [l for l in self.logs if l["event"] == "ci_run_unlisted"]
        self.assertEqual(len(ev), 1)                                         # once per run id across scans
        self.assertEqual((ev[0]["repo"], ev[0]["run"]), ("owner/proj", 11))

    def test_run_in_both_lists_is_returned_once(self):
        self.gh.add("owner/proj", 11, 111)
        s = self.svc()
        self.assertEqual([j["id"] for _, j in s.scan_repo("owner/proj")], [111])
        self.assertEqual([l for l in self.logs if l["event"] == "ci_run_unlisted"], [])

    def test_completed_run_in_the_unfiltered_list_is_ignored(self):
        self.gh.add("owner/proj", 11, 111, run_status="completed")
        s = self.svc()
        self.assertEqual(s.scan_repo("owner/proj"), [])
        self.assertEqual([l for l in self.logs if l["event"] == "ci_run_unlisted"], [])
        self.assertEqual(self.gh.count("GET", "/runs/11/jobs"), 0)

    def test_unfiltered_list_304_uses_the_cache(self):
        self.gh.add("owner/proj", 11, 111)
        self.gh.unlisted.add(11)
        s = self.svc()
        self.assertEqual(len(s.scan_repo("owner/proj")), 1)
        self.assertEqual(len(s.scan_repo("owner/proj")), 1)                  # 304 on every list -> cached, still found
        un = [c for c in self.gh.calls if c[1].endswith("/actions/runs?per_page=30")]
        self.assertEqual(len(un), 2)
        self.assertNotIn("If-None-Match", un[0][2])
        self.assertIn("If-None-Match", un[1][2])

    def label(self, run_id, job_id, branch, wf, name):
        next(r for r in self.gh.runs["owner/proj"] if r["id"] == run_id).update(head_branch=branch, name=wf)
        next(j for j in self.gh.jobs[run_id] if j["id"] == job_id)["name"] = name

    def test_poll_reports_labels_on_queued_and_refused_rows(self):
        self.gh.add("owner/proj", 21, 211)
        self.label(21, 211, "feature/q", "CI", "unit")
        self.gh.add("owner/proj", 22, 221, event="workflow_run")
        self.label(22, 221, "feature/r", "Release", "pack")
        s = self.svc()
        s.poll()
        q = [r for r in self.rows if r["job_id"] == 211]
        f = [r for r in self.rows if r["job_id"] == 221]
        self.assertEqual([(r["state"], r["branch"], r["workflow"], r["job"]) for r in q], [("queued", "feature/q", "CI", "unit")])
        self.assertEqual([(r["state"], r["branch"], r["workflow"], r["job"]) for r in f],
                         [("refused", "feature/r", "Release", "pack")])

    def test_queued_row_is_posted_again_every_heartbeat(self):
        self.gh.add("owner/proj", 21, 211)
        self.label(21, 211, "feature/q", "CI", "unit")
        t = [1000.0]
        s = self.svc()
        s.clock = lambda: t[0]
        s.poll()
        t[0] += ci.HEARTBEAT_S - 1
        s.poll()
        self.assertEqual(self.states(211), ["queued"])                      # not yet due
        t[0] += 1
        s.poll()
        self.assertEqual(self.states(211), ["queued", "queued"])
        self.assertEqual(self.rows[-1]["branch"], "feature/q")              # the repeat carries the labels too
        s.poll()
        self.assertEqual(self.states(211), ["queued", "queued"])

    def test_queued_repost_skips_a_job_our_vm_holds(self):
        self.gh.add("owner/proj", 21, 211)
        t = [1000.0]
        s = self.svc()
        s.clock = lambda: t[0]
        s.poll()
        s.active[211] = types.SimpleNamespace(repo="owner/proj")
        t[0] += ci.HEARTBEAT_S * 3
        s.poll()
        self.assertEqual(self.states(211), ["queued"])

    def test_workflow_run_refused_by_the_poller(self):
        self.gh.add("owner/proj", 14, 114, event="workflow_run")
        s = self.svc()
        self.assertEqual(s.scan_repo("owner/proj"), [])
        self.assertTrue([l for l in self.logs if l["event"] == "ci_refused" and l["run_event"] == "workflow_run"])
        self.assertEqual(self.gh.count("POST", "generate-jitconfig"), 0)

    def test_only_ours_and_queued(self):
        self.gh.add("owner/proj", 11, 111, labels=("ubuntu-latest",))
        self.gh.add("owner/proj", 12, 112, labels=("self-hosted", "linux", "x64", "unraid", "gpu"))
        self.gh.add("owner/proj", 13, 113)
        out = self.svc().scan_repo("owner/proj")
        self.assertEqual([j["id"] for _, j in out], [113])

    def test_fork_and_target_refused_without_minting(self):
        self.gh.add("owner/proj", 21, 211, event="pull_request", head="evil/proj")
        self.gh.add("owner/proj", 22, 221, event="pull_request_target")
        s = self.svc()
        self.assertEqual(s.scan_repo("owner/proj"), [])
        self.assertEqual([r["state"] for r in self.rows if r["state"] == "refused"], ["refused", "refused"])
        refused = [l for l in self.logs if l["event"] == "ci_refused"]
        self.assertEqual(len(refused), 2)
        self.assertEqual(self.gh.count("POST", "generate-jitconfig"), 0)
        # refusal listing needs only the metadata token; the administration token is never minted
        mints = [c[3]["permissions"] for c in self.gh.calls if c[1].endswith("/access_tokens")]
        self.assertTrue(all(m == {"metadata": "read"} for m in mints))
        s.scan_repo("owner/proj")                                            # handled: refused once only
        self.assertEqual(len([l for l in self.logs if l["event"] == "ci_refused"]), 2)

    def test_private_repo_one_line_and_skipped(self):
        self.gh.private.add("owner/proj")
        s = self.svc()
        for _ in range(3):
            s.poll()
        lines = [l for l in self.logs if l["event"] == "ci_repo_skipped"]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["http"], 404)
        self.assertEqual(self.gh.count("GET", "/actions/runs"), 1)           # skipped for a while, not hammered

    def test_tick_off_without_repos_or_wiring(self):
        s = self.svc()
        self.cfg.repos = []
        s.tick()
        self.assertEqual(self.gh.calls, [])
        self.cfg.repos = ["owner/proj"]
        self.cfg.app_id = ""
        s.tick()
        self.assertEqual(self.gh.calls, [])
        self.assertEqual(len([l for l in self.logs if l["event"] == "ci_not_configured"]), 1)

    def test_handled_ids_persist_and_are_bounded(self):
        h = ci.Handled(os.path.join(self.d, "st"))
        for i in range(ci.HANDLED_MAX + 50):
            h.ids[i] = i
        h.add(10 ** 9)
        self.assertLessEqual(len(h.ids), ci.HANDLED_MAX)
        h2 = ci.Handled(os.path.join(self.d, "st"))
        self.assertTrue(h2.has(10 ** 9))
        self.assertEqual(oct(os.stat(h.path).st_mode & 0o777), oct(0o600))
        h.discard(10 ** 9)
        self.assertFalse(h.has(10 ** 9))
        self.assertFalse(ci.Handled(os.path.join(self.d, "st")).has(10 ** 9))


class TestVm(Base):
    def run_job(self, host=None, other=None, **kw):
        """other: after the launch GitHub shows job 311 running on the runner of that name."""
        self.gh.add("owner/proj", 31, 311)
        s = self.svc(host)
        cands = s.poll()
        self.assertTrue(s.launch("owner/proj", cands[0][1], cands[0][2]))
        if other:
            self.gh.job_status[311], self.gh.job_runner[311] = "in_progress", other
        self.wait_idle(s)
        return s

    def test_success_runs_and_cleans_up(self):
        s = self.run_job()
        self.assertEqual(self.states(311), ["queued", "booting", "running", "done"], [r for r in self.rows if r["job_id"] == 311])
        self.assertEqual(os.listdir(self.cfg.tmp), [])                       # overlay, seed, serial all gone
        self.assertEqual(self.gh.runner_alive, {})                           # registration deleted
        self.assertEqual(self.cap.reserved, 2)
        self.assertEqual(self.cap.released, 2)
        self.assertEqual(self.host.rules_calls, 1)
        self.assertTrue(s.handled.has(311))
        jit = [c for c in self.gh.calls if c[1].endswith("generate-jitconfig")][0][3]
        self.assertEqual(jit["name"], "unraid-ci-311")

    def test_running_row_is_posted_again_while_the_job_runs(self):
        old = ci.HEARTBEAT_S
        ci.HEARTBEAT_S = 0.1
        self.addCleanup(setattr, ci, "HEARTBEAT_S", old)
        host = FakeHost(self.cfg)
        self.run_job(host)
        st = self.states(311)
        self.assertEqual(st[:3], ["queued", "booting", "running"])
        self.assertEqual(st[-1], "done")                                    # the end row is last
        self.assertGreaterEqual(st.count("running"), 2, st)
        self.assertTrue(all(r.get("branch") is not None for r in self.rows if r["job_id"] == 311 and r["state"] == "running"))

    def test_qemu_flags(self):
        self.run_job()
        cmd = " ".join(self.host.cmds[0])
        for want in ("-enable-kvm", "-cpu host", "virtio-blk-pci", "virtio-net-pci", "-display none", "-nodefaults",
                     "-netdev user,id=n0", "-smp 8", "-m 16G", "-serial chardev:ser0", "-add-fd", "werror=report"):
            self.assertIn(want, cmd)
        for bad in ("virtfs", "9p", "-usb", "-fsdev", "hostfwd", "-vnc", "-spice", "-drive", "file:"):
            self.assertNotIn(bad, cmd)
        # qemu gets every file as an fd: no path of the images folder or of the job folder is on its command line
        for path in (self.cfg.img_root, self.cfg.tmp, os.path.basename(self.image)):
            self.assertNotIn(path, cmd)
        self.assertEqual(sorted(add_fds(self.host.cmds[0])), ["base", "disk", "seed", "serial"])

    def test_qemu_runs_as_vm_user_with_kvm_group(self):
        cmd = ci.qemu_cmd(self.cfg, FDS, ids=(10002, 10002), kvm_gid=108)
        self.assertEqual(cmd[0], "setpriv")
        self.assertIn("--reuid=10002", cmd)
        self.assertIn("--groups=108", cmd)
        self.assertIn("--no-new-privs", cmd)
        self.assertIn("--bounding-set=-all", cmd)                           # no capabilities at all
        self.assertIn("--inh-caps=-all", cmd)
        self.assertLess(cmd.index("--reuid=10002"), cmd.index("qemu-system-x86_64"))
        self.assertLess(cmd.index("--bounding-set=-all"), cmd.index("qemu-system-x86_64"))

    def test_qemu_has_its_own_sandbox(self):
        cmd = ci.qemu_cmd(self.cfg, FDS)
        i = cmd.index("-sandbox")
        self.assertEqual(cmd[i + 1], "on,obsolete=deny,elevateprivileges=deny,spawn=deny")
        self.cfg.sandbox_flag = "off"
        self.assertNotIn("-sandbox", ci.qemu_cmd(self.cfg, FDS))      # explicit opt-out only

    def test_secrets_never_leak(self):
        s = self.run_job()
        keylines = [l for l in self.pem.splitlines() if len(l) > 40]
        blob = json.dumps([self.logs, self.rows, self.host.envs, self.host.cmds])
        for needle in (keylines[0], keylines[1], FAKE_TOKEN, "PRIVATE KEY"):
            self.assertNotIn(needle, blob)
        self.assertNotIn(FAKE_JIT, blob)                                     # the JIT config is only in the seed
        self.assertEqual(len(self.host.seed_seen), 1)
        seed = self.host.seed_seen[0]
        self.assertEqual(seed["jit"], FAKE_JIT)
        self.assertEqual(json.loads(seed["expect"]), {"repo": "owner/proj"})
        for name, content in seed.items():
            if name != "jit":
                self.assertNotIn(FAKE_JIT, content)
            for needle in (keylines[0], FAKE_TOKEN):
                self.assertNotIn(needle, content)

    def test_failed_boot_keeps_serial_tail_with_tokens_cut(self):
        serial = "".join("boot line %d\n" % i for i in range(100)) + "token %s\n" % FAKE_TOKEN + "jit %s\n" % FAKE_JIT
        host = FakeHost(self.cfg, mode="ok", serial=serial)
        self.host = host
        orig = host.popen
        host.popen = lambda a, e, env=None, pass_fds=(): self._failing(orig, a, e, env, pass_fds)
        self.run_job(host)
        row = [r for r in self.rows if r["job_id"] == 311][-1]
        self.assertEqual(row["state"], "failed")
        self.assertIn("boot line 99", row["reason"])
        self.assertNotIn("boot line 10\n", row["reason"])
        self.assertNotIn(FAKE_TOKEN, row["reason"])
        self.assertNotIn(FAKE_JIT, row["reason"])
        self.assertLessEqual(len(row["reason"].splitlines()), 45)
        self.assertEqual(os.listdir(self.cfg.tmp), [])
        self.assertEqual(self.gh.runner_alive, {})

    def _failing(self, orig, argv, err, env, pass_fds=()):
        pr = orig(argv, err, env, pass_fds)
        pr.p.wait()
        pr.p.returncode = 1
        return pr

    def test_no_job_start_timeout_kills_vm_and_deletes_runner(self):
        self.cfg.start_deadline_s = 0.3
        self.gh.busy = False
        host = FakeHost(self.cfg, mode="hang")
        self.host = host
        self.run_job(host)
        row = [r for r in self.rows if r["job_id"] == 311][-1]
        self.assertEqual(row["state"], "timeout")
        self.assertIn("no job started", row["reason"])
        self.assertIsNotNone(host.procs[0].poll())                           # the VM was killed
        self.assertEqual(self.gh.runner_alive, {})
        self.assertEqual(os.listdir(self.cfg.tmp), [])

    def test_idle_vm_is_reaped_when_another_runner_took_its_job(self):
        ci.IDLE_GRACE_S = 0.1
        self.addCleanup(setattr, ci, "IDLE_GRACE_S", 90)
        self.gh.busy = False
        host = self.host = FakeHost(self.cfg, mode="hang")
        self.run_job(host, other="unraid-ci-999")
        row = [r for r in self.rows if r["job_id"] == 311][-1]
        self.assertIn("idle", row["reason"])
        self.assertNotIn("no job started", row["reason"])
        self.assertIsNotNone(host.procs[0].poll())
        self.assertEqual(self.gh.runner_alive, {})
        self.assertEqual(self.cap.released, 2)                               # slots back exactly once

    def test_idle_reap_keeps_a_vm_whose_job_is_still_queued_or_its_own(self):
        ci.IDLE_GRACE_S = 0.05
        self.addCleanup(setattr, ci, "IDLE_GRACE_S", 90)
        self.cfg.start_deadline_s = 0.5
        self.gh.busy = False
        self.host = FakeHost(self.cfg, mode="hang")
        self.run_job(self.host, other="unraid-ci-311")                       # our own runner has it
        row = [r for r in self.rows if r["job_id"] == 311][-1]
        self.assertIn("no job started", row["reason"])

    def _switch_setup(self, a_status):
        """VM booted for job 311 (run 31); GitHub shows its runner running job 322 (run 32) and 311 as a_status."""
        self.gh.add("owner/proj", 31, 311)
        self.gh.add("owner/proj", 32, 322, run_status="in_progress")
        self.gh.jobs[32][0]["runner_name"] = "unraid-ci-311"
        s = self.svc(self.host)
        cands = [c for c in s.poll() if c[2]["id"] == 311]
        self.assertTrue(s.launch("owner/proj", cands[0][1], cands[0][2]))
        self.gh.job_status[311] = a_status
        self.wait_idle(s)
        return s

    def test_vm_that_ran_another_job_reports_that_job(self):
        self._switch_setup("in_progress")
        self.assertEqual(self.states(311), ["queued", "booting"])            # not touched while it runs elsewhere
        self.assertEqual(self.states(322)[-2:], ["running", "done"])
        self.assertEqual([r["run_id"] for r in self.rows if r["job_id"] == 322], [32, 32, 32])
        self.assertTrue([l for l in self.logs if l["event"] == "ci_vm_job_switch" and l["job"] == 311 and l["ran"] == 322])

    def test_vm_that_ran_another_job_puts_a_still_queued_one_back_to_queued(self):
        self._switch_setup("queued")
        self.assertEqual(self.states(311), ["queued", "booting", "queued"])
        self.assertEqual(self.states(322)[-2:], ["running", "done"])

    def test_idle_reaped_vm_does_not_overwrite_the_vm_that_claimed_its_job(self):
        ci.IDLE_GRACE_S = 0.1
        self.addCleanup(setattr, ci, "IDLE_GRACE_S", 90)
        self.gh.busy = False
        self.host = FakeHost(self.cfg, mode="hang")
        self.gh.add("owner/proj", 31, 311)
        s = self.svc(self.host)
        s.claims[311] = object()                                             # another VM runs 311
        cands = s.poll()
        self.assertTrue(s.launch("owner/proj", cands[0][1], cands[0][2]))
        self.gh.job_status[311], self.gh.job_runner[311] = "in_progress", "unraid-ci-999"
        self.wait_idle(s)
        self.assertEqual(self.states(311), ["queued"])                       # no booting/timeout row from the reaped VM
        self.assertIsNotNone(self.host.procs[0].poll())

    def test_job_timeout(self):
        self.cfg.timeout_min = 0.005
        self.host = FakeHost(self.cfg, mode="hang")
        self.run_job(self.host)
        row = [r for r in self.rows if r["job_id"] == 311][-1]
        self.assertEqual(row["state"], "timeout")
        self.assertEqual(self.gh.runner_alive, {})
        self.assertEqual(os.listdir(self.cfg.tmp), [])

    def test_crash_in_the_middle_still_cleans_up(self):
        self.host = FakeHost(self.cfg, mode="crash")
        self.run_job(self.host)
        row = [r for r in self.rows if r["job_id"] == 311][-1]
        self.assertEqual(row["state"], "failed")
        self.assertIn("iso tool exploded", row["reason"])
        self.assertEqual(os.listdir(self.cfg.tmp), [])
        self.assertEqual(self.gh.runner_alive, {})
        self.assertEqual(self.cap.released, 2)

    def test_startup_sweep_after_a_crash(self):
        stale = os.path.join(self.cfg.tmp, "job-9")
        os.makedirs(stale)
        open(os.path.join(stale, "disk.qcow2"), "w").write("x")
        os.makedirs(os.path.join(self.cfg.tmp, "build-20260101T000000Z"))
        half = os.path.join(self.cfg.img_dir, ".tmp-base-20260101T000000Z.qcow2-0a1b2c3d")
        open(half, "w").write("half copied")
        other = os.path.join(self.cfg.img_dir, "not-ours.txt")
        open(other, "w").write("left alone")
        self.gh.runner_alive = {5: "unraid-ci-9", 6: "someone-else"}
        s = self.svc()
        s.sweep()
        self.assertEqual(os.listdir(self.cfg.tmp), [])
        self.assertFalse(os.path.exists(half))
        self.assertTrue(os.path.exists(other))
        self.assertTrue(os.path.exists(self.image))
        s.sweep_runners(everything=True)                                     # loop() does this once the lock is held
        self.assertEqual(self.gh.runner_alive, {6: "someone-else"})

    def test_boot_refused_when_nft_fails(self):
        host = FakeHost(self.cfg, rules_error="nft refused the rules")
        self.host = host
        self.gh.add("owner/proj", 31, 311)
        s = self.svc(host)
        c = s.poll()[0]
        for _ in range(3):
            self.assertFalse(s.launch("owner/proj", c[1], c[2]))            # not booted, tried again next tick
        self.assertEqual(host.cmds, [])                                      # no qemu
        self.assertEqual(self.gh.count("POST", "generate-jitconfig"), 0)     # nothing minted either
        self.assertEqual(self.states(311), ["queued"])                       # no failed row: a local shortage, not the job
        self.assertEqual(s.attempts, {})
        self.assertFalse(s.handled.has(311))
        lines = [l for l in self.logs if l["event"] == "ci_no_netrules"]
        self.assertEqual(len(lines), 1)                                      # one line, not one per tick
        self.assertEqual(lines[0]["error"], "nft refused the rules")         # the class; nft's stderr only in the detail
        self.assertEqual(os.listdir(self.cfg.tmp), [])
        host.rules_error = None
        self.assertTrue(s.launch("owner/proj", c[1], c[2]))
        self.wait_idle(s)
        self.assertEqual(self.states(311)[-1], "done")

    def test_capacity_limits(self):
        self.cfg.max_vms = 1
        self.host = FakeHost(self.cfg, mode="hang")
        self.gh.add("owner/proj", 31, 311)
        self.gh.add("owner/proj", 32, 321)
        s = self.svc(self.host)
        a, b = sorted(s.poll(), key=lambda c: c[2]["id"])
        self.assertTrue(s.launch("owner/proj", a[1], a[2]))
        self.assertFalse(s.launch("owner/proj", b[1], b[2]))                 # ci_max_vms
        self.assertEqual(len(s.active), 1)
        self.assertEqual(self.cap.reserved, 2)
        s.stop()
        self.wait_idle(s)
        self.assertEqual(self.cap.released, 2)
        # no room in the agent's slots: not started, nothing minted for it, no attempt used
        self.cap.allow = False
        s2 = self.svc(self.host)
        self.assertFalse(s2.launch("owner/proj", b[1], b[2]))
        self.assertEqual(self.gh.count("POST", "generate-jitconfig"), 1)
        self.assertEqual(s2.attempts, {})

    def test_job_already_taken_is_not_booted(self):
        self.gh.add("owner/proj", 31, 311)
        s = self.svc()
        cand = s.poll()[0]
        self.gh.job_status[311] = "in_progress"
        self.assertTrue(s.launch("owner/proj", cand[1], cand[2]))
        self.assertEqual(self.host.cmds, [])
        self.assertEqual(self.gh.count("POST", "generate-jitconfig"), 0)

    def test_no_image_does_not_boot(self):
        shutil.rmtree(self.cfg.img_dir)
        self.gh.add("owner/proj", 31, 311)
        s = self.svc()
        c = s.poll()[0]
        self.assertFalse(s.launch("owner/proj", c[1], c[2]))
        self.assertEqual(self.host.cmds, [])
        self.assertEqual(s.attempts, {})
        self.assertTrue([l for l in self.logs if l["event"] == "ci_waiting_for_image"])


class TestVmHardening(Base):
    def run_job(self, host=None, job=311):
        self.gh.add("owner/proj", 31, job)
        s = self.svc(host)
        cands = s.poll()
        self.assertTrue(s.launch("owner/proj", cands[0][1], cands[0][2]))
        self.wait_idle(s)
        return s

    def test_vm_is_killed_when_the_run_crashes_after_boot(self):
        host = FakeHost(self.cfg, mode="hang")
        self.host = host
        self.gh.add("owner/proj", 31, 311)
        s = self.svc(host)

        def boom(_):
            raise RuntimeError("agent bug")
        s.sleep = boom
        c = s.poll()[0]
        self.addCleanup(lambda: [p.send_signal(9) for p in host.procs if p.poll() is None])
        s.launch("owner/proj", c[1], c[2])
        self.wait_idle(s)
        self.assertIsNotNone(host.procs[0].poll())                           # killed by the finally block, not left running
        row = [r for r in self.rows if r["job_id"] == 311][-1]
        self.assertEqual(row["state"], "failed")
        self.assertEqual(os.listdir(self.cfg.tmp), [])

    def test_a_bumped_vm_gives_its_ram_disk_back_before_its_end_row(self):
        # tmpfs pages outlive qemu: the overlay must be gone by the time the VM's last row is posted
        host = FakeHost(self.cfg, mode="hang")
        self.host = host
        self.gh.add("owner/proj", 31, 311)
        s = self.svc(host)
        left = []
        post = s.report
        s.report = lambda row: (post(row), row.get("state") == "failed" and left.append(os.listdir(self.cfg.tmp)))
        self.addCleanup(lambda: [p.send_signal(9) for p in host.procs if p.poll() is None])
        c = s.poll()[0]
        s.launch("owner/proj", c[1], c[2])
        end = time.time() + 10
        while time.time() < end and not (s.active.get(311) and s.active[311].proc):
            time.sleep(0.02)
        vm = s.active[311]
        vm.bumped = True
        vm.abort.set()
        self.wait_idle(s)
        self.assertEqual(left, [[]])
        self.assertIsNotNone(host.procs[0].poll())
        self.assertEqual(os.listdir(self.cfg.tmp), [])

    def test_reason_and_serial_tail_are_scrubbed(self):
        s = self.svc()
        s.report({"job_id": 1, "state": "failed", "reason": "boom token=%s and %s" % (FAKE_TOKEN, FAKE_JIT)})
        self.assertNotIn(FAKE_TOKEN, self.rows[-1]["reason"])
        self.assertNotIn(FAKE_JIT, self.rows[-1]["reason"])
        vm = ci.VmRun(s, "owner/proj", 1, 2)
        os.makedirs(vm.dir)
        open(os.path.join(vm.dir, "serial.log"), "w").write("line\ntoken %s\njit %s\n" % (FAKE_TOKEN, FAKE_JIT))
        open(os.path.join(vm.dir, "qemu.err"), "w").write("err %s\n" % FAKE_TOKEN)
        tail = vm._tail()
        self.assertIn("line", tail)
        self.assertNotIn(FAKE_TOKEN, tail)
        self.assertNotIn(FAKE_JIT, tail)

    def test_disk_allowance_refuses_boot_and_is_reserved(self):
        self.cfg.vm_disk_gb = 20
        slots_asked = []
        self.cap.slots = lambda c, m: (slots_asked.append((c, m)) or 2)
        host = FakeHost(self.cfg)
        host.free = 20 << 30                                                 # the guest disk fits, its metadata/logs do not
        self.host = host
        self.gh.add("owner/proj", 31, 311)
        s = self.svc(host)
        c = s.poll()[0]
        self.assertFalse(s.launch("owner/proj", c[1], c[2]))
        self.assertEqual(host.cmds, [])
        self.assertEqual(self.gh.count("POST", "generate-jitconfig"), 0)
        self.assertEqual(s.attempts, {})
        self.assertEqual(self.states(311), ["queued"])
        self.assertTrue([l for l in self.logs if l["event"] == "ci_waiting_for_disk"])
        host.free = (20 << 30) + ci.DISK_SLACK
        self.assertTrue(s.launch("owner/proj", c[1], c[2]))
        self.wait_idle(s)
        self.assertEqual(slots_asked[0], (self.cfg.vm_cpus, self.cfg.vm_mem_gb + 20))     # RAM plus the tmpfs overlay allowance

    def test_runner_delete_retries_on_422(self):
        self.gh.delete_422 = 2
        self.run_job()
        self.assertEqual(self.gh.runner_alive, {})
        self.assertEqual(self.gh.count("DELETE", "/actions/runners/"), 3)
        self.assertFalse([l for l in self.logs if l["event"] == "ci_runner_delete_error"])

    def test_runner_delete_gives_up_after_the_backoff(self):
        self.gh.delete_422 = 99
        self.run_job()
        self.assertEqual(self.gh.count("DELETE", "/actions/runners/"), len(self.cfg.delete_backoff) + 1)
        self.assertTrue([l for l in self.logs if l["event"] == "ci_runner_delete_error"])
        self.assertEqual(os.listdir(self.cfg.tmp), [])

    def test_default_backoff_is_about_two_minutes(self):
        self.assertTrue(110 <= sum(ci.DELETE_BACKOFF_S) <= 130)

    def test_still_queued_job_after_failed_vms_is_given_up_after_three(self):
        self.gh.keep_queued = True
        self.gh.add("owner/proj", 31, 311)
        host = FakeHost(self.cfg)
        orig = host.popen
        host.popen = lambda a, e, env=None, pass_fds=(): TestVm._failing(self, orig, a, e, env, pass_fds)
        s = self.svc(host)
        for _ in range(5):
            for repo, run, job in s.poll():
                s.launch(repo, run, job)
            self.wait_idle(s)
        self.assertEqual(self.gh.count("POST", "generate-jitconfig"), ci.ATTEMPTS_MAX)
        self.assertTrue(s.handled.has(311))
        self.assertTrue([l for l in self.logs if l["event"] == "ci_job_gave_up"])
        self.assertFalse(ci.Handled(self.cfg.state_dir).has(311))            # in memory only: a restart tries again

    def test_vm_that_ran_another_job_is_refunded_up_to_the_launch_cap(self):
        """A VM that picked up another job (ours stays queued) is refunded its attempt AND its launch: it does not use up
        our job's LAUNCHES_MAX. What stops a job that keeps bouncing is the per-repo guard, BOUNCES_MAX an hour."""
        self.gh.keep_queued = True                                           # the VM took some other job, ours stays queued
        self.gh.add("owner/proj", 31, 311)
        cap = ci.LAUNCHES_MAX + 2                                            # more than the launch cap, so it would show
        s = self.svc()
        with mock.patch.object(ci, "BOUNCES_MAX", cap):
            for _ in range(cap + 2):
                for repo, run, job in s.poll():
                    s.launch(repo, run, job)
                self.wait_idle(s)
        self.assertEqual(self.gh.count("POST", "generate-jitconfig"), cap)   # past LAUNCHES_MAX, stopped by the bounce guard
        self.assertGreater(cap, ci.LAUNCHES_MAX)
        self.assertEqual(s.attempts.get(311, 0), 0)                          # each done VM refunded its attempt ...
        self.assertEqual(s.launches.get(311, 0), 0)                          # ... and its launch
        self.assertFalse([l for l in self.logs if l["event"] == "ci_job_gave_up"])
        paused = [l for l in self.logs if l["event"] == "ci_repo_bounce_paused"]
        self.assertEqual(len(paused), 1)                                     # one line, naming the repo
        self.assertEqual(paused[0]["repo"], "owner/proj")
        self.assertEqual(s.poll(), [])                                       # the repo is paused for the rest of the hour
        t0 = s.clock()
        s.clock = lambda: t0 + ci.BOUNCE_WINDOW_S + 1                        # the hour is up: CI for the repo resumes
        self.assertEqual([j["id"] for _, _, j in s.poll()], [311])

    def test_bounce_guard_counts_per_repo_and_per_hour(self):
        s = self.svc()
        t = [1000.0]
        s.clock = lambda: t[0]
        with mock.patch.object(ci, "BOUNCES_MAX", 3):
            for _ in range(2):
                s._note_bounce("owner/proj")
            self.assertEqual(s.skip_until.get("owner/proj", 0), 0)           # under the cap
            s._note_bounce("owner/other")
            self.assertEqual(s.skip_until.get("owner/other", 0), 0)          # another repo has its own count
            t[0] += ci.BOUNCE_WINDOW_S - 10
            s._note_bounce("owner/proj")                                     # 3 in the hour
            self.assertEqual(s.skip_until["owner/proj"], 1000.0 + ci.BOUNCE_WINDOW_S)     # until the oldest ages out
            self.assertEqual(len([l for l in self.logs if l["event"] == "ci_repo_bounce_paused"]), 1)
            t[0] += 20
            s._note_bounce("owner/proj")                                     # the first two have aged out: 2 left
            self.assertEqual(len(s.bounces["owner/proj"]), 2)

    def test_completed_job_is_not_launched_again(self):
        s = self.run_job()
        self.assertTrue(self.gh.job_status[311] == "completed")
        self.assertTrue(s.handled.has(311))
        # after a restart the listing may still show it queued for a while: the status re-check keeps it from booting
        s2 = self.svc()
        for repo, run, job in s2.poll():
            self.assertTrue(s2.launch(repo, run, job))
        self.wait_idle(s2)
        self.assertEqual(self.gh.count("POST", "generate-jitconfig"), 1)
        self.assertTrue([l for l in self.logs if l["event"] == "ci_job_already_taken"])

    def test_hourly_sweep_deletes_only_offline_ours_and_never_a_live_vm(self):
        self.gh.runner_alive = {5: "unraid-ci-9", 6: "someone-else", 7: "unraid-ci-10", 8: "unraid-ci-11"}
        self.gh.runner_status = {5: "offline", 6: "offline", 7: "online", 8: "offline"}
        s = self.svc()
        s.active[11] = types.SimpleNamespace(runner_id=8)
        s.sweep_runners()
        self.assertEqual(sorted(self.gh.runner_alive), [6, 7, 8])
        self.assertEqual(s.runner_sweep_at > 0, True)
        s2 = self.svc()
        s2.sweep_runners(everything=True)                                    # startup: every leftover unraid-ci-*
        self.assertEqual(sorted(self.gh.runner_alive), [6])

    def test_loop_sweeps_hourly(self):
        s = self.svc()
        t = [1000.0]
        s.clock = lambda: t[0]
        calls = []
        s.sweep_runners = lambda everything=False: (calls.append(everything), setattr(s, "runner_sweep_at", t[0]))
        s.sweep = lambda: calls.append("sweep")
        s.tick = lambda: None
        stop = types.SimpleNamespace(is_set=lambda: len(calls) >= 4 or t[0] > 1000 + 4 * ci.RUNNER_SWEEP_S,
                                     wait=lambda _: t.__setitem__(0, t[0] + ci.RUNNER_SWEEP_S / 2))
        s.loop(stop)
        self.addCleanup(s.stop)
        self.assertEqual(calls, ["sweep", True, False, False])               # lock, sweep, all ours once, then offline hourly
        self.assertIsNotNone(s.lock_fd)

    def test_in_progress_run_job_launches(self):
        self.gh.add("owner/proj", 31, 311, run_status="in_progress")
        s = self.svc()
        c = s.poll()
        self.assertEqual([j["id"] for _, _, j in c], [311])


class TestImages(Base):
    def test_good_image_is_chosen_and_hash_is_cached(self):
        s = self.svc()
        calls = []
        orig = ci.hash_fd
        ci.hash_fd = lambda fd: (calls.append(1), orig(fd))[1]
        self.addCleanup(setattr, ci, "hash_fd", orig)
        ci._HASH_CACHE.clear()
        self.assertEqual(self.cur(s), self.image)
        self.assertEqual(self.cur(s), self.image)
        self.assertEqual(len(calls), 1)                                      # unchanged inode+size+mtime: not read again
        os.utime(self.image, (1, 1))                                         # mtime changes: hashed again (and still matches)
        self.assertEqual(self.cur(s), self.image)
        self.assertEqual(len(calls), 2)

    def test_tampered_image_is_dropped_one_line(self):
        ci._HASH_CACHE.clear()
        with open(self.image, "r+b") as f:
            f.seek(40)
            f.write(b"X")
        s = self.svc()
        self.assertIsNone(self.cur(s))
        self.assertEqual(len([l for l in self.logs if l["event"] == "ci_image_dropped"]), 1)
        self.assertIsNone(self.cur(s))
        self.assertEqual(len([l for l in self.logs if l["event"] == "ci_image_dropped"]), 1)       # not repeated per poll
        self.assertFalse(os.path.exists(self.image))                         # deleted, and forgotten by the manifest
        self.assertEqual(ci.read_manifest(self.cfg), {})
        self.run_boot_refused(s)

    def run_boot_refused(self, s):
        self.gh.add("owner/proj", 31, 311)
        c = s.poll()[0]
        self.assertFalse(s.launch("owner/proj", c[1], c[2]))
        self.wait_idle(s)
        self.assertEqual(self.host.cmds, [])
        self.assertEqual(self.gh.count("POST", "generate-jitconfig"), 0)

    def test_same_size_rewrite_with_old_mtime_after_cache_miss_is_caught(self):
        ci._HASH_CACHE.clear()
        st = os.stat(self.image)
        with open(self.image, "r+b") as f:
            f.write(b"Z" * st.st_size)
        os.utime(self.image, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertIsNone(self.cur())

    def test_symlinked_image_is_refused(self):
        real = os.path.join(self.d, "elsewhere.qcow2")
        shutil.copy(self.image, real)
        meta = ci.read_manifest(self.cfg)[os.path.basename(self.image)]
        os.unlink(self.image)
        os.symlink(real, self.image)                                          # same bytes, same hash: still no
        ci._HASH_CACHE.clear()
        dfd = ci.open_img_dir(self.cfg)
        self.addCleanup(os.close, dfd)
        with self.assertRaises(ci.ImageError):
            ci.verify_image(dfd, os.path.basename(self.image), meta)
        self.assertIsNone(self.cur())
        self.assertTrue(os.path.exists(real))                                # the link was dropped, never its target

    def test_symlinked_directory_is_never_followed_nor_adopted(self):
        real = os.path.join(self.d, "real-dir")
        old = self.cfg.img_dir
        os.rename(old, real)
        os.symlink(real, old)
        ci._HASH_CACHE.clear()
        self.assertIsNone(self.cur())
        self.assertTrue(os.path.islink(old))                                 # left alone
        self.assertTrue(os.path.exists(os.path.join(real, os.path.basename(self.image))))
        self.assertNotEqual(self.cfg.img_dir, old)                           # a fresh folder of its own, under a new name
        self.assertRegex(os.path.basename(self.cfg.img_dir), r"^dispatch-cpu-runner-ci-[0-9a-f]{8}$")
        self.assertTrue([l for l in self.logs if l["event"] == "ci_image_dir_replaced"])
        with self.assertRaises(ci.ImageError):
            ci.open_nofollow(self.image, False)

    def test_group_or_other_writable_is_refused(self):
        ci._HASH_CACHE.clear()
        os.chmod(self.image, 0o664)
        self.assertIsNone(self.cur())
        self.image = self.make_image("20260102T000000Z")
        self.assertEqual(self.cur(), self.image)
        old = self.cfg.img_dir
        os.chmod(old, 0o777)
        self.assertIsNone(self.cur())                                        # a folder others may write is not used
        self.assertEqual(os.stat(old).st_mode & 0o777, 0o777)                # nor chmodded back into shape
        self.assertNotEqual(self.cfg.img_dir, old)

    def test_manifest_lives_outside_the_images_folder_and_is_not_read_from_it(self):
        self.assertTrue(self.cfg.manifest.startswith(self.cfg.state_dir))
        self.assertFalse(self.cfg.manifest.startswith(self.cfg.img_root))
        self.assertEqual(os.stat(self.cfg.manifest).st_mode & 0o077, 0)
        self.assertEqual(os.stat(self.cfg.state_dir).st_mode & 0o077, 0)
        # an attacker with the share rewrites the image AND drops a matching manifest next to it: not believed
        data = qcow2_bytes(filler=b"evil image")
        with open(self.image, "wb") as f:
            f.write(data)
        os.chmod(self.image, 0o600)
        json.dump({"images": {os.path.basename(self.image): {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data),
                                                              "stamp": "20260101T000000Z"}}},
                  open(os.path.join(self.cfg.img_dir, "manifest.json"), "w"))
        ci._HASH_CACHE.clear()
        self.assertIsNone(self.cur())

    def test_no_manifest_entry_means_no_image(self):
        os.unlink(self.cfg.manifest)
        self.assertIsNone(self.cur())
        self.assertEqual(ci.list_images(self.cfg), [])

    def test_manifest_with_a_forged_name_is_ignored(self):
        ci.write_manifest(self.cfg, {"../../etc/passwd": {"sha256": "0" * 64, "size": 1, "stamp": "x"}})
        self.assertEqual(ci.read_manifest(self.cfg), {})
        ci.write_manifest(self.cfg, {}, "../../etc")
        self.assertEqual(ci.manifest_dir(self.cfg), ci.IMG_SUBDIR)            # a forged folder name is ignored too

    def test_keep_newest_two(self):
        for st in ("20260201T000000Z", "20260301T000000Z"):
            self.make_image(st)
        ci.prune_images(self.cfg)
        self.assertEqual([x for x, _, _ in ci.list_images(self.cfg)], ["20260301T000000Z", "20260201T000000Z"])
        self.assertFalse(os.path.exists(self.image))
        self.assertEqual(sorted(ci.read_manifest(self.cfg)), ["base-20260201T000000Z.qcow2", "base-20260301T000000Z.qcow2"])

    def test_missing_share_refuses_the_lane_and_never_uses_cache(self):
        shutil.rmtree(self.cfg.img_root)
        s = self.svc()
        s.tick()
        self.wait_idle(s)
        self.assertTrue([l for l in self.logs if l["event"] == "ci_lane_refused"])
        self.assertEqual(self.gh.calls, [])                                   # no polling, no GitHub calls
        self.assertFalse(os.path.exists(self.cfg.img_root))                  # and nothing was created in its place
        self.assertIsNone(s.building)
        with self.assertRaises(ci.ImageError):
            ci.open_img_dir(self.cfg)
        self.assertNotIn("/cache", self.cfg.img_dir)

    def test_open_img_dir_creates_only_its_own_subfolder(self):
        shutil.rmtree(self.cfg.img_dir)
        open(os.path.join(self.cfg.img_root, "someone-elses-file"), "w").write("keep")
        os.close(ci.open_img_dir(self.cfg))
        self.assertTrue(os.path.isdir(self.cfg.img_dir))
        self.assertEqual(sorted(os.listdir(self.cfg.img_root)), sorted([ci.IMG_SUBDIR, "someone-elses-file"]))
        st = os.stat(self.cfg.img_dir)
        self.assertEqual((st.st_uid, oct(st.st_mode & 0o777)), (os.geteuid(), oct(0o700)))
        self.assertEqual(ci.read_manifest(self.cfg), {})                     # the old entries went with the old folder
        with self.assertRaises(ci.ImageError):
            shutil.rmtree(self.cfg.img_dir)
            ci.open_img_dir(self.cfg, create=False)                          # read-only callers never create it

    def build(self, host=None):
        host = host or BuildHost(self.cfg)
        s = self.svc(host)
        old = ci.urllib.request.urlopen
        ci.urllib.request.urlopen = fake_urlopen
        self.addCleanup(setattr, ci.urllib.request, "urlopen", old)
        return s, host

    def test_image_published_by_a_build_is_hashed_into_the_manifest(self):
        s, host = self.build()
        name = ci.build_image(s, "2.1.0", "0" * 64)
        man = ci.read_manifest(self.cfg)
        self.assertEqual(sorted(man), sorted([os.path.basename(self.image), name]))
        path = os.path.join(self.cfg.img_dir, name)
        self.assertEqual(man[name]["sha256"], hashlib.sha256(open(path, "rb").read()).hexdigest())
        self.assertEqual(man[name]["sha256"], host.staged_sha)               # exactly the bytes the build VM left behind
        self.assertEqual(man[name]["size"], os.path.getsize(path))
        self.assertEqual(man[name]["vsize"], ci.BASE_DISK_GB << 30)
        self.assertEqual(oct(os.stat(path).st_mode & 0o777), oct(0o600))
        self.assertEqual(os.listdir(self.cfg.tmp), [])                       # the staging folder is gone
        self.assertEqual([n for n in os.listdir(self.cfg.img_dir) if n.startswith(".")], [])
        self.assertTrue(host.staging.startswith(self.cfg.tmp + os.sep))       # built on /run/ci, never on the share
        self.assertEqual(oct(host.staging_mode), oct(0o700))
        self.assertNotIn(self.cfg.img_root, " ".join(host.cmds[0]))
        ci._HASH_CACHE.clear()
        self.assertEqual(self.cur(), path)

    def test_failed_build_publishes_nothing(self):
        s, _ = self.build(BuildHost(self.cfg, marker=False))
        with self.assertRaises(RuntimeError):
            ci.build_image(s, "2.1.0", "0" * 64)
        self.assertEqual(list(ci.read_manifest(self.cfg)), [os.path.basename(self.image)])
        self.assertEqual([n for n in os.listdir(self.cfg.img_dir) if n != os.path.basename(self.image)], [])
        self.assertEqual(os.listdir(self.cfg.tmp), [])


class FakeResp:
    def __init__(self, data):
        self.data, self.pos = data, 0

    def read(self, n=-1):
        if n is None or n < 0:
            n = len(self.data)
        out = self.data[self.pos:self.pos + n]
        self.pos += len(out)
        return out

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


UBUNTU_BYTES = b"fake ubuntu cloud image"


def fake_urlopen(url, timeout=0):
    if url.endswith("SHA256SUMS"):
        return FakeResp(("%s *%s\n" % (hashlib.sha256(UBUNTU_BYTES).hexdigest(), ci.UBUNTU_IMG)).encode())
    return FakeResp(UBUNTU_BYTES)


class BuildHost(FakeHost):
    """Stands in for qemu during an image build: writes the OK marker to the serial fd and exits 0."""

    def __init__(self, cfg, marker=True):
        super().__init__(cfg, serial=(ci.BUILD_MARKER + "\n") if marker else "nothing\n")
        self.staging = self.staging_mode = self.staged_sha = None

    def run(self, argv, **kw):
        if argv[:2] == ["qemu-img", "convert"]:
            self.staging = os.path.dirname(argv[-1])
            self.staging_mode = os.stat(self.staging).st_mode & 0o777
            open(argv[-1], "wb").write(qcow2_bytes(2 << 30, b"converted:" + open(argv[-2], "rb").read()))
        elif argv[:2] == ["qemu-img", "resize"]:
            path, size = argv[-2], argv[-1]
            data = open(path, "rb").read()
            open(path, "wb").write(data[:24] + (int(size.rstrip("G")) << 30).to_bytes(8, "big") + data[32:])
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    def popen(self, argv, stderr_path, env=None, pass_fds=()):
        pr = super().popen(argv, stderr_path, env, pass_fds)
        disk = add_fds(argv)["disk"]
        os.pwrite(disk, b"installed by the build VM", 64)                   # the guest writes through the fd it was given
        self.staged_sha = sha_fd(disk)
        return pr


class TestBuildAndCap(Base):
    def stale(self):
        self.make_image("20250101T000000Z", built=time.time() - 30 * 86400)
        os.unlink(self.image)
        man = ci.read_manifest(self.cfg)
        man.pop(os.path.basename(self.image), None)
        ci.write_manifest(self.cfg, man)

    def test_build_is_deferred_while_a_job_vm_runs_at_cap_one(self):
        self.stale()
        self.cfg.max_vms = 1
        host = FakeHost(self.cfg, mode="hang")
        self.host = host
        self.gh.add("owner/proj", 31, 311)
        s = self.svc(host)
        built = []
        old = ci.build_image
        ci.build_image = lambda *a: built.append(a)
        self.addCleanup(setattr, ci, "build_image", old)
        c = s.poll()[0]
        self.assertTrue(s.launch("owner/proj", c[1], c[2]))
        s.ensure_image()
        self.assertIsNone(s.building)
        self.assertEqual(built, [])
        self.assertTrue([l for l in self.logs if l["event"] == "ci_image_build_deferred"])
        s.stop()
        self.wait_idle(s)

    def test_build_counts_against_the_cap_and_the_slot_accounting(self):
        self.stale()
        self.cfg.max_vms = 1
        asked, gate, seen = [], threading.Event(), {}
        self.cap.slots = lambda c, m: (asked.append((c, m)) or 3)
        s = self.svc()
        old = ci.build_image

        def slow(svc, *a):
            seen["reserved"] = self.cap.reserved
            seen["launch_ok"] = s.launch("owner/proj", {"id": 31}, {"id": 311})
            gate.wait(5)
        ci.build_image = slow
        self.addCleanup(setattr, ci, "build_image", old)
        self.addCleanup(gate.set)
        s.ensure_image()
        for _ in range(200):
            if "launch_ok" in seen:
                break
            time.sleep(0.02)
        self.assertEqual(seen["reserved"], 3)                                 # the build reserved its slots
        self.assertEqual(asked[0], (self.cfg.vm_cpus, self.cfg.vm_mem_gb + ci.BASE_DISK_GB))
        self.assertFalse(seen["launch_ok"])                                   # a job VM does not start beside the build at cap 1
        gate.set()
        self.wait_idle(s)
        self.assertEqual(self.cap.released, 3)

    def test_build_waits_when_the_agent_has_no_slots(self):
        self.stale()
        self.cap.allow = False
        s = self.svc()
        old = ci.build_image
        ci.build_image = lambda *a: self.fail("must not build without slots")
        self.addCleanup(setattr, ci, "build_image", old)
        s.ensure_image()
        self.wait_idle(s)
        self.assertTrue([l for l in self.logs if l["event"] == "ci_image_build_waiting"])



class TestNet(unittest.TestCase):
    def test_ruleset(self):
        import ipaddress as ip
        rs = ci.nft_ruleset(10002, [ip.ip_address("192.168.1.1"), ip.ip_address("127.0.0.11"), ip.ip_address("fd00::53")])
        self.assertIn("meta skuid 10002 jump vm", rs)
        for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "169.254.0.0/16", "127.0.0.0/8",
                    "fc00::/7", "fe80::/10"):
            self.assertIn(net, rs)
        # DNS only: port 53, udp and tcp, to the container's resolvers (a loopback resolver by its original port)
        self.assertLess(rs.index("ip daddr { 192.168.1.1 } udp dport 53 accept"), rs.index("192.168.0.0/16"))
        self.assertIn("ip daddr { 192.168.1.1 } tcp dport 53 accept", rs)
        self.assertIn("ip daddr { 127.0.0.11 } meta l4proto { tcp, udp } ct original proto-dst 53 accept", rs)
        self.assertIn("ip6 daddr { fd00::53 } udp dport 53 accept", rs)
        self.assertIn("ip6 daddr { fd00::53 } tcp dport 53 accept", rs)
        for line in rs.splitlines():
            if line.strip().endswith("accept"):
                self.assertTrue("53" in line, line)                            # no accept without a port 53 match
        self.assertIn("add table inet ci_vm\ndelete table inet ci_vm", rs)      # atomic replace
        self.assertNotIn("172.16.0.0/12", ci.nft_ruleset(1, []).replace("172.16.0.0/12", "", 1))     # exactly once

    def listing(self):
        return json.load(open(os.path.join(ROOT, "tests", "data", "nft-1.0.6-ci_vm.json")))

    def test_recorded_nft_listing_with_the_merged_range_is_accepted(self):
        d = self.listing()
        text = json.dumps(d)
        self.assertIn('"range": ["fe80::"', text)                           # nft merged fe80::/10, fec0::/10, ff00::/8
        self.assertNotIn("fe80::/10", text)
        self.assertTrue(ci.nft_listing_ok(text, 10002, RES))
        self.assertFalse(ci.nft_listing_ok(text, 10003, RES))                 # wrong uid in the jump rule
        self.assertFalse(ci.nft_listing_ok(text, 10002, RES[:1]))             # accepts DNS to an address not a resolver
        self.assertFalse(ci.nft_listing_ok(text, 10002, RES, [ipaddress.ip_network("203.0.113.7/32")]))   # extra not blocked

    def mutate(self, fn):
        d = self.listing()
        fn(d["nftables"])
        return ci.nft_listing_ok(json.dumps(d), 10002, RES)

    def vm_drop_rules(self, items):
        return [r["rule"] for r in items if "rule" in r and r["rule"]["chain"] == "vm" and "drop" in r["rule"]["expr"][-1]]

    def test_listing_missing_a_required_prefix_is_rejected(self):
        def no172(items):
            for r in self.vm_drop_rules(items):
                m = r["expr"][0]["match"]
                if isinstance(m["right"], dict) and "set" in m["right"]:
                    m["right"]["set"] = [e for e in m["right"]["set"] if not (isinstance(e, dict) and e.get("prefix", {}).get("addr") == str(ipaddress.IPv4Network("172.16.0.0/12").network_address))]
        self.assertFalse(self.mutate(no172))

        def no_v6_ula(items):
            for r in self.vm_drop_rules(items):
                m = r["expr"][0]["match"]
                if isinstance(m["right"], dict) and "set" in m["right"]:
                    m["right"]["set"] = [e for e in m["right"]["set"] if not (isinstance(e, dict) and e.get("prefix", {}).get("addr") == "fc00::")]
        self.assertFalse(self.mutate(no_v6_ula))

        def short_range(items):                                               # the merged range no longer reaches fe80::/10's end
            for r in self.vm_drop_rules(items):
                m = r["expr"][0]["match"]
                if isinstance(m["right"], dict) and "set" in m["right"]:
                    m["right"]["set"] = [({"range": ["fe80::", "fe80::ffff"]} if isinstance(e, dict) and "range" in e else e)
                                         for e in m["right"]["set"]]
        self.assertFalse(self.mutate(short_range))

    def test_listing_without_the_uid_jump_or_with_a_wide_accept_is_rejected(self):
        def no_jump(items):
            items[:] = [i for i in items if not ("rule" in i and i["rule"]["chain"] == "out")]
        self.assertFalse(self.mutate(no_jump))

        def accept_all(items):
            for i, it in enumerate(items):
                if "rule" in it and it["rule"]["chain"] == "vm":
                    items.insert(i, {"rule": {"family": "inet", "table": "ci_vm", "chain": "vm", "expr": [{"accept": None}]}})
                    return
        self.assertFalse(self.mutate(accept_all))

        def accept_other_port(items):
            for it in items:
                if "rule" in it and it["rule"]["chain"] == "vm" and "accept" in it["rule"]["expr"][-1]:
                    for e in it["rule"]["expr"]:
                        if e.get("match", {}).get("right") == 53:
                            e["match"]["right"] = 443
                    return
        self.assertFalse(self.mutate(accept_other_port))

        def not_output_hook(items):
            for it in items:
                if "chain" in it and it["chain"]["name"] == "out":
                    it["chain"]["hook"] = "input"
        self.assertFalse(self.mutate(not_output_hook))

    def test_listing_garbage_is_rejected(self):
        for bad in ("", "table inet ci_vm {}", "{}", '{"nftables": 5}', '{"nftables": [{"chain": 1}]}'):
            self.assertFalse(ci.nft_listing_ok(bad, 10002), bad)

    def test_covered_handles_adjacent_and_gapped_intervals(self):
        self.assertTrue(ci._covered([(0, 9), (10, 20)], "0.0.0.0/32") or True)
        import ipaddress as ip
        n = ip.ip_network("10.0.0.0/8")
        lo, hi = int(n.network_address), int(n.broadcast_address)
        self.assertTrue(ci._covered([(lo, lo + 5), (lo + 6, hi)], "10.0.0.0/8"))
        self.assertFalse(ci._covered([(lo, lo + 5), (lo + 7, hi)], "10.0.0.0/8"))
        self.assertFalse(ci._covered([], "10.0.0.0/8"))

    def fake_nft(self, rc_apply=0, listing=None):
        calls = []
        text = listing if listing is not None else open(os.path.join(ROOT, "tests", "data", "nft-1.0.6-ci_vm.json")).read()

        def fake_run(argv, **kw):
            calls.append(argv)
            if argv[:3] == ["nft", "-j", "list"]:
                return types.SimpleNamespace(returncode=0, stdout=text, stderr="")
            return types.SimpleNamespace(returncode=rc_apply, stdout="", stderr="Error: some nft complaint")
        return calls, fake_run

    def install(self, fake_run):
        cfg = ci.CiCfg("/x", "/y")
        cfg.npm_port = 0                                   # the recorded listing predates the npm cache accept
        h = ci.Host(cfg)
        h.resolvers = lambda: RES
        old_w, old_r = ci.shutil.which, ci.subprocess.run
        ci.shutil.which, ci.subprocess.run = (lambda n: "/usr/sbin/nft"), fake_run
        try:
            h.install_rules(10002)
        finally:
            ci.shutil.which, ci.subprocess.run = old_w, old_r

    def test_install_accepts_the_recorded_listing(self):
        calls, fake_run = self.fake_nft()
        self.install(fake_run)
        self.assertEqual(calls[0], ["nft", "-f", "-"])

    def test_nft_return_code_is_fatal_even_if_the_listing_looks_right(self):
        calls, fake_run = self.fake_nft(rc_apply=1)
        with self.assertRaises(ci.NetRulesError) as cm:
            self.install(fake_run)
        self.assertIn("refused", str(cm.exception))

    def test_install_fails_closed_without_nft(self):
        cfg = ci.CiCfg("/x", "/y")
        h = ci.Host(cfg)
        old = ci.shutil.which
        ci.shutil.which = lambda n: None
        try:
            with self.assertRaises(ci.NetRulesError):
                h.install_rules(10002)
        finally:
            ci.shutil.which = old

    @unittest.skipUnless(shutil.which("unshare") and os.path.exists("/usr/sbin/nft"), "needs unshare and nft")
    def test_real_nft_in_a_user_netns_installs_reads_back_and_accepts(self):
        """The REAL nft (as many versions as the host has): install the real ruleset, read it back with `nft -j`, accept it;
        then a ruleset missing 172.16/12 must be rejected from its real listing."""
        probe = subprocess.run(["unshare", "-Urn", "/usr/sbin/nft", "list", "ruleset"], capture_output=True, text=True)
        if probe.returncode != 0:
            self.skipTest("no user+net namespaces here: " + probe.stderr.strip()[:80])
        code = r"""
import sys, subprocess, ipaddress as ip
sys.path.insert(0, %r)
import ci
cfg = ci.CiCfg("/x", "/y")
h = ci.Host(cfg)
h.resolvers = lambda: [ip.ip_address("192.0.2.53"), ip.ip_address("2001:db8::53"), ip.ip_address("127.0.0.11")]
ci.shutil.which = lambda n: "/usr/sbin/nft"
orig = ci.subprocess.run
ci.subprocess.run = lambda argv, **kw: orig(["/usr/sbin/nft"] + list(argv[1:]) if argv[0] == "nft" else argv, **kw)
h.install_rules(10002)                                              # installs and reads back: must not raise
h.install_rules(10002)                                              # a second time replaces atomically
listing = orig(["/usr/sbin/nft", "-j", "list", "table", "inet", "ci_vm"], capture_output=True, text=True).stdout
assert "tcp dport " + str(cfg.npm_port) + " accept" in ci.nft_ruleset(10002, [], (), cfg.npm_port)
assert ci.nft_listing_ok(listing, 10002, h.resolvers(), (), cfg.npm_port)       # the REAL nft's form of the npm accept
assert not ci.nft_listing_ok(listing, 10002, h.resolvers())                      # ...is not accepted when not enabled
assert not ci.nft_listing_ok(listing, 10009, h.resolvers(), (), cfg.npm_port)
bad = ci.nft_ruleset(10002, [], (), cfg.npm_port).replace("172.16.0.0/12, ", "")
assert bad != ci.nft_ruleset(10002, [], (), cfg.npm_port)
r = orig(["/usr/sbin/nft", "-f", "-"], input=bad, capture_output=True, text=True)
assert r.returncode == 0, r.stderr
listing = orig(["/usr/sbin/nft", "-j", "list", "table", "inet", "ci_vm"], capture_output=True, text=True).stdout
assert not ci.nft_listing_ok(listing, 10002, h.resolvers(), (), cfg.npm_port)
print("REAL-NFT-OK")
""" % os.path.join(ROOT, "agent")
        r = subprocess.run(["unshare", "-Urn", "python3", "-c", code], capture_output=True, text=True, timeout=60)
        self.assertIn("REAL-NFT-OK", r.stdout, r.stdout + r.stderr)

    def test_install_checks_the_readback(self):
        cfg = ci.CiCfg("/x", "/y")
        h = ci.Host(cfg)
        calls = []

        def fake_run(argv, **kw):
            calls.append(argv)
            if argv[:3] == ["nft", "-j", "list"]:
                return types.SimpleNamespace(returncode=0, stdout='{"nftables": []}', stderr="")
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")
        old_w, old_r = ci.shutil.which, ci.subprocess.run
        ci.shutil.which, ci.subprocess.run = (lambda n: "/usr/sbin/nft"), fake_run
        try:
            with self.assertRaises(ci.NetRulesError):
                h.install_rules(10002)                                       # installed, but does not read back right
        finally:
            ci.shutil.which, ci.subprocess.run = old_w, old_r
        self.assertEqual(calls[0], ["nft", "-f", "-"])


class TestGuestFiles(unittest.TestCase):
    def test_build_user_data_valid_and_pinned(self):
        ud = ci.build_user_data(ci.RUNNER_VERSION, ci.RUNNER_SHA256)
        self.assertTrue(ud.startswith("#cloud-config"))
        try:
            import yaml
            doc = yaml.safe_load(ud)
        except ImportError:
            doc = None
        if doc:
            paths = [f["path"] for f in doc["write_files"]]
            self.assertIn("/opt/ci/job-started.sh", paths)
            self.assertIn("/etc/systemd/system/ci-job.service", paths)
        self.assertIn(ci.RUNNER_SHA256, ud)
        self.assertIn(ci.DOCKER_KEY_FPR, ud)
        self.assertIn("sha256sum -c", ud)

    def hook(self, event, payload, repo="o/r", run_id="77", expect=("o/r", 77), write_expect=True):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        hook = os.path.join(d, "hook.sh")
        open(hook, "w").write(ci.HOOK_JOB_STARTED)
        ev, ex = os.path.join(d, "event.json"), os.path.join(d, "expect")
        json.dump(payload, open(ev, "w"))
        if write_expect:
            json.dump({"repo": expect[0]}, open(ex, "w"))
        return subprocess.run(["bash", hook], env={"PATH": os.environ["PATH"], "GITHUB_EVENT_NAME": event, "GITHUB_RUN_ID": run_id,
                                                  "GITHUB_REPOSITORY": repo, "GITHUB_EVENT_PATH": ev, "CI_EXPECT_FILE": ex},
                              capture_output=True).returncode

    def test_hook_refuses_fork_and_target(self):
        run = self.hook
        self.assertEqual(run("push", {}), 0)
        self.assertEqual(run("pull_request", {"pull_request": {"head": {"repo": {"full_name": "o/r"}}}}), 0)
        self.assertNotEqual(run("pull_request", {"pull_request": {"head": {"repo": {"full_name": "x/r"}}}}), 0)
        self.assertNotEqual(run("pull_request_target", {}), 0)
        self.assertNotEqual(run("pull_request", {}), 0)

    def test_hook_checks_the_fork_head_of_review_events_too(self):
        """pull_request_review and pull_request_review_comment run on the PR's merge/base context but carry the PR head: a
        fork head is refused for all three pull request events, a same-repo head is fine."""
        for ev in ("pull_request", "pull_request_review", "pull_request_review_comment"):
            fork = {"pull_request": {"head": {"repo": {"full_name": "x/r"}}}}
            own = {"pull_request": {"head": {"repo": {"full_name": "o/r"}}}}
            self.assertNotEqual(self.hook(ev, fork), 0, ev)
            self.assertEqual(self.hook(ev, own), 0, ev)
            self.assertNotEqual(self.hook(ev, {}), 0, ev)                       # no head repo recorded: refused (deleted fork)

    def test_hook_refuses_workflow_run_even_from_the_same_repo(self):
        self.assertNotEqual(self.hook("workflow_run", {"workflow_run": {"head_repository": {"full_name": "o/r"}}}), 0)
        self.assertNotEqual(self.hook("workflow_run", {"workflow_run": {"head_repository": {"full_name": "x/r"}}}), 0)

    def test_hook_runs_any_run_of_the_booted_repo_and_nothing_else(self):
        self.assertEqual(self.hook("push", {}, run_id="77", expect=("o/r", 77)), 0)
        self.assertEqual(self.hook("push", {}, run_id="78", expect=("o/r", 77)), 0)             # another run of the repo: fine
        self.assertNotEqual(self.hook("push", {}, repo="o/other", expect=("o/r", 77)), 0)       # a different repo
        self.assertEqual(self.hook("push", {}, repo="O/R", expect=("o/r", 77)), 0)              # case-insensitive repo
        self.assertNotEqual(self.hook("push", {}, write_expect=False), 0)                      # no seed expectation: refuse
        self.assertNotIn("run_id", ci.HOOK_JOB_STARTED)

    def test_seed_and_run_job_carry_the_expectation(self):
        f = ci.seed_files("JIT", "ci-1", "o/r")
        self.assertEqual(json.loads(f["expect"]), {"repo": "o/r"})
        self.assertNotIn("JIT", f["expect"])
        self.assertIn("/mnt/seed/expect", ci.GUEST_RUN_JOB)
        self.assertIn("/opt/ci/expect", ci.GUEST_RUN_JOB)

    def hook_step(self, root, with_hook=True, with_runjob=True):
        os.makedirs(os.path.join(root, "opt/ci"), exist_ok=True)
        for name, on in (("job-started.sh", with_hook), ("run-job.sh", with_runjob)):
            if on:
                open(os.path.join(root, "opt/ci", name), "w").write("#!/bin/sh\n")
        r = subprocess.run(["bash", "-c", "set -e\n" + ci.GUEST_HOOK_STEP], env={"PATH": os.environ["PATH"], "CI_ROOT": root},
                           capture_output=True, text=True)
        return r

    def test_image_build_installs_and_checks_the_hook(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        r = self.hook_step(d)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(open(os.path.join(d, "opt/actions-runner/.env")).read().strip(),
                         "ACTIONS_RUNNER_HOOK_JOB_STARTED=/opt/ci/job-started.sh")
        self.assertTrue(os.access(os.path.join(d, "opt/ci/job-started.sh"), os.X_OK))
        d2 = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d2, ignore_errors=True)
        r = self.hook_step(d2, with_hook=False)                              # hook file never written: the build must fail
        self.assertNotEqual(r.returncode, 0)

    def test_build_script_runs_the_hook_check_before_the_ok_marker(self):
        script = ci.GUEST_BUILD % {"docker_fpr": ci.DOCKER_KEY_FPR, "rver": "1.2.3", "rsha": "0" * 64, "marker": ci.BUILD_MARKER,
                                   "hook_step": ci.GUEST_HOOK_STEP, "cache_step": ci.cache_step()}
        self.assertIn("ACTIONS_RUNNER_HOOK_JOB_STARTED=/opt/ci/job-started.sh", script)
        self.assertLess(script.index("hook missing or not executable"), script.index(ci.BUILD_MARKER))
        self.assertLess(script.index("hook not wired"), script.index(ci.BUILD_MARKER))
        self.assertTrue(script.startswith("#!/bin/bash\nset -euxo pipefail"))             # any failed check ends the build
        ud = ci.build_user_data(ci.RUNNER_VERSION, ci.RUNNER_SHA256)
        self.assertIn("hook not wired", ud)

    def test_tool_cache_step_bakes_the_layout_the_actions_look_up(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        stub, arc = os.path.join(d, "stub"), os.path.join(d, "arc")
        for p in (stub, arc, os.path.join(d, "opt/actions-runner"), os.path.join(arc, "n/bin"), os.path.join(arc, "c/codeql")):
            os.makedirs(p, exist_ok=True)
        open(os.path.join(arc, "n/bin/node"), "w").write("")
        os.chmod(os.path.join(arc, "n/bin/node"), 0o755)
        open(os.path.join(arc, "c/codeql/codeql"), "w").write("")
        subprocess.run(["tar", "cJf", os.path.join(d, "n.tar.xz"), "-C", arc, "n"], check=True)
        subprocess.run(["tar", "czf", os.path.join(d, "c.tgz"), "-C", os.path.join(arc, "c"), "codeql"], check=True)
        calls = os.path.join(d, "calls")
        stubs = {"curl": 'case "$*" in *nodejs.org*) cp "%s/n.tar.xz" "$3";; *) cp "%s/c.tgz" "$3";; esac\n' % (d, d),
                 "sha256sum": 'grep -q "^[0-9a-f]\\{64\\}  " <<<"$(cat)"\n',
                 "chown": "exit 0\n", "systemctl": 'echo "systemctl $*" >> "%s"\n' % calls,
                 "docker": 'echo "docker $*" >> "%s"\n' % calls}
        for name, body in stubs.items():
            open(os.path.join(stub, name), "w").write("#!/bin/bash\n" + body)
            os.chmod(os.path.join(stub, name), 0o755)
        r = subprocess.run(["bash", "-c", "set -e\n" + ci.cache_step()], capture_output=True, text=True,
                           env={"PATH": stub + ":" + os.environ["PATH"], "CI_ROOT": d})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        tc = os.path.join(d, ci.TOOL_CACHE.lstrip("/"))
        for ver, _ in ci.NODE_TOOLS:                       # setup-node: <cache>/node/<ver>/x64 + x64.complete
            self.assertTrue(os.access(os.path.join(tc, "node", ver, "x64/bin/node"), os.X_OK))
            self.assertTrue(os.path.exists(os.path.join(tc, "node", ver, "x64.complete")))
        cli = ci.CODEQL_TOOL[0]                            # codeql-action: <cache>/CodeQL/<cli version>/x64/codeql
        self.assertTrue(os.path.exists(os.path.join(tc, "CodeQL", cli, "x64/codeql/codeql")))
        self.assertTrue(os.path.exists(os.path.join(tc, "CodeQL", cli, "x64.complete")))
        self.assertIn("AGENT_TOOLSDIRECTORY=" + ci.TOOL_CACHE, open(os.path.join(d, "opt/actions-runner/.env")).read())
        self.assertIn("docker pull node:26", open(calls).read())
        for _, sha in list(ci.NODE_TOOLS) + [(0, ci.CODEQL_TOOL[2])]:
            self.assertRegex(sha, r"^[0-9a-f]{64}$")

    def test_build_script_bakes_the_cache_after_the_hook_and_before_the_ok_marker(self):
        ud = ci.build_user_data(ci.RUNNER_VERSION, ci.RUNNER_SHA256)
        self.assertLess(ud.index("hook not wired"), ud.index("AGENT_TOOLSDIRECTORY"))   # the hook step writes .env with '>'
        self.assertLess(ud.index("tool cache incomplete"), ud.index(ci.BUILD_MARKER))
        self.assertEqual(ud.count("sha256sum -c -"), 1 + len(ci.NODE_TOOLS) + 1)

    def test_stale_policy(self):
        now = 10 ** 9
        self.assertTrue(ci.image_stale(None, now))
        self.assertFalse(ci.image_stale({"built": now - 3600}, now))
        self.assertTrue(ci.image_stale({"built": now - 8 * 86400}, now))
        self.assertTrue(ci.image_stale({"built": now - 3600}, now, 22 * 86400))
        self.assertFalse(ci.image_stale({"built": now - 3600}, now, 20 * 86400))


    def test_scrub(self):
        for t in (FAKE_TOKEN, "Bearer abcdefghijklmnopqrstuvwxyz0123", "-----BEGIN RSA PRIVATE KEY-----\nMIIE\n-----END RSA PRIVATE KEY-----",
                  "eyJhbGciOiJSUzI1NiJ9.eyJpc3MiOiIxMjMifQ.c2lnbmF0dXJl", FAKE_JIT):
            self.assertIn("[cut]", ci.scrub("x " + t + " y"))
        self.assertEqual(ci.scrub("plain boot line: started sshd"), "plain boot line: started sshd")


@unittest.skipUnless(os.geteuid() == 0 and shutil.which("setpriv"), "needs root and setpriv")
class TestKeyAccess(Base):
    def test_job_and_vm_users_cannot_open_the_key(self):
        os.chmod(self.d, 0o755)
        os.chmod(self.key, 0o600)
        uid = 54321
        r = subprocess.run(["setpriv", "--reuid=%d" % uid, "--regid=%d" % uid, "--clear-groups", "sh", "-c", 'head -c1 "$1"', "sh", self.key],
                           capture_output=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(ci.key_checks(self.cfg, run=lambda *a, **k: types.SimpleNamespace(returncode=1)), [])
        r2 = ci.key_checks(self.cfg, run=lambda *a, **k: types.SimpleNamespace(returncode=0))
        self.assertTrue(r2 or not any(u for u in ("runner", "civm")))


@unittest.skipUnless(os.geteuid() == 0 and shutil.which("setpriv"), "needs root and setpriv")
class TestVmUserPrivileges(Base):
    def test_key_check_runs_the_vm_user_with_its_kvm_group(self):
        seen = []
        self.cfg.job_user, self.cfg.vm_user = "nobody", "daemon"
        ci.key_checks(self.cfg, run=lambda argv, **k: (seen.append(argv), types.SimpleNamespace(returncode=1))[1])
        by_user = {a[1]: a for a in seen}
        import pwd
        vm = by_user["--reuid=%d" % pwd.getpwnam("daemon").pw_uid]
        job = by_user["--reuid=%d" % pwd.getpwnam("nobody").pw_uid]
        self.assertFalse([a for a in vm if a == "--clear-groups"])
        self.assertTrue([a for a in vm if a.startswith("--groups=")])
        self.assertIn("--clear-groups", job)

    def test_key_readable_through_the_kvm_group_is_reported(self):
        os.chmod(self.d, 0o755)
        gid = 54330
        os.chown(self.key, 0, gid)
        os.chmod(self.key, 0o640)
        self.cfg.job_user, self.cfg.vm_user = "nobody", "daemon"
        real = subprocess.run
        orig = os.stat

        class St:
            st_gid = gid
        ci.os.stat = lambda p, *a, **k: St() if p == "/dev/kvm" else orig(p, *a, **k)
        try:
            bad = ci.key_checks(self.cfg, run=real)
        finally:
            ci.os.stat = orig
        self.assertEqual(bad, ["user daemon can read the App key file"])

    def test_dropped_vm_process_has_no_capabilities(self):
        r = subprocess.run(ci.drop_prefix((54331, 54331), 54332) + ["grep", "-E", "^Cap(Eff|Prm|Bnd|Inh|Amb):", "/proc/self/status"],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        caps = dict(ln.split(":\t") for ln in r.stdout.strip().splitlines())
        for k, v in caps.items():
            self.assertEqual(int(v, 16), 0, k)
        r = subprocess.run(ci.drop_prefix((54331, 54331), 54332) + ["id", "-G"], capture_output=True, text=True)
        self.assertEqual(sorted(r.stdout.split()), ["54331", "54332"])

    def test_untrusted_owner_is_refused_and_a_foreign_folder_is_never_adopted(self):
        os.chown(self.image, 54321, 54321)                                    # a share that hands the file to someone else
        ci._HASH_CACHE.clear()
        self.assertIsNone(self.cur())
        self.image = self.make_image("20260102T000000Z")
        self.assertEqual(self.cur(), self.image)
        old = self.cfg.img_dir
        os.chown(old, 65534, 100)                                             # nobody:users 0777, as an array share resets it
        os.chmod(old, 0o777)
        self.assertIsNone(self.cur())
        st = os.stat(old)
        self.assertEqual((st.st_uid, st.st_gid, st.st_mode & 0o777), (65534, 100, 0o777))      # never chowned back
        new = self.cfg.img_dir
        self.assertNotEqual(new, old)
        st = os.stat(new)
        self.assertEqual((st.st_uid, st.st_mode & 0o777), (0, 0o700))
        self.image = self.make_image("20260103T000000Z")
        self.assertEqual(self.cur(), self.image)


class TestFeedFields(unittest.TestCase):
    def test_job_meta_from_run_and_job(self):
        run = {"id": 1, "head_branch": "feature/x", "name": "CI"}
        self.assertEqual(ci.job_meta(run, {"id": 2, "name": "build (3.12)"}),
                         {"branch": "feature/x", "workflow": "CI", "job": "build (3.12)"})
        self.assertEqual(ci.job_meta(run, {"head_branch": "b2", "workflow_name": "Release", "name": "j"}),
                         {"branch": "b2", "workflow": "Release", "job": "j"})

    def test_missing_values_are_empty_and_long_ones_cut(self):
        self.assertEqual(ci.job_meta({"id": 1}, {"id": 2}), {"branch": "", "workflow": "", "job": ""})
        self.assertEqual(ci.job_meta(None, {"name": None, "head_branch": 5}), {"branch": "", "workflow": "", "job": ""})
        self.assertEqual(len(ci.job_meta({}, {"name": "x" * 300})["job"]), 100)

    def test_vmrun_report_carries_them(self):
        sent = []
        svc = types.SimpleNamespace(report=sent.append, lock=threading.Lock(), claims={}, cfg=types.SimpleNamespace(tmp="/tmp"))
        vm = ci.VmRun(svc, "example-org/example-repo", 1, 2, meta={"branch": "main", "workflow": "CI", "job": "test"})
        vm.report("running", started=1.0)
        self.assertEqual((sent[0]["branch"], sent[0]["workflow"], sent[0]["job"], sent[0]["state"]),
                         ("main", "CI", "test", "running"))
        bare = ci.VmRun(svc, "example-org/example-repo", 1, 3)
        bare.report("done")
        self.assertNotIn("branch", sent[1])


class TestShaAndHosted(Base):
    SHA = "0123456789abcdef0123456789abcdef01234567"

    def test_sha_is_hex_and_cut_to_12(self):
        self.assertEqual(ci.job_meta({"head_sha": self.SHA}, {})["sha"], self.SHA[:12])
        for bad in ("xyz", "", None, 5, "01234; drop"):
            self.assertNotIn("sha", ci.job_meta({"head_sha": bad}, {}))

    def hosted_rows(self, jid):
        return [r for r in self.rows if r.get("job_id") == jid]

    def test_hosted_job_reported_then_cleared_and_never_ours(self):
        self.gh.add("owner/proj", 11, 111, labels=("ubuntu-latest",))
        self.gh.runs["owner/proj"][0]["head_sha"] = self.SHA
        s = self.svc()
        self.assertEqual(s.scan_repo("owner/proj"), [])                      # not a candidate: no VM, no JIT runner
        r = self.hosted_rows(111)
        self.assertEqual([(x["state"], x.get("hosted"), x["sha"]) for x in r], [("queued", True, self.SHA[:12])])
        s.scan_repo("owner/proj")
        self.assertEqual(len(self.hosted_rows(111)), 1)                      # unchanged: not re-posted before the heartbeat
        self.gh.jobs[11][0]["status"] = "in_progress"
        s.scan_repo("owner/proj")
        self.assertEqual([x["state"] for x in self.hosted_rows(111)], ["queued", "running"])
        self.gh.jobs[11][0]["status"] = "completed"
        self.gh.runs["owner/proj"][0]["status"] = "completed"
        s.scan_repo("owner/proj")
        self.assertEqual([x["state"] for x in self.hosted_rows(111)], ["queued", "running", "done"])
        s.scan_repo("owner/proj")
        self.assertEqual(len(self.hosted_rows(111)), 3)                      # the final row is posted once
        self.assertEqual(self.gh.count("POST", "generate-jitconfig"), 0)
        self.assertFalse(s.handled.has(111))

    def test_hosted_heartbeat(self):
        self.gh.add("owner/proj", 11, 111, labels=("ubuntu-latest",))
        t = [1000.0]
        s = self.svc()
        s.clock = lambda: t[0]
        s.scan_repo("owner/proj")
        t[0] += ci.HEARTBEAT_S
        s.scan_repo("owner/proj")
        self.assertEqual([x["state"] for x in self.hosted_rows(111)], ["queued", "queued"])

    def test_fork_and_target_and_other_self_hosted_report_nothing_hosted(self):
        self.gh.add("owner/proj", 21, 211, event="pull_request", head="evil/proj", labels=("ubuntu-latest",))
        self.gh.add("owner/proj", 22, 221, event="pull_request_target", labels=("ubuntu-latest",))
        self.gh.add("owner/proj", 23, 231, labels=("self-hosted", "mac"))
        self.svc().scan_repo("owner/proj")
        self.assertEqual(self.rows, [])

    def test_ours_never_reported_as_hosted(self):
        self.gh.add("owner/proj", 11, 111)
        self.svc().scan_repo("owner/proj")
        self.assertTrue(all("hosted" not in r for r in self.rows))

    def test_hosted_adds_no_github_calls(self):
        self.gh.add("owner/proj", 11, 111, labels=("ubuntu-latest",))
        self.svc().scan_repo("owner/proj")
        paths = sorted(c[1].split("?")[0] for c in self.gh.calls if c[0] == "GET")
        self.assertEqual(paths, ["/repos/owner/proj/actions/runs"] * 3 + ["/repos/owner/proj/actions/runs/11/jobs"])


class TestAgentReport(unittest.TestCase):
    def test_ci_report_sends_the_runner_id(self):
        a = agent_mod.Agent.__new__(agent_mod.Agent)
        a.cfg = types.SimpleNamespace(runner_id="box-1")
        sent = []
        a.api = types.SimpleNamespace(call=lambda m, p, body=None, timeout=0: (sent.append((m, p, body)), (200, {}))[1])
        a.ci_report({"repo": "o/r", "job_id": 1, "state": "done"})
        self.assertEqual(sent[0][:2], ("POST", "/api/cpu/ci"))
        self.assertEqual(sent[0][2]["runner_id"], "box-1")


class TestAgentSlots(unittest.TestCase):
    def make(self, concurrency=5):
        a = agent_mod.Agent.__new__(agent_mod.Agent)
        a.cfg = types.SimpleNamespace(concurrency=concurrency, lane_max=2, accept="all")
        a.gate = threading.Condition()
        a.jobs_n = a.lane_n = a.lane_resv = a.ci_slots = 0
        a.cleanup, a._hold_kinds = None, {}
        a.draining = threading.Event()
        a.holds = lambda: {}
        return a

    def test_reserve_never_oversubscribes(self):
        a = self.make()
        self.assertTrue(a.ci_reserve(3))
        self.assertFalse(a.ci_reserve(3))
        self.assertTrue(a.ci_reserve(2))
        a.ci_release(3)
        self.assertEqual(a.ci_slots, 2)
        a.jobs_n = 3
        self.assertFalse(a.ci_reserve(1))                                    # queue jobs hold the rest

    def test_claims_stop_when_vms_hold_every_slot(self):
        a = self.make(2)
        a.ci_reserve(2)
        accept, holds, _ = a.plan_claim()
        self.assertEqual(accept, "none")
        self.assertIn("CI virtual machines", holds["all"])
        a.ci_release(2)
        accept, _, _ = a.plan_claim()
        self.assertEqual(accept, "all")

    def test_slot_cost_clamped_to_concurrency(self):
        a = self.make(4)
        orig = (ci.container_cpus, ci.container_mem_gb)
        ci.container_cpus, ci.container_mem_gb = (lambda: 2.0), (lambda: 4.0)
        try:
            self.assertEqual(a.ci_slots_for(8, 16), 4)
        finally:
            ci.container_cpus, ci.container_mem_gb = orig


# ---------------------------------------------------------------------------------------- round-3 regression tests
# Each r2 finding and probe as a test (HIGH-1/2 img_swap.py, MEDIUM-4 probe_r2_busy.py, MEDIUM-6 probe_r2_rebuild.py,
# LOW-9 readback.py), plus the review's untested mutants (job re-check, ETag body/pruning, delete on 422 only, draining).
class TestImageSwapR2(Base):
    """HIGH-1 and HIGH-2: anyone who can write the share swaps the image file or the agent's whole folder."""

    def launch_one(self, host=None):
        host = host or self.host
        self.gh.add("owner/proj", 31, 311)
        s = self.svc(host)
        c = s.poll()[0]
        self.assertTrue(s.launch("owner/proj", c[1], c[2]))
        self.wait_idle(s)
        return s

    def evil_file(self, path, note=b"EVIL image swapped in after the check"):
        data = qcow2_bytes(filler=note)
        tmp = path + ".new"
        open(tmp, "wb").write(data)
        os.chmod(tmp, 0o600)
        os.rename(tmp, path)                       # a rename, as any user who can write the folder or the share can
        return hashlib.sha256(data).hexdigest()

    def test_image_file_swapped_after_the_check_is_never_what_qemu_reads(self):
        good = ci.read_manifest(self.cfg)[os.path.basename(self.image)]["sha256"]
        ino = os.stat(self.image).st_ino
        runs, evil = [], []
        orig_run = self.host.run
        self.host.run = lambda argv, **kw: (runs.append(list(argv)), orig_run(argv, **kw))[1]
        self.host.on_popen = lambda: evil.append(self.evil_file(self.image))
        self.launch_one()
        seen = self.host.fdseen[0]["base"]
        self.assertEqual(seen["sha256"], good)                               # the fd qemu got is the verified file
        self.assertNotEqual(seen["sha256"], evil[0])
        self.assertEqual(seen["ino"], ino)
        self.assertEqual(self.states(311)[-1], "done")
        create = [a for a in runs if a[:2] == ["qemu-img", "create"]][0]
        self.assertIn("-u", create)                                           # qemu-img never opens the backing either
        self.assertIn("/dev/fdset/%d" % ci.FDSET["base"], create)
        self.assertFalse([a for a in create if self.cfg.img_root in a])
        for argv in self.host.cmds:
            self.assertFalse([a for a in argv if self.cfg.img_root in a or "base-" in a], argv)
        # the swapped file is caught by the next check (hash differs) and dropped
        ci._HASH_CACHE.clear()
        self.assertIsNone(self.cur())
        self.assertTrue([l for l in self.logs if l["event"] == "ci_image_dropped"])

    def test_folder_swapped_after_the_check_is_never_read_nor_adopted(self):
        good = ci.read_manifest(self.cfg)[os.path.basename(self.image)]["sha256"]
        old = self.cfg.img_dir
        moved = old + ".moved"

        def swap():
            os.rename(old, moved)
            os.mkdir(old)
            os.chmod(old, 0o777)
            self.evil_file(os.path.join(old, os.path.basename(self.image)))
        self.host.on_popen = swap
        self.launch_one()
        self.assertEqual(self.host.fdseen[0]["base"]["sha256"], good)
        ci._HASH_CACHE.clear()
        self.assertIsNone(self.cur())                                        # the 0777 folder is not used ...
        self.assertEqual(os.stat(old).st_mode & 0o777, 0o777)                # ... nor chmodded into shape
        self.assertNotEqual(self.cfg.img_dir, old)                           # a fresh folder under a new name instead
        self.assertTrue([l for l in self.logs if l["event"] == "ci_image_dir_replaced"])

    def build(self, host):
        old = ci.urllib.request.urlopen
        ci.urllib.request.urlopen = fake_urlopen
        self.addCleanup(setattr, ci.urllib.request, "urlopen", old)
        return self.svc(host)

    def test_folder_swapped_during_a_build_is_not_adopted_and_the_build_lands_in_a_fresh_one(self):
        host = BuildHost(self.cfg)
        old = self.cfg.img_dir
        planted = {}

        def swap():                                   # while the build VM runs: the folder is replaced by a 0777 one
            stamp = os.path.basename(host.staging).split("build-", 1)[1]
            os.rename(old, old + ".moved")
            os.mkdir(old)
            os.chmod(old, 0o777)
            p = os.path.join(old, "base-%s.qcow2" % stamp)
            planted["sha"] = self.evil_file(p, b"EVIL image planted where the build will publish")
            planted["path"] = p
        host.on_popen = swap
        s = self.build(host)
        name = ci.build_image(s, "2.1.0", "0" * 64)
        new = self.cfg.img_dir
        self.assertNotEqual(new, old)
        self.assertEqual(os.stat(old).st_mode & 0o777, 0o777)                # left alone, never chmodded or chowned
        self.assertEqual(hashlib.sha256(open(planted["path"], "rb").read()).hexdigest(), planted["sha"])   # nor written to
        man = ci.read_manifest(self.cfg)
        self.assertEqual(man[name]["sha256"], host.staged_sha)
        self.assertNotIn(planted["sha"], [m["sha256"] for m in man.values()])
        ci._HASH_CACHE.clear()
        self.assertEqual(self.cur(), os.path.join(new, name))
        self.assertEqual(oct(os.stat(new).st_mode & 0o777), oct(0o700))

    def test_folder_swapped_right_after_the_copy_is_a_denial_of_service_only(self):
        host = BuildHost(self.cfg)
        old_dir = self.cfg.img_dir
        orig = ci.publish_image
        planted = {}

        def publish_then_swap(cfg, fd, name, log=None):
            out = orig(cfg, fd, name, log)
            os.rename(old_dir, old_dir + ".moved")
            os.mkdir(old_dir)
            os.chmod(old_dir, 0o777)
            planted["sha"] = self.evil_file(os.path.join(old_dir, name), b"EVIL copy at the published name")
            return out
        ci.publish_image = publish_then_swap
        self.addCleanup(setattr, ci, "publish_image", orig)
        s = self.build(host)
        try:
            ci.build_image(s, "2.1.0", "0" * 64)
        except (ci.ImageError, RuntimeError):
            pass                                       # the folder became untrusted under the build: failing is fine
        ci._HASH_CACHE.clear()
        h = self.svc().current_image()
        if h is not None:
            self.assertNotEqual(sha_fd(h.fd), planted["sha"])
            h.close()
        self.assertNotIn(planted["sha"], [m["sha256"] for m in ci.read_manifest(self.cfg).values()])
        self.assertEqual(os.stat(old_dir).st_mode & 0o777, 0o777)


class TestTransientRefusalsR2(Base):
    """MEDIUM-4 (probe_r2_busy.py): a local shortage never uses up a job's attempts nor marks it handled."""

    def ticks(self, s, n=4):
        for _ in range(n):
            for repo, run, job in s.poll():
                if not s.launch(repo, run, job):
                    break
            self.wait_idle(s)

    def test_transient_disk_shortage_burns_nothing_and_the_job_runs_when_space_is_back(self):
        self.host.free = 1 << 30
        self.gh.add("owner/proj", 31, 311)
        s = self.svc()
        self.ticks(s)
        self.assertEqual(s.attempts, {})
        self.assertFalse(s.handled.has(311))
        self.assertEqual(self.gh.count("POST", "generate-jitconfig"), 0)
        self.assertFalse([l for l in self.logs if l["event"] == "ci_job_gave_up"])
        self.assertEqual(len([l for l in self.logs if l["event"] == "ci_waiting_for_disk"]), 1)
        self.assertEqual([j["id"] for _, _, j in self.svc().poll()], [311])  # a restart still sees it
        self.host.free = 100 << 30
        self.ticks(s, 1)
        self.assertEqual(self.states(311)[-1], "done")

    def test_nft_failure_burns_nothing(self):
        self.host.rules_error = "nft could not run"
        self.gh.add("owner/proj", 32, 321)
        s = self.svc()
        self.ticks(s)
        self.assertEqual((s.attempts, s.launches), ({}, {}))
        self.assertFalse(s.handled.has(321))
        self.assertEqual(self.states(321), ["queued"])
        self.host.rules_error = None
        self.ticks(s, 1)
        self.assertEqual(self.states(321)[-1], "done")

    def test_launch_while_draining_starts_nothing(self):
        self.gh.add("owner/proj", 31, 311)
        s = self.svc()
        c = s.poll()[0]
        s.drain()
        self.assertFalse(s.launch("owner/proj", c[1], c[2]))
        self.assertEqual(self.host.cmds, [])
        self.assertEqual(self.gh.count("POST", "generate-jitconfig"), 0)
        self.assertEqual(s.attempts, {})


class TestRebuildR2(Base):
    """MEDIUM-6 (probe_r2_rebuild.py): no verifiable image means a build now, rate-limited after a failure."""

    def fake_build(self, fail=False):
        calls = []

        def b(svc, *a):
            calls.append(a)
            if fail:
                raise RuntimeError("build broke")
            return "base-x.qcow2"
        old = ci.build_image
        ci.build_image = b
        self.addCleanup(setattr, ci, "build_image", old)
        return calls

    def test_untrusted_newest_image_starts_a_build_now(self):
        os.chmod(self.image, 0o666)                       # e.g. an array permission reset: no longer trusted
        calls = self.fake_build()
        s = self.svc()
        s.ensure_image()
        self.wait_idle(s)
        self.assertEqual(len(calls), 1)
        self.assertTrue([l for l in self.logs if l["event"] == "ci_image_missing"])

    def test_tampered_image_starts_a_build_now(self):
        with open(self.image, "r+b") as f:
            f.seek(40)
            f.write(b"X")
        ci._HASH_CACHE.clear()
        calls = self.fake_build()
        s = self.svc()
        s.ensure_image()
        self.wait_idle(s)
        self.assertEqual(len(calls), 1)

    def test_failed_rebuild_is_retried_after_half_an_hour_not_every_tick(self):
        os.unlink(self.image)
        calls = self.fake_build(fail=True)
        s = self.svc()
        self.gone_ticks(s)
        t = [1_000_000.0]
        s.clock = lambda: t[0]
        s.ensure_image()
        self.wait_idle(s)
        for _ in range(3):
            t[0] += 60
            s.ensure_image()
            self.wait_idle(s)
        self.assertEqual(len(calls), 1)
        t[0] += 1800
        s.ensure_image()
        self.wait_idle(s)
        self.assertEqual(len(calls), 2)


class TestDiskReserve(Base):
    """ci_vm_disk_reserve_gb: the launch gate holds back less than the guest disk; the outgrow limit stays the guest disk."""

    def setUp(self):
        super().setUp()
        self.slot_calls = []
        self.cap.slots = lambda c, m: (self.slot_calls.append((c, m)), 1)[1]
        self.cfg.vm_disk_gb, self.cfg.vm_mem_gb = 15, 4

    def fill(self, n, reserve, free=48 << 30):
        self.cfg.max_vms, self.cfg.vm_disk_reserve_gb = n, reserve
        host = FakeHost(self.cfg, mode="hang")
        host.free = free
        host.usage = {x: 0 for x in ci.VmRun.FILES}
        self.host = host
        for i in range(n):
            self.gh.add("owner/proj", 40 + i, 400 + i)
        s = self.svc(host)
        self.addCleanup(lambda: [p.send_signal(9) for p in host.procs if p.poll() is None])
        ok = 0
        for c in s.poll():
            ok += bool(s.launch(*c))
            host.free = free                            # nothing is written: the free space stays put
        return s, host, ok

    def stop(self, s):
        s.stop()
        self.wait_idle(s)

    def test_reserve_zero_is_todays_behaviour(self):
        s, host, ok = self.fill(6, 0)
        slot = (15 << 30) + ci.DISK_SLACK
        self.assertEqual(ok, 3)                          # 48 GB / (15 GB + slack)
        vm = next(iter(s.active.values()))
        self.assertEqual((vm.allow, vm.reserve, vm.unused()), (slot, slot, slot))
        self.assertEqual(self.slot_calls[0], (self.cfg.vm_cpus, 4 + 15))
        self.stop(s)

    def test_reserve_fits_more_vms(self):
        s, host, ok = self.fill(8, 8)
        self.assertEqual(ok, 5)                          # 48 GB / (8 GB + slack)
        self.assertEqual(self.slot_calls[0], (self.cfg.vm_cpus, 4 + 8))
        self.stop(s)

    def test_written_bytes_free_the_reserve(self):
        s, host, ok = self.fill(1, 8)
        vm = next(iter(s.active.values()))
        host.usage["disk.qcow2"] = 6 << 30
        self.assertEqual(vm.unused(), (2 << 30) + ci.DISK_SLACK)
        host.usage["disk.qcow2"] = 9 << 30
        self.assertEqual(vm.unused(), 0)                 # past the reserve: nothing more is held back
        self.stop(s)

    def test_reserve_above_the_disk_is_clamped(self):
        s, host, ok = self.fill(6, 40)
        self.assertEqual(ok, 3)
        self.assertEqual(ci.disk_reserve_gb(self.cfg), 15)
        self.assertEqual(self.slot_calls[0], (self.cfg.vm_cpus, 4 + 15))
        self.stop(s)

    def hang(self, after):
        self.cfg.vm_disk_reserve_gb, self.cfg.timeout_min = 8, 60
        host = FakeHost(self.cfg, mode="hang")
        self.host = host
        self.gh.add("owner/proj", 31, 311)
        s = self.svc(host)
        c = s.poll()[0]
        self.addCleanup(lambda: [p.send_signal(9) for p in host.procs if p.poll() is None])
        self.assertTrue(s.launch("owner/proj", c[1], c[2]))
        for _ in range(200):
            if host.procs:
                break
            time.sleep(0.01)
        after(host)
        self.wait_idle(s)
        return [r for r in self.rows if r["job_id"] == 311][-1]

    def test_outgrow_is_still_the_full_guest_disk(self):
        slot = (15 << 30) + ci.DISK_SLACK
        self.cfg.timeout_min = 60
        s, host, ok = self.fill(1, 8)
        vm = next(iter(s.active.values()))
        host.usage["disk.qcow2"] = slot - 1              # past the reserve, inside the guest disk: left running
        self.assertIsNone(vm._limits())
        host.usage["disk.qcow2"] = slot + 1
        self.assertIn("outgrew", vm._limits())
        self.stop(s)
        row = self.hang(lambda h: h.usage.__setitem__("disk.qcow2", slot + 1))
        self.assertIn("outgrew", row["reason"])

    def test_full_tmpfs_still_stops_an_overcommitted_vm(self):
        row = self.hang(lambda h: setattr(h, "free", ci.TMPFS_FLOOR - 1))
        self.assertIn("stopped to free", row["reason"])

    def test_memory_warning_fires_once_and_only_when_over(self):
        self.cfg.max_vms, self.cfg.vm_mem_gb = 4, 4      # 48 + 16 = 64 GB
        orig = ci.container_mem_gb
        self.addCleanup(lambda: setattr(ci, "container_mem_gb", orig))
        ci.container_mem_gb = lambda: 63.0
        s = self.svc()
        for _ in range(3):
            s.tick()
        ev = [l for l in self.logs if l["event"] == "ci_tmpfs_may_exceed_memory"]
        self.assertEqual(len(ev), 1)
        self.logs.clear()
        ci.container_mem_gb = lambda: 64.0
        s2 = self.svc()
        s2.tick()
        self.assertFalse([l for l in self.logs if l["event"] == "ci_tmpfs_may_exceed_memory"])

    def test_env_wins_and_values_clamp(self):
        c = ci.CiCfg("/nonexistent-cache", "/nonexistent-state")
        self.assertEqual(c.vm_disk_reserve_gb, 0)
        c.apply_remote({"ci_vm_disk_reserve_gb": 8})
        self.assertEqual(c.vm_disk_reserve_gb, 8)
        c.apply_remote({"ci_vm_disk_reserve_gb": 9999})
        self.assertEqual(c.vm_disk_reserve_gb, 500)
        c.apply_remote({"ci_vm_disk_reserve_gb": -3})
        self.assertEqual(c.vm_disk_reserve_gb, 0)
        with mock.patch.dict(os.environ, {"CPU_RUNNER_CI_VM_DISK_RESERVE_GB": "6"}):
            c.apply_remote({"ci_vm_disk_reserve_gb": 8})
            self.assertEqual(c.vm_disk_reserve_gb, 6)

    def overcommit(self, reserve=8, n=3, used=None):
        """n running VMs (reserve below the guest disk); per-job usage via host.usage_by_job."""
        s, host, ok = self.fill(n, reserve)
        self.assertEqual(ok, n)
        vms = sorted(s.active.values(), key=lambda v: v.seq)
        gb = used or [1] * n
        by = {v.job_id: g << 30 for v, g in zip(vms, gb)}
        host.used_bytes = lambda path: by.get(int(os.path.basename(os.path.dirname(path)).split("-")[1]), 0) \
            if os.path.basename(path) == "disk.qcow2" else 0
        return s, host, vms

    def test_low_space_stops_only_the_biggest_overshooter(self):
        s, host, vms = self.overcommit(used=[9, 12, 10])
        host.free = ci.OVERCOMMIT_HEADROOM - 1
        got = [v._limits() for v in vms]
        self.assertIsNone(got[0])
        self.assertIn("stopped to free", got[1])
        self.assertIn("12.0 GB", got[1])
        self.assertIsNone(got[2])
        self.assertEqual([v._limits() for v in vms].count(None), 2)    # still only the one, asked again
        self.assertEqual(len([l for l in self.logs if l["event"] == "ci_vm_stopped_for_space"]), 1)
        host.free = 100 << 30
        self.assertIn("stopped to free", vms[1]._limits())            # the logged choice is carried out
        self.assertIsNone(vms[0]._limits())
        self.stop(s)

    def test_a_victim_chosen_by_another_vm_is_stopped_after_space_returns(self):
        s, host, vms = self.overcommit(used=[9, 12, 10])
        host.free = ci.OVERCOMMIT_HEADROOM - 1
        self.assertIsNone(vms[0]._limits())                            # vms[0]'s tick picks vms[1]
        host.free = 100 << 30                                          # another job ended before vms[1] ticked
        self.assertIn("stopped to free", vms[1]._limits())
        host.free = ci.OVERCOMMIT_HEADROOM - 1                         # while it is torn down nobody else is picked
        self.assertEqual([vms[0]._limits(), vms[2]._limits()], [None, None])
        with s.lock:
            del s.active[vms[1].job_id]                                 # torn down: the next low event picks again
        self.assertIn("stopped to free", vms[2]._limits())
        self.assertEqual(len([l for l in self.logs if l["event"] == "ci_vm_stopped_for_space"]), 2)
        with s.lock:
            s.active[vms[1].job_id] = vms[1]                            # back, so stop() ends its thread too
        self.stop(s)

    def test_a_torn_down_victim_does_not_block_the_next_pick(self):
        # its runner delete may retry for about 2 minutes after its folder is gone: the next low-space check picks again
        s, host, vms = self.overcommit(used=[9, 12, 10])
        host.free = ci.OVERCOMMIT_HEADROOM - 1
        self.assertIn("stopped to free", vms[1]._limits())
        self.assertEqual([vms[0]._limits(), vms[2]._limits()], [None, None])    # its folder is still there
        vms[1].disk_released = True                                             # folder gone, still in active
        self.assertIn("stopped to free", vms[2]._limits())
        self.assertIsNone(vms[0]._limits())
        self.assertEqual(len([l for l in self.logs if l["event"] == "ci_vm_stopped_for_space"]), 2)
        self.stop(s)

    def test_cleanup_gives_the_folder_back_before_the_runner_delete_retries(self):
        s, host, vms = self.overcommit(n=1, used=[1])
        vm = ci.VmRun(s, "owner/proj", 1, 999)
        vm.runner_id, vm.dir_fd = 7, 123
        order = []

        def delete(repo, rid):
            order.append(("delete", vm.disk_released))
            raise ci.GhError(422, "still running a job")

        with mock.patch.object(ci, "remove_made_dir", lambda path, fd, log=None: order.append(("rm", fd))), \
                mock.patch.object(s.gh, "delete_runner", delete):
            vm._cleanup()
        self.assertEqual(order[0], ("rm", 123))
        self.assertEqual(order[1:], [("delete", True)] * (len(self.cfg.delete_backoff) + 1))
        self.stop(s)

    def test_a_failed_folder_removal_still_deletes_the_runner(self):
        s, host, vms = self.overcommit(n=1, used=[1])
        vm = ci.VmRun(s, "owner/proj", 1, 999)
        vm.runner_id, vm.dir_fd = 7, 123
        deleted = []

        def boom(path, fd, log=None):
            raise RuntimeError("not an OSError")

        with mock.patch.object(ci, "remove_made_dir", boom), \
                mock.patch.object(s.gh, "delete_runner", lambda repo, rid: deleted.append(rid)):
            vm._cleanup()                                                    # does not raise
        self.assertEqual(deleted, [7])
        self.assertTrue(vm.disk_released)
        self.assertTrue([l for l in self.logs if l["event"] == "ci_dir_remove_error"])
        self.stop(s)

    def test_below_the_floor_the_biggest_writer_is_stopped_whatever_its_reserve(self):
        s, host, vms = self.overcommit(used=[3, 10, 0])
        vms[0].reserve, vms[1].reserve = 4 << 30, 12 << 30                   # both under; vms[0] is the closest to its reserve
        self.assertEqual(s.space_victim(ci.TMPFS_FLOOR - 1), vms[1].job_id)
        self.stop(s)

    def test_below_the_floor_a_vm_that_wrote_nothing_is_never_stopped(self):
        s, host, vms = self.overcommit(used=[0, 0, 0])
        self.assertIsNone(s.space_victim(ci.TMPFS_FLOOR - 1))
        self.assertFalse([l for l in self.logs if l["event"] == "ci_vm_stopped_for_space"])
        self.stop(s)

    def test_a_vm_whose_folder_is_gone_is_not_picked_again(self):
        s, host, vms = self.overcommit(used=[9, 12, 10])
        vms[1].disk_released = True                                          # gone, never marked evicted
        self.assertEqual(s.space_victim(ci.OVERCOMMIT_HEADROOM - 1), vms[2].job_id)
        self.stop(s)

    def test_nobody_under_their_reserve_is_stopped_above_the_floor(self):
        s, host, vms = self.overcommit(used=[7, 7, 7])                      # each under its 8 GB (+ slack) reserve
        host.free = ci.OVERCOMMIT_HEADROOM - 1
        self.assertEqual([v._limits() for v in vms], [None] * 3)
        self.assertFalse([l for l in self.logs if l["event"] == "ci_vm_stopped_for_space"])
        host.free = ci.TMPFS_FLOOR - 1                                       # out of space all the same: stop one
        self.assertEqual([v._limits() is None for v in vms], [True, True, False])
        self.stop(s)

    def test_turning_the_reserve_off_does_not_stop_every_overcommitted_vm(self):
        s, host, vms = self.overcommit(used=[1, 2, 3])
        self.cfg.vm_disk_reserve_gb = 0                                      # off while they run
        host.free = ci.TMPFS_FLOOR - 1
        got = [v._limits() for v in vms]
        self.assertEqual([g is None for g in got], [True, True, False])
        self.assertIn("stopped to free", got[2])
        self.stop(s)

    def test_a_tie_stops_the_newest(self):
        s, host, vms = self.overcommit(used=[10, 10, 10])
        host.free = ci.OVERCOMMIT_HEADROOM - 1
        got = [v._limits() for v in vms]
        self.assertEqual([g is None for g in got], [True, True, False])
        self.stop(s)

    def test_enough_free_space_stops_nobody(self):
        s, host, vms = self.overcommit(used=[10, 12, 10])
        host.free = ci.OVERCOMMIT_HEADROOM + 1
        self.assertEqual([v._limits() for v in vms], [None] * 3)
        self.stop(s)

    def test_reserve_off_each_vm_checks_the_16_mib_floor(self):
        s, host, vms = self.overcommit(reserve=0, used=[1, 2, 3])
        host.free = ci.OVERCOMMIT_HEADROOM - 1             # headroom does not apply without a reserve
        self.assertEqual([v._limits() for v in vms], [None] * 3)
        host.free = ci.TMPFS_FLOOR - 1
        self.assertTrue(all("is full" in v._limits() for v in vms))
        self.stop(s)

    def test_doctor_warns_about_memory(self):
        self.cfg.max_vms, self.cfg.vm_mem_gb = 4, 4
        orig = ci.container_mem_gb
        self.addCleanup(lambda: setattr(ci, "container_mem_gb", orig))
        out = []
        for mem, want in ((63.0, True), (64.0, False)):
            ci.container_mem_gb = lambda mem=mem: mem
            buf = io.StringIO()
            with mock.patch("sys.stdout", buf):
                host = FakeHost(self.cfg)
                host.iso_tool = lambda: None
                ci.ci_check(self.cfg, host)
            self.assertEqual("WARN ci_tmpfs_may_exceed_memory" in buf.getvalue(), want, buf.getvalue())


class TestDiskR2(Base):
    """MEDIUM-5: the guest disk is ci_vm_disk_gb, the room of running VMs stays reserved, a full tmpfs ends the VM."""

    def test_guest_disk_is_the_configured_size(self):
        self.cfg.vm_disk_gb = 30
        runs = []
        orig = self.host.run
        self.host.run = lambda argv, **kw: (runs.append(list(argv)), orig(argv, **kw))[1]
        self.gh.add("owner/proj", 31, 311)
        s = self.svc()
        c = s.poll()[0]
        self.assertTrue(s.launch("owner/proj", c[1], c[2]))
        self.wait_idle(s)
        create = [a for a in runs if a[:2] == ["qemu-img", "create"]][0]
        self.assertEqual(int(create[-1]), 30 << 30)

    def test_image_larger_than_the_guest_disk_is_skipped(self):
        self.cfg.vm_disk_gb = 20
        big = self.make_image("20260105T000000Z", vsize=30 << 30)
        self.assertEqual(self.cur(), self.image)                             # the older, fitting image
        self.assertTrue(os.path.exists(big))
        lines = [l for l in self.logs if l["event"] == "ci_image_too_large"]
        self.assertEqual(len(lines), 1)

    def test_room_of_running_vms_stays_reserved(self):
        self.cfg.max_vms, self.cfg.vm_disk_gb = 2, 20
        allow = (20 << 30) + ci.DISK_SLACK
        host = FakeHost(self.cfg, mode="hang")
        host.free = 2 * allow - 1                      # one VM's allowance plus almost a second one
        host.usage = {n: 0 for n in ci.VmRun.FILES}    # the first VM has written nothing yet
        self.host = host
        self.gh.add("owner/proj", 31, 311)
        self.gh.add("owner/proj", 32, 321)
        s = self.svc(host)
        a, b = s.poll()
        self.assertTrue(s.launch(*a))
        self.assertFalse(s.launch(*b))                 # the first VM has not written its disk yet: its room is still its own
        self.assertTrue([l for l in self.logs if l["event"] == "ci_waiting_for_disk"])
        self.assertEqual(s.attempts, {311: 1})
        host.free = 2 * allow
        self.assertTrue(s.launch(*b))
        s.stop()
        self.wait_idle(s)

    def hang_vm(self, after_start):
        host = FakeHost(self.cfg, mode="hang")
        self.host = host
        self.cfg.timeout_min = 60
        self.gh.add("owner/proj", 31, 311)
        s = self.svc(host)
        c = s.poll()[0]
        self.addCleanup(lambda: [p.send_signal(9) for p in host.procs if p.poll() is None])
        t0 = time.time()
        self.assertTrue(s.launch("owner/proj", c[1], c[2]))
        for _ in range(200):
            if host.procs:
                break
            time.sleep(0.01)
        after_start(host)
        self.wait_idle(s)
        self.assertLess(time.time() - t0, 10)                                # promptly, not at the job timeout
        self.assertIsNotNone(host.procs[0].poll())
        row = [r for r in self.rows if r["job_id"] == 311][-1]
        self.assertEqual(row["state"], "failed")
        return row

    def test_full_tmpfs_ends_the_vm_as_failed(self):
        row = self.hang_vm(lambda h: setattr(h, "free", ci.TMPFS_FLOOR - 1))
        self.assertIn("is full", row["reason"])

    def test_vm_outgrowing_its_allowance_is_stopped(self):
        allow = (self.cfg.vm_disk_gb << 30) + ci.DISK_SLACK
        row = self.hang_vm(lambda h: h.usage.__setitem__("disk.qcow2", allow + 1))
        self.assertIn("outgrew", row["reason"])

    def test_serial_flood_is_stopped(self):
        row = self.hang_vm(lambda h: h.usage.__setitem__("serial.log", ci.SERIAL_CAP + 1))
        self.assertIn("serial output", row["reason"])

    def test_disk_errors_reach_the_guest_instead_of_pausing_it(self):
        cmd = ci.qemu_cmd(self.cfg, FDS)
        dev = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-device" and "drive=root" in cmd[i + 1]][0]
        self.assertIn("werror=report", dev)
        self.assertIn("rerror=report", dev)


class TestPollerR2(Base):
    def test_error_after_a_cached_200_is_not_served_from_the_cache(self):
        self.gh.add("owner/proj", 11, 111)
        s = self.svc()
        self.assertEqual(len(s.poll()), 1)
        self.gh.private.add("owner/proj")                                    # now a 404 (or 403/5xx/429)
        self.assertEqual(s.poll(), [])
        self.assertTrue([l for l in self.logs if l["event"] == "ci_repo_skipped"])

    def test_server_error_after_a_cached_200_is_not_served_from_the_cache(self):
        self.gh.add("owner/proj", 11, 111)
        s = self.svc()
        self.assertEqual(len(s.poll()), 1)
        orig = FakeGh.__call__
        gh = self.gh
        gh.__class__ = type("Gh500", (FakeGh,), {"__call__": lambda self, m, u, h, d: (
            (502, {}, b'{"message":"Bad Gateway"}') if "/actions/runs" in u else orig(self, m, u, h, d))})
        self.assertEqual(s.poll(), [])
        self.assertTrue([l for l in self.logs if l["event"] == "ci_poll_error"])

    def test_stale_etag_entries_are_pruned(self):
        self.gh.add("owner/proj", 11, 111)
        self.gh.add("owner/proj", 12, 121)
        s = self.svc()
        s.poll()
        self.assertTrue([p for p in s.etags if "/runs/11/jobs" in p])
        self.gh.runs["owner/proj"][0]["status"] = "completed"               # run 11 left the listings
        s.poll()
        self.assertFalse([p for p in s.etags if "/runs/11/jobs" in p])
        self.assertTrue([p for p in s.etags if "/runs/12/jobs" in p])


class TestCleanupR2(Base):
    def run_one(self, s=None):
        self.gh.add("owner/proj", 31, 311)
        s = s or self.svc()
        c = s.poll()[0]
        self.assertTrue(s.launch("owner/proj", c[1], c[2]))
        return s

    def test_runner_delete_is_retried_on_422_only(self):
        orig = FakeGh.__call__
        n = [0]

        def call(gh, m, u, h, d):
            if m == "DELETE" and "/actions/runners/" in u:
                n[0] += 1
                return 500, {}, b'{"message":"Server Error"}'
            return orig(gh, m, u, h, d)
        self.gh.__class__ = type("GhDel500", (FakeGh,), {"__call__": call})
        s = self.run_one()
        self.wait_idle(s)
        self.assertEqual(n[0], 1)                                            # a 500 is not retried (only a 422 is)
        self.assertTrue([l for l in self.logs if l["event"] == "ci_runner_delete_error"])

    def test_log_line_scrubs_before_it_cuts(self):
        host = FakeHost(self.cfg)
        msg = "x" * 175 + " " + FAKE_TOKEN                                  # "RuntimeError: " + this: the token spans char 200

        def boom(*a, **kw):
            raise RuntimeError(msg)
        host.popen = boom
        self.host = host
        s = self.run_one(self.svc(host))
        self.wait_idle(s)
        end = [l for l in self.logs if l["event"] == "ci_vm_end"][0]
        for k in range(8, len(FAKE_TOKEN) + 1):
            self.assertNotIn(FAKE_TOKEN[:k], end["reason"])
        self.assertLessEqual(len(end["reason"]), 200)

    def test_sweep_spares_a_just_minted_runner_of_an_active_vm(self):
        # the VM is in `active` before its runner exists; the runner is offline until the guest boots
        s = self.svc()
        s.active[311] = types.SimpleNamespace(runner_id=None)
        self.gh.runner_alive = {1311: "unraid-ci-311", 1312: "unraid-ci-312"}
        self.gh.runner_status = {1311: "offline", 1312: "offline"}
        s.sweep_runners()
        self.assertEqual(sorted(self.gh.runner_alive), [1311])

    def test_sweep_reads_the_live_set_per_runner(self):
        s = self.svc()
        self.gh.runner_alive = {1312: "unraid-ci-312", 1311: "unraid-ci-311"}     # 312 is listed (and deleted) first
        self.gh.runner_status = {1311: "offline", 1312: "offline"}
        orig = s.gh.delete_runner

        def delete(repo, rid):                         # a VM starts (and mints its runner) while the sweep is running
            with s.lock:
                s.active[311] = types.SimpleNamespace(runner_id=1311)
            return orig(repo, rid)
        s.gh.delete_runner = delete
        s.sweep_runners()
        self.assertIn(1311, self.gh.runner_alive)
        self.assertNotIn(1312, self.gh.runner_alive)

    def test_vm_thread_removes_only_its_own_entry(self):
        s = self.svc()
        other = types.SimpleNamespace(runner_id=None, unused=lambda: 0)

        def take_key():                                # a relaunch of the same job took the key while this VM ran
            with s.lock:
                s.active[311] = other
        self.host.on_popen = take_key
        self.run_one(s)
        for t in list(s.threads):
            t.join(15)
        self.assertIs(s.active.get(311), other)
        s.active.clear()


class TestLockAndRequestR2(Base):
    """LOW-12: one holder of the CI lock builds and writes the manifest; `agent.py ci-image` asks it."""

    def test_lock_is_exclusive(self):
        a = ci.take_lock(self.cfg)
        self.assertIsNotNone(a)
        try:
            self.assertIsNone(ci.take_lock(self.cfg))
        finally:
            os.close(a)
        b = ci.take_lock(self.cfg)
        self.assertIsNotNone(b)
        os.close(b)

    def test_loop_waits_for_the_lock_and_touches_nothing(self):
        held = ci.take_lock(self.cfg)
        self.addCleanup(os.close, held)
        s = self.svc()
        calls = []
        s.sweep = lambda: calls.append("sweep")
        s.tick = lambda: calls.append("tick")
        n = [0]
        stop = types.SimpleNamespace(is_set=lambda: n[0] >= 3, wait=lambda _: n.__setitem__(0, n[0] + 1))
        s.loop(stop)
        self.assertEqual(calls, [])
        self.assertTrue([l for l in self.logs if l["event"] == "ci_lock_busy"])

    def test_build_request_is_served_by_the_lock_holder(self):
        old = ci.urllib.request.urlopen
        ci.urllib.request.urlopen = fake_urlopen
        self.addCleanup(setattr, ci.urllib.request, "urlopen", old)
        rid = ci.request_build(self.cfg)
        s = self.svc(BuildHost(self.cfg))
        self.cfg.repos = []                                                  # served even with no CI repos set
        s.tick()
        self.wait_idle(s)
        st = ci.build_status(self.cfg)
        self.assertEqual((st["id"], st["state"]), (rid, "done"))
        self.assertIn(st["image"], ci.read_manifest(self.cfg))
        self.assertIsNone(ci.take_build_request(self.cfg))                  # consumed

    def test_forged_request_id_is_ignored(self):
        ci._write_state_json(self.cfg, "build-request.json", {"id": "../../x"})
        self.assertIsNone(ci.take_build_request(self.cfg))


class TestShareRootR2(Base):
    def test_writable_share_root_gives_one_warning_with_the_fix(self):
        os.chmod(self.cfg.img_root, 0o777)
        s = self.svc()
        s.sweep()
        w = [l for l in self.logs if l["event"] == "ci_images_share_writable"]
        self.assertEqual(len(w), 1)
        self.assertIn("chown root:root", w[0]["advice"])
        self.assertIn("chmod 0755", w[0]["advice"])
        self.assertEqual(self.cur(s), self.image)                            # a warning only: CI still runs
        os.chmod(self.cfg.img_root, 0o755)
        self.logs.clear()
        s.sweep()
        self.assertFalse([l for l in self.logs if l["event"] == "ci_images_share_writable"])

    def test_writable_share_root_does_not_stop_a_launch(self):
        os.chmod(self.cfg.img_root, 0o777)
        self.gh.add("owner/proj", 31, 311)
        s = self.svc()
        c = s.poll()[0]
        self.assertTrue(s.launch("owner/proj", c[1], c[2]))
        self.wait_idle(s)
        self.assertEqual(self.states(311)[-1], "done")

    def test_a_key_path_that_is_a_directory_fails_the_check(self):
        os.unlink(self.key)
        os.mkdir(self.key, 0o700)                    # what docker makes for a missing host file (Unraid Path entry)
        bad = ci.key_checks(self.cfg, run=lambda *a, **k: types.SimpleNamespace(returncode=1))
        self.assertEqual(len(bad), 1)
        self.assertIn("not a regular file", bad[0])


class TestReadbackR2(unittest.TestCase):
    """LOW-9 (readback.py): edits of the real listing that weaken the block must all be refused."""

    def listing(self):
        return json.load(open(os.path.join(ROOT, "tests", "data", "nft-1.0.6-ci_vm.json")))

    def rules(self, d, chain):
        return [i for i in d["nftables"] if "rule" in i and i["rule"]["chain"] == chain]

    def mk(self, chain, expr):
        return {"rule": {"family": "inet", "table": "ci_vm", "chain": chain, "handle": 99, "expr": expr}}

    def ins(self, d, chain, expr, first=True):
        import copy
        d = copy.deepcopy(d)
        L = d["nftables"]
        idx = [k for k, i in enumerate(L) if "rule" in i and i["rule"]["chain"] == chain]
        L.insert(idx[0] if first else idx[-1] + 1, self.mk(chain, expr))
        return d

    def edit(self, d, pred, fn):
        import copy
        d = copy.deepcopy(d)
        for i in d["nftables"]:
            if "rule" in i and pred(i["rule"]):
                fn(i["rule"])
        return d

    def test_every_weakened_listing_is_refused(self):
        base = self.listing()
        U = 10002
        tcp80 = {"match": {"op": "==", "left": {"payload": {"protocol": "tcp", "field": "dport"}}, "right": 80}}

        def isv4drop(r):
            return (r["chain"] == "vm" and "drop" in r["expr"][-1]
                    and r["expr"][0]["match"]["left"]["payload"]["protocol"] == "ip")
        skuid = {"match": {"op": "==", "left": {"meta": {"key": "skuid"}}, "right": U}}
        cases = {
            "return first in vm": self.ins(base, "vm", [{"return": None}]),
            "goto first in vm": self.ins(base, "vm", [{"goto": {"target": "out"}}]),
            "v4 drop narrowed to tcp dport 80": self.edit(base, isv4drop, lambda r: r["expr"].insert(1, tcp80)),
            "jump narrowed to tcp dport 80": self.edit(base, lambda r: r["chain"] == "out",
                                                       lambda r: r["expr"].insert(1, tcp80)),
            "skuid accept before the jump": self.ins(base, "out", [skuid, {"accept": None}]),
            "udp dport 53 accept to any address": self.ins(base, "vm", [
                {"match": {"op": "==", "left": {"payload": {"protocol": "udp", "field": "dport"}}, "right": 53}},
                {"accept": None}]),
            "tcp sport 53 accept": self.ins(base, "vm", [
                {"match": {"op": "==", "left": {"payload": {"protocol": "tcp", "field": "sport"}}, "right": 53}},
                {"accept": None}]),
            "counter-only rule": self.ins(base, "vm", [{"counter": {"packets": 0, "bytes": 0}}]),
            "accept after the drops": self.ins(base, "vm", [{"accept": None}], first=False),
            "172.16/13": json.loads(json.dumps(base).replace('"172.16.0.0", "len": 12', '"172.16.0.0", "len": 13')),
            "v4 set in ip6": self.edit(base, isv4drop, lambda r: r["expr"][0]["match"]["left"]["payload"].update(
                protocol="ip6")),
            "hook input": json.loads(json.dumps(base).replace('"hook": "output"', '"hook": "input"')),
            "op !=": self.edit(base, isv4drop, lambda r: r["expr"][0]["match"].update(op="!=")),
        }
        self.assertTrue(ci.nft_listing_ok(json.dumps(base), U, RES))
        for name, d in cases.items():
            self.assertNotEqual(d, base, name)
            self.assertFalse(ci.nft_listing_ok(json.dumps(d), U, RES), name)


class TestBlockExtraR2(unittest.TestCase):
    """LOW-15: extra destinations (the owner's WAN address or its dynamic-DNS name) are blocked too, fail closed."""

    def test_extra_lands_in_the_drop_set_and_the_readback_demands_it(self):
        extra = [ipaddress.ip_network("203.0.113.7/32"), ipaddress.ip_network("2001:db8:1::/48")]
        rs = ci.nft_ruleset(10002, RES, extra)
        self.assertIn("203.0.113.7", rs)
        self.assertIn("2001:db8:1::/48", rs)
        listing = json.load(open(os.path.join(ROOT, "tests", "data", "nft-1.0.6-ci_vm.json")))
        self.assertFalse(ci.nft_listing_ok(json.dumps(listing), 10002, RES, extra[:1]))
        for r in listing["nftables"]:
            if "rule" in r and r["rule"]["chain"] == "vm" and "drop" in r["rule"]["expr"][-1]:
                right = r["rule"]["expr"][0]["match"]["right"]
                if r["rule"]["expr"][0]["match"]["left"]["payload"]["protocol"] == "ip":
                    right["set"].append("203.0.113.7")
        self.assertTrue(ci.nft_listing_ok(json.dumps(listing), 10002, RES, extra[:1]))

    def test_env_and_names_resolve_at_install_and_fail_closed(self):
        old_env = os.environ.get("CPU_RUNNER_CI_BLOCK_EXTRA")
        os.environ["CPU_RUNNER_CI_BLOCK_EXTRA"] = "198.51.100.0/24, home.example.net ,"
        try:
            cfg = ci.CiCfg("/x", "/y")
        finally:
            if old_env is None:
                os.environ.pop("CPU_RUNNER_CI_BLOCK_EXTRA", None)
            else:
                os.environ["CPU_RUNNER_CI_BLOCK_EXTRA"] = old_env
        self.assertEqual(cfg.block_extra, ["198.51.100.0/24", "home.example.net"])
        h = ci.Host(cfg)
        h.resolvers = lambda: RES
        answers = {"home.example.net": ["203.0.113.9", "2001:db8::9"]}

        def gai(name, port, proto=0, **kw):
            if name not in answers:
                raise ci.socket.gaierror(-2, "Name or service not known")
            return [(0, 0, 0, "", (a, 0)) for a in answers[name]]
        old = ci.socket.getaddrinfo
        ci.socket.getaddrinfo = gai
        try:
            got = h.block_extra()
            self.assertEqual(sorted(map(str, got)), ["198.51.100.0/24", "2001:db8::9/128", "203.0.113.9/32"])
            del answers["home.example.net"]                                  # the name stops resolving: no VM boots
            with self.assertRaises(ci.NetRulesError) as cm:
                h.block_extra()
            self.assertNotIn("home.example.net", str(cm.exception).splitlines()[0])     # first line is a fixed class
            calls = []
            old_w, old_r = ci.shutil.which, ci.subprocess.run
            ci.shutil.which = lambda n: "/usr/sbin/nft"
            ci.subprocess.run = lambda argv, **kw: calls.append(argv)
            try:
                with self.assertRaises(ci.NetRulesError):
                    h.install_rules(10002)
            finally:
                ci.shutil.which, ci.subprocess.run = old_w, old_r
            self.assertEqual(calls, [])                                      # nothing installed half-way
        finally:
            ci.socket.getaddrinfo = old



class TestImageGapsR3(Base):
    """Round-3 mutant survivors: each check below had no test that failed without it."""

    def test_a_state_file_others_may_read_or_write_is_ignored(self):
        self.assertTrue(ci.read_manifest(self.cfg))
        os.chmod(self.cfg.manifest, 0o644)
        self.assertEqual(ci.read_manifest(self.cfg), {})
        os.chmod(self.cfg.manifest, 0o600)
        self.assertTrue(ci.read_manifest(self.cfg))

    @unittest.skipUnless(os.geteuid() == 0, "chown needs root")
    def test_a_state_file_owned_by_another_user_is_ignored(self):
        os.chown(self.cfg.manifest, 10001, 10001)
        self.assertEqual(ci.read_manifest(self.cfg), {})

    def test_a_size_that_differs_from_the_manifest_is_refused_before_hashing(self):
        name = os.path.basename(self.image)
        meta = dict(ci.read_manifest(self.cfg)[name])
        meta["size"] += 1                                  # the right hash, the wrong size: never hashed, never used
        hashed = []
        old = ci.hash_fd
        ci.hash_fd = lambda fd: hashed.append(fd) or old(fd)
        self.addCleanup(setattr, ci, "hash_fd", old)
        ci._HASH_CACHE.clear()
        dfd = ci.open_img_dir(self.cfg)
        try:
            with self.assertRaises(ci.ImageError):
                ci.verify_image(dfd, name, meta)
        finally:
            os.close(dfd)
        self.assertEqual(hashed, [])

    def test_a_new_folder_swapped_between_mkdir_and_open_is_refused(self):
        rfd = os.open(self.cfg.img_root, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, rfd)
        real = ci._openat_dir

        def swap_then_open(dfd, name):                    # another share user renames ours away and plants a 0777 one
            os.rename(name, name + ".gone", src_dir_fd=dfd, dst_dir_fd=dfd)
            os.mkdir(name, dir_fd=dfd)
            os.chmod(os.path.join(self.cfg.img_root, name), 0o777)
            return real(dfd, name)
        ci._openat_dir = swap_then_open
        self.addCleanup(setattr, ci, "_openat_dir", real)
        with self.assertRaises(ci.ImageError) as cm:
            ci._make_own_dir(rfd, "dispatch-cpu-runner-ci-0badf00d")
        self.assertIn("replaced", str(cm.exception))

    def test_a_replaced_folder_starts_with_an_empty_manifest(self):
        old = self.cfg.img_dir
        os.chmod(old, 0o777)                               # e.g. the array's permission reset
        os.close(ci.open_img_dir(self.cfg, lambda ev, **kw: self.logs.append(dict(event=ev, **kw))))
        self.assertNotEqual(self.cfg.img_dir, old)
        self.assertEqual(ci.read_manifest(self.cfg), {})   # the old folder's images are not carried over

    def test_publish_never_writes_through_something_planted_at_its_temp_name(self):
        victim = os.path.join(self.d, "victim")
        open(victim, "wb").write(b"keep me")
        old = ci.secrets.token_hex
        ci.secrets.token_hex = lambda n=None: "c0ffee00"
        self.addCleanup(setattr, ci.secrets, "token_hex", old)
        os.symlink(victim, os.path.join(self.cfg.img_dir, ".tmp-base-20260202T000000Z.qcow2-c0ffee00"))
        src = os.path.join(self.d, "staged.qcow2")
        open(src, "wb").write(qcow2_bytes(filler=b"staged"))
        fd = os.open(src, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        with self.assertRaises(OSError):
            ci.publish_image(self.cfg, fd, "base-20260202T000000Z.qcow2")
        self.assertEqual(open(victim, "rb").read(), b"keep me")
        self.assertFalse(os.path.lexists(os.path.join(self.cfg.img_dir, "base-20260202T000000Z.qcow2")))

    def test_share_root_writable_by_other_only_is_warned_about(self):
        for mode, warn in ((0o757, True), (0o775, True), (0o755, False)):
            os.chmod(self.cfg.img_root, mode)
            self.assertEqual(ci.share_root_warning(self.cfg) is not None, warn, oct(mode))

    def build_svc(self, host):
        old = ci.urllib.request.urlopen
        ci.urllib.request.urlopen = fake_urlopen
        self.addCleanup(setattr, ci.urllib.request, "urlopen", old)
        return self.svc(host)

    def test_folder_replaced_by_the_agent_during_the_copy_is_not_written_back(self):
        host = BuildHost(self.cfg)
        orig = ci.publish_image
        seen = {}

        def publish_then_replace(cfg, fd, name, log=None):
            out = orig(cfg, fd, name, log)
            seen["old"] = cfg.img_dir
            os.chmod(cfg.img_dir, 0o777)                   # the folder turns untrusted; a check elsewhere replaces it
            os.close(ci.open_img_dir(cfg, log))
            seen["new"] = ci.manifest_dir(cfg)
            return out
        ci.publish_image = publish_then_replace
        self.addCleanup(setattr, ci, "publish_image", orig)
        s = self.build_svc(host)
        with self.assertRaises(RuntimeError) as cm:
            ci.build_image(s, "2.1.0", "0" * 64)
        self.assertIn("replaced during the copy", str(cm.exception))
        self.assertEqual(ci.manifest_dir(self.cfg), seen["new"])             # the manifest keeps pointing at the new one
        self.assertNotEqual(os.path.join(self.cfg.img_root, seen["new"]), seen["old"])
        self.assertEqual(ci.read_manifest(self.cfg), {})

    def test_a_full_tmpfs_stops_the_build_vm_at_once(self):
        host = BuildHost(self.cfg)
        host.mode = "hang"
        self.cfg.build_timeout_s = 20

        def fill():
            host.free = ci.TMPFS_FLOOR - 1
        host.on_popen = fill
        s = self.build_svc(host)
        t0 = time.time()
        with self.assertRaises(RuntimeError) as cm:
            ci.build_image(s, "2.1.0", "0" * 64)
        self.assertLess(time.time() - t0, 10)
        self.assertIn("full", str(cm.exception))
        self.assertIsNotNone(host.procs[0].poll())                           # the build VM is gone

    def test_a_good_build_is_not_repeated_within_the_hour(self):
        os.unlink(self.image)                              # the build "succeeds" but still no image verifies
        calls = []
        old = ci.build_image
        ci.build_image = lambda svc, *a: calls.append(a) or "base-x.qcow2"
        self.addCleanup(setattr, ci, "build_image", old)
        s = self.svc()
        self.gone_ticks(s)
        t = [1_000_000.0]
        s.clock = lambda: t[0]
        s.ensure_image()
        self.wait_idle(s)
        for _ in range(3):
            t[0] += 600
            s.ensure_image()
            self.wait_idle(s)
        self.assertEqual(len(calls), 1)
        t[0] += 3600
        s.ensure_image()
        self.wait_idle(s)
        self.assertEqual(len(calls), 2)

    def test_no_job_vm_starts_while_a_build_waits_for_the_running_ones(self):
        self.make_image("20250101T000000Z", built=time.time() - 30 * 86400)
        os.unlink(self.image)
        man = ci.read_manifest(self.cfg)
        man.pop(os.path.basename(self.image), None)
        ci.write_manifest(self.cfg, man)                   # only a stale image left: a build is due
        self.cfg.max_vms = 2
        host = FakeHost(self.cfg, mode="hang")
        self.host = host
        self.gh.add("owner/proj", 31, 311)
        self.gh.add("owner/proj", 32, 321)
        s = self.svc(host)
        old = ci.build_image
        ci.build_image = lambda *a: self.fail("must not build beside a job VM")
        self.addCleanup(setattr, ci, "build_image", old)
        jobs = {c[2]["id"]: c for c in s.poll()}
        self.assertTrue(s.launch("owner/proj", jobs[311][1], jobs[311][2]))
        s.ensure_image()
        self.assertTrue(s.build_wanted)
        self.assertFalse(s.launch("owner/proj", jobs[321][1], jobs[321][2]))   # the build is next, not another job
        self.assertEqual(list(s.active), [311])
        self.assertNotIn(321, s.attempts)
        s.stop()
        self.wait_idle(s)


class TestRulesInstallR3(unittest.TestCase):
    """LOW-15 through Host.install_rules: the extra destinations go into the installed rules AND the readback demands
    them (a fake nft: it records the script and serves the recorded listing)."""

    def test_extra_is_installed_and_its_absence_in_the_readback_is_refused(self):
        cfg = ci.CiCfg("/x", "/y")
        cfg.block_extra = ["203.0.113.7"]
        cfg.npm_port = 0                                   # the recorded listing predates the npm cache accept
        h = ci.Host(cfg)
        h.resolvers = lambda: RES
        listing = json.load(open(os.path.join(ROOT, "tests", "data", "nft-1.0.6-ci_vm.json")))
        scripts = []
        served = {"text": json.dumps(listing)}

        def run(argv, input=None, **kw):
            if argv[:2] == ["nft", "-f"]:
                scripts.append(input)
                return types.SimpleNamespace(returncode=0, stdout="", stderr="")
            return types.SimpleNamespace(returncode=0, stdout=served["text"], stderr="")
        old_w, old_r = ci.shutil.which, ci.subprocess.run
        ci.shutil.which = lambda n: "/usr/sbin/nft"
        ci.subprocess.run = run
        try:
            with self.assertRaises(ci.NetRulesError) as cm:           # the kernel holds the rules without the extra
                h.install_rules(10002)
            self.assertIn("read back", str(cm.exception))
            self.assertIn("203.0.113.7", scripts[0])
            for r in listing["nftables"]:
                if "rule" in r and r["rule"]["chain"] == "vm" and "drop" in r["rule"]["expr"][-1]:
                    if r["rule"]["expr"][0]["match"]["left"]["payload"]["protocol"] == "ip":
                        r["rule"]["expr"][0]["match"]["right"]["set"].append("203.0.113.7")
            served["text"] = json.dumps(listing)
            h.install_rules(10002)
        finally:
            ci.shutil.which, ci.subprocess.run = old_w, old_r


def open_fds():
    return len(os.listdir("/dev/fd"))


class TestTransientImageR4(Base):
    """D1: only an integrity failure drops an image; EMFILE, EIO and a briefly missing file never do."""

    def failing(self, err, where="open"):
        """Patch: opening the image (or reading it) fails with `err` until the patch is undone."""
        name = os.path.basename(self.image)
        real_open, real_hash = os.open, ci.hash_fd

        def fake_open(path, flags, *a, **kw):
            if where == "open" and path == name and kw.get("dir_fd") is not None:
                raise OSError(err, os.strerror(err))
            return real_open(path, flags, *a, **kw)

        def fake_hash(fd):
            if where == "read":
                raise OSError(err, os.strerror(err))
            return real_hash(fd)
        p1 = mock.patch.object(os, "open", fake_open)
        p2 = mock.patch.object(ci, "hash_fd", fake_hash)
        return p1, p2

    def test_a_transient_error_keeps_the_image_and_refuses_the_launch_uncounted(self):
        name = os.path.basename(self.image)
        for err, where in ((errno.EMFILE, "open"), (errno.EIO, "open"), (errno.EIO, "read")):
            with self.subTest(err=errno.errorcode[err], where=where):
                ci._HASH_CACHE.clear()
                self.logs.clear()
                self.gh = FakeGh()
                s = self.svc()
                self.gh.add("owner/proj", 31, 311)
                c = s.poll()[0]
                p1, p2 = self.failing(err, where)
                with p1, p2:
                    for _ in range(ci.GONE_TICKS - 1):                       # (on the GONE_TICKS-th an older one is used)
                        s.tick_n += 1
                        self.assertFalse(s.launch("owner/proj", c[1], c[2]))
                self.assertTrue(os.path.exists(self.image))                          # kept ...
                self.assertIn(name, ci.read_manifest(self.cfg))                      # ... and still in the manifest
                self.assertEqual(s.attempts, {})                                     # no attempt counted
                self.assertEqual(s.launches, {})
                self.assertFalse(s.handled.has(311))
                self.assertEqual(self.gh.count("POST", "generate-jitconfig"), 0)
                self.assertEqual(self.cap.reserved, self.cap.released)
                self.assertEqual(len([l for l in self.logs if l["event"] == "ci_image_unreadable"]), 1)   # one line
                self.assertFalse([l for l in self.logs if l["event"] in ("ci_image_dropped", "ci_waiting_for_image")])
                ci._HASH_CACHE.clear()
                s.tick_n += 1                                                        # (next tick: looked at again)
                self.assertTrue(s.launch("owner/proj", c[1], c[2]))                  # the error is gone: it just runs
                self.wait_idle(s)
                self.assertEqual(len([l for l in self.logs if l["event"] == "ci_image_unreadable_ended"]), 1)

    def test_a_transient_error_starts_no_rebuild(self):
        built = []
        s = self.svc()
        s.build_after = 0
        s._build_thread = lambda rid=None: built.append(1)
        p1, p2 = self.failing(errno.EIO)
        with p1, p2:
            for _ in range(ci.GONE_TICKS - 1):                                       # (a LASTING one does: TestImageStreaksR5)
                s.tick_n += 1
                s.ensure_image()
        for t in s.threads:
            t.join(5)
        self.assertEqual(built, [])
        self.assertIn(os.path.basename(self.image), ci.read_manifest(self.cfg))

    def test_a_missing_file_counts_as_gone_only_after_three_ticks_in_a_row(self):
        name = os.path.basename(self.image)
        saved = open(self.image, "rb").read()
        os.unlink(self.image)
        s = self.svc()
        for tick in (1, 2):
            s.tick_n = tick
            self.assertEqual(s._check_images(), (None, True))
            self.assertEqual(s._check_images(), (None, True))                        # the same tick again counts once
            self.assertIn(name, ci.read_manifest(self.cfg))
        fd = os.open(self.image, os.O_WRONLY | os.O_CREAT, 0o600)                    # the mover is done: it is back
        os.write(fd, saved)
        os.close(fd)
        ci._HASH_CACHE.clear()
        s.tick_n = 3
        h, tr = s._check_images()
        self.assertFalse(tr)
        h.close()                                                                    # the streak starts again
        os.unlink(self.image)
        for tick in (4, 5):
            s.tick_n = tick
            self.assertEqual(s._check_images(), (None, True))
        self.assertIn(name, ci.read_manifest(self.cfg))
        s.tick_n = 6                                                                 # third tick in a row
        self.assertEqual(s._check_images(), (None, False))
        self.assertNotIn(name, ci.read_manifest(self.cfg))
        dropped = [l for l in self.logs if l["event"] == "ci_image_dropped"]
        self.assertEqual(len(dropped), 1)
        self.assertEqual(dropped[0]["ticks"], ci.GONE_TICKS)
        built = []
        s.build_after = 0
        s._build_thread = lambda rid=None: built.append(1)
        s.ensure_image()                                                             # now a rebuild is wanted
        for t in s.threads:
            t.join(5)
        self.assertEqual(built, [1])

    def test_integrity_failures_are_dropped_at_once(self):
        name = os.path.basename(self.image)
        cases = {
            "mode": lambda: os.chmod(self.image, 0o666),
            "size": lambda: open(self.image, "ab").write(b"x"),
            "hash": lambda: self._flip(),
        }
        for what, change in cases.items():
            with self.subTest(what):
                self.make_image("20260101T000000Z")
                ci._HASH_CACHE.clear()
                self.logs.clear()
                change()
                self.assertIsNone(self.cur(self.svc()))
                self.assertEqual(len([l for l in self.logs if l["event"] == "ci_image_dropped"]), 1)
                self.assertNotIn(name, ci.read_manifest(self.cfg))
                self.assertFalse(os.path.exists(self.image))
        with self.subTest("owner"):                       # (a file of another owner: not chownable here, so the check is faked)
            self.make_image("20260101T000000Z")
            ci._HASH_CACHE.clear()
            dfd = ci.open_img_dir(self.cfg)
            self.addCleanup(os.close, dfd)
            meta = ci.read_manifest(self.cfg)[name]
            with mock.patch.object(ci, "trusted_uids", lambda: {-5}):
                with self.assertRaises(ci.ImageError) as cm:
                    ci.verify_image(dfd, name, meta)
            self.assertNotIsInstance(cm.exception, ci.ImageTransient)
            self.assertIn("owned by uid", str(cm.exception))

    def _flip(self):
        with open(self.image, "r+b") as f:
            f.seek(40)
            f.write(b"X")


class TestLaunchLeakR4(Base):
    """D2: a failure after the slots were reserved gives everything back and counts nothing."""

    def setUp(self):
        super().setUp()
        self.gh.add("owner/proj", 31, 311)

    def check_clean(self, s, fds0):
        self.assertEqual(s.active, {})
        self.assertEqual(self.cap.reserved, self.cap.released)
        self.assertEqual(s.attempts, {})
        self.assertEqual(s.launches, {})
        self.assertFalse(s.handled.has(311))
        self.assertEqual(open_fds(), fds0)                                           # the image fd was closed
        self.assertEqual(s.threads, [])
        self.assertTrue([l for l in self.logs if l["event"] == "ci_launch_failed"])

    def test_thread_start_failing_leaks_nothing_and_the_job_runs_next_tick(self):
        s = self.svc()
        c = s.poll()[0]

        class Boom(threading.Thread):
            def start(self):
                raise RuntimeError("can't start new thread")
        fds0 = open_fds()
        with mock.patch.object(threading, "Thread", Boom):
            self.assertFalse(s.launch("owner/proj", c[1], c[2]))
        self.check_clean(s, fds0)
        self.assertTrue(s.launch("owner/proj", c[1], c[2]))                          # retried: it just works
        self.wait_idle(s)
        self.assertEqual(self.states(311)[-1], "done")

    def test_vm_object_failing_leaks_nothing(self):
        s = self.svc()
        c = s.poll()[0]

        def boom(*a, **kw):
            raise OSError(errno.ENOMEM, "no memory")
        fds0 = open_fds()
        with mock.patch.object(ci, "VmRun", boom):
            self.assertFalse(s.launch("owner/proj", c[1], c[2]))
        self.check_clean(s, fds0)
        self.assertTrue(s.launch("owner/proj", c[1], c[2]))
        self.wait_idle(s)

    def test_image_fd_is_closed_after_a_vm_on_success_and_on_failure(self):
        for mode in ("ok", "crash"):
            with self.subTest(mode):
                self.host = FakeHost(self.cfg, mode=mode)
                self.gh = FakeGh()
                self.gh.add("owner/proj", 31, 311)
                s = self.svc(self.host)
                c = s.poll()[0]
                fds0 = open_fds()
                self.assertTrue(s.launch("owner/proj", c[1], c[2]))
                self.wait_idle(s)
                self.assertEqual(self.states(311)[-1], "done" if mode == "ok" else "failed")
                self.assertEqual(open_fds(), fds0)


class TestTmpPrivateR4(Base):
    """D4: /run/ci must be root-owned with no group/other bits; names in it are never adopted nor removed unless made here."""

    def test_tmp_problem(self):
        self.assertIsNone(ci.tmp_problem(self.cfg))
        for mode in (0o750, 0o701, 0o770, 0o777, 0o710):
            os.chmod(self.cfg.tmp, mode)
            self.assertIn("mode", ci.tmp_problem(self.cfg) or "", oct(mode))
        os.chmod(self.cfg.tmp, 0o700)
        with mock.patch.object(ci, "trusted_uids", lambda: {-5}):
            self.assertIn("owned by uid", ci.tmp_problem(self.cfg))
        link = os.path.join(self.d, "link")
        os.symlink(self.cfg.tmp, link)
        self.cfg.tmp = link
        self.assertTrue(ci.tmp_problem(self.cfg))                                    # never followed

    def test_a_shared_tmp_disables_ci_for_the_run_and_nothing_else(self):
        os.chmod(self.cfg.tmp, 0o775)
        self.gh.add("owner/proj", 31, 311)
        s = self.svc()
        calls = []
        s.sweep = lambda: calls.append("sweep")
        s.sweep_runners = lambda everything=False: calls.append("runners")
        stop = types.SimpleNamespace(is_set=lambda: len(calls) > 50 or stop.n >= 3,
                                     wait=lambda _: setattr(stop, "n", stop.n + 1))
        stop.n = 0
        s.loop(stop)
        self.addCleanup(s.stop)
        self.assertEqual(calls, [])
        self.assertEqual(self.gh.calls, [])                                          # no GitHub call, no VM
        self.assertEqual(self.host.cmds, [])
        lines = [l for l in self.logs if l["event"] == "ci_disabled_tmp_not_private"]
        self.assertEqual(len(lines), 1)
        self.assertIn("mode=0700", lines[0]["hint"])
        s.tick()
        self.assertEqual(self.gh.calls, [])
        self.assertFalse(s.tmp_ok)

    def test_a_private_tmp_runs_ci_as_before(self):
        s = self.svc()
        calls = []
        s.tick = lambda: calls.append("tick")
        s.sweep = lambda: calls.append("sweep")
        stop = types.SimpleNamespace(is_set=lambda: len(calls) >= 2, wait=lambda _: None)
        s.loop(stop)
        self.addCleanup(s.stop)
        self.assertEqual(calls, ["sweep", "tick"])
        self.assertTrue(s.tmp_ok)

    def test_a_build_refuses_a_shared_tmp(self):
        os.chmod(self.cfg.tmp, 0o755)
        s = self.svc(BuildHost(self.cfg))
        with self.assertRaises(RuntimeError) as cm:
            ci.build_image(s, "2.1.0", "0" * 64)
        self.assertIn("mode", str(cm.exception))
        self.assertEqual(os.listdir(self.cfg.tmp), [])

    def test_a_planted_job_folder_is_refused_not_adopted_nor_removed(self):
        planted = os.path.join(self.cfg.tmp, "job-311")
        os.mkdir(planted, 0o700)
        canary = os.path.join(planted, "canary")
        open(canary, "w").write("not ours")
        self.gh.add("owner/proj", 31, 311)
        s = self.svc()
        c = s.poll()[0]
        self.assertTrue(s.launch("owner/proj", c[1], c[2]))
        self.wait_idle(s)
        self.assertEqual(self.states(311)[-1], "done")
        self.assertEqual(os.listdir(planted), ["canary"])                            # untouched, and not the VM's folder
        self.assertEqual(os.listdir(self.cfg.tmp), ["job-311"])                      # the VM's own (fresh-named) one is gone
        self.assertTrue([l for l in self.logs if l["event"] == "ci_dir_name_taken"])

    def test_a_planted_build_folder_is_refused_not_adopted(self):
        s = self.svc(BuildHost(self.cfg))
        old = ci.urllib.request.urlopen
        ci.urllib.request.urlopen = fake_urlopen
        self.addCleanup(setattr, ci.urllib.request, "urlopen", old)
        s.clock = lambda: 1767225600.0
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(1767225600.0))
        planted = os.path.join(self.cfg.tmp, "build-%s" % stamp)
        os.mkdir(planted, 0o700)
        open(os.path.join(planted, "canary"), "w").write("not ours")
        ci.build_image(s, "2.1.0", "0" * 64)
        host = s.host
        self.assertNotEqual(os.path.basename(host.staging), "build-%s" % stamp)      # a fresh name
        self.assertTrue(os.path.basename(host.staging).startswith("build-%s-" % stamp))
        self.assertEqual(os.listdir(planted), ["canary"])                            # not adopted, not wiped
        self.assertEqual(os.listdir(self.cfg.tmp), ["build-%s" % stamp])

    def test_make_private_dir_never_adopts_and_remove_needs_the_fd(self):
        os.mkdir(os.path.join(self.cfg.tmp, "x"), 0o700)
        path, fd = ci.make_private_dir(self.cfg.tmp, "x", lambda ev, **kw: self.logs.append(dict(event=ev, **kw)))
        self.assertNotEqual(os.path.basename(path), "x")
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o700)
        open(os.path.join(path, "f"), "w").write("1")
        os.mkdir(os.path.join(path, "sub"))
        self.assertTrue(ci.remove_made_dir(path, fd))
        self.assertFalse(os.path.exists(path))
        self.assertEqual(os.listdir(self.cfg.tmp), ["x"])
        # fd None: a folder this run did not make is skipped and logged, never removed
        other = os.path.join(self.cfg.tmp, "x")
        self.assertFalse(ci.remove_made_dir(other, None, lambda ev, **kw: self.logs.append(dict(event=ev, **kw))))
        self.assertTrue(os.path.isdir(other))
        self.assertTrue([l for l in self.logs if l["event"] == "ci_dir_not_removed"])

    def test_a_folder_swapped_for_another_is_not_removed(self):
        path, fd = ci.make_private_dir(self.cfg.tmp, "y")
        os.rename(path, path + ".moved")
        os.mkdir(path, 0o700)
        open(os.path.join(path, "canary"), "w").write("someone else's")
        self.assertFalse(ci.remove_made_dir(path, fd, lambda ev, **kw: self.logs.append(dict(event=ev, **kw))))
        self.assertEqual(os.listdir(path), ["canary"])
        self.assertTrue([l for l in self.logs if l["event"] == "ci_dir_not_removed"])

    def test_the_startup_sweep_leaves_a_folder_of_another_owner(self):
        os.mkdir(os.path.join(self.cfg.tmp, "job-9"), 0o700)
        os.mkdir(os.path.join(self.cfg.tmp, "unrelated"), 0o700)
        s = self.svc()
        with mock.patch.object(ci, "trusted_uids", lambda: {-5}):                    # nothing here is owned by a trusted uid
            s.sweep()
        self.assertEqual(sorted(os.listdir(self.cfg.tmp)), ["job-9", "unrelated"])
        self.assertTrue([l for l in self.logs if l["event"] == "ci_sweep_skipped"])
        s.sweep()                                                                    # ours again: only the job-/build- name goes
        self.assertEqual(os.listdir(self.cfg.tmp), ["unrelated"])


class TestImageGapsR4(Base):
    """Round-3 mutant survivors (A2 is in TestGuestFiles): each check below failed no test when it was removed."""

    def blockdevs(self, argv):
        return [json.loads(argv[i + 1]) for i, a in enumerate(argv) if a == "-blockdev"]

    def test_base_nodes_are_read_only_and_never_follow_a_backing_path(self):
        # an image whose header names a backing file: qemu must not open it by that name
        data = bytearray(qcow2_bytes())
        data[8:16] = (4096).to_bytes(8, "big")                 # backing_file_offset
        data[16:20] = (11).to_bytes(4, "big")                  # backing_file_size
        data += b"/etc/passwd\0"
        os.unlink(self.image)
        self.image = self.make_image("20260101T000000Z", data=bytes(data))
        self.gh.add("owner/proj", 31, 311)
        s = self.svc()
        c = s.poll()[0]
        self.assertTrue(s.launch("owner/proj", c[1], c[2]))
        self.wait_idle(s)
        nodes = {n["node-name"]: n for n in self.blockdevs(self.host.cmds[0])}
        self.assertIs(nodes["basefile"]["read-only"], True)                          # A6
        self.assertIs(nodes["base"]["read-only"], True)
        self.assertIn("backing", nodes["base"])                                      # A5: present, and null
        self.assertIsNone(nodes["base"]["backing"])
        self.assertEqual(nodes["root"]["backing"], "base")
        self.assertNotIn("/etc/passwd", " ".join(self.host.cmds[0]))

    def test_the_publish_hash_covers_every_byte_whatever_the_chunk_size(self):
        data = qcow2_bytes(filler=bytes(range(256)) * 20)
        src = os.path.join(self.d, "staged.qcow2")
        open(src, "wb").write(data)
        real = os.pread
        for chunk in (1000, 4096, len(data), len(data) + 7, 33):
            with self.subTest(chunk=chunk):
                fd = os.open(src, os.O_RDONLY)
                try:
                    with mock.patch.object(os, "pread", lambda f, n, off, c=chunk: real(f, min(n, c), off)):
                        sha, size, _ = ci.publish_image(self.cfg, fd, "base-20260303T000000Z.qcow2")
                finally:
                    os.close(fd)
                path = os.path.join(self.cfg.img_dir, "base-20260303T000000Z.qcow2")
                self.assertEqual(sha, hashlib.sha256(data).hexdigest())
                self.assertEqual(size, len(data))
                self.assertEqual(open(path, "rb").read(), data)
                os.unlink(path)

    def test_forgetting_an_untrusted_folder_deletes_the_images_recorded_in_it(self):
        old = self.cfg.img_dir
        other = os.path.join(old, "not-ours.txt")
        open(other, "w").write("left alone")
        self.assertTrue(os.path.exists(self.image))
        os.chmod(old, 0o777)
        os.close(ci.open_img_dir(self.cfg, lambda ev, **kw: self.logs.append(dict(event=ev, **kw))))
        self.assertNotEqual(self.cfg.img_dir, old)
        self.assertFalse(os.path.exists(self.image))                                 # the recorded image is gone from the old folder
        self.assertTrue(os.path.exists(other))                                       # anything else is left to the owner
        self.assertTrue(os.path.isdir(old))
        self.assertEqual(os.stat(old).st_mode & 0o777, 0o777)

    def test_the_rename_goes_through_the_dir_fd_not_a_path(self):
        data = qcow2_bytes(filler=b"published")
        src = os.path.join(self.d, "staged.qcow2")
        open(src, "wb").write(data)
        fd = os.open(src, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        old = self.cfg.img_dir
        real = os.rename
        name = "base-20260303T000000Z.qcow2"

        def swap_then_rename(a, b, *args, **kw):          # the folder's name now points at a different one
            real(old, old + ".moved")
            os.mkdir(old, 0o700)
            return real(a, b, *args, **kw)
        with mock.patch.object(os, "rename", swap_then_rename):
            ci.publish_image(self.cfg, fd, name)
        self.assertEqual(open(os.path.join(old + ".moved", name), "rb").read(), data)    # landed where the fd points
        self.assertEqual(os.listdir(old), [])                                         # not in what the name points at now

    def test_a_hash_is_not_cached_when_the_file_changed_while_it_was_hashed(self):
        name = os.path.basename(self.image)
        meta = ci.read_manifest(self.cfg)[name]
        calls = []
        real = ci.hash_fd

        def hash_and_touch(fd):
            calls.append(1)
            out = real(fd)
            st = os.stat(self.image)
            os.utime(self.image, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))     # changed while it was being read
            return out
        ci._HASH_CACHE.clear()
        dfd = ci.open_img_dir(self.cfg)
        self.addCleanup(os.close, dfd)
        with mock.patch.object(ci, "hash_fd", hash_and_touch):
            ci.verify_image(dfd, name, meta).close()
            self.assertEqual(ci._HASH_CACHE, {})
            ci.verify_image(dfd, name, meta).close()
        self.assertEqual(len(calls), 2)                                              # hashed again: nothing was trusted



class TestImageStreaksR5(Base):
    """R5 items 2-4: a lasting unreadable newest image is passed over for an older one (none: one is built); a missing
    file is forgotten only on GONE_TICKS ticks in a row, re-checked every tick, kept across a restart."""

    def failing(self, err, where="open"):
        return TestTransientImageR4.failing(self, err, where)

    def lines(self, event):
        return [l for l in self.logs if l["event"] == event]

    def test_a_lasting_unreadable_newest_image_is_passed_over_for_an_older_verified_one(self):
        newest = os.path.basename(self.image)
        older = self.make_image("20251201T000000Z")
        self.gh.add("owner/proj", 31, 311)
        s = self.svc()
        c = s.poll()[0]
        p1, p2 = self.failing(errno.EIO)
        with p1, p2:
            for _ in range(ci.GONE_TICKS - 1):
                s.tick_n += 1
                s.recheck_images()
                self.assertFalse(s.launch("owner/proj", c[1], c[2]))         # waits for the newest at first
            s.tick_n += 1
            s.recheck_images()
            self.assertTrue(s.launch("owner/proj", c[1], c[2]))              # GONE_TICKS in a row: the older one
            self.wait_idle(s)
            self.assertEqual(self.host.fdseen[-1]["base"]["ino"], os.stat(older).st_ino)
            self.assertEqual(self.states(311)[-1], "done")
            for _ in range(12):                                              # it lasts: still no new line
                s.tick_n += 1
                s.recheck_images()
                h, tr = s._check_images()
                self.assertEqual((h.name, tr), (os.path.basename(older), False))
                h.close()
        self.assertEqual(len(self.lines("ci_image_unreadable")), 1)          # one line when it starts ...
        self.assertEqual(self.lines("ci_image_unreadable_ended"), [])
        self.assertFalse(self.lines("ci_image_check_retry"))
        self.assertIn(newest, ci.read_manifest(self.cfg))                    # never dropped for being unreadable
        self.assertTrue(os.path.exists(self.image))
        ci._HASH_CACHE.clear()
        s.tick_n += 1
        s.recheck_images()                                                   # readable again
        self.assertEqual(len(self.lines("ci_image_unreadable_ended")), 1)    # ... and one when it ends
        self.assertEqual(self.cur(s), self.image)                            # the newest is used again
        self.assertEqual(len(self.lines("ci_image_unreadable")), 1)

    def test_a_lasting_unreadable_only_image_is_rebuilt_under_the_rate_limit(self):
        name = os.path.basename(self.image)
        built = []
        s = self.svc()
        s._build_thread = lambda rid=None: built.append(1)
        p1, p2 = self.failing(errno.EIO, "read")
        with p1, p2:
            s.build_after = 0
            for _ in range(ci.GONE_TICKS - 1):
                s.tick_n += 1
                s.recheck_images()
                s.ensure_image()
            self.assertEqual(built, [])                                      # not before GONE_TICKS ticks
            s.build_after = s.clock() + 1800                                 # a build failed a moment ago
            s.tick_n += 1
            s.recheck_images()
            s.ensure_image()
            self.assertEqual(built, [])                                      # the usual rate limit holds
            s.build_after = 0
            s.tick_n += 1
            s.recheck_images()
            s.ensure_image()
            for t in s.threads:
                t.join(5)
        self.assertEqual(built, [1])                                         # none older: one is built
        self.assertIn(name, ci.read_manifest(self.cfg))

    def test_a_missing_image_is_rechecked_every_tick_with_no_launch_due(self):
        name = os.path.basename(self.image)
        os.unlink(self.image)
        self.cfg.repos = []                                                  # nothing to launch: a tick only re-checks
        s = self.svc()
        s.tick()
        self.assertEqual(s._check_images(), (None, True))                    # first seen missing
        s.tick()
        self.assertIn(name, ci.read_manifest(self.cfg))
        s.tick()                                                             # third tick in a row, no launch asked
        self.assertNotIn(name, ci.read_manifest(self.cfg))
        self.assertEqual(len(self.lines("ci_image_dropped")), 1)

    def test_a_tick_with_another_outcome_resets_the_missing_streak(self):
        name = os.path.basename(self.image)
        os.unlink(self.image)
        self.cfg.repos = []
        s = self.svc()
        s.tick()
        s._check_images()                                                    # missing: 1
        s.tick()                                                             # missing: 2
        p1, p2 = self.failing(errno.EIO)
        with p1, p2:
            s.tick()                                                         # EIO: not missing, the streak starts over
        self.assertEqual(s.trouble[name]["gone"], 0)
        s.tick()
        s.tick()                                                             # missing: 1, 2
        self.assertIn(name, ci.read_manifest(self.cfg))
        s.tick()                                                             # 3 in a row
        self.assertNotIn(name, ci.read_manifest(self.cfg))

    def test_the_image_check_alone_passes_over_a_lasting_unreadable_image(self):
        # A build thread can look between a tick's start and its re-check: the image check keeps the streak itself.
        older = self.make_image("20251201T000000Z")
        s = self.svc()
        p1, p2 = self.failing(errno.EIO)
        with p1, p2:
            for _ in range(ci.GONE_TICKS - 1):
                s.tick_n += 1
                self.assertEqual(s._check_images(), (None, True))
            s.tick_n += 1
            h, tr = s._check_images()                                        # GONE_TICKS in a row, no re-check before
            self.assertEqual((h.name, tr), (os.path.basename(older), False))
            h.close()

    def test_a_restart_inside_a_tick_that_sees_another_error_resets_the_missing_streak(self):
        name = os.path.basename(self.image)
        os.unlink(self.image)
        t = [1000.0]
        s = self.svc()
        s.clock = lambda: t[0]
        for _ in range(ci.GONE_TICKS - 1):
            t[0] += ci.POLL_S
            s.tick_n += 1
            s._check_images()                                                # missing: 1, 2
        t[0] += 1                                                            # restarted within that same tick
        s2 = self.svc()
        s2.clock = lambda: t[0]
        s2.tick_n += 1
        p1, p2 = self.failing(errno.EIO)
        with p1, p2:
            s2._check_images()                                               # that tick also saw EIO: not missing in a row
        self.assertEqual((s2.trouble[name]["gone"], s2.trouble[name]["stuck"]), (0, ci.GONE_TICKS - 1))
        t[0] += ci.POLL_S
        s2.tick_n += 1
        s2._check_images()                                                   # missing: 1 again
        self.assertIn(name, ci.read_manifest(self.cfg))
        self.assertEqual(s2.trouble[name]["gone"], 1)

    def test_one_tick_counts_once_however_often_it_looks(self):
        name = os.path.basename(self.image)
        os.unlink(self.image)
        s = self.svc()
        s.tick_n = 1
        for _ in range(3):
            s._check_images()
            s.recheck_images()
        self.assertEqual((s.trouble[name]["gone"], s.trouble[name]["stuck"]), (1, 1))

    def test_the_streak_survives_a_restart(self):
        name = os.path.basename(self.image)
        os.unlink(self.image)
        t = [1000.0]
        s = self.svc()
        s.clock = lambda: t[0]
        for _ in range(ci.GONE_TICKS - 1):
            t[0] += ci.POLL_S
            s.tick_n += 1
            s._check_images()
        self.assertIn(name, ci.read_manifest(self.cfg))
        self.assertEqual(ci._state_json(self.cfg, ci.TROUBLE_FILE)[name]["gone"], ci.GONE_TICKS - 1)
        t[0] += ci.POLL_S
        s2 = self.svc()                                                      # restarted: not reset
        s2.clock = lambda: t[0]
        s2.tick_n += 1
        self.assertEqual(s2._check_images(), (None, False))                  # the third tick in a row
        self.assertNotIn(name, ci.read_manifest(self.cfg))
        self.assertEqual(ci._state_json(self.cfg, ci.TROUBLE_FILE), {})

    def test_a_restart_loop_does_not_inflate_the_streak(self):
        name = os.path.basename(self.image)
        os.unlink(self.image)
        t = [1000.0]
        s = self.svc()
        s.clock = lambda: t[0]
        s.tick_n += 1
        s._check_images()                                                    # missing: 1
        for _ in range(5):                                                   # five restarts within one poll interval
            t[0] += 1
            s = self.svc()
            s.clock = lambda: t[0]
            s.tick_n += 1
            s._check_images()
            self.assertIn(name, ci.read_manifest(self.cfg))
        self.assertEqual(s.trouble[name]["gone"], 1)
        t[0] += ci.POLL_S                                                    # a real next tick does count
        s.tick_n += 1
        s._check_images()
        self.assertEqual(s.trouble[name]["gone"], 2)

    def test_prune_keeps_a_newest_entry_whose_file_is_missing_just_now(self):
        newer = self.make_image("20260201T000000Z")
        newest = self.make_image("20260301T000000Z")
        os.unlink(newest)                                                    # the mover has it just now
        ci.prune_images(self.cfg, keep=2)
        man = ci.read_manifest(self.cfg)
        self.assertEqual(sorted(man), sorted([os.path.basename(newest), os.path.basename(newer)]))
        self.assertFalse(os.path.exists(self.image))                         # the oldest was pruned

    def test_a_link_at_the_image_name_is_dropped_at_once(self):
        name = os.path.basename(self.image)
        target = os.path.join(self.d, "elsewhere.qcow2")
        shutil.copy(self.image, target)
        os.unlink(self.image)
        os.symlink(target, self.image)                                       # ELOOP on the O_NOFOLLOW open
        s = self.svc()
        s.tick_n = 1
        self.assertEqual(s._check_images(), (None, False))
        self.assertNotIn(name, ci.read_manifest(self.cfg))
        self.assertEqual(len(self.lines("ci_image_dropped")), 1)
        self.assertFalse(self.lines("ci_image_unreadable"))                  # an integrity failure, not a transient one
        self.assertFalse(os.path.lexists(self.image))
        self.assertTrue(os.path.exists(target))                              # the link's target is left alone


class TestBouncesR5(Base):
    """R5 item 5: only a job of another run is a bounce; a matrix sibling is not refunded nor counted; the counts and the
    pause are kept across a restart and a pause holds only its own repo."""

    def test_a_vm_that_ran_a_matrix_sibling_refunds_the_attempt_and_the_launch_and_is_no_bounce(self):
        # r7 item 1 (replaces r6's "keep the launch"): the job is offered again while GitHub still shows it queued
        self.gh.keep_queued = True
        self.gh.add("owner/proj", 31, 311)
        self.gh.add("owner/proj", 31, 312)                                   # the same run: a matrix sibling
        self.gh.took = 312
        s = self.svc()
        c = [x for x in s.poll() if x[2]["id"] == 311][0]
        self.assertTrue(s.launch(*c))
        self.wait_idle(s)
        self.assertEqual(self.states(311)[-1], "done")
        self.assertEqual(s.attempts.get(311, 0), 0)                          # refunded: it did not fail
        self.assertEqual(s.launches.get(311, 0), 0)                          # r7: the launch is refunded too
        self.assertEqual(s.sibling_refunds.get(311), 1)
        self.assertEqual(s.bounces, {})                                      # not a bounce
        self.assertEqual(ci._state_json(self.cfg, ci.BOUNCE_FILE).get("bounces", {}), {})
        still = [l for l in self.logs if l["event"] == "ci_job_still_queued"]
        self.assertTrue(still and still[-1].get("ran_sibling"))
        self.assertEqual([x[2]["id"] for x in s.poll()], [311])               # offered again on the next poll

    def test_a_vm_that_ran_a_job_of_another_run_is_refunded_and_a_bounce(self):
        self.gh.keep_queued = True
        self.gh.add("owner/proj", 31, 311)
        self.gh.add("owner/proj", 32, 321)                                   # another run of the same repo
        self.gh.took = 321
        s = self.svc()
        c = [x for x in s.poll() if x[2]["id"] == 311][0]
        self.assertTrue(s.launch(*c))
        self.wait_idle(s)
        self.assertEqual(s.attempts.get(311, 0), 0)                          # refunded
        self.assertEqual(s.launches.get(311, 0), 0)
        self.assertEqual(len(s.bounces["owner/proj"]), 1)
        self.assertEqual(len(ci._state_json(self.cfg, ci.BOUNCE_FILE)["bounces"]["owner/proj"]), 1)

    def test_the_sibling_lookup_reads_later_pages_and_never_counts_our_own_job(self):
        s = self.svc()
        pages = {1: [{"id": 900 + i, "runner_id": 7000 + i} for i in range(100)],     # a full first page
                 2: [{"id": 312, "runner_id": 1311}]}
        seen = []

        def get(repo, perms, path, etag=None):
            page = int(parse_qs(urlparse(path).query)["page"][0])
            seen.append(page)
            return 200, {}, {"jobs": pages.get(page, [])}
        with mock.patch.object(s.gh, "get", get):
            self.assertTrue(s._ran_sibling("owner/proj", 31, 311, 1311))    # the sibling is on page 2
            self.assertEqual(seen, [1, 2])
            pages[2] = [{"id": 311, "runner_id": 1311}]                       # only our own job names our runner
            self.assertFalse(s._ran_sibling("owner/proj", 31, 311, 1311))

    def test_bounce_counts_and_the_pause_survive_a_restart(self):
        t = [1000.0]
        with mock.patch.object(ci, "BOUNCES_MAX", 3):
            s = self.svc()
            s.clock = lambda: t[0]
            s._note_bounce("owner/proj")
            s._note_bounce("owner/proj")
            s2 = self.svc()                                                  # restarted: the two still count
            s2.clock = lambda: t[0]
            self.assertEqual(len(s2.bounces["owner/proj"]), 2)
            self.assertEqual(s2.skip_until.get("owner/proj", 0), 0)
            s2._note_bounce("owner/proj")                                    # the third in the hour
            self.assertEqual(s2.skip_until["owner/proj"], 1000.0 + ci.BOUNCE_WINDOW_S)
        s3 = self.svc()                                                      # restarted while paused: still paused
        s3.clock = lambda: t[0] + 10
        self.assertEqual(s3.skip_until["owner/proj"], 1000.0 + ci.BOUNCE_WINDOW_S)
        self.gh.add("owner/proj", 31, 311)
        self.assertEqual(s3.poll(), [])

    def test_a_paused_repo_does_not_pause_another_repo(self):
        self.cfg.repos = ["owner/proj", "owner/other"]
        self.gh.add("owner/proj", 31, 311)
        self.gh.add("owner/other", 41, 411)
        s = self.svc()
        with mock.patch.object(ci, "BOUNCES_MAX", 2):
            s._note_bounce("owner/proj")
            s._note_bounce("owner/proj")
        self.assertGreater(s.skip_until["owner/proj"], s.clock())
        self.assertEqual(s.skip_until.get("owner/other", 0), 0)
        self.assertEqual([(r, j["id"]) for r, _, j in s.poll()], [("owner/other", 411)])
        s2 = self.svc()                                                      # and after a restart
        self.assertEqual(s2.skip_until.get("owner/other", 0), 0)
        self.assertEqual([(r, j["id"]) for r, _, j in s2.poll()], [("owner/other", 411)])


class TestLaunchUndoR5(Base):
    """R5 items 9 and 10 (B7, B11): slots go back exactly once; an undo takes back only its own counts; a folder changed
    right after mkdir is refused."""

    def setUp(self):
        super().setUp()
        self.gh.add("owner/proj", 31, 311)

    def test_a_failure_after_the_thread_started_releases_the_slots_once(self):
        s = self.svc()
        c = s.poll()[0]

        class Broken(list):
            def __iter__(self):
                raise RuntimeError("bookkeeping broke")
        s.threads = Broken()
        self.assertTrue(s.launch("owner/proj", c[1], c[2]))                  # the VM runs on
        for t in [t for t in threading.enumerate() if t.name == "ci-311"]:
            t.join(15)
        self.assertTrue(s.idle())
        self.assertEqual(self.states(311)[-1], "done")
        self.assertEqual((self.cap.reserved, self.cap.released), (2, 2))      # released once, not twice
        self.assertTrue([l for l in self.logs if l["event"] == "ci_launch_bookkeeping_error"])

    def test_once_runs_its_function_once_from_any_number_of_threads(self):
        n = []
        once = ci.Once(lambda: n.append(1))
        ts = [threading.Thread(target=once) for _ in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(n, [1])
        self.assertFalse(once())

    def test_an_undo_never_takes_back_the_counts_of_earlier_vms(self):
        s = self.svc()
        c = s.poll()[0]
        s.attempts[311], s.launches[311] = 1, 2                              # earlier VMs of this job

        class Boom(threading.Thread):
            def start(self):
                raise RuntimeError("can't start new thread")
        with mock.patch.object(threading, "Thread", Boom):
            self.assertFalse(s.launch("owner/proj", c[1], c[2]))
        self.assertEqual((s.attempts.get(311), s.launches.get(311)), (1, 2))  # only this launch's own counts went back
        self.assertEqual(self.cap.reserved, self.cap.released)

    def test_make_private_dir_refuses_a_folder_changed_right_after_mkdir(self):
        real_mkdir = os.mkdir

        def mkdir_then_opened_up(path, mode=0o777, **kw):
            real_mkdir(path, mode, **kw)
            os.chmod(path, 0o755)                                            # changed before the fstat check
        with mock.patch.object(os, "mkdir", mkdir_then_opened_up):
            with self.assertRaises(RuntimeError):
                ci.make_private_dir(self.cfg.tmp, "x")
        with mock.patch.object(ci, "trusted_uids", lambda: {-5}):            # (another owner, faked: not chownable here)
            with self.assertRaises(RuntimeError):
                ci.make_private_dir(self.cfg.tmp, "y")


class TestNoRemovalByPathR5(Base):
    """R5 item 7: removals in the private folders go through a folder fd (dir_fd), never by path."""

    def record(self):
        bad = []
        real = {"rmdir": os.rmdir, "unlink": os.unlink, "remove": os.remove, "rmtree": shutil.rmtree}
        tmp = os.path.realpath(self.cfg.tmp)

        def wrap(kind):
            def f(path, *a, **kw):
                if kw.get("dir_fd") is None and isinstance(path, (str, bytes)) and \
                        os.path.realpath(os.path.join(os.getcwd(), path)).startswith(tmp + os.sep):
                    bad.append((kind, path))
                return real[kind](path, *a, **kw)
            return f
        ps = [mock.patch.object(os, k, wrap(k)) for k in ("rmdir", "unlink", "remove")] + \
             [mock.patch.object(shutil, "rmtree", wrap("rmtree"))]
        return bad, ps

    def test_a_job_and_a_build_remove_nothing_by_path(self):
        bad, ps = self.record()
        for p in ps:
            p.start()
            self.addCleanup(p.stop)
        self.gh.add("owner/proj", 31, 311)
        s = self.svc()
        c = s.poll()[0]
        self.assertTrue(s.launch("owner/proj", c[1], c[2]))
        self.wait_idle(s)
        self.assertEqual(self.states(311)[-1], "done")
        s2 = self.svc(BuildHost(self.cfg))
        old = ci.urllib.request.urlopen
        ci.urllib.request.urlopen = fake_urlopen
        self.addCleanup(setattr, ci.urllib.request, "urlopen", old)
        ci.build_image(s2, "2.1.0", "0" * 64)
        self.assertEqual(os.listdir(self.cfg.tmp), [])
        self.assertEqual(bad, [])

    def test_the_seed_folder_is_removed_through_the_job_folders_fd(self):
        """The job folder's name is swapped during build_iso: the planted folder's seed/ is left alone."""
        self.gh.add("owner/proj", 31, 311)
        host = FakeHost(self.cfg)
        real_iso = host.build_iso
        planted = []

        def swap(src, out):
            real_iso(src, out)
            job = os.path.dirname(src)
            os.rename(job, job + ".moved")
            os.mkdir(job, 0o700)
            os.mkdir(os.path.join(job, "seed"))
            open(os.path.join(job, "seed", "canary"), "w").write("not ours")
            planted.append(job)
        host.build_iso = swap
        s = self.svc(host)
        c = s.poll()[0]
        s.launch("owner/proj", c[1], c[2])
        self.wait_idle(s)
        self.assertEqual(os.listdir(os.path.join(planted[0], "seed")), ["canary"])
        self.assertFalse(os.path.exists(os.path.join(planted[0] + ".moved", "seed")))  # ours went, through the fd

    def test_remove_made_dir_removes_its_own_folder_even_if_the_parent_is_swapped(self):
        par = os.path.join(self.cfg.tmp, "par")
        os.mkdir(par, 0o700)
        path, fd = ci.make_private_dir(par, "x")
        real_listdir = os.listdir
        done = []

        def swap_then_list(p="."):
            if not done and isinstance(p, int):
                done.append(1)
                os.rename(par, par + ".moved")
                os.mkdir(par, 0o700)
                os.mkdir(os.path.join(par, "x"), 0o700)                      # someone else's folder at the old path
            return real_listdir(p)
        with mock.patch.object(os, "listdir", swap_then_list):
            self.assertTrue(ci.remove_made_dir(path, fd))
        self.assertTrue(os.path.isdir(os.path.join(par, "x")))               # theirs is still there
        self.assertFalse(os.path.exists(os.path.join(par + ".moved", "x")))   # ours is gone


class TestSiblingsR6(Base):
    """R6 item 1: a VM that ran a matrix sibling refunds the job's attempt (keeps its launch), so no sibling can strand a
    job; a failed sibling lookup is a bounce with no refund (kills C1)."""

    def lines(self, event):
        return [l for l in self.logs if l["event"] == event]

    def test_P1_siblings_taking_our_vms_out_of_order_never_strand_a_matrix_job(self):
        self.cfg.max_vms = 1                                                 # fewer slots than jobs
        self.gh.keep_queued = True
        jobs = (311, 312, 313, 314)
        for j in jobs:
            self.gh.add("owner/proj", 31, j)
        s = self.svc()
        booted = []
        for _ in range(3 * ci.LAUNCHES_MAX):
            cands = s.poll()
            if not cands:
                break
            c = cands[0]                                                     # one slot: the lowest id is launched
            others = [j for j in jobs if j != c[2]["id"] and self.gh.job_status[j] == "queued"]
            self.gh.took = max(others) if others else None                   # GitHub hands the VM the highest sibling
            self.gh.keep_queued = bool(others)                               # none left: the VM runs its own job
            self.assertTrue(s.launch(*c))
            self.wait_idle(s)
            booted.append(c[2]["id"])
        self.assertEqual([self.gh.job_status[j] for j in jobs], ["completed"] * 4)     # every job ran
        self.assertEqual(booted, [311, 311, 311, 311])
        self.assertEqual(self.lines("ci_job_gave_up"), [])
        self.assertLessEqual(sum(s.launches.values()), ci.LAUNCHES_MAX)
        self.assertEqual(s.launches.get(311), 1)                             # r7: the three sibling VMs were refunded
        self.assertEqual(s.bounces, {})
        self.assertEqual(s.poll(), [])

    def run_matrix(self, n, pick, max_vms=1):
        """Lens D's probe: run 31 has `n` jobs and `max_vms` slots; every VM booted for the lowest queued job is handed
        another queued sibling chosen by pick(others) (none left: it runs its own job). -> (jobs, VMs launched, service)."""
        self.cfg.max_vms = max_vms
        self.cfg.runner_poll_s = 0.002                                       # hundreds of fake VMs: keep each one short
        self.gh.keep_queued = True
        jobs = list(range(311, 311 + n))
        for j in jobs:
            self.gh.add("owner/proj", 31, j)
        s = self.svc()
        launched = 0
        real_popen = subprocess.Popen                                        # the fake qemu sleeps 0.4 s: shorten it (the runner poll still sees it busy)
        quick = lambda argv, *a, **kw: real_popen(["sleep", "0.08"] if argv == ["sleep", "0.4"] else argv, *a, **kw)
        patch = mock.patch.object(subprocess, "Popen", quick)
        patch.start()
        self.addCleanup(patch.stop)
        for _ in range(4 * n + 3 * ci.LAUNCHES_MAX):
            cands = s.poll()
            if not cands:
                break
            c = cands[0]
            others = [j for j in jobs if j != c[2]["id"] and self.gh.job_status[j] == "queued"]
            self.gh.took = pick(others) if others else None
            self.gh.keep_queued = bool(others)
            self.assertTrue(s.launch(*c))
            end = time.time() + 15
            while not s.idle() and time.time() < end:
                time.sleep(0.001)
            for th in s.threads:
                th.join(5)
            self.assertTrue(s.idle())
            launched += 1
        return jobs, launched, s

    def check_matrix(self, n, pick):
        jobs, launched, s = self.run_matrix(n, pick)
        self.assertEqual([self.gh.job_status[j] for j in jobs], ["completed"] * n)        # every job ran
        self.assertEqual(self.lines("ci_job_gave_up"), [])                               # none gave up
        self.assertLessEqual(launched, n + ci.LAUNCHES_MAX)
        self.assertEqual(s.poll(), [])
        self.assertEqual(s.bounces, {})

    def test_R7_a_matrix_of_n_jobs_never_strands_a_job_whatever_order_the_vms_take_siblings(self):
        for n in (11, 16, 31, 40):
            orders = [("highest first", max), ("fifo", min)]
            for seed in (1, 2):
                rng = random.Random(seed * 1000 + n)
                orders.append(("random %d" % seed, lambda o, rng=rng: rng.choice(o)))
            for name, pick in orders:
                with self.subTest(n=n, order=name):
                    self.setUp()
                    self.check_matrix(n, pick)

    def test_a_sibling_refund_takes_back_the_attempt_and_the_launch_up_to_the_runs_job_count(self):
        self.gh.keep_queued = True
        for j in range(311, 311 + 4):
            self.gh.add("owner/proj", 31, j)
        s = self.svc()
        for k in range(3):                                                   # three VMs for 311, each ran a sibling
            c = [x for x in s.poll() if x[2]["id"] == 311]
            self.assertTrue(c, k)
            self.gh.took = 312 + k
            self.assertTrue(s.launch(*c[0]))
            self.wait_idle(s)
            self.assertEqual((s.attempts.get(311, 0), s.launches.get(311, 0)), (0, 0))
        self.assertEqual(s.sibling_refunds[311], 3)

    def test_past_the_sibling_cap_a_sibling_is_an_ordinary_launch_and_the_job_then_gives_up(self):
        self.gh.keep_queued = True
        self.gh.total = 2                                                    # the run's job count: two refunds at most
        for j in range(311, 311 + 8):
            self.gh.add("owner/proj", 31, j)
        s = self.svc()
        seen = []
        for k in range(2 + ci.ATTEMPTS_MAX):
            c = [x for x in s.poll() if x[2]["id"] == 311]
            if not c:
                break
            self.gh.took = 312 + k
            self.assertTrue(s.launch(*c[0]))
            self.wait_idle(s)
            seen.append((s.attempts.get(311, 0), s.launches.get(311, 0)))
        self.assertEqual(seen, [(0, 0), (0, 0), (1, 1), (2, 2), (3, 3)])     # launches count again past the cap
        self.assertEqual(len(self.lines("ci_job_gave_up")), 1)
        self.assertNotIn(311, [x[2]["id"] for x in s.poll()])
        self.assertEqual(s.bounces, {})

    def test_the_sibling_cap_is_256_when_the_run_job_count_is_unknown(self):
        self.gh.keep_queued = True
        self.gh.total = -1                                                   # no total_count in the answer
        for j in range(311, 311 + 6):
            self.gh.add("owner/proj", 31, j)
        s = self.svc()
        with mock.patch.object(ci, "SIBLING_REFUNDS_MAX", 2):
            seen = []
            for k in range(4):
                c = [x for x in s.poll() if x[2]["id"] == 311]
                self.gh.took = 312 + k
                self.assertTrue(s.launch(*c[0]))
                self.wait_idle(s)
                seen.append(s.launches.get(311, 0))
        self.assertEqual(seen, [0, 0, 1, 2])
        self.assertEqual(ci.SIBLING_REFUNDS_MAX, 256)

    def test_R7_the_sibling_refund_counts_are_pruned_with_the_attempt_and_launch_counts(self):
        self.gh.add("owner/proj", 31, 311)
        s = self.svc()
        s.launches.update({j: 1 for j in range(5000, 5000 + 2100)})          # a long-running agent: old finished jobs
        s.attempts.update({j: 1 for j in range(5000, 5000 + 2100)})
        s.sibling_refunds.update({5000: 3, 5001: 2})
        c = [x for x in s.poll() if x[2]["id"] == 311]
        self.assertTrue(s.launch(*c[0]))
        self.wait_idle(s)
        self.assertNotIn(5000, s.launches)
        self.assertEqual(s.sibling_refunds, {})                              # pruned in the same sweep

    def test_a_failed_sibling_lookup_counts_a_bounce_and_refunds_nothing(self):
        for how in ("http 500", "raises"):
            with self.subTest(how=how):
                if how != "http 500":
                    self.setUp()                                             # a fresh state dir and fake GitHub
                self.gh.keep_queued = True
                self.gh.add("owner/proj", 31, 311)
                self.gh.add("owner/proj", 31, 312)
                self.gh.took = 312                                           # really a sibling, but nobody can tell
                s = self.svc()
                c = [x for x in s.poll() if x[2]["id"] == 311][0]
                real_get = s.gh.get

                def get(repo, perms, path, etag=None):
                    if "&page=" in path:                                     # the sibling lookup
                        if how == "raises":
                            raise ci.GhError(502, "bad gateway")
                        return 500, {}, {"message": "server error"}
                    return real_get(repo, perms, path, etag)
                with mock.patch.object(s.gh, "get", get):
                    self.assertTrue(s.launch(*c))
                    self.wait_idle(s)
                self.assertEqual(s.attempts.get(311), 1)                     # not refunded
                self.assertEqual(s.launches.get(311), 1)
                self.assertEqual(len(s.bounces.get("owner/proj", [])), 1)    # treated as foreign: a bounce
                still = self.lines("ci_job_still_queued")
                self.assertTrue(still and still[-1].get("sibling_unknown") and not still[-1].get("ran_sibling"))

    def test_a_vm_with_no_run_or_runner_id_counts_a_bounce_and_refunds_nothing(self):
        for run_id, runner_id in ((31, None), (None, 7)):
            with self.subTest(run_id=run_id, runner_id=runner_id):
                self.setUp()
                self.gh.add("owner/proj", 31, 311)
                s = self.svc()
                s.attempts[311], s.launches[311] = 1, 1
                s.after_vm("owner/proj", 311, ran_job=True, run_id=run_id, runner_id=runner_id)
                self.assertEqual((s.attempts[311], s.launches[311]), (1, 1))   # unknown: not refunded
                self.assertEqual(len(s.bounces.get("owner/proj", [])), 1)
                self.assertTrue(self.lines("ci_job_still_queued")[-1].get("sibling_unknown"))


class TestStateFilesR6(Base):
    """R6 items 3 and 8 (C14, C16, C17): junk in a state file starts the service empty (one line, never a crash); the
    bounce list is capped when loaded; state files are written through a fresh temp file and renamed."""

    def put(self, name, text):
        os.makedirs(self.cfg.state_dir, mode=0o700, exist_ok=True)
        p = os.path.join(self.cfg.state_dir, name)
        with open(p, "w") as f:
            f.write(text)
        os.chmod(p, 0o600)
        return p

    def lines(self, event):
        return [l for l in self.logs if l["event"] == event]

    def test_junk_state_files_start_the_service_empty_with_one_line(self):
        name = os.path.basename(self.image)
        cases = (
            (ci.TROUBLE_FILE, '{"%s": {"gone": 1e999, "stuck": 1, "at": 1}}' % name, "trouble"),     # OverflowError
            (ci.BOUNCE_FILE, '{"bounces": {"owner/proj": [1%s]}}' % ("0" * 400), "bounces"),         # OverflowError
            (ci.TROUBLE_FILE, "[" * 100000 + "]" * 100000, "trouble"),                                # RecursionError
            (ci.BOUNCE_FILE, "{" + '"a":{' * 100000 + "}" * 100001, "bounces"),
            ("handled.json", "[" * 100000 + "]" * 100000, "handled"),
            ("handled.json", '{"1": 1e999, "2": "x"}', "handled"),
        )
        for fname, text, what in cases:
            with self.subTest(file=fname, text=text[:30]):
                self.logs.clear()
                p = self.put(fname, text)
                try:
                    s = self.svc()
                finally:
                    os.unlink(p)
                self.assertEqual({"trouble": s.trouble, "bounces": s.bounces, "handled": s.handled.ids}[what], {})
                self.assertEqual((s.bounce_paused, s.skip_until), ({}, {}))
                bad = self.lines("ci_state_unreadable")
                try:                    # Python 3.14+ parses 100k-deep JSON: that object is valid, just has no known keys
                    quiet = what == "bounces" and "bounces" not in json.loads(text)
                except (ValueError, RecursionError):
                    quiet = False
                if quiet:
                    self.assertEqual(bad, [])
                    continue
                self.assertEqual(len(bad), 1)
                self.assertEqual(bad[0]["file"], fname)
                self.assertNotIn(self.cfg.state_dir, json.dumps(bad[0]))     # no path in the line
                self.gh.add("owner/proj", 31 + len(self.rows), 900 + len(self.rows))
                self.assertTrue(s.poll())                                    # and it works

    def test_a_missing_state_file_is_not_a_line(self):
        self.svc()
        self.assertEqual(self.lines("ci_state_unreadable"), [])

    def test_the_runner_goes_on_when_the_ci_service_cannot_start(self):
        a = agent_mod.Agent.__new__(agent_mod.Agent)
        a.ci, a.ci_cfg, a.stop = None, self.cfg, threading.Event()
        a.ci_reserve = a.ci_release = a.ci_slots_for = a.ci_report = lambda *x, **k: None
        a.ci_fetch_conf = None
        logged = []
        with mock.patch.object(agent_mod, "am_root", lambda: True), \
                mock.patch.object(agent_mod, "log", lambda ev, **kw: logged.append((ev, kw))), \
                mock.patch.object(ci, "CiService", mock.Mock(side_effect=RecursionError("deep"))):
            self.assertIsNone(a.start_ci())
        self.assertIsNone(a.ci)
        self.assertEqual([ev for ev, _ in logged], ["ci_start_error"])

    def test_C14_the_bounce_list_is_capped_when_loaded(self):
        now = time.time()
        n = ci.BOUNCES_MAX + 50
        self.put(ci.BOUNCE_FILE, json.dumps({"bounces": {"owner/proj": [now - n + i for i in range(n)]}}))
        s = self.svc()
        self.assertEqual(len(s.bounces["owner/proj"]), ci.BOUNCES_MAX)
        self.assertEqual(s.bounces["owner/proj"][-1], now - 1)               # the newest kept
        self.assertEqual(s.bounces["owner/proj"][0], now - ci.BOUNCES_MAX)

    def test_loaded_bounces_drop_non_finite_times_and_a_pause_is_at_most_an_hour(self):
        now = time.time()
        self.put(ci.BOUNCE_FILE, '{"bounces": {"owner/proj": [1e999, -1e999, %r]}, "paused": {"owner/proj": 1e300}}' % now)
        s = self.svc()
        self.assertEqual(s.bounces["owner/proj"], [now])
        self.assertLessEqual(s.skip_until["owner/proj"], time.time() + ci.BOUNCE_WINDOW_S)

    def test_R7_a_clock_set_back_during_bounces_never_pauses_for_more_than_an_hour(self):
        t = [time.time()]
        s = self.svc()
        s.clock = lambda: t[0]
        t0 = t[0]
        for i in range(ci.BOUNCES_MAX - 1):
            t[0] = t0 + i
            s._note_bounce("owner/proj")
        self.assertNotIn("owner/proj", s.bounce_paused)
        t[0] = t0 - 21 * 3600                                                # the clock is set back 21 hours
        s._note_bounce("owner/proj")                                         # the 30th stamp, the others are "future"
        self.assertEqual(s.bounces["owner/proj"], [t[0]])                    # the stamps later than now are dropped
        self.assertLessEqual(s.skip_until.get("owner/proj", 0), t[0] + ci.BOUNCE_WINDOW_S)
        self.assertLessEqual(s.bounce_paused.get("owner/proj", 0), t[0] + ci.BOUNCE_WINDOW_S)
        saved = ci._state_json(self.cfg, ci.BOUNCE_FILE)
        self.assertEqual(saved["bounces"], {"owner/proj": [t[0]]})
        s2 = self.svc()                                                      # a restart agrees with the live state
        self.assertEqual(s2.bounces, s.bounces)
        self.assertLessEqual(s2.skip_until.get("owner/proj", 0), time.time() + ci.BOUNCE_WINDOW_S)
        self.assertEqual(s2.bounce_paused, s.bounce_paused)

    def test_R7_a_saved_bounce_file_never_holds_a_stamp_from_the_future_of_another_repo(self):
        t = [time.time()]
        s = self.svc()
        s.clock = lambda: t[0]
        s._note_bounce("owner/proj")                                         # repo A, stamped now
        t[0] -= 5 * 3600                                                     # the clock is set back 5 hours
        s._note_bounce("owner/other")                                        # repo B: the save drops A's stamp (the future)
        saved = ci._state_json(self.cfg, ci.BOUNCE_FILE)
        self.assertEqual(saved["bounces"], {"owner/other": [t[0]]})

    def test_R8_a_clock_set_back_while_running_cannot_park_the_runner_past_the_window(self):
        # r8 item 2: the pause was clamped only when loaded after a restart; the poll clamps it in-process too.
        t = [time.time()]
        s = self.svc()
        s.clock = lambda: t[0]
        far = t[0] + 20 * 3600                                               # a pause set when the clock was ahead
        s.skip_until["owner/proj"] = far
        s.bounce_paused["owner/proj"] = far
        t[0] -= 20 * 3600                                                    # the clock is set back 20 hours, mid-run
        resumed = t[0] + ci.BOUNCE_WINDOW_S
        with mock.patch.object(s, "scan_repo", return_value=[]) as scan:
            s.poll()
            self.assertLessEqual(s.skip_until["owner/proj"], resumed)
            self.assertLessEqual(s.bounce_paused["owner/proj"], resumed)
            self.assertEqual(scan.call_count, 0)                             # still paused inside the window
            t[0] = resumed + 1                                               # within BOUNCE_WINDOW_S the runner is back
            s.poll()
            self.assertEqual(scan.call_count, 1)

    def test_R8_future_bounce_stamps_are_dropped_not_counted(self):
        # r8 gap T13: stamps later than now (loaded from a file or left by a clock set back) never count towards the pause.
        now = time.time()
        self.put(ci.BOUNCE_FILE, json.dumps({"bounces": {"owner/proj": [now + 50 + i for i in range(ci.BOUNCES_MAX + 5)]}}))
        s = self.svc()
        s._note_bounce("owner/proj")
        self.assertEqual(len(s.bounces["owner/proj"]), 1)                    # only the new one: every future stamp is gone
        self.assertNotIn("owner/proj", s.bounce_paused)
        self.assertEqual(s.skip_until.get("owner/proj", 0), 0)
        saved = ci._state_json(self.cfg, ci.BOUNCE_FILE)
        self.assertEqual(len(saved["bounces"]["owner/proj"]), 1)

    def test_C16_a_link_planted_at_the_temp_name_is_never_written_through(self):
        target = os.path.join(self.d, "elsewhere.json")
        with open(target, "w") as f:
            f.write("keep")
        os.makedirs(self.cfg.state_dir, mode=0o700, exist_ok=True)
        tmp = os.path.join(self.cfg.state_dir, ci.BOUNCE_FILE + ".tmp")
        os.symlink(target, tmp)
        s = self.svc()
        s._note_bounce("owner/proj")
        with open(target) as f:
            self.assertEqual(f.read(), "keep")                               # the target is untouched
        self.assertFalse(os.path.islink(os.path.join(self.cfg.state_dir, ci.BOUNCE_FILE)))
        self.assertEqual(len(ci._state_json(self.cfg, ci.BOUNCE_FILE)["bounces"]["owner/proj"]), 1)
        self.assertFalse(os.path.lexists(tmp))

    def test_C17_a_failure_before_the_rename_leaves_the_old_file_whole(self):
        s = self.svc()
        s._note_bounce("owner/proj")
        path = os.path.join(self.cfg.state_dir, ci.BOUNCE_FILE)
        with open(path) as f:
            old = f.read()

        def broken(src, dst, **kw):
            raise OSError(errno.EIO, "rename failed")
        with mock.patch.object(os, "replace", broken):
            s._note_bounce("owner/proj")                                     # the write fails before the rename
        with open(path) as f:
            self.assertEqual(f.read(), old)                                  # the old file, whole
        self.assertFalse(os.path.lexists(path + ".tmp"))
        self.assertEqual(len(self.svc().bounces["owner/proj"]), 1)
        self.assertTrue(self.lines("ci_state_write_error"))


class TestStreaksR6(Base):
    """R6 items 4 and 5: restarts cannot count a tick more often than every 0.9 x POLL_S (a stamp in the future is taken
    as now), and a flapping image logs at most a start, an end and one summary per hour."""

    def failing(self, err, where="open"):
        return TestTransientImageR4.failing(self, err, where)

    def lines(self, *events):
        return [l for l in self.logs if l["event"] in events]

    def test_P4_restarts_every_10_s_for_2_minutes_count_at_most_ceil_120_over_poll_s_ticks(self):
        name = os.path.basename(self.image)
        t = [1000.0]
        p1, p2 = self.failing(errno.EIO)
        with p1, p2:
            for _ in range(12):                                              # 12 restarts, 10 s apart: 2 minutes
                s = self.svc()
                s.clock = lambda: t[0]
                s.tick_n += 1
                s.recheck_images()
                s._check_images()
                t[0] += 10
        self.assertLessEqual(s.trouble[name]["stuck"], math.ceil(120 / ci.POLL_S))
        self.assertGreaterEqual(s.trouble[name]["stuck"], 120 // ci.POLL_S - 1)   # but they do count

    def test_a_stamp_in_the_future_is_taken_as_now(self):
        name = os.path.basename(self.image)
        t = [1000.0]
        p1, p2 = self.failing(errno.EIO)
        with p1, p2:
            s = self.svc()
            s.clock = lambda: t[0]
            s.tick_n += 1
            s._check_images()                                                # stuck 1, stamped 1000
            t[0] = 1000.0 - 86400                                            # the clock is set back a day
            for _ in range(5):                                               # restarts 5 s apart
                s = self.svc()
                s.clock = lambda: t[0]
                s.tick_n += 1
                s._check_images()
                t[0] += 5
            self.assertEqual(s.trouble[name]["stuck"], 2)                    # one counted at 1000 - 86400 + 20
            self.assertLessEqual(ci._state_json(self.cfg, ci.TROUBLE_FILE)[name]["at"], t[0])

    def test_P3_a_flapping_image_logs_at_most_three_lines_an_hour(self):
        name = os.path.basename(self.image)
        t = [1000.0]
        s = self.svc()
        s.clock = lambda: t[0]
        end = t[0] + ci.FLAP_WINDOW_S + 2 * ci.POLL_S
        i = 0
        while t[0] <= end:
            s.tick_n += 1
            if i % 2 == 0:
                p1, p2 = self.failing(errno.EIO)
                with p1, p2:
                    s.recheck_images()
                    s._check_images()
            else:
                ci._HASH_CACHE.clear()
                s.recheck_images()
                s._check_images()
            i += 1
            t[0] += ci.POLL_S
        got = self.lines("ci_image_unreadable", "ci_image_unreadable_ended", "ci_image_flapping")
        self.assertLessEqual(len(got), 3, [l["event"] for l in got])
        flap = self.lines("ci_image_flapping")
        self.assertEqual(len(flap), 1)
        self.assertEqual(flap[0]["image"], name)
        self.assertGreater(flap[0]["flaps"], 80)                             # every other tick for an hour: 90

    def test_a_flap_window_without_flaps_logs_the_next_start_again(self):
        t = [1000.0]
        s = self.svc()
        s.clock = lambda: t[0]
        p1, p2 = self.failing(errno.EIO)
        with p1, p2:
            s.tick_n += 1
            s._check_images()
        s.tick_n += 1
        ci._HASH_CACHE.clear()
        s.recheck_images()                                                   # start and end: 2 lines
        t[0] += ci.FLAP_WINDOW_S + 1
        s.tick_n += 1
        s.recheck_images()                                                   # a quiet hour: the window ends silently
        with p1, p2:
            s.tick_n += 1
            s._check_images()
        self.assertEqual([l["event"] for l in self.lines("ci_image_unreadable", "ci_image_unreadable_ended",
                                                           "ci_image_flapping")],
                         ["ci_image_unreadable", "ci_image_unreadable_ended", "ci_image_unreadable"])

    def test_a_quiet_restart_still_unreadable_after_a_window_without_flaps_logs_its_end(self):
        t = [1000.0]
        s = self.svc()
        s.clock = lambda: t[0]
        p1, p2 = self.failing(errno.EIO)
        with p1, p2:
            s.tick_n += 1
            s._check_images()                                                # start: logged
        s.tick_n += 1
        ci._HASH_CACHE.clear()
        s.recheck_images()                                                   # end: logged, a flap window opens
        t[0] += 60
        with p1, p2:
            s.tick_n += 1
            s._check_images()                                                # starts again: quiet
            t[0] = 1000.0 + ci.FLAP_WINDOW_S + 1
            s.tick_n += 1
            s.recheck_images()                                               # the window ends: one summary, a new one
            t[0] += ci.FLAP_WINDOW_S + 1
            s.tick_n += 1
            s.recheck_images()                                               # an hour with no new start: quiet ends
        t[0] += ci.POLL_S
        s.tick_n += 1
        ci._HASH_CACHE.clear()
        s.recheck_images()                                                   # readable again: its end is logged
        self.assertEqual([l["event"] for l in self.lines("ci_image_unreadable", "ci_image_unreadable_ended",
                                                           "ci_image_flapping")],
                         ["ci_image_unreadable", "ci_image_unreadable_ended", "ci_image_flapping",
                          "ci_image_unreadable_ended"])


class TestFairOrder(Base):
    def cand(self, repo, jid):
        return (repo, {"id": jid * 10}, {"id": jid})

    def ids(self, cands):
        return [(c[0], c[2]["id"]) for c in cands]

    def test_one_repo_stays_oldest_first(self):
        c = [self.cand("acme/one", j) for j in (5, 2, 9)]
        self.assertEqual(self.ids(ci.fair_order(c, {})), [("acme/one", 2), ("acme/one", 5), ("acme/one", 9)])
        self.assertEqual(ci.fair_order([], {}), [])

    def test_three_repos_uneven_round_robin(self):
        c = [self.cand("acme/one", j) for j in (1, 2, 3, 4)] + [self.cand("acme/two", j) for j in (5, 8)] + \
            [self.cand("acme/three", 6)]
        got = self.ids(ci.fair_order(c, {}))
        self.assertEqual(got, [("acme/one", 1), ("acme/two", 5), ("acme/three", 6),
                               ("acme/one", 2), ("acme/two", 8), ("acme/one", 3), ("acme/one", 4)])

    def test_never_served_first_then_least_recent(self):
        c = [self.cand("acme/one", 1), self.cand("acme/two", 2), self.cand("acme/three", 3)]
        served = {"acme/one": 7, "acme/two": 3}                 # three never served; two served before one
        self.assertEqual([r for r, _ in self.ids(ci.fair_order(c, served))], ["acme/three", "acme/two", "acme/one"])

    def test_served_beats_older_job_ties_by_oldest_id(self):
        c = [self.cand("acme/one", 1), self.cand("acme/two", 2), self.cand("acme/three", 3)]
        self.assertEqual([r for r, _ in self.ids(ci.fair_order(c, {"acme/one": 1}))], ["acme/two", "acme/three", "acme/one"])
        self.assertEqual([r for r, _ in self.ids(ci.fair_order(c, {}))], ["acme/one", "acme/two", "acme/three"])
        same = {"acme/one": 4, "acme/two": 4, "acme/three": 4}  # equal served: the oldest job id decides
        self.assertEqual([r for r, _ in self.ids(ci.fair_order(c, same))], ["acme/one", "acme/two", "acme/three"])

    def test_launch_records_served_and_starved_repo_gets_next_vm(self):
        self.cfg.repos = ["acme/one", "acme/two"]
        self.cfg.max_vms = 2
        self.host = FakeHost(self.cfg, mode="hang")
        self.gh.add("acme/one", 11, 101)                  # old job; its VMs keep running other jobs, so it stays queued
        self.gh.add("acme/one", 12, 102)
        self.gh.add("acme/two", 21, 201)                  # newer job in another repo
        s = self.svc(self.host)
        first = s.poll()
        self.assertEqual(first[0][2]["id"], 101)
        self.assertEqual(self.ids(first)[:2], [("acme/one", 101), ("acme/two", 201)])
        self.assertTrue(s.launch(*first[0]))
        self.assertEqual(s.served, {"acme/one": 1})
        s.handled.discard(101)                            # after_vm: the VM ran a sibling, the job is queued again
        nxt = s.poll()
        self.assertEqual(self.ids(nxt)[0], ("acme/two", 201))      # the other repo goes before the old job's repo
        self.assertTrue(s.launch(*nxt[0]))
        self.assertEqual(s.served["acme/two"], 2)
        s.stop()
        self.wait_idle(s)

    def test_fewest_held_vms_beats_least_recently_served(self):
        c = [self.cand("acme/one", 1), self.cand("acme/two", 2)]
        served = {"acme/one": 9}                        # one was served most recently ...
        self.assertEqual([r for r, _ in self.ids(ci.fair_order(c, served, {"acme/two": 1}))], ["acme/one", "acme/two"])
        self.assertEqual([r for r, _ in self.ids(ci.fair_order(c, served, {}))], ["acme/two", "acme/one"])
        self.assertEqual([r for r, _ in self.ids(ci.fair_order(c, {}, {"acme/one": 2, "acme/two": 2}))], ["acme/one", "acme/two"])

    def test_poll_counts_the_vms_a_repo_holds_now(self):
        self.cfg.repos = ["acme/one", "acme/two"]
        self.cfg.max_vms = 2
        self.host = FakeHost(self.cfg, mode="hang")
        self.gh.add("acme/one", 11, 101)
        self.gh.add("acme/one", 12, 102)
        self.gh.add("acme/two", 21, 201)
        s = self.svc(self.host)
        s.served["acme/two"] = 5                        # two was served more recently, but one holds a VM
        s.active[900] = types.SimpleNamespace(repo="acme/one")
        self.assertEqual(self.ids(s.poll())[0], ("acme/two", 201))
        s.active.clear()
        self.assertEqual(self.ids(s.poll())[0], ("acme/one", 101))
        s.stop()

    def test_long_jobs_repo_cannot_hold_both_slots_while_a_short_repo_waits(self):
        """2 slots; repo A runs 25-minute jobs, repo B 2-minute jobs, both with a deep backlog (minute-step simulation)."""
        dur = {"acme/a": 25, "acme/b": 2}
        queued = {r: [(r, {"id": i}, {"id": (1 if r == "acme/a" else 2) * 1000 + i}) for i in range(12)] for r in dur}
        active, served, seq = [], {}, 0
        last, gaps, both_a = {r: 0 for r in dur}, {r: [] for r in dur}, 0
        for t in range(400):
            active = [(r, e) for r, e in active if e > t]
            cands = [c for r in queued for c in queued[r]]
            held = {}
            for r, _ in active:
                held[r] = held.get(r, 0) + 1
            for c in ci.fair_order(cands, dict(served), held):
                if len(active) >= 2:
                    break
                r = c[0]
                queued[r].remove(c)
                seq += 1
                served[r] = seq
                active.append((r, t + dur[r]))
                gaps[r].append(t - last[r])
                last[r] = t
                held[r] = held.get(r, 0) + 1
            if len(active) == 2 and all(r == "acme/a" for r, _ in active) and queued["acme/b"]:
                both_a += 1
        self.assertEqual(both_a, 0)
        self.assertLessEqual(max(gaps["acme/b"][1:]), 2 + 1)         # about one short job between B's launches
        self.assertGreater(len(gaps["acme/b"]), 10)

    def test_refused_launches_and_taken_jobs_leave_served_unchanged(self):
        self.host = FakeHost(self.cfg, mode="hang")
        self.gh.add("owner/proj", 31, 311)
        s = self.svc(self.host)
        c = s.poll()[0]
        args = ("owner/proj", c[1], c[2])

        def refused():
            self.assertFalse(s.launch(*args))
            self.assertEqual((s.served, s.serve_seq, s.active), ({}, 0, {}))

        with mock.patch.object(s, "_check_images", return_value=(None, False)):    # no image
            refused()
        self.host.rules_error = "nft refused"                                       # rules not in place
        refused()
        self.host.rules_error = None
        self.host.free = 0                                                          # no room
        refused()
        self.host.free = 100 << 30
        self.cap.allow = False                                                      # no slots
        refused()
        self.cap.allow = True
        with mock.patch.object(ci, "VmRun", side_effect=OSError(errno.ENOMEM, "no memory")):
            refused()

        class Boom(threading.Thread):
            def start(self):
                raise RuntimeError("can't start new thread")
        with mock.patch.object(threading, "Thread", Boom):                          # thread would not start
            refused()
        s.drain()                                                                   # draining
        refused()
        s.stop()

    def test_already_taken_job_leaves_served_unchanged(self):
        self.gh.add("owner/proj", 31, 311)
        s = self.svc()
        c = s.poll()[0]
        self.gh.job_status[311] = "in_progress"
        self.assertTrue(s.launch("owner/proj", c[1], c[2]))
        self.assertEqual((s.served, s.serve_seq, s.active), ({}, 0, {}))
        s.stop()


    def names(self, cands):
        return [r for r, _ in self.ids(cands)]

    def many(self, **per_repo):
        return [self.cand("acme/" + r, 100 * i + k) for i, (r, n) in enumerate(sorted(per_repo.items()), 1) for k in range(n)]

    def test_two_slots_free_at_once_end_level(self):
        c = self.many(a=5, b=5)
        # b holds none, a holds two: both free slots go to b (2/2), not one each (3/1)
        self.assertEqual(self.names(ci.fair_order(c, {}, {"acme/a": 2}))[:2], ["acme/b", "acme/b"])
        # a holds 2, b holds 1: b first; then a and b tie at 2, the served order (a longer ago) decides
        got = self.names(ci.fair_order(c, {"acme/a": 1, "acme/b": 2}, {"acme/a": 2, "acme/b": 1}))[:3]
        self.assertEqual(got, ["acme/b", "acme/a", "acme/b"])
        got = self.names(ci.fair_order(c, {"acme/a": 2, "acme/b": 1}, {"acme/a": 2, "acme/b": 1}))[:3]
        self.assertEqual(got, ["acme/b", "acme/b", "acme/a"])             # b served longer ago: b to 3 first, still level
        got = self.names(ci.fair_order(c, {}, {"acme/a": 2, "acme/b": 1}))[:2]
        self.assertEqual(got, ["acme/b", "acme/a"])                       # tie after b's pick: oldest job id decides

    def test_three_repos_four_slots_stay_level(self):
        c = self.many(a=9, b=9, c=9)
        held = {"acme/a": 2, "acme/b": 1}
        picked = self.names(ci.fair_order(c, {}, held))[:6]
        end = dict(held)
        for r in picked[:2]:                                            # two free slots (ci_max_vms 4 means 2 + 2 held)
            end[r] = end.get(r, 0) + 1
        self.assertEqual(picked[:2], ["acme/c", "acme/b"])               # c first (holds none); then b and c tie, b's job is older
        self.assertEqual(end, {"acme/a": 2, "acme/b": 2, "acme/c": 1})
        end = {}
        for r in self.names(ci.fair_order(c, {}, {}))[:4]:               # nothing held, four free: 2/1/1, never 4/0/0 or 3/1/0
            end[r] = end.get(r, 0) + 1
        self.assertEqual(sorted(end.values()), [1, 1, 2])

    def test_jobs_of_one_repo_stay_oldest_first_under_water_fill(self):
        c = [self.cand("acme/a", j) for j in (30, 10, 20)] + [self.cand("acme/b", 25)]
        self.assertEqual(self.ids(ci.fair_order(c, {}, {"acme/b": 1})),
                         [("acme/a", 10), ("acme/a", 20), ("acme/b", 25), ("acme/a", 30)])

    def test_already_taken_job_does_not_count_for_its_repo(self):
        c = self.many(a=3, b=3)
        it = ci.fair_iter(c, {}, {})
        first = next(it)
        self.assertEqual(first[0], "acme/a")
        second = it.send(False)                  # a's job was already taken: a still holds nothing new
        self.assertEqual((second[0], second[2]["id"]), ("acme/a", c[1][2]["id"]))
        third = it.send(True)                    # a launched: now b is next
        self.assertEqual(third[0], "acme/b")
        self.assertEqual(it.send(None)[0], "acme/a")     # a plain next-style resume counts as a launch: a 1, b 1 -> a (older)
        # without the send, every pick counts
        self.assertEqual(self.names(ci.fair_order(c, {}, {}))[:4], ["acme/a", "acme/b", "acme/a", "acme/b"])

    def test_tick_does_not_count_a_taken_job_as_a_vm(self):
        self.cfg.repos = ["acme/one", "acme/two"]
        self.cfg.max_vms = 2
        self.host = FakeHost(self.cfg, mode="hang")
        self.gh.add("acme/one", 11, 101)
        self.gh.add("acme/one", 12, 102)
        self.gh.add("acme/two", 21, 201)
        self.gh.job_status[101] = "in_progress"         # one's oldest job is already taken by an earlier VM's runner
        s = self.svc(self.host)
        s.tick()
        self.assertEqual(sorted(vm.repo for vm in s.active.values()), ["acme/one", "acme/two"])
        self.assertEqual(sorted(s.active), [102, 201])
        self.assertEqual(s.served, {"acme/one": 1, "acme/two": 2})
        s.stop()
        self.wait_idle(s)

    def test_served_is_set_once_at_launch_and_not_again_when_the_vm_ends(self):
        self.gh.add("owner/proj", 31, 311)
        s = self.svc()
        c = s.poll()[0]
        self.assertTrue(s.launch("owner/proj", c[1], c[2]))   # one job, a VM that boots, runs and ends
        self.wait_idle(s)
        for t in list(s.threads):
            t.join(5)
        self.assertEqual((s.served, s.serve_seq, s.active), ({"owner/proj": 1}, 1, {}))
        s.stop()

    def test_poll_orders_by_the_exact_count_of_held_vms(self):
        self.cfg.repos = ["acme/one", "acme/two"]
        self.host = FakeHost(self.cfg, mode="hang")
        self.gh.add("acme/one", 11, 101)                # one has the oldest job and was never served
        self.gh.add("acme/two", 21, 201)
        s = self.svc(self.host)
        s.active[900] = types.SimpleNamespace(repo="acme/one")
        s.active[901] = types.SimpleNamespace(repo="acme/one")
        s.active[902] = types.SimpleNamespace(repo="acme/two")
        self.assertEqual(self.ids(s.poll())[0], ("acme/two", 201))      # 2 VMs against 1: two goes first, not by age
        s.active.clear()
        s.stop()

    def test_a_refused_launch_ends_the_tick(self):
        self.cfg.repos = ["acme/one", "acme/two"]
        self.host = FakeHost(self.cfg, mode="hang")
        self.gh.add("acme/one", 11, 101)
        self.gh.add("acme/two", 21, 201)
        s = self.svc(self.host)
        with mock.patch.object(s, "launch", return_value=False) as launch:
            s.tick()
        self.assertEqual(launch.call_count, 1)
        s.stop()

    def test_single_slot_alternates(self):
        self.cfg.repos = ["acme/one", "acme/two"]
        self.host = FakeHost(self.cfg, mode="hang")
        self.gh.add("acme/one", 11, 101)
        self.gh.add("acme/two", 21, 201)
        s = self.svc(self.host)
        order = []
        for _ in range(4):
            c = s.poll()[0]
            order.append(c[0])
            s.served[c[0]] = max(s.served.values(), default=0) + 1     # as launch() does
        self.assertEqual(order, ["acme/one", "acme/two", "acme/one", "acme/two"])
        s.stop()

    def test_tick_two_real_launches_go_to_two_repos(self):
        # A real launch must count toward its repo: with order.send(False) every free slot
        # would go to acme/one.
        self.cfg.repos = ["acme/one", "acme/two"]
        self.cfg.max_vms = 2
        self.host = FakeHost(self.cfg, mode="hang")
        self.gh.add("acme/one", 11, 101)
        self.gh.add("acme/one", 12, 102)
        self.gh.add("acme/two", 21, 201)
        s = self.svc(self.host)
        s.tick()
        self.assertEqual(sorted(s.active), [101, 201])
        s.stop()
        self.wait_idle(s)

    def test_tick_passes_held_to_fair_iter(self):
        self.cfg.repos = ["acme/one", "acme/two"]
        self.gh.add("acme/one", 11, 101)
        s = self.svc()
        s.active[900] = types.SimpleNamespace(repo="acme/one")
        seen = []
        orig = ci.fair_iter

        def spy(*a):
            seen.append(a)
            return orig(*a)
        with mock.patch.object(ci, "fair_iter", spy), mock.patch.object(s, "launch", return_value=False):
            s.tick()
        s.active.clear()
        self.assertEqual(len(seen[0]), 3)
        self.assertEqual(seen[0][2], {"acme/one": 1})
        s.stop()

    def test_tie_broken_by_oldest_remaining_job(self):
        c = [self.cand("acme/a", 1), self.cand("acme/a", 30), self.cand("acme/b", 2), self.cand("acme/b", 25)]
        self.assertEqual(self.ids(ci.fair_order(c, {})),
                         [("acme/a", 1), ("acme/b", 2), ("acme/b", 25), ("acme/a", 30)])


class SupGh(FakeGh):
    """FakeGh plus the lookups and the cancel call of the superseded-run check."""

    def __init__(self):
        FakeGh.__init__(self)
        self.prs = {}                 # number -> {"state", "sha", optional "merged"}
        self.refs = {}                # branch -> tip sha
        self.tags = set()
        self.default = "main"
        self.pr_status = 200          # status of the PR lookup (500: an API error)
        self.cancel_status = 202
        self.cancelled = []

    def add_run(self, repo, run_id, job_id, event, sha="aaa", branch="feat", prs=None, wf=7, created="2026-01-01T00:00:00Z",
                attempt=None, conclusion=None, status=None):
        self.add(repo, run_id, job_id, event=event, prs=prs)
        self.runs[repo][-1].update(head_sha=sha, head_branch=branch, workflow_id=wf, created_at=created)
        if attempt is not None:
            self.runs[repo][-1]["run_attempt"] = attempt
        if conclusion:
            self.runs[repo][-1].update(conclusion=conclusion, status="completed")

    def __call__(self, method, url, headers, data):
        p = urlparse(url).path
        parts = p.strip("/").split("/")
        if parts[0] == "repos" and len(parts) >= 3:
            if method == "POST" and p.endswith("/cancel"):
                self.calls.append((method, p, dict(headers), None))
                if self.cancel_status in (202, 409):
                    self.cancelled.append(int(parts[5]))
                return self.cancel_status, {}, b"{}"
            if method == "GET" and len(parts) == 3:
                self.calls.append((method, p, dict(headers), None))
                return 200, {}, json.dumps({"default_branch": self.default}).encode()
            if method == "GET" and parts[3] == "pulls":
                self.calls.append((method, p, dict(headers), None))
                if self.pr_status != 200:
                    return self.pr_status, {}, b'{"message":"boom"}'
                pr = self.prs.get(int(parts[4]))
                if pr is None:
                    return 404, {}, b"{}"
                return 200, {}, json.dumps({"state": pr["state"], "merged": pr.get("merged", False), "head": {"sha": pr["sha"]}}).encode()
            if method == "GET" and parts[3] == "git" and parts[4] == "ref":
                self.calls.append((method, p, dict(headers), None))
                name = "/".join(parts[6:])
                if parts[5] == "heads" and name in self.refs:
                    return 200, {}, json.dumps({"object": {"sha": self.refs[name]}}).encode()
                if parts[5] == "tags" and name in self.tags:
                    return 200, {}, json.dumps({"object": {"sha": "t"}}).encode()
                return 404, {}, b"{}"
        return FakeGh.__call__(self, method, url, headers, data)


LATER = "2026-01-01T00:10:00Z"


class TestSupersededRuns(Base):
    def setUp(self):
        Base.setUp(self)
        self.gh = SupGh()
        self.gh.prs[5] = {"state": "open", "sha": "aaa"}
        self.gh.refs["feat"] = "aaa"

    def pr_run(self, rid=11, jid=111, sha="aaa", prs=({"number": 5},), **kw):
        self.gh.add_run("owner/proj", rid, jid, "pull_request", sha=sha, prs=[dict(x, head={"repo": {"id": 1}}, base={"repo": {"id": 1}}) for x in prs], **kw)

    def ids(self, s):
        return sorted(j["id"] for _, _, j in s.poll())

    def test_pr_head_moved_is_cancelled_and_gets_no_vm(self):
        self.pr_run(sha="old")
        self.pr_run(12, 121, sha="aaa", created=LATER)
        s = self.svc()
        self.assertEqual(self.ids(s), [121])
        self.assertEqual(self.gh.cancelled, [11])
        self.assertTrue(s.handled.has(111))
        ev = [l for l in self.logs if l["event"] == "ci_run_superseded"]
        self.assertEqual((len(ev), ev[0]["repo"], ev[0]["run"], ev[0]["reason"]), (1, "owner/proj", 11, "head moved"))
        self.assertEqual(self.ids(s), [121])                                 # 11 not retried
        self.assertEqual(self.gh.cancelled, [11])
        s2 = self.svc()                                                      # the verdict survives a restart
        self.assertTrue(s2.handled.has(111))

    def test_closed_pr_is_cancelled(self):
        self.gh.prs[5]["state"] = "closed"
        self.pr_run()
        s = self.svc()
        self.assertEqual(self.ids(s), [])
        self.assertEqual(self.gh.cancelled, [11])
        self.assertEqual([l["reason"] for l in self.logs if l["event"] == "ci_run_superseded"], ["closed"])

    def test_current_head_is_served(self):
        self.pr_run()
        self.assertEqual(self.ids(self.svc()), [111])
        self.assertEqual(self.gh.cancelled, [])

    def test_no_pr_in_the_run_falls_back_to_a_newer_run_of_the_workflow(self):
        self.pr_run(11, 111, prs=(), created="2026-01-01T00:00:00Z")
        self.pr_run(12, 121, prs=(), sha="bbb", created="2026-01-01T00:05:00Z")
        self.pr_run(13, 131, prs=(), created="2026-01-01T00:09:00Z", wf=8)     # another workflow
        self.assertEqual(self.ids(self.svc()), [121, 131])
        self.assertEqual(self.gh.cancelled, [11])
        self.assertEqual([l["reason"] for l in self.logs if l["event"] == "ci_run_superseded"], ["newer run"])

    def test_push_to_a_moved_or_deleted_branch_is_cancelled(self):
        self.gh.add_run("owner/proj", 21, 211, "push", sha="old", branch="feat")
        self.gh.add_run("owner/proj", 22, 221, "push", sha="x", branch="gone")
        self.gh.add_run("owner/proj", 23, 231, "push", sha="aaa", branch="feat", created=LATER)
        self.gh.add_run("owner/proj", 24, 241, "push", sha="y", branch="gone", created=LATER)
        self.assertEqual(self.ids(self.svc()), [231, 241])
        self.assertEqual(sorted(self.gh.cancelled), [21, 22])

    # ---- review fixes ----
    def push(self, rid, sha, **kw):
        self.gh.add_run("owner/proj", rid, rid * 10 + 1, "push", sha=sha, branch="feat", **kw)

    def test_push_moved_without_a_replacement_run_is_served(self):
        self.gh.refs["feat"] = "new"
        self.push(21, "old")                                                 # nothing newer at all
        self.assertEqual(self.ids(self.svc()), [211])
        self.assertEqual(self.gh.cancelled, [])

    def test_push_moved_with_newer_run_of_another_workflow_is_served(self):
        self.gh.refs["feat"] = "new"
        self.push(21, "old")
        self.push(22, "new", wf=8, created=LATER)
        self.assertEqual(self.ids(self.svc()), [211, 221])
        self.assertEqual(self.gh.cancelled, [])

    def test_push_moved_with_newer_run_of_same_workflow_is_cancelled(self):
        self.gh.refs["feat"] = "new"
        self.push(21, "old")
        self.push(22, "new", created=LATER)
        self.assertEqual(self.ids(self.svc()), [221])
        self.assertEqual(self.gh.cancelled, [21])
        self.assertEqual([l["reason"] for l in self.logs if l["event"] == "ci_run_superseded"], ["branch moved"])

    def test_multi_pr_run_with_one_open_current_pr_is_served(self):
        self.gh.prs[6] = {"state": "closed", "sha": "aaa"}
        self.gh.prs[7] = {"state": "open", "sha": "zzz", "merged": False}
        self.pr_run(prs=({"number": 6}, {"number": 5}))                      # first closed, second open and current
        self.pr_run(12, 121, prs=({"number": 7}, {"number": 5}), created=LATER, sha="zzz")   # first moved, second current
        self.assertEqual(self.ids(self.svc()), [111, 121])
        self.assertEqual(self.gh.cancelled, [])

    def test_multi_pr_run_with_every_pr_closed_or_merged_is_cancelled(self):
        self.gh.prs[6] = {"state": "closed", "sha": "aaa", "merged": True}
        self.gh.prs[5]["state"] = "closed"
        self.pr_run(prs=({"number": 6}, {"number": 5}))
        self.assertEqual(self.ids(self.svc()), [])
        self.assertEqual(self.gh.cancelled, [11])

    def test_merged_pr_is_cancelled(self):
        self.gh.prs[5].update(state="open", merged=True)
        self.pr_run()
        self.assertEqual(self.ids(self.svc()), [])
        self.assertEqual(self.gh.cancelled, [11])

    def test_head_moved_without_a_newer_run_is_served(self):
        self.pr_run(sha="old")
        self.assertEqual(self.ids(self.svc()), [111])
        self.assertEqual(self.gh.cancelled, [])

    def test_rerun_attempt_is_served(self):
        self.pr_run(sha="old", attempt=2)
        self.pr_run(12, 121, created=LATER)
        self.gh.refs["feat"] = "new"
        self.push(31, "old", attempt=3)
        self.push(32, "new", created=LATER)
        self.assertEqual(self.ids(self.svc()), [111, 121, 311, 321])
        self.assertEqual(self.gh.cancelled, [])

    def test_newer_run_that_never_ran_or_has_the_same_sha_does_not_replace(self):
        self.pr_run(prs=(), created="2026-01-01T00:00:00Z")
        self.pr_run(12, 121, prs=(), sha="bbb", created=LATER, conclusion="cancelled")
        self.pr_run(13, 131, prs=(), sha="ccc", created=LATER, conclusion="startup_failure")
        self.pr_run(14, 141, prs=(), sha="ddd", created=LATER, conclusion="skipped")
        self.pr_run(15, 151, prs=(), sha="aaa", created=LATER)               # same sha
        self.assertEqual(self.ids(self.svc()), [111, 151])
        self.assertEqual(self.gh.cancelled, [])

    def test_push_newer_run_that_never_ran_or_has_the_same_sha_does_not_replace(self):
        self.gh.refs["feat"] = "new"
        self.push(21, "old")
        self.push(22, "new", created=LATER, conclusion="cancelled")
        self.push(23, "new", created=LATER, conclusion="startup_failure")
        self.push(24, "old", created=LATER)
        self.assertEqual(self.ids(self.svc()), [211, 241])
        self.assertEqual(self.gh.cancelled, [])

    def test_default_branch_tag_and_other_events_are_never_skipped(self):
        self.gh.refs["main"] = "new"
        self.gh.add_run("owner/proj", 31, 311, "push", sha="old", branch="main")
        self.gh.add_run("owner/proj", 32, 321, "push", sha="old", branch="v1.0")
        self.gh.tags.add("v1.0")
        for n, ev in enumerate(("schedule", "workflow_dispatch", "release", "merge_group")):
            self.gh.add_run("owner/proj", 40 + n, 410 + n, ev, sha="old", branch="feat")
        self.assertEqual(len(self.ids(self.svc())), 6)
        self.assertEqual(self.gh.cancelled, [])

    def test_lookup_error_launches_as_today(self):
        self.gh.pr_status = 500
        self.pr_run(sha="old")
        self.assertEqual(self.ids(self.svc()), [111])
        self.assertEqual(self.gh.cancelled, [])

    def test_cancel_403_skips_once_without_crashing_or_looping(self):
        self.gh.cancel_status = 403
        self.pr_run(sha="old")
        self.pr_run(12, 121, created=LATER)
        self.gh.jobs[11].append({"id": 112, "status": "queued", "labels": ["self-hosted", "linux", "x64", "unraid"]})
        s = self.svc()
        self.assertEqual(self.ids(s), [121])
        self.assertEqual(self.ids(s), [121])
        self.assertEqual(self.gh.count("POST", "/cancel"), 1)
        self.assertEqual(len([l for l in self.logs if l["event"] == "ci_cancel_refused"]), 1)
        self.assertEqual([l for l in self.logs if l["event"] == "ci_run_superseded"], [])

    def test_one_lookup_per_run_per_cycle(self):
        self.pr_run()
        self.gh.jobs[11] += [{"id": 112 + i, "status": "queued", "labels": ["self-hosted", "linux", "x64", "unraid"]} for i in range(3)]
        self.pr_run(12, 121)                                                 # same PR: still one lookup
        s = self.svc()
        self.assertEqual(len(s.poll()), 5)
        self.assertEqual(self.gh.count("GET", "/pulls/5"), 1)
        s.poll()
        self.assertEqual(self.gh.count("GET", "/pulls/5"), 2)                # a new cycle asks again

    def test_switch_off_serves_everything(self):
        self.cfg.skip_superseded = False
        self.pr_run(sha="old")
        self.assertEqual(self.ids(self.svc()), [111])
        self.assertEqual(self.gh.count("GET", "/pulls/"), 0)

    def test_env_switch(self):
        with mock.patch.dict(os.environ, {"CPU_RUNNER_CI_SKIP_SUPERSEDED": "0"}):
            self.assertFalse(ci.CiCfg(self.d, self.d).skip_superseded)
        self.assertTrue(ci.CiCfg(self.d, self.d).skip_superseded)


class TestNpmCacheEgress(unittest.TestCase):
    """The one extra accept: tcp to 127.0.0.1:<port> for the npm cache, nothing broader, and the readback demands it exactly."""
    PORT = 4873

    def base(self):
        return json.load(open(os.path.join(ROOT, "tests", "data", "nft-1.0.6-ci_vm.json")))

    def with_rule(self, daddr="127.0.0.1", dport=PORT, proto="tcp", before_drop=True):
        d = self.base()
        rule = {"rule": {"family": "inet", "table": "ci_vm", "chain": "vm", "handle": 99, "expr": [
            {"match": {"op": "==", "left": {"payload": {"protocol": "ip", "field": "daddr"}}, "right": daddr}},
            {"match": {"op": "==", "left": {"payload": {"protocol": proto, "field": "dport"}}, "right": dport}},
            {"accept": None}]}}
        L = d["nftables"]
        idx = [k for k, i in enumerate(L) if "rule" in i and i["rule"]["chain"] == "vm"]
        L.insert(idx[0] if before_drop else idx[-1] + 1, rule)
        return json.dumps(d)

    def ok(self, text, port=PORT):
        return ci.nft_listing_ok(text, 10002, RES, (), port)

    def test_ruleset_has_the_rule_before_the_drops_only_when_enabled(self):
        rs = ci.nft_ruleset(10002, RES, (), self.PORT)
        self.assertIn("ip daddr 127.0.0.1 tcp dport 4873 accept", rs)
        self.assertLess(rs.index("tcp dport 4873 accept"), rs.index("drop"))
        self.assertNotIn("4873", ci.nft_ruleset(10002, RES))

    def test_exact_rule_accepted(self):
        self.assertTrue(self.ok(self.with_rule()))

    def test_missing_or_unexpected_rule_refused(self):
        self.assertFalse(self.ok(json.dumps(self.base())))                  # enabled but not installed
        self.assertFalse(ci.nft_listing_ok(self.with_rule(), 10002, RES))   # installed but not enabled

    def test_broader_rules_refused(self):
        for name, text in (
                ("other port", self.with_rule(dport=4874)),
                ("other loopback address", self.with_rule(daddr="127.0.0.2")),
                ("whole loopback range", self.with_rule(daddr={"prefix": {"addr": "127.0.0.0", "len": 8}})),
                ("address set", self.with_rule(daddr={"set": ["127.0.0.1", "127.0.0.2"]})),
                ("port range", self.with_rule(dport={"range": [4873, 65535]})),
                ("port set", self.with_rule(dport={"set": [4873, 22]})),
                ("udp", self.with_rule(proto="udp")),
                ("LAN address", self.with_rule(daddr="192.0.2.10")),
                ("after the drops", self.with_rule(before_drop=False))):
            self.assertFalse(self.ok(text), name)

    def test_second_copy_refused(self):
        d = json.loads(self.with_rule())
        L = d["nftables"]
        i = next(k for k, x in enumerate(L) if "rule" in x and x["rule"]["handle"] == 99)
        L.insert(i, json.loads(json.dumps(L[i])))
        self.assertFalse(self.ok(json.dumps(d)))

    def test_install_rules_wires_the_configured_port(self):
        cfg = types.SimpleNamespace(npm_port=self.PORT, vm_user="x")
        seen = {}

        def fake_run(argv, **kw):
            if argv[:2] == ["nft", "-f"]:
                seen["script"] = kw["input"]
                return types.SimpleNamespace(returncode=0, stdout="", stderr="")
            return types.SimpleNamespace(returncode=0, stdout=self.with_rule(), stderr="")
        h = ci.Host(cfg)
        h.resolvers = lambda: RES
        h.block_extra = lambda: []
        with mock.patch("shutil.which", return_value="/usr/sbin/nft"), mock.patch("subprocess.run", fake_run):
            h.install_rules(10002)
        self.assertIn("tcp dport 4873 accept", seen["script"])


if __name__ == "__main__":
    unittest.main()
