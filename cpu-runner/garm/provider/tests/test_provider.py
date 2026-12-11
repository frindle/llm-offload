"""Unit tests for garm-provider-qemu with a fake VM backend and a fake GARM (no qemu, no network, no root)."""
import base64, contextlib, importlib.machinery, importlib.util, io, json, os, shutil, signal, sys, tempfile, types, unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
PATH = os.path.join(HERE, "..", "garm-provider-qemu")
loader = importlib.machinery.SourceFileLoader("gpq", PATH)
spec = importlib.util.spec_from_loader("gpq", loader)
gpq = importlib.util.module_from_spec(spec)
loader.exec_module(gpq)

GB = 1 << 30


class FakeCfg:
    vm_disk_gb, vm_cpus, vm_mem_gb, vm_disk_reserve_gb = 20, 8, 16, 0


class FakeBackend:
    def __init__(self, free_gb=100, refuse=None):
        self.cfg, self.free, self.vms, self.log, self.refuse = FakeCfg(), free_gb * GB, {}, [], refuse

    @contextlib.contextmanager
    def lock(self):
        yield

    def preflight(self):
        self.log.append("preflight")
        if self.refuse:
            raise gpq.ProviderError(self.refuse)

    def free_bytes(self):
        return self.free

    def entries(self):
        return [gpq.Entry(gpq.dir_name(n), v["meta"], v["alive"], v["used"]) for n, v in self.vms.items()]

    def reserve(self, name, meta):
        self.vms[name] = {"meta": meta, "alive": True, "used": 0}
        self.log.append("reserve " + name)

    def spawn(self, name, payload):
        self.log.append("spawn " + name)
        self.payload = payload

    def wait_running(self, name, timeout):
        self.log.append("running " + name)

    def destroy(self, name):
        self.vms.pop(name[5:] if name.startswith("garm-") and name[5:] in self.vms else name, None)
        self.log.append("destroy " + name)


class FakeHttp:
    def __init__(self, fail_post=False, fail_get=False):
        self.gets, self.posts, self.fail_post, self.fail_get = [], [], fail_post, fail_get

    def get(self, url, token):
        self.gets.append((url, token))
        if self.fail_get:
            raise gpq.ProviderError("GARM answered 500 for /metadata")
        name = url.rsplit("/", 1)[1]
        if name == "runner":
            return json.dumps({"agentId": 77, "agentName": "x"}).encode()
        return ("file-" + name).encode()

    def post(self, url, token, body):
        if self.fail_post:
            raise gpq.ProviderError("GARM answered 500 for /status")
        self.posts.append((url, token, body))


def bootstrap(name="garm-abc", repo="https://github.com/frindle/llm-offload", meta="http://127.0.0.1:9997/api/v1/metadata",
              cb="http://127.0.0.1:9997/api/v1/callbacks", token="tok"):
    return json.dumps({"name": name, "repo_url": repo, "metadata-url": meta, "callback-url": cb, "instance-token": token,
                       "pool_id": "pool-1", "image": "x", "flavor": "y"})


def provider(backend=None, http=None, env=None, stdin="", **st):
    st.setdefault("allowed_repos", ["frindle/llm-offload"])
    base = {"GARM_CONTROLLER_ID": "ctl-1", "GARM_POOL_ID": "pool-1"}
    base.update(env or {})
    return gpq.Provider(base, gpq.Settings(**st), backend or FakeBackend(), http or FakeHttp(), stdin, now=lambda: 1000.0)


class CreateTests(unittest.TestCase):
    def test_create_tags_and_returns_instance_json(self):
        be, http = FakeBackend(), FakeHttp()
        out = json.loads(provider(be, http, stdin=bootstrap()).run("CreateInstance"))
        self.assertEqual(out["name"], "garm-abc")
        self.assertEqual(out["provider_id"], "garm-abc")
        self.assertEqual(out["status"], "running")
        self.assertEqual((out["os_type"], out["os_arch"]), ("linux", "amd64"))
        meta = be.vms["garm-abc"]["meta"]
        self.assertEqual((meta["controller_id"], meta["pool_id"], meta["repo"]), ("ctl-1", "pool-1", "frindle/llm-offload"))
        self.assertEqual(be.log, ["preflight", "reserve garm-abc", "spawn garm-abc", "running garm-abc"])

    def test_jit_is_rebuilt_from_the_three_metadata_files(self):
        be, http = FakeBackend(), FakeHttp()
        provider(be, http, stdin=bootstrap()).run("CreateInstance")
        self.assertEqual([u.rsplit("/", 1)[1] for u, _ in http.gets], ["runner", "credentials", "credentials_rsaparams"])
        self.assertTrue(all(t == "tok" for _, t in http.gets))
        jit = json.loads(base64.b64decode(be.payload["jit"]))
        self.assertEqual(sorted(jit), [".credentials", ".credentials_rsaparams", ".runner"])
        self.assertEqual(base64.b64decode(jit[".credentials"]), b"file-credentials")
        self.assertEqual(be.payload["repo"], "frindle/llm-offload")

    def test_callbacks_never_send_idle(self):
        # idle would hide a runner that never connects from GARM's bootstrap-timeout reaper (pending/installing/failed only)
        http = FakeHttp()
        provider(FakeBackend(), http, stdin=bootstrap()).run("CreateInstance")
        self.assertEqual([p[2]["status"] for p in http.posts], ["installing"])
        self.assertNotIn("idle", [p[2]["status"] for p in http.posts])
        self.assertTrue(http.posts[0][0].endswith("/api/v1/callbacks/status"))

    def test_callback_failure_after_running_is_logged_and_not_fatal(self):
        be, errs = FakeBackend(), []
        p = provider(be, FakeHttp(fail_post=True), stdin=bootstrap())
        p.err = errs.append
        out = json.loads(p.run("CreateInstance"))          # must not raise
        self.assertEqual(out["name"], "garm-abc")
        self.assertIn("garm-abc", be.vms)                   # the VM (maybe already running a job) is kept
        self.assertNotIn("destroy garm-abc", be.log)
        self.assertEqual(len(errs), 1)
        self.assertIn("VM kept", errs[0])

    def test_callback_that_raises_arbitrary_error_is_not_fatal(self):
        class Boom(FakeHttp):
            def post(self, url, token, body):
                raise OSError("connection reset")
        be = FakeBackend()
        p = provider(be, Boom(), stdin=bootstrap())
        p.err = lambda m: None
        p.run("CreateInstance")
        self.assertIn("garm-abc", be.vms)

    def test_failure_before_running_destroys_the_vm(self):
        be = FakeBackend()
        with self.assertRaises(gpq.ProviderError):
            provider(be, FakeHttp(fail_get=True), stdin=bootstrap()).run("CreateInstance")
        self.assertEqual(be.vms, {})
        self.assertIn("destroy garm-abc", be.log)

    def test_wait_running_failure_destroys_the_vm(self):
        be = FakeBackend()
        def boom(name, timeout):
            raise gpq.ProviderError("VM did not start")
        be.wait_running = boom
        with self.assertRaises(gpq.ProviderError):
            provider(be, FakeHttp(), stdin=bootstrap()).run("CreateInstance")
        self.assertEqual(be.vms, {})

    def test_refuses_at_max_vms(self):
        be = FakeBackend()
        provider(be, stdin=bootstrap("a1")).run("CreateInstance")
        with self.assertRaises(gpq.ProviderError) as cm:
            provider(be, stdin=bootstrap("a2")).run("CreateInstance")
        self.assertIn("max_vms=1", str(cm.exception))
        self.assertEqual(cm.exception.code, 1)
        self.assertEqual(list(be.vms), ["a1"])

    def test_max_vms_counts_other_controllers_too(self):
        be = FakeBackend()
        be.vms["x"] = {"meta": {"controller_id": "other", "reserve": 0}, "alive": True, "used": 0}
        with self.assertRaises(gpq.ProviderError):
            provider(be, stdin=bootstrap()).run("CreateInstance")

    def test_refuses_when_no_room_and_does_not_reserve(self):
        be = FakeBackend(free_gb=10)         # a VM needs 20 GB + slack
        with self.assertRaises(gpq.ProviderError) as cm:
            provider(be, FakeHttp(), stdin=bootstrap(), max_vms=3).run("CreateInstance")
        self.assertIn("no room", str(cm.exception))
        self.assertEqual(be.vms, {})
        self.assertFalse(any(l.startswith("reserve") for l in be.log))

    def test_room_arithmetic(self):
        be = FakeBackend(free_gb=45)
        provider(be, stdin=bootstrap("a1"), max_vms=3).run("CreateInstance")
        provider(be, stdin=bootstrap("a2"), max_vms=3).run("CreateInstance")       # 45 - 20.25 >= 20.25
        self.assertEqual(sorted(be.vms), ["a1", "a2"])
        with self.assertRaises(gpq.ProviderError):
            provider(be, stdin=bootstrap("a3"), max_vms=3).run("CreateInstance")  # 45 - 40.5 < 20.25
        be2 = FakeBackend(free_gb=45)
        with self.assertRaises(gpq.ProviderError):
            provider(be2, stdin=bootstrap("b1"), max_vms=3, reserved_for_old_gb=30).run("CreateInstance")

    def test_refusal_from_preflight(self):
        be = FakeBackend(refuse="refused: no verified base image")
        with self.assertRaises(gpq.ProviderError):
            provider(be, stdin=bootstrap()).run("CreateInstance")
        self.assertEqual(be.vms, {})

    def test_duplicate_exit_code(self):
        be = FakeBackend()
        provider(be, stdin=bootstrap("a1"), max_vms=3).run("CreateInstance")
        with self.assertRaises(gpq.ProviderError) as cm:
            provider(be, stdin=bootstrap("a1"), max_vms=3).run("CreateInstance")
        self.assertEqual(cm.exception.code, gpq.EXIT_DUPLICATE)

    def test_input_validation(self):
        for stdin, why in ((bootstrap(repo="https://github.com/frindle"), "repository-level"),
                           (bootstrap(repo="https://github.com/evil/other"), "allowed_repos"),
                           (bootstrap(meta="http://192.0.2.10:9997/x"), "loopback"),
                           (bootstrap(token=""), "token"),
                           (bootstrap(name="../etc"), "folder name"),
                           ("not json", "bootstrap JSON")):
            with self.assertRaises(gpq.ProviderError, msg=why) as cm:
                provider(stdin=stdin).run("CreateInstance")
            self.assertIn(why, str(cm.exception))

    def test_empty_allowed_repos_refuses_every_repo(self):
        for allowed in ([], None):
            kw = {} if allowed is None else {"allowed_repos": allowed}
            st = gpq.Settings(**kw)
            self.assertEqual(st.allowed_repos, [])
            be = FakeBackend()
            with self.assertRaises(gpq.ProviderError) as cm:
                gpq.Provider({"GARM_CONTROLLER_ID": "ctl-1"}, st, be, FakeHttp(), bootstrap(), now=lambda: 1000.0).run("CreateInstance")
            self.assertIn("allowed_repos", str(cm.exception))
            self.assertEqual(be.vms, {})

    def test_remote_urls_allowed_by_config(self):
        provider(stdin=bootstrap(meta="http://192.0.2.10:9997/api/v1/metadata", cb="http://192.0.2.10:9997/api/v1/callbacks"),
                 allow_remote_urls=True).run("CreateInstance")

    def test_needs_controller_id(self):
        with self.assertRaises(gpq.ProviderError):
            provider(env={"GARM_CONTROLLER_ID": ""}, stdin=bootstrap()).run("CreateInstance")


def seeded():
    be = FakeBackend()
    be.vms["mine1"] = {"meta": {"name": "mine1", "controller_id": "ctl-1", "pool_id": "pool-1", "reserve": 0}, "alive": True, "used": 0}
    be.vms["mine2"] = {"meta": {"name": "mine2", "controller_id": "ctl-1", "pool_id": "pool-2", "reserve": 0}, "alive": False, "used": 0}
    be.vms["theirs"] = {"meta": {"name": "theirs", "controller_id": "ctl-OTHER", "pool_id": "pool-1", "reserve": 0}, "alive": True, "used": 0}
    return be


class ScopingTests(unittest.TestCase):
    def test_list_only_this_controller_and_pool(self):
        out = json.loads(provider(seeded()).run("ListInstances"))
        self.assertEqual([i["name"] for i in out], ["mine1"])

    def test_list_without_pool_returns_all_of_the_controller(self):
        out = json.loads(provider(seeded(), env={"GARM_POOL_ID": ""}).run("ListInstances"))
        self.assertEqual(sorted(i["name"] for i in out), ["mine1", "mine2"])
        self.assertEqual({i["name"]: i["status"] for i in out}, {"mine1": "running", "mine2": "stopped"})

    def test_empty_list_is_a_json_array(self):
        self.assertEqual(provider().run("ListInstances"), "[]")

    def test_remove_all_touches_only_this_controller(self):
        be = seeded()
        provider(be).run("RemoveAllInstances")
        self.assertEqual(list(be.vms), ["theirs"])

    def test_delete_of_foreign_or_missing_vm_is_a_noop_success(self):
        be = seeded()
        provider(be, env={"GARM_INSTANCE_ID": "theirs"}).run("DeleteInstance")
        provider(be, env={"GARM_INSTANCE_ID": "nope"}).run("DeleteInstance")
        self.assertIn("theirs", be.vms)

    def test_delete_own(self):
        be = seeded()
        provider(be, env={"GARM_INSTANCE_ID": "mine1"}).run("DeleteInstance")
        self.assertNotIn("mine1", be.vms)

    def test_get_instance(self):
        out = json.loads(provider(seeded(), env={"GARM_INSTANCE_ID": "mine1"}).run("GetInstance"))
        self.assertEqual((out["name"], out["status"]), ("mine1", "running"))

    def test_get_foreign_instance_is_not_found(self):
        with self.assertRaises(gpq.ProviderError) as cm:
            provider(seeded(), env={"GARM_INSTANCE_ID": "theirs"}).run("GetInstance")
        self.assertEqual(cm.exception.code, gpq.EXIT_NOT_FOUND)

    def test_stop_destroys_and_start_is_refused(self):
        be = seeded()
        provider(be, env={"GARM_INSTANCE_ID": "mine1"}).run("StopInstance")
        self.assertNotIn("mine1", be.vms)
        with self.assertRaises(gpq.ProviderError):
            provider(be, env={"GARM_INSTANCE_ID": "mine2"}).run("StartInstance")
        with self.assertRaises(gpq.ProviderError) as cm:
            provider(be, env={"GARM_INSTANCE_ID": "gone"}).run("Stop")
        self.assertEqual(cm.exception.code, gpq.EXIT_NOT_FOUND)


class MiscCommandTests(unittest.TestCase):
    def test_version_and_interface(self):
        p = provider()
        self.assertEqual(p.run("GetVersion"), gpq.VERSION)
        self.assertIn("v0.1.1", json.loads(p.run("GetSupportedInterfaceVersions")))

    def test_schemas_are_json(self):
        p = provider()
        self.assertEqual(json.loads(p.run("GetConfigJSONSchema"))["type"], "object")
        self.assertEqual(json.loads(p.run("GetExtraSpecsJSONSchema"))["type"], "object")

    def test_validate_pool_info(self):
        enc = lambda o: base64.b64encode(json.dumps(o).encode()).decode()
        provider(env={"GARM_POOL_EXTRASPECS": enc({})}).run("ValidatePoolInfo")
        with self.assertRaises(gpq.ProviderError):
            provider(env={"GARM_POOL_EXTRASPECS": enc({"a": 1})}).run("ValidatePoolInfo")

    def test_unknown_command(self):
        with self.assertRaises(gpq.ProviderError):
            provider().run("Nope")

    def test_unknown_config_key_is_rejected(self):
        with self.assertRaises(gpq.ProviderError):
            gpq.Settings(bogus=1)

    def test_allowed_repos_must_be_a_list(self):
        for bad in ("frindle/llm-offload", {"a": 1}, 5, ("a/b",), ["ok/ok", 3]):
            with self.assertRaises(gpq.ProviderError, msg=repr(bad)):
                gpq.Settings(allowed_repos=bad)
        with self.assertRaises(gpq.ProviderError):
            gpq.Settings(block_extra="192.0.2.0/24")
        self.assertEqual(gpq.Settings(allowed_repos=["a/b"]).allowed_repos, ["a/b"])

    def test_max_lifetime_default_and_validation(self):
        self.assertEqual(gpq.Settings().max_lifetime_min, 360)
        self.assertEqual(gpq.Settings(max_lifetime_min=480).max_lifetime_min, 480)
        for bad in (0, -5, "360", True, 1.5):
            with self.assertRaises(gpq.ProviderError, msg=repr(bad)):
                gpq.Settings(max_lifetime_min=bad)

    def test_max_lifetime_is_read_from_toml(self):
        with tempfile.TemporaryDirectory() as d:
            f = os.path.join(d, "p.toml")
            with open(f, "w") as fh:
                fh.write("max_lifetime_min = 300\n")
            self.assertEqual(gpq.Settings.load(f).max_lifetime_min, 300)

    def test_example_toml_loads_with_placeholders_filled(self):
        import tomllib
        raw = open(os.path.join(HERE, "..", "garm-provider-qemu.toml.example")).read()
        raw = raw.replace("@@MAX_VMS@@", "1").replace("@@BLOCK_EXTRA@@", '["192.0.2.0/24"]')
        st = gpq.Settings(**tomllib.loads(raw))
        self.assertEqual((st.max_vms, st.max_lifetime_min, st.block_extra), (1, 360, ["192.0.2.0/24"]))


class MainTests(unittest.TestCase):
    def test_main_exit_codes_and_stdout(self):
        with tempfile.TemporaryDirectory() as d:
            cfgp = os.path.join(d, "p.toml")
            open(cfgp, "w").write('tmp = "%s"\nallowed_repos = ["frindle/llm-offload"]\n' % d)
            env = {"GARM_COMMAND": "ListInstances", "GARM_CONTROLLER_ID": "c", "GARM_PROVIDER_CONFIG_FILE": cfgp}
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.assertEqual(gpq.main([], env, io.StringIO("")), 0)
                self.assertEqual(json.loads(out.getvalue()), [])
                env["GARM_COMMAND"] = "GetInstance"
                env["GARM_INSTANCE_ID"] = "nope"
                self.assertEqual(gpq.main([], env, io.StringIO("")), gpq.EXIT_NOT_FOUND)
                env["GARM_COMMAND"] = "Bogus"
                self.assertEqual(gpq.main([], env, io.StringIO("")), 1)


class EmptyAllowedReposStartTests(unittest.TestCase):
    def run_main(self, toml, command="ListInstances"):
        with tempfile.TemporaryDirectory() as d:
            cfgp = os.path.join(d, "p.toml")
            open(cfgp, "w").write('tmp = "%s"\n%s' % (d, toml))
            env = {"GARM_COMMAND": command, "GARM_CONTROLLER_ID": "c", "GARM_PROVIDER_CONFIG_FILE": cfgp}
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = gpq.main([], env, io.StringIO(""))
            return rc, out.getvalue(), err.getvalue()

    def test_provider_refuses_to_start_with_empty_or_missing_allowed_repos(self):
        for toml in ("", "allowed_repos = []\n"):
            rc, out, err = self.run_main(toml)
            self.assertNotEqual(rc, 0)
            self.assertEqual(out, "")
            self.assertIn("allowed_repos is empty", err)

    def test_provider_starts_with_a_repo_listed(self):
        rc, out, err = self.run_main('allowed_repos = ["frindle/llm-offload"]\n')
        self.assertEqual((rc, json.loads(out)), (0, []))

    def test_shipped_example_has_a_non_empty_allowed_repos(self):
        import tomllib
        raw = open(os.path.join(HERE, "..", "garm-provider-qemu.toml.example")).read()
        raw = raw.replace("@@MAX_VMS@@", "1").replace("@@BLOCK_EXTRA@@", "[]")
        self.assertTrue(tomllib.loads(raw)["allowed_repos"])


class RealBackendTaggingTests(unittest.TestCase):
    """The on-disk side of tagging, on a temp folder: old-runner folders are invisible, GARM folders carry their tag."""

    def setUp(self):
        self.d = tempfile.mkdtemp(dir=os.environ.get("TMPDIR"))
        os.chmod(self.d, 0o700)
        self.st = gpq.Settings(tmp=self.d)
        self.be = gpq.RealBackend(self.st)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.d, ignore_errors=True)

    def test_old_runner_folders_are_never_listed_or_destroyed(self):
        for old in ("job-12345", "build-abc", "garm-notag"):
            os.mkdir(os.path.join(self.d, old), 0o700)
        open(os.path.join(self.d, "job-12345", "disk.qcow2"), "w").write("x")
        meta = {"name": "r1", "provider_id": "r1", "controller_id": "ctl-1", "pool_id": "p", "reserve": 5}
        self.be.reserve("r1", meta)
        names = [e.name for e in self.be.entries()]
        self.assertEqual(names, ["garm-r1"])           # garm-notag has no meta.json: not ours
        p = gpq.Provider({"GARM_CONTROLLER_ID": "ctl-1"}, self.st, self.be, FakeHttp())
        p.run("RemoveAllInstances")
        self.assertEqual(sorted(os.listdir(self.d)), ["build-abc", "garm-notag", "job-12345"])

    def test_foreign_controller_survives_remove_all(self):
        self.be.reserve("a", {"name": "a", "controller_id": "ctl-1", "reserve": 0})
        self.be.reserve("b", {"name": "b", "controller_id": "ctl-2", "reserve": 0})
        gpq.Provider({"GARM_CONTROLLER_ID": "ctl-1"}, self.st, self.be, FakeHttp()).run("RemoveAllInstances")
        self.assertEqual(sorted(os.listdir(self.d)), ["garm-b"])

    def test_reserve_refuses_a_taken_name(self):
        os.mkdir(os.path.join(self.d, "garm-x"), 0o700)
        with self.assertRaises(gpq.ProviderError):
            self.be.reserve("x", {"name": "x", "controller_id": "c"})
        self.assertEqual(os.listdir(self.d), ["garm-x"])


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def time(self):
        return self.t

    def sleep(self, s):
        self.t += s
        if self.t > 1000.0 + 30 * 3600:           # a supervisor loop that never stops must fail the test, not hang it
            raise RuntimeError("fake clock ran 30 h without the VM being stopped")


class DestroyTests(unittest.TestCase):
    """RealBackend.destroy on a folder with a fake pid tree: signals are recorded, nothing is really killed."""

    def setUp(self):
        self.d = tempfile.mkdtemp(dir=os.environ.get("TMPDIR"))
        os.chmod(self.d, 0o700)
        self.be = gpq.RealBackend(gpq.Settings(tmp=self.d))
        self.path = os.path.join(self.d, "garm-vm1")
        os.mkdir(self.path, 0o700)
        open(os.path.join(self.path, gpq.SUP_PID), "w").write("4001")
        open(os.path.join(self.path, gpq.QEMU_PID), "w").write("4002")
        self.sigs, self.alive = [], {4001: True}
        self.clock = FakeClock()

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def run_destroy(self, sup_dies_on_term, qemu_comm=True, held=(4002,)):
        def kill(pid, sig):
            self.sigs.append(("kill", pid, sig))
            if sig == signal.SIGKILL or sup_dies_on_term:
                self.alive[pid] = False
        def killpg(pid, sig):
            self.sigs.append(("killpg", pid, sig))
        with mock.patch.object(gpq, "time", self.clock), \
             mock.patch.object(gpq, "_pid_is", lambda pid, needle: self.alive.get(pid, False)), \
             mock.patch.object(gpq, "_comm_is_qemu", lambda pid: qemu_comm and pid in (4002, 4003)), \
             mock.patch.object(gpq, "_qemu_pids_in", lambda path: list(held)), \
             mock.patch.object(gpq.os, "kill", kill), mock.patch.object(gpq.os, "killpg", killpg), \
             mock.patch.object(gpq.ci, "remove_made_dir", lambda path, fd, log=None: (os.close(fd), shutil.rmtree(path))):
            self.be.destroy("vm1")

    def test_sigterm_then_sigkill_when_supervisor_ignores_term(self):
        self.run_destroy(sup_dies_on_term=False)
        self.assertEqual(self.sigs, [("kill", 4001, signal.SIGTERM), ("kill", 4001, signal.SIGKILL),
                                     ("killpg", 4002, signal.SIGKILL)])
        self.assertGreaterEqual(self.clock.t - 1000.0, 20)          # it waited the full grace period first
        self.assertFalse(os.path.exists(self.path))

    def test_no_sigkill_for_supervisor_that_exits_on_term(self):
        self.run_destroy(sup_dies_on_term=True)
        self.assertEqual(self.sigs[0], ("kill", 4001, signal.SIGTERM))
        self.assertNotIn(("kill", 4001, signal.SIGKILL), self.sigs)
        self.assertEqual(self.sigs[-1], ("killpg", 4002, signal.SIGKILL))   # qemu's group is still swept
        self.assertFalse(os.path.exists(self.path))

    def test_killpg_falls_back_to_kill(self):
        calls = []
        def killpg(pid, sig):
            raise ProcessLookupError()
        with mock.patch.object(gpq, "time", self.clock), \
             mock.patch.object(gpq, "_pid_is", lambda pid, needle: False), \
             mock.patch.object(gpq, "_comm_is_qemu", lambda pid: True), \
             mock.patch.object(gpq, "_qemu_pids_in", lambda path: [4002]), \
             mock.patch.object(gpq.os, "kill", lambda pid, sig: calls.append((pid, sig))), \
             mock.patch.object(gpq.os, "killpg", killpg), \
             mock.patch.object(gpq.ci, "remove_made_dir", lambda path, fd, log=None: (os.close(fd), shutil.rmtree(path))):
            self.be.destroy("vm1")
        self.assertEqual(calls, [(4002, signal.SIGKILL)])

    def test_pid_that_is_not_ours_is_never_signalled(self):
        self.alive[4001] = False
        self.run_destroy(sup_dies_on_term=True, qemu_comm=False)
        self.assertEqual(self.sigs, [])

    def test_stale_qemu_pid_reused_by_another_vms_qemu_is_never_signalled(self):
        # qemu.pid says 4002, but 4002 is now another VM's qemu (it holds none of this VM's files); this VM's own
        # qemu, if any, is the one holding its folder open.
        self.alive[4001] = False
        self.run_destroy(sup_dies_on_term=True, held=())
        self.assertEqual(self.sigs, [])
        self.sigs.clear()
        os.mkdir(self.path, 0o700)
        open(os.path.join(self.path, gpq.QEMU_PID), "w").write("4002")
        self.run_destroy(sup_dies_on_term=True, held=(4003,))
        self.assertEqual(self.sigs, [("killpg", 4003, signal.SIGKILL)])

    def test_missing_folder_is_a_noop(self):
        shutil.rmtree(self.path)
        self.be.destroy("vm1")


class LateQemuDestroyTests(unittest.TestCase):
    """Real processes: a fake supervisor that starts its 'qemu' (a renamed sleep) late, after it has been told to stop."""

    SUP = (
        "import os, signal, subprocess, sys, time\n"
        "d, qemu, side, write_pid = sys.argv[1:5]\n"
        "def term(*a):\n"
        "    time.sleep(0.6)\n"                                  # qemu starts inside the grace window, after SIGTERM
        "    p = subprocess.Popen([qemu, '300'], start_new_session=True, stdout=open(os.path.join(d, 'disk.qcow2'), 'w'))\n"
        "    if write_pid == '1':\n"
        "        open(os.path.join(d, 'qemu.pid'), 'w').write(str(p.pid))\n"
        "    open(side, 'w').write(str(p.pid))\n"
        "    os._exit(0)\n"
        "signal.signal(signal.SIGTERM, term)\n"
        "open(os.path.join(d, 'supervisor.pid'), 'w').write(str(os.getpid()))\n"
        "time.sleep(300)\n")

    def setUp(self):
        self.d = tempfile.mkdtemp(dir=os.environ.get("TMPDIR"))
        os.chmod(self.d, 0o700)
        self.bin = os.path.join(self.d, "qemu-system-fake")
        os.symlink(shutil.which("sleep"), self.bin)
        self.side = os.path.join(self.d, "child.pid")
        self.be = gpq.RealBackend(gpq.Settings(tmp=self.d))
        self.path = os.path.join(self.d, "garm-vm1")
        os.mkdir(self.path, 0o700)
        self.sup = self.child = None

    def tearDown(self):
        for pid in (self.child, self.sup.pid if self.sup else None):
            if pid:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
        if self.sup:
            self.sup.wait()
        shutil.rmtree(self.d, ignore_errors=True)

    def go(self, write_pid):
        import subprocess, time
        self.sup = subprocess.Popen([sys.executable, "-c", self.SUP, self.path, self.bin, self.side, write_pid, "garm-vm1"])
        for _ in range(100):
            if os.path.exists(os.path.join(self.path, "supervisor.pid")):
                break
            time.sleep(0.05)
        time.sleep(0.2)
        self.be.destroy("vm1")
        self.sup.wait()
        time.sleep(0.3)
        self.child = int(open(self.side).read())
        self.assertFalse(os.path.exists(self.path))

    def alive(self, pid):
        try:
            with open("/proc/%d/stat" % pid) as f:
                return f.read().rsplit(")", 1)[1].split()[0] != "Z"
        except OSError:
            return False

    def test_qemu_started_late_in_the_grace_window_is_killed(self):
        self.go("1")
        self.assertFalse(self.alive(self.child), "qemu was orphaned by destroy")

    def test_qemu_without_a_pid_file_is_found_by_its_open_files_and_killed(self):
        self.go("0")
        self.assertFalse(self.alive(self.child), "qemu without qemu.pid was orphaned by destroy")


class FakeProc:
    pid = 4242

    def __init__(self, polls_alive):
        self.n, self.polls_alive = 0, polls_alive

    def poll(self):
        self.n += 1
        return None if self.n <= self.polls_alive else 0


class FakeHost:
    root = False

    def __init__(self, clock, free=10 << 30, used=0, serial=0, polls_alive=10 ** 9):
        self.clock, self.free, self.used, self.serial = clock, free, used, serial
        self.proc = FakeProc(polls_alive)

    def run(self, argv, timeout=None):
        return types.SimpleNamespace(returncode=0, stderr="")

    def build_iso(self, src, dst):
        pass

    def kvm_gid(self):
        return 0

    def popen(self, cmd, errpath, pass_fds=()):
        return self.proc

    def used_bytes(self, path):
        return self.serial if path.endswith("serial.log") else self.used

    def free_bytes(self, path):
        return self.free


class SuperviseTests(unittest.TestCase):
    """supervise() with a fake host and a fake clock: which condition stops a running VM, and that the folder is removed."""

    def setUp(self):
        self.d = tempfile.mkdtemp(dir=os.environ.get("TMPDIR"))
        os.chmod(self.d, 0o700)
        self.path = os.path.join(self.d, "garm-vm1")
        os.mkdir(self.path, 0o700)
        self.allow = 1000
        self.clock, self.killed, self.removed = FakeClock(), [], []

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def go(self, host, **st):
        st.setdefault("max_lifetime_min", 360)
        with open(os.path.join(self.path, gpq.META), "w") as f:
            f.write(json.dumps({"name": "vm1", "allow": self.allow}))
        settings = gpq.Settings(tmp=self.d, **st)
        out = io.StringIO()
        image = types.SimpleNamespace(fd=-1, close=lambda: None)
        def rm(path, fd, log=None):
            self.removed.append(path)
            os.close(fd)
        with contextlib.redirect_stdout(out), \
             mock.patch.object(gpq, "newest_image", lambda cfg: image), \
             mock.patch.object(gpq, "_kill", lambda proc: self.killed.append(proc.pid)), \
             mock.patch.object(gpq.signal, "signal", lambda *a: None), \
             mock.patch.object(gpq.time, "sleep", lambda s: None), \
             mock.patch.object(gpq.ci, "write_seed_dir", lambda *a: None), \
             mock.patch.object(gpq.ci, "seed_files", lambda *a: {}), \
             mock.patch.object(gpq.ci, "_rm_at", lambda *a: None), \
             mock.patch.object(gpq.ci, "_open_for_qemu", lambda *a, **k: -1), \
             mock.patch.object(gpq.ci, "_open_serial", lambda *a: -1), \
             mock.patch.object(gpq.ci, "_close_all", lambda fds: None), \
             mock.patch.object(gpq.ci, "qemu_cmd", lambda *a, **k: ["qemu"]), \
             mock.patch.object(gpq.ci, "remove_made_dir", rm):
            state = gpq.supervise("garm-vm1", settings, {"jit": "x", "repo": "a/b"}, host=host,
                                  sleep=self.clock.sleep, clock=self.clock.time)
        events = [json.loads(l) for l in out.getvalue().splitlines() if l.startswith("{")]
        return state, events

    def end_event(self, events):
        return [e for e in events if e["event"] == "vm_end"][0]

    def test_lifetime_kill(self):
        state, ev = self.go(FakeHost(self.clock), max_lifetime_min=2)
        self.assertEqual(state, "stopped")
        self.assertEqual(self.killed, [4242])
        self.assertIn("max lifetime (2 min)", self.end_event(ev)["reason"])
        self.assertGreaterEqual(self.end_event(ev)["seconds"], 120)
        self.assertLess(self.end_event(ev)["seconds"], 125)       # not earlier, not much later
        self.assertEqual(self.removed, [self.path])

    def test_lifetime_default_is_360_minutes(self):
        state, ev = self.go(FakeHost(self.clock), max_lifetime_min=gpq.Settings().max_lifetime_min)
        self.assertGreaterEqual(self.end_event(ev)["seconds"], 360 * 60)
        self.assertLess(self.end_event(ev)["seconds"], 360 * 60 + 5)

    def test_tmpfs_floor_kill(self):
        state, ev = self.go(FakeHost(self.clock, free=gpq.ci.TMPFS_FLOOR - 1))
        self.assertEqual(state, "stopped")
        self.assertEqual(self.killed, [4242])
        self.assertIn("is full", self.end_event(ev)["reason"])
        self.assertLess(self.end_event(ev)["seconds"], 5)

    def test_disk_allowance_kill(self):
        state, ev = self.go(FakeHost(self.clock, used=400))     # 4 files x 400 > allow 1000
        self.assertEqual(state, "stopped")
        self.assertEqual(self.killed, [4242])
        self.assertIn("disk allowance", self.end_event(ev)["reason"])

    def test_disk_within_allowance_is_not_killed(self):
        state, ev = self.go(FakeHost(self.clock, used=100, polls_alive=5))
        self.assertEqual(state, "done")
        self.assertEqual(self.killed, [])

    def test_serial_cap_kill(self):
        self.allow = 0                                             # disk allowance check off: only the serial cap can fire
        state, ev = self.go(FakeHost(self.clock, serial=gpq.ci.SERIAL_CAP + 1))
        self.assertEqual(state, "stopped")
        self.assertIn("serial", self.end_event(ev)["reason"])

    def test_natural_exit_is_done_and_folder_removed(self):
        state, ev = self.go(FakeHost(self.clock, polls_alive=3))
        self.assertEqual(state, "done")
        self.assertEqual(self.killed, [])
        self.assertEqual(self.removed, [self.path])


DEPLOY = os.path.join(HERE, "..", "..", "deploy-pilot.sh")


class DeployScriptTests(unittest.TestCase):
    """The deploy script cannot run here (root, docker); check its pure parts and the properties the review asked for."""

    @classmethod
    def setUpClass(cls):
        cls.text = open(DEPLOY).read()

    def bash(self, script, **env):
        import subprocess
        r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=dict(os.environ, **env), timeout=30)
        return r

    def function(self, name):
        import re
        m = re.search(r"^%s\(\) +\{[^\n]*\}[ \t]*$" % name, self.text, re.M) or re.search(r"^%s\(\) +\{.*?^\}" % name, self.text, re.S | re.M)
        self.assertIsNotNone(m, name)
        return m.group(0)

    def test_render_is_literal_for_awkward_secret_values(self):
        for secret in ("a&b|c", "x\\1&&", "p/q;r$s`t'u\"v", "@@OTHER@@", "&"):
            r = self.bash(self.function("render") + '\nprintf \'k = "@@A@@"\\nm = @@B@@ # @@A@@\\n\' | render A B',
                          A=secret, B="[\"192.0.2.0/24\"]")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(r.stdout, 'k = "%s"\nm = ["192.0.2.0/24"] # %s\n' % (secret, secret))

    def test_config_binds_loopback_and_nothing_is_published(self):
        cfg = open(os.path.join(HERE, "..", "..", "config.toml.example")).read()
        self.assertIn('bind = "127.0.0.1"', cfg)
        self.assertNotIn("0.0.0.0", [l.split("#")[0] for l in cfg.splitlines() if "bind" in l and "=" in l][0])
        self.assertNotRegex(self.text, r"(^|\s)-p\s+\S*9997")
        self.assertNotIn("0.0.0.0", self.text)

    def test_every_url_is_loopback(self):
        import re
        self.assertEqual(re.findall(r"https?://[^/\"' ]+:\d+", self.text), ["http://127.0.0.1:9997"])
        self.assertIn('callback-url "$API/api/v1/callbacks"', self.text)

    def test_cli_runs_only_through_docker_exec(self):
        self.assertIn('docker exec -e HOME=/cli-home "$SIDECAR" garm-cli "$@"', self.function("cli"))
        self.assertNotIn("bin/garm-cli\" ", self.text.replace("$APPDATA/bin/garm-cli:/usr/local/bin/garm-cli:ro", ""))

    def test_max_runners_derives_from_max_vms_and_is_refused_above(self):
        self.assertIn('MAX_RUNNERS="${MAX_RUNNERS:-$MAX_VMS}"', self.text)
        self.assertNotIn('MAX_RUNNERS:-3', self.text)
        self.assertRegex(self.function("preflight"), r'\[ "\$MAX_RUNNERS" -le "\$MAX_VMS" \] \|\| die')
        self.assertIn("MAX_VMS", open(os.path.join(HERE, "..", "garm-provider-qemu.toml.example")).read())

    def test_rollback_deletes_the_scale_set_before_stopping_the_sidecar(self):
        rb = self.function("rollback")
        self.assertLess(rb.index("delete_scaleset"), rb.index("docker stop"))
        d = self.function("delete_scaleset")
        self.assertIn('cli scaleset delete "$sid"', d)
        self.assertIn("not found", d)

    def test_has_is_an_exact_match(self):
        h = self.function("has")
        self.assertIn('x.get("name") == sys.argv[1]', h)
        self.assertNotIn("grep", h)

    def test_no_sed_substitution_of_values(self):
        self.assertNotIn("sed -e \"s|@@", self.text)
        self.assertNotIn('sed -i "s|', self.text)


FAKE_DOCKER = """#!/bin/sh
# fake docker: `inspect` says everything runs; `exec [-i] [-e K=V] CONTAINER cmd...` runs cmd locally (fake garm-cli is on PATH)
case "$1" in
  inspect) echo true; exit 0;;
  exec) shift
        while [ "$1" = -i ] || [ "$1" = -e ]; do [ "$1" = -e ] && shift; shift; done
        shift; exec "$@";;
esac
exit 99
"""

FAKE_GARM_CLI = """#!/usr/bin/env python3
# fake garm-cli with the v0.2.2 delete rule: refuses while the scale set is enabled or has instances
import json, os, sys
st_path, log_path = os.environ["FAKE_STATE"], os.environ["FAKE_LOG"]
st = json.load(open(st_path))
a = sys.argv[1:]
open(log_path, "a").write(" ".join(a) + "\\n")
def save(): json.dump(st, open(st_path, "w"))
def out(o): print(json.dumps(o))
if a[:2] == ["repo", "list"]:
    out([{"id": "repo-1", "name": os.environ["REPO_NAME"], "owner": os.environ["REPO_OWNER"]}])
elif a[:2] == ["scaleset", "list"]:
    out([] if st["gone"] else [{"id": "ss-1", "name": os.environ["SCALESET"]}])
elif a[:2] == ["scaleset", "update"]:
    if st["gone"]: print("scale set not found", file=sys.stderr); sys.exit(1)
    if "--enabled=false" in a: st["enabled"] = False
    if "--min-idle-runners" in a and a[a.index("--min-idle-runners") + 1] == "0": st["min_idle"] = 0
    save()
elif a[:2] == ["scaleset", "show"]:
    if st["gone"]: print("scale set not found", file=sys.stderr); sys.exit(1)
    if not st["enabled"] and st["min_idle"] == 0 and st["instances"] > 0 and st["drain_after"] > 0:
        st["drain_after"] -= 1
        if st["drain_after"] == 0: st["instances"] = 0
        save()
    out({"id": "ss-1", "instances": [{"name": "r%d" % i} for i in range(st["instances"])]})
elif a[:2] == ["scaleset", "delete"]:
    if st["gone"] or st["delete_says_not_found"]: print("scale set not found", file=sys.stderr); sys.exit(1)
    if st["enabled"] or st["instances"] > 0:
        print("scale set is enabled or has runners", file=sys.stderr); sys.exit(1)
    st["gone"] = True; save()
else:
    sys.exit(2)
"""


class DeleteScalesetBehaviourTests(unittest.TestCase):
    """Runs the real delete_scaleset() against a fake garm-cli that enforces GARM v0.2.2's delete rule."""

    @classmethod
    def setUpClass(cls):
        cls.text = open(DEPLOY).read()

    def setUp(self):
        self.d = tempfile.mkdtemp(dir=os.environ.get("TMPDIR"))
        self.bindir = os.path.join(self.d, "bin")
        os.mkdir(self.bindir)
        for name, body in (("docker", FAKE_DOCKER), ("garm-cli", FAKE_GARM_CLI)):
            path = os.path.join(self.bindir, name)
            open(path, "w").write(body)
            os.chmod(path, 0o755)
        self.state, self.log, self.mark = (os.path.join(self.d, n) for n in ("state.json", "calls.log", "mark"))
        open(self.mark, "w").close()

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def function(self, name):
        return DeployScriptTests.function(self, name)

    def run_fn(self, force="0", timeout_s="3", **state):
        import subprocess
        st = dict(gone=False, enabled=True, min_idle=1, instances=1, drain_after=2, delete_says_not_found=False)
        st.update(state)
        json.dump(st, open(self.state, "w"))
        open(self.log, "w").close()
        script = "set -euo pipefail\n" + "\n".join(self.function(f) for f in ("log", "die", "cli", "pyc", "delete_failed", "delete_scaleset")) \
            + "\ndelete_scaleset\n"
        env = dict(os.environ, PATH=self.bindir + os.pathsep + os.environ["PATH"], FAKE_STATE=self.state, FAKE_LOG=self.log,
                   CLI_MARK=self.mark, SIDECAR="sc", REPO_NAME="repo", REPO_OWNER="owner", SCALESET="garm-unraid",
                   ROLLBACK_FORCE=force, ROLLBACK_DRAIN_TIMEOUT=timeout_s, ROLLBACK_POLL_S="0.1")
        r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env, timeout=60)
        return r, json.load(open(self.state)), open(self.log).read().splitlines()

    def test_live_scale_set_is_disabled_drained_then_deleted(self):
        r, st, calls = self.run_fn()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(st["gone"])
        upd = [c for c in calls if c.startswith("scaleset update")]
        self.assertEqual(len(upd), 1)
        self.assertIn("--enabled=false", upd[0])
        self.assertIn("--min-idle-runners 0", upd[0])
        kinds = [" ".join(c.split()[:2]) for c in calls]
        self.assertLess(kinds.index("scaleset update"), kinds.index("scaleset show"))
        self.assertLess(len(kinds) - 1 - kinds[::-1].index("scaleset show"), kinds.index("scaleset delete"))
        self.assertEqual(kinds.count("scaleset delete"), 1)

    def test_never_drains_fails_clearly_without_deleting(self):
        r, st, calls = self.run_fn(timeout_s="1", drain_after=0)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("scale set", r.stderr)
        self.assertIn("runners still attached", r.stderr)
        self.assertFalse(st["gone"])
        self.assertTrue(any("--bypass-github-errors" in c for c in calls))     # only tried after the timeout

    def test_no_bypass_when_it_drained(self):
        r, st, calls = self.run_fn(delete_says_not_found=False)
        self.assertFalse(any("--bypass-github-errors" in c for c in calls))

    def test_force_continues_when_it_never_drains(self):
        r, st, calls = self.run_fn(force="1", timeout_s="1", drain_after=0)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("ROLLBACK_FORCE", r.stdout)
        self.assertFalse(st["gone"])

    def test_already_gone_is_success(self):
        r, st, calls = self.run_fn(gone=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(any(c.startswith("scaleset delete") for c in calls))

    def test_gone_between_list_and_delete_is_success(self):
        r, st, calls = self.run_fn(delete_says_not_found=True, instances=0, drain_after=0)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("already gone", r.stdout)


class MemoryGuardAndKeyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = open(DEPLOY).read()

    def guard(self, mem, tmpfs, max_vms, vm_gb="16"):
        import subprocess
        fn = lambda n: DeployScriptTests.function(self, n)
        script = "set -euo pipefail\n" + "\n".join(fn(f) for f in ("die", "size_mib", "memory_guard")) + "\nmemory_guard\n"
        src = tempfile.mkdtemp(dir=os.environ.get("TMPDIR"))
        self.addCleanup(shutil.rmtree, src, True)
        os.mkdir(os.path.join(src, "provider"))
        open(os.path.join(src, "provider", "garm-provider-qemu.toml.example"), "w").write("vm_mem_gb = %s\n" % vm_gb)
        env = dict(os.environ, SIDECAR_MEM=mem, SIDECAR_TMPFS=tmpfs, MAX_VMS=max_vms, SRC=src)
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env, timeout=30)

    def test_vm_mem_gb_env_cannot_shrink_what_the_guard_checks(self):
        # The provider's toml takes vm_mem_gb from the example as-is, so an env value must not change the guard's sum.
        import subprocess
        fn = lambda n: DeployScriptTests.function(self, n)
        script = "set -euo pipefail\n" + "\n".join(fn(f) for f in ("die", "size_mib", "memory_guard")) + "\nmemory_guard\n"
        env = dict(os.environ, SIDECAR_MEM="30g", SIDECAR_TMPFS="24g", MAX_VMS="1", VM_MEM_GB="1",
                   SRC=os.path.join(HERE, "..", ".."))
        self.assertNotEqual(subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env, timeout=30).returncode, 0)

    def test_refuses_when_memory_is_below_tmpfs_plus_vms(self):
        r = self.guard("30g", "24g", "1")           # needs 40
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("SIDECAR_MEM", r.stderr)
        self.assertNotEqual(self.guard("48g", "24g", "2").returncode, 0)    # needs 56
        self.assertNotEqual(self.guard("40959m", "24g", "1").returncode, 0)

    def test_accepts_exactly_enough_and_scales_with_max_vms(self):
        self.assertEqual(self.guard("40g", "24g", "1").returncode, 0)
        self.assertEqual(self.guard("56g", "24g", "2").returncode, 0)
        self.assertEqual(self.guard("1t", "24g", "3", vm_gb="8").returncode, 0)

    def test_vm_memory_is_read_from_the_shipped_provider_config(self):
        import subprocess
        fn = lambda n: DeployScriptTests.function(self, n)
        script = "set -euo pipefail\n" + "\n".join(fn(f) for f in ("die", "size_mib", "memory_guard")) + "\nmemory_guard\n"
        src = os.path.join(HERE, "..", "..")
        env = dict(os.environ)
        env.update(SIDECAR_MEM="30g", SIDECAR_TMPFS="24g", MAX_VMS="1", SRC=src)
        r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env, timeout=30)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("16 GB", r.stderr)
        env["SIDECAR_MEM"] = "40g"
        self.assertEqual(subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env, timeout=30).returncode, 0)

    def test_preflight_calls_the_guard(self):
        self.assertIn("memory_guard", DeployScriptTests.function(self, "preflight"))

    def test_key_is_piped_never_written_to_a_file(self):
        import subprocess
        d = tempfile.mkdtemp(dir=os.environ.get("TMPDIR"))
        try:
            bindir = os.path.join(d, "bin")
            os.mkdir(bindir)
            rec = os.path.join(d, "stdin.rec")
            open(os.path.join(bindir, "docker"), "w").write(
                "#!/bin/sh\ncat > \"$REC\"\nprintf '%s\\n' \"$*\" > \"$REC.args\"\n")
            os.chmod(os.path.join(bindir, "docker"), 0o755)
            key = os.path.join(d, "fake.pem")
            open(key, "w").write("FAKE-KEY-FOR-TESTS\n")
            fn = lambda n: DeployScriptTests.function(self, n)
            # the credentials-add step of garm_setup, lifted out of its `else` branch
            body = DeployScriptTests.function(self, "garm_setup")
            a = body.index("    local rc=0")
            b = body.index('    log "credentials added"')
            script = ("set -euo pipefail\n" + "\n".join(fn(f) for f in ("log", "die", "cli_in"))
                      + "\n" + body[a:b].replace("    local rc=0", "rc=0") + "\n")
            env = dict(os.environ, PATH=bindir + os.pathsep + os.environ["PATH"], REC=rec, KEY_SRC=key, SIDECAR="sc",
                       CRED_NAME="c", APP_ID="1", INST_ID="2")
            r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(open(rec).read(), "FAKE-KEY-FOR-TESTS\n")
            args = open(rec + ".args").read()
            self.assertIn("exec -i", args)
            self.assertIn("--private-key-path /dev/stdin", args)
            self.assertNotIn("fake.pem", args)
            self.assertNotIn("/tmp/app.pem", self.text)
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
