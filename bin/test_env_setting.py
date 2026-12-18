#!/usr/bin/env python3
"""Tests for queue_config.env_setting (the settings file the web UI writes) and for prompt_paid reading its key, apps
and caps live from that file. Fake values only.   python3 -m pytest test_env_setting.py"""
import os, sys, tempfile, unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import queue_config as qc

FAKE_KEY = "sk-ant-FAKE0123456789abcdef"


def bump(p):
    """Make the file's signature differ even when size and the filesystem clock tick are the same."""
    st = os.stat(p)
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))


class EnvSetting(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.f = Path(self.tmp.name) / "settings.env"
        self.saved = dict(os.environ)
        for k in ("QUEUE_ENV_FILE", "DEMO_A", "DEMO_B", "DARKBLOOM_API_KEY", "DARKBLOOM_BASE_URL", "ANTHROPIC_API_KEY",
                  "PROMPT_PAID_APPS", "PROMPT_PAID_DAILY_USD", "PROMPT_PAID_MONTHLY_USD", "PROMPT_PAID_KEY_FILE"):
            os.environ.pop(k, None)
        qc._ENV_FILE_CACHE.update(path=None, sig=None, data={})

    def tearDown(self):
        os.environ.clear(); os.environ.update(self.saved)
        self.tmp.cleanup()

    def use(self, text):
        self.f.write_text(text)
        os.environ["QUEUE_ENV_FILE"] = str(self.f)

    def test_file_wins_over_env(self):
        os.environ["DEMO_A"] = "from-env"
        self.use("DEMO_A=from-file\n")
        self.assertEqual(qc.env_setting("DEMO_A"), "from-file")
        self.assertEqual(qc.env_setting("DEMO_B", "dflt"), "dflt")
        os.environ["DEMO_B"] = "only-env"
        self.assertEqual(qc.env_setting("DEMO_B"), "only-env")

    def test_present_empty_line_wins_over_env(self):
        os.environ["DEMO_A"] = "from-env"
        self.use("DEMO_A=\n")
        self.assertEqual(qc.env_setting("DEMO_A"), "")                   # explicit off
        self.assertEqual(qc.env_file_entry("DEMO_A"), (True, ""))
        self.assertEqual(qc.env_file_entry("DEMO_B"), (False, ""))
        self.assertEqual(qc.env_setting("DEMO_B", "d"), "d")             # absent, no env: default
        self.use("OTHER=1\n")                                            # line gone: env applies again
        bump(self.f)                                                     # same size as before: a coarse fs clock must not hide the change
        self.assertEqual(qc.env_setting("DEMO_A"), "from-env")

    def test_hand_replaced_file_new_inode_is_seen(self):
        self.use("DEMO_A=one\n")
        self.assertEqual(qc.env_setting("DEMO_A"), "one")
        ino = os.stat(self.f).st_ino
        new = self.f.parent / "edited.tmp"
        new.write_text("DEMO_A=two\n")                                   # same size
        os.utime(new, ns=(1, os.stat(self.f).st_mtime_ns))                # same mtime too
        os.replace(new, self.f)
        self.assertNotEqual(os.stat(self.f).st_ino, ino)
        self.assertEqual(qc.env_setting("DEMO_A"), "two")

    def test_missing_file_and_unset_var_use_env(self):
        os.environ["DEMO_A"] = "from-env"
        self.assertEqual(qc.env_setting("DEMO_A"), "from-env")            # QUEUE_ENV_FILE unset
        os.environ["QUEUE_ENV_FILE"] = str(self.f)                        # set, file missing
        self.assertEqual(qc.env_setting("DEMO_A"), "from-env")
        self.f.mkdir()                                                    # a directory (docker made one)
        self.assertEqual(qc.env_setting("DEMO_A"), "from-env")
        self.assertIsNone(qc.env_setting("DEMO_B"))

    def test_quotes_comments_and_repeats(self):
        self.use("# DEMO_A=commented\n\nexport DEMO_A = plain # trailing\nDEMO_B='quoted # kept'\n"
                 "DEMO_C=\"dq\"\nDEMO_D=#notvalue\nDEMO_E=a#b\nDEMO_A=last\nnot a line\n")
        self.assertEqual(qc.env_setting("DEMO_A"), "last")
        self.assertEqual(qc.env_setting("DEMO_B"), "quoted # kept")
        self.assertEqual(qc.env_setting("DEMO_C"), "dq")
        self.assertEqual(qc.env_setting("DEMO_D"), "")                   # a present line, empty value
        self.assertEqual(qc.env_setting("DEMO_E"), "a#b")
        self.assertEqual(qc.parse_env_text("DEMO_A=plain # c\n")["DEMO_A"], "plain")

    def test_cache_refreshes_on_change(self):
        self.use("DEMO_A=one\n")
        self.assertEqual(qc.env_setting("DEMO_A"), "one")
        self.f.write_text("DEMO_A=two\n")           # same size, maybe same mtime tick
        bump(self.f)
        self.assertEqual(qc.env_setting("DEMO_A"), "two")
        self.f.write_text("DEMO_A=three-longer\n")  # size change
        self.assertEqual(qc.env_setting("DEMO_A"), "three-longer")

    def test_cache_not_reread_when_unchanged(self):
        self.use("DEMO_A=one\n")
        qc.env_setting("DEMO_A")
        self.assertEqual(qc._ENV_FILE_CACHE["data"], {"DEMO_A": "one"})
        qc._ENV_FILE_CACHE["data"] = {"DEMO_A": "marker"}       # a re-read would replace this
        self.assertEqual(qc.env_setting("DEMO_A"), "marker")

    def test_darkbloom_precedence(self):
        os.environ["DARKBLOOM_BASE_URL"] = "http://env.example:1"
        os.environ["DARKBLOOM_API_KEY"] = "env-key-0123456789abcdef"
        self.assertEqual(qc.darkbloom_setting("DARKBLOOM_BASE_URL"), "http://env.example:1")   # absent: env
        self.use("DARKBLOOM_BASE_URL=http://file.example:2\nDARKBLOOM_API_KEY=\n")
        self.assertEqual(qc.darkbloom_setting("DARKBLOOM_BASE_URL"), "http://file.example:2")  # file wins
        self.assertFalse(qc.darkbloom_setting("DARKBLOOM_API_KEY"))                            # empty = off
        self.assertFalse(qc._darkbloom_key({}))
        os.environ["DARKBLOOM_LANE_FROM_ENV"] = "1"          # a lane job: its own env is the truth
        self.assertEqual(qc.darkbloom_setting("DARKBLOOM_BASE_URL"), "http://env.example:1")
        self.assertEqual(qc.darkbloom_setting("DARKBLOOM_API_KEY"), "env-key-0123456789abcdef")

    def test_darkbloom_reads_the_file(self):
        os.environ["DARKBLOOM_BASE_URL"] = "http://old.example:1"
        self.use("DARKBLOOM_BASE_URL=http://new.example:2\nDARKBLOOM_API_KEY=%s\n" % FAKE_KEY)
        self.assertEqual(qc._setting_nonempty("DARKBLOOM_BASE_URL"), "http://new.example:2")
        self.assertEqual(qc._darkbloom_key({}), FAKE_KEY)
        self.assertEqual(qc.darkbloom_default_base(), "http://new.example:2")


class EnvFileShapes(unittest.TestCase):
    """Only ENOENT is absent. A symlink (dangling or not), a directory or a FIFO at the settings path is unreadable, so
    secrets fail closed; the values and the verdict come from one read."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.f = self.d / "settings.env"
        self.saved = dict(os.environ)
        os.environ["QUEUE_ENV_FILE"] = str(self.f)
        os.environ["DARKBLOOM_API_KEY"] = "FAKE_ENV_KEY_0123456789abcdef"
        os.environ["DEMO_A"] = "env-a"
        qc._ENV_FILE_CACHE.update(path=None, sig=None, data={})

    def tearDown(self):
        os.environ.clear(); os.environ.update(self.saved)
        self.tmp.cleanup()

    def assert_unreadable(self):
        d, bad = qc.env_file_read()
        self.assertEqual((d, bad), ({}, True))
        self.assertTrue(qc.env_file_unreadable())
        self.assertIsNone(qc.env_setting("DARKBLOOM_API_KEY"))
        self.assertEqual(qc.env_setting("DEMO_A"), "env-a")

    def test_symlink_to_a_readable_file(self):
        real = self.d / "real.env"
        real.write_text("DARKBLOOM_API_KEY=FAKE_LINKED_0123456789\n")
        self.f.symlink_to(real)
        self.assert_unreadable()

    def test_dangling_symlink(self):
        self.f.symlink_to(self.d / "nowhere.env")
        self.assert_unreadable()

    def test_directory(self):
        self.f.mkdir()
        self.assert_unreadable()

    def test_fifo_does_not_block(self):
        if not hasattr(os, "mkfifo"):
            self.skipTest("no mkfifo")
        os.mkfifo(str(self.f))
        self.assert_unreadable()

    def test_missing_is_absent(self):
        self.assertEqual(qc.env_file_read(), ({}, False))
        self.assertEqual(qc.env_setting("DARKBLOOM_API_KEY"), "FAKE_ENV_KEY_0123456789abcdef")

    def test_good_read_after_a_bad_one_is_not_flagged(self):
        """Regression: the verdict belongs to the read that produced the values, not to a flag a later call reset."""
        self.f.mkdir()
        self.assertTrue(qc.env_file_unreadable())
        self.f.rmdir()
        self.f.write_text("DARKBLOOM_API_KEY=\n")
        self.assertEqual(qc.env_file_read(), ({"DARKBLOOM_API_KEY": ""}, False))
        self.assertEqual(qc.env_setting("DARKBLOOM_API_KEY"), "")

    def test_env_setting_reads_once(self):
        calls = []
        real = qc.env_file_read
        def counting():
            calls.append(1)
            return real()
        qc.env_file_read = counting
        try:
            self.f.write_text("DEMO_A=file-a\n")
            self.assertEqual(qc.env_setting("DEMO_A"), "file-a")
        finally:
            qc.env_file_read = real
        self.assertEqual(len(calls), 1)


class DarkbloomDefaultBaseLive(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.f = Path(self.tmp.name) / "settings.env"
        self.saved = dict(os.environ)
        for k in ("DARKBLOOM_BASE_URL", "DARKBLOOM_LANE_FROM_ENV", "DARKBLOOM_KEY_FROM_ENV"):
            os.environ.pop(k, None)
        os.environ["QUEUE_ENV_FILE"] = str(self.f)
        qc._ENV_FILE_CACHE.update(path=None, sig=None, data={})

    def tearDown(self):
        os.environ.clear(); os.environ.update(self.saved)
        self.tmp.cleanup()

    def test_base_from_record_follows_a_settings_change(self):
        import darkbloom_chat as dbc
        rec = {"api_key": "FAKE_KEY_0123456789"}
        self.f.write_text("DARKBLOOM_BASE_URL=http://127.0.0.1:18001\n")
        self.assertEqual(dbc.base_from_record(rec), "http://127.0.0.1:18001")
        self.f.write_text("DARKBLOOM_BASE_URL=http://127.0.0.1:18002/\n")
        bump(self.f)
        self.assertEqual(dbc.base_from_record(rec), "http://127.0.0.1:18002")


class PromptPaidLive(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.f = Path(self.tmp.name) / "settings.env"
        self.kf = Path(self.tmp.name) / "key"
        self.saved = dict(os.environ)
        for k in ("ANTHROPIC_API_KEY", "PROMPT_PAID_APPS", "PROMPT_PAID_DAILY_USD", "PROMPT_PAID_MONTHLY_USD"):
            os.environ.pop(k, None)
        os.environ["PROMPT_PAID_KEY_FILE"] = str(self.kf)
        os.environ["QUEUE_ENV_FILE"] = str(self.f)
        qc._ENV_FILE_CACHE.update(path=None, sig=None, data={})
        import prompt_paid
        self.pp = prompt_paid

    def tearDown(self):
        os.environ.clear(); os.environ.update(self.saved)
        self.tmp.cleanup()

    def test_key_apps_caps_follow_the_file(self):
        self.assertEqual(self.pp.read_key(), "")
        self.f.write_text("ANTHROPIC_API_KEY=%s\nPROMPT_PAID_APPS=app-a,app-b\nPROMPT_PAID_DAILY_USD=1.5\n"
                          "PROMPT_PAID_MONTHLY_USD=9\n" % FAKE_KEY)
        self.assertEqual(self.pp.read_key(), FAKE_KEY)
        self.assertEqual(self.pp.allowed_apps(), {"app-a", "app-b"})
        self.assertEqual(self.pp.caps(), (1.5, 9.0))
        self.f.write_text("PROMPT_PAID_APPS=app-c\nPROMPT_PAID_DAILY_USD=0.25\n")          # key line removed
        bump(self.f)
        self.assertEqual(self.pp.read_key(), "")
        self.assertEqual(self.pp.allowed_apps(), {"app-c"})
        self.assertEqual(self.pp.caps(), (0.25, self.pp.MONTHLY_DEFAULT))

    def test_file_key_beats_key_file_beats_env(self):
        os.environ["ANTHROPIC_API_KEY"] = "env-key-0123456789abcdef"
        self.assertEqual(self.pp.read_key(), "env-key-0123456789abcdef")
        self.kf.write_text("keyfile-0123456789abcdef"); self.kf.chmod(0o600)
        self.assertEqual(self.pp.read_key(), "keyfile-0123456789abcdef")
        self.f.write_text("ANTHROPIC_API_KEY=%s\n" % FAKE_KEY)
        self.assertEqual(self.pp.read_key(), FAKE_KEY)

    def test_present_empty_key_line_means_no_key(self):
        os.environ["ANTHROPIC_API_KEY"] = "env-key-0123456789abcdef"
        self.kf.write_text("keyfile-0123456789abcdef"); self.kf.chmod(0o600)
        self.f.write_text("ANTHROPIC_API_KEY=\n")
        self.assertEqual(self.pp.read_key(), "")

    def test_unreadable_settings_file_fails_closed_for_secrets(self):
        """Regression: a cleared key must not come back from the environment because the file cannot be read."""
        os.environ["DARKBLOOM_API_KEY"] = "FAKE_ENV_KEY_0123456789abcdef"
        os.environ["DEMO_A"] = "env-a"
        self.f.write_text("DARKBLOOM_API_KEY=\n")
        os.environ["QUEUE_ENV_FILE"] = str(self.f)
        self.assertEqual(qc.env_setting("DARKBLOOM_API_KEY"), "")
        self.f.chmod(0)
        if os.access(self.f, os.R_OK):
            self.skipTest("running as root: chmod 0 does not block reads")
        os.utime(self.f, ns=(1, 10 ** 18))
        self.assertIsNone(qc.env_setting("DARKBLOOM_API_KEY"))
        self.assertTrue(qc.env_file_unreadable())
        self.assertEqual(qc.env_setting("DEMO_A"), "env-a")        # non-secrets keep the old fallback
        self.f.chmod(0o600)
        self.assertEqual(qc.env_setting("DARKBLOOM_API_KEY"), "")

    def test_missing_file_is_absent_not_an_error(self):
        os.environ["QUEUE_ENV_FILE"] = str(self.f)
        os.environ["DARKBLOOM_API_KEY"] = "FAKE_ENV_KEY_0123456789abcdef"
        self.assertEqual(qc.env_setting("DARKBLOOM_API_KEY"), "FAKE_ENV_KEY_0123456789abcdef")
        self.assertFalse(qc.env_file_unreadable())

    def test_prompt_paid_key_unreadable_file_means_no_key(self):
        os.environ["ANTHROPIC_API_KEY"] = "env-key-0123456789abcdef"
        self.f.write_text("ANTHROPIC_API_KEY=\n")
        self.f.chmod(0)
        if os.access(self.f, os.R_OK):
            self.skipTest("running as root")
        os.utime(self.f, ns=(1, 10 ** 18))
        self.assertEqual(self.pp.read_key(), "")


    def test_no_settings_file_is_the_old_behaviour(self):
        del os.environ["QUEUE_ENV_FILE"]
        os.environ["PROMPT_PAID_APPS"] = "x-app"
        self.assertEqual(self.pp.allowed_apps(), {"x-app"})
        self.kf.write_text("keyfile-0123456789abcdef"); self.kf.chmod(0o600)
        self.assertEqual(self.pp.read_key(), "keyfile-0123456789abcdef")


if __name__ == "__main__":
    unittest.main()
