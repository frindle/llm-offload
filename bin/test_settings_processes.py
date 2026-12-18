#!/usr/bin/env python3
"""Settings-page precedence in every process that reads Darkbloom settings, and a simulated container restart for the
Anthropic key. Fake values only.   python3 -m pytest test_settings_processes.py"""
import importlib.util, os, subprocess, sys, tempfile, unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import queue_config as qc

FAKE = "sk-ant-FAKE0123456789abcdef"
KEYS = ("QUEUE_ENV_FILE", "DARKBLOOM_API_KEY", "DARKBLOOM_BASE_URL", "DARKBLOOM_LANE_FROM_ENV", "DARKBLOOM_KEY_FROM_ENV",
        "ANTHROPIC_API_KEY", "PROMPT_PAID_KEY_FILE", "CPU_LANE_LLM_LOCAL_JSON", "DARKBLOOM_LOCAL_JSON")


def load(name, fname):
    loader = SourceFileLoader(name, str(HERE / fname))
    spec = importlib.util.spec_from_loader(name, loader)
    m = importlib.util.module_from_spec(spec)
    loader.exec_module(m)
    return m


def reset():
    qc._ENV_FILE_CACHE.update(path=None, sig=None, data={})


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.f = self.dir / "settings.env"
        self.saved = dict(os.environ)
        for k in KEYS:
            os.environ.pop(k, None)
        os.environ["DARKBLOOM_LOCAL_JSON"] = str(self.dir / "nope.json")        # no vendor file: the container case
        os.environ["CPU_LANE_LLM_LOCAL_JSON"] = str(self.dir / "nope.json")
        os.environ["QUEUE_ENV_FILE"] = str(self.f)
        reset()

    def tearDown(self):
        os.environ.clear(); os.environ.update(self.saved)
        self.tmp.cleanup()

    def put(self, text):
        self.f.write_text(text)
        st = os.stat(self.f)
        os.utime(self.f, ns=(st.st_atime_ns, st.st_mtime_ns + 7_000_000_000))
        reset()


class ProcessReads(Base):
    """For each process: the settings value wins over the environment, an empty value is off, an absent line falls back."""

    def test_plex_bypass_api_key(self):
        try:
            import plex_bypass_http as ph
        except ImportError:
            if os.environ.get("GITHUB_ACTIONS"):   # CI only: plex_bypass* is a separate project, left out of the public repo
                self.skipTest("plex_bypass_http is not in the public repo")
            raise
        os.environ["DARKBLOOM_API_KEY"] = "env-key-0123456789"
        os.environ["HOME"] = str(self.dir)                                       # KEY_FILE fallback finds nothing
        self.assertEqual(ph._api_key(), "env-key-0123456789")                    # absent: env
        self.put("DARKBLOOM_API_KEY=file-key-0123456789\n")
        self.assertEqual(ph._api_key(), "file-key-0123456789")                   # settings win
        self.put("DARKBLOOM_API_KEY=\n")
        self.assertNotEqual(ph._api_key(), "env-key-0123456789")                 # empty: the env key is not used

    def test_deadman_health_url(self):
        dm = load("qdm_t", "queue-deadman.py")
        os.environ["DARKBLOOM_BASE_URL"] = "http://192.0.2.1:8000/v1"
        self.assertEqual(dm.health_url(self.dir), "http://192.0.2.1:8000/health")
        self.put("DARKBLOOM_BASE_URL=http://192.0.2.2:9/v1\n")
        self.assertEqual(dm.health_url(self.dir), "http://192.0.2.2:9/health")
        self.put("DARKBLOOM_BASE_URL=\n")
        self.assertEqual(dm.health_url(self.dir), "http://127.0.0.1:8000/health")

    def test_cpu_lane_upstream(self):
        import cpu_lane
        os.environ["DARKBLOOM_BASE_URL"] = "http://127.0.0.1:1111"
        self.assertEqual(cpu_lane.llm_upstream()[0], "http://127.0.0.1:1111")
        self.put("DARKBLOOM_BASE_URL=http://127.0.0.1:2222\n")
        self.assertEqual(cpu_lane.llm_upstream()[0], "http://127.0.0.1:2222")
        self.put("DARKBLOOM_BASE_URL=\n")
        self.assertEqual(cpu_lane.llm_upstream(), (None, None))                  # cleared: off, env ignored

    def test_lane_plan_default_base(self):
        import lane_plan
        os.environ["DARKBLOOM_BASE_URL"] = "http://192.0.2.1:1"
        rec = {"api_key": "k"}
        self.assertEqual(lane_plan.base_from_record(rec), "http://192.0.2.1:1")
        self.put("DARKBLOOM_BASE_URL=http://192.0.2.5:5\n")
        self.assertEqual(lane_plan.base_from_record(rec), "http://192.0.2.5:5")
        self.put("DARKBLOOM_BASE_URL=\n")
        self.assertEqual(lane_plan.base_from_record(rec), "http://127.0.0.1:8000")

    def test_worker_known_host(self):
        w = load("ow_t", "ollama-worker.py")
        os.environ["DARKBLOOM_BASE_URL"] = "http://192.0.2.1:1"
        self.assertTrue(w._darkbloom_known_host("http://192.0.2.1:1"))
        self.put("DARKBLOOM_BASE_URL=http://192.0.2.7:7\n")
        self.assertTrue(w._darkbloom_known_host("http://192.0.2.7:7"))
        self.assertFalse(w._darkbloom_known_host("http://192.0.2.1:1"))
        self.put("DARKBLOOM_BASE_URL=\n")
        self.assertFalse(w._darkbloom_known_host("http://192.0.2.1:1"))

    def test_worker_key_rotation_gate(self):
        w = load("ow_t2", "ollama-worker.py")
        os.environ["DARKBLOOM_API_KEY"] = "env-key-0123456789"
        self.assertFalse(w._darkbloom_key_rotated_retry_legacy("http://192.0.2.1:1", {}))     # env key: no rotation retry
        self.put("DARKBLOOM_API_KEY=\n")
        # a cleared key is not "a key from the environment": the gate no longer short-circuits on it
        self.assertFalse(bool(qc.darkbloom_setting("DARKBLOOM_API_KEY")))

    def test_mini_swe_runner_read_local(self):
        m = load("msr_t", "mini-swe-runner.py")
        m.LOCAL_JSON = self.dir / "nope.json"
        os.environ["DARKBLOOM_BASE_URL"] = "http://192.0.2.1:1"
        self.assertEqual(m._read_local()["base_url"], "http://192.0.2.1:1/v1")
        self.put("DARKBLOOM_BASE_URL=http://192.0.2.9:9\n")
        self.assertEqual(m._read_local()["base_url"], "http://192.0.2.9:9/v1")
        self.put("DARKBLOOM_BASE_URL=\nDARKBLOOM_API_KEY=\n")
        with self.assertRaises(OSError):
            m._read_local()                                                      # both off: no endpoint at all

    def test_lane_job_keeps_its_own_env(self):
        """A job the daemon starts on a route lane carries that lane's endpoint; the settings value must not replace it."""
        os.environ["DARKBLOOM_BASE_URL"] = "http://192.0.2.1:1"
        os.environ["DARKBLOOM_LANE_FROM_ENV"] = "1"
        self.put("DARKBLOOM_BASE_URL=http://192.0.2.9:9\n")
        self.assertEqual(qc.darkbloom_setting("DARKBLOOM_BASE_URL"), "http://192.0.2.1:1")

    def test_daemon_base_follows_a_clear(self):
        """Regression: ollama-queue.py read the default base from the environment once, at import."""
        os.environ["DARKBLOOM_BASE_URL"] = "http://192.0.2.1:1"
        self.put("DARKBLOOM_API_KEY=FAKE_SENTINEL_KEY_0123456789\nDARKBLOOM_BASE_URL=\n")
        q = load("q_probe_clear", "ollama-queue.py")
        self.assertEqual(q._darkbloom_base_from_record({"api_key": "k"}), "http://127.0.0.1:8000")
        self.put("DARKBLOOM_BASE_URL=http://192.0.2.9:9\n")
        self.assertEqual(q._darkbloom_base_from_record({"api_key": "k"}), "http://192.0.2.9:9")


class RestartKeepsClear(Base):
    def test_clear_survives_a_restart_with_the_old_env(self):
        home = self.dir / "home"
        home.mkdir()
        (self.dir / "settings").mkdir(mode=0o700)
        sf = self.dir / "settings" / "settings.env"
        sf.write_text("ANTHROPIC_API_KEY=\n")
        kf = home / ".config" / "ollama-queue" / "anthropic-key"
        env = dict(os.environ, HOME=str(home), QUEUE_ENV_FILE=str(sf), QUEUE_BIN_DIR=str(HERE), ANTHROPIC_API_KEY=FAKE,
                   GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="t@example.test", QUEUE_STATE_DIR=str(home / "state"),
                   PYTHONPATH=str(HERE), PROMPT_PAID_KEY_FILE=str(kf))
        kf.parent.mkdir(parents=True); kf.write_text(FAKE)                       # left by an earlier start
        p = subprocess.run(["bash", str(HERE / "queue-image" / "entrypoint.sh"), "true"], env=env, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn(FAKE, p.stdout + p.stderr)
        self.assertFalse(kf.exists(), "the key file must not come back from the container's old env")
        os.environ.update(HOME=str(home), QUEUE_ENV_FILE=str(sf), PROMPT_PAID_KEY_FILE=str(kf), ANTHROPIC_API_KEY=FAKE)
        reset()
        import prompt_paid
        self.assertEqual(prompt_paid.read_key(), "")
        # absent line: the old behaviour (env -> key file); set line: the env value is not written
        sf.write_text("OTHER=1\n")
        subprocess.run(["bash", str(HERE / "queue-image" / "entrypoint.sh"), "true"], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(kf.read_text(), FAKE)
        kf.unlink()
        sf.write_text("ANTHROPIC_API_KEY=sk-ant-OTHERFAKE0123456789\n")
        subprocess.run(["bash", str(HERE / "queue-image" / "entrypoint.sh"), "true"], env=env, capture_output=True, text=True, timeout=60)
        self.assertFalse(kf.exists())

    def test_unreadable_settings_file_does_not_write_the_key(self):
        """Regression: a settings file that cannot be read must not let the environment key be written back."""
        home = self.dir / "home"
        home.mkdir()
        (self.dir / "settings").mkdir(mode=0o700)
        sf = self.dir / "settings" / "settings.env"
        sf.write_text("ANTHROPIC_API_KEY=\n")
        sf.chmod(0)
        if os.access(sf, os.R_OK):
            self.skipTest("running as root")
        kf = home / ".config" / "ollama-queue" / "anthropic-key"
        env = dict(os.environ, HOME=str(home), QUEUE_ENV_FILE=str(sf), QUEUE_BIN_DIR=str(HERE), ANTHROPIC_API_KEY=FAKE,
                   GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="t@example.test", QUEUE_STATE_DIR=str(home / "state"),
                   PYTHONPATH=str(HERE), PROMPT_PAID_KEY_FILE=str(kf))
        p = subprocess.run(["bash", str(HERE / "queue-image" / "entrypoint.sh"), "true"], env=env, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertFalse(kf.exists())
        self.assertNotIn(FAKE, p.stdout + p.stderr)
        sf.chmod(0o600)


if __name__ == "__main__":
    unittest.main()
