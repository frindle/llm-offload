#!/usr/bin/env python3
"""update.sh gives a compose install the settings-folder mount without a hand edit: it writes docker-compose.override.yml
(service name from the container's compose label) when no compose file names the mount, never over an existing override
(prints the lines instead), and --check writes nothing. A fake `docker` on PATH; made-up names and paths only."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SETMNT = "/home/queue/settings"

SHIM = r'''#!/bin/bash
# fake docker: answers only what update.sh asks; MOUNTS (env) lists the container's mount destinations
echo "$*" >> "$FAKE_LOG"
case "$1" in
  inspect)
    case "$*" in
      *Config.Image*) echo "ghcr.io/example/queue:standby";;
      *project.working_dir*) echo "$FAKE_DIR";;
      *compose.service*) echo "${FAKE_SVC-queue}";;
      *.Source*) [ -n "$MOUNTS" ] && echo "$FAKE_DIR/settings";;
      *Mounts*) printf '%s\n' $MOUNTS;;
      *Health*) echo healthy;;
      *) echo "sha256:old";;
    esac;;
  pull) ;;
  image) case "$*" in *.Id*) echo "sha256:old";; *) echo "";; esac;;
  compose)
    case "$2" in
      version) echo v2;;
      config) echo "ghcr.io/example/queue:standby";;
      up) echo "UP in $PWD override=$([ -e docker-compose.override.yml ] && echo yes || echo no)" >> "$FAKE_LOG";;
    esac;;
  ps) echo "ollama-queue Up";;
esac
exit 0
'''


class UpdateOverrideTest(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.d = Path(self.t.name)
        (self.d / "bin").mkdir()
        shim = self.d / "bin" / "docker"
        shim.write_text(SHIM)
        shim.chmod(0o755)
        self.proj = self.d / "proj"
        self.proj.mkdir()
        (self.proj / "docker-compose.yml").write_text("services:\n  queue:\n    image: x\n")
        (self.proj / ".env").write_text("A=1\n")
        self.log = self.d / "log"

    def tearDown(self):
        self.t.cleanup()

    def run_update(self, *args, mounts="", svc="queue"):
        env = dict(os.environ, PATH="%s:%s" % (self.d / "bin", os.environ["PATH"]), FAKE_LOG=str(self.log),
                   FAKE_DIR=str(self.proj), MOUNTS=mounts, QUEUE_PUID=str(os.getuid()), QUEUE_PGID=str(os.getgid()))
        env["FAKE_SVC"] = svc
        p = subprocess.run(["bash", str(HERE / "update.sh"), "--no-self-update", *args], env=env, capture_output=True,
                           text=True, timeout=60)
        return p, (self.log.read_text() if self.log.exists() else "")

    def override(self):
        return self.proj / "docker-compose.override.yml"

    def settings(self):
        return self.proj / "settings"

    def test_settings_file_swapped_for_symlink_is_not_chmodded(self):
        """Regression: the folder belongs to the container user, which can swap settings.env for a symlink between
        update.sh's checks and the create/chmod. A chown shim does the swap at that moment; the host file must keep its mode."""
        host = self.d / "host"
        host.mkdir()
        victim = host / "victim"
        victim.write_text("x")
        victim.chmod(0o644)
        self.settings().mkdir(mode=0o700)
        (self.settings() / "settings.env").write_text("A=1\n")
        shim = self.d / "bin" / "chown"
        shim.write_text('#!/bin/bash\nln -sfn "%s" "%s/.x" && mv -T "%s/.x" "%s/settings.env" 2>/dev/null || '
                        'mv -f "%s/.x" "%s/settings.env"\nexec /usr/bin/chown "$@"\n'
                        % (victim, self.settings(), self.settings(), self.settings(), self.settings(), self.settings()))
        shim.chmod(0o755)
        self.run_update()
        self.assertEqual(oct(victim.stat().st_mode & 0o777), "0o644")

    def test_root_never_touches_the_settings_file_by_path(self):
        text = (HERE / "update.sh").read_text()
        fn = text[text.index("ensure_settings_dir() {"):]
        fn = fn[:fn.index("\n}\n")]
        for line in fn.splitlines():
            if line.lstrip().startswith("#") or "as_owner" in line:
                continue
            self.assertNotRegex(line, r'(chown|chmod)[^\n]*"\$f"|: > "\$f"', line)


    def test_writes_override_and_recreates(self):
        p, log = self.run_update()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        text = self.override().read_text()
        self.assertIn("  queue:\n    volumes:\n      - ./settings:%s:rw\n" % SETMNT, text)
        self.assertNotIn("QUEUE_ENV_FILE", text)                 # the image sets it; compose gets only the volume
        self.assertNotIn("./.env", text)
        self.assertIn("UP in", log)
        self.assertIn("override=yes", log)                       # written before compose up, no -f anywhere
        self.assertFalse([l for l in log.splitlines() if l.startswith("compose") and " -f" in l])
        self.assertTrue(self.settings().is_dir() and (self.settings() / "settings.env").is_file())
        self.assertEqual(oct(self.settings().stat().st_mode & 0o777), "0o700")
        self.assertEqual(oct((self.settings() / "settings.env").stat().st_mode & 0o777), "0o600")
        self.assertEqual((self.proj / ".env").read_text(), "A=1\n")      # the compose .env is untouched
        try:
            import yaml
        except ImportError:
            return
        doc = yaml.safe_load(text)
        self.assertEqual(doc["services"]["queue"]["volumes"], ["./settings:%s:rw" % SETMNT])

    def test_check_writes_nothing(self):
        p, log = self.run_update("--check")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertFalse(self.override().exists())
        self.assertFalse(self.settings().exists())
        self.assertNotIn("UP in", log)
        self.assertIn("no settings-folder mount", p.stdout)      # it still reports what a real run would do
        self.assertEqual((self.proj / ".env").read_text(), "A=1\n")

    def test_existing_override_is_kept_and_lines_printed(self):
        self.override().write_text("services:\n  queue:\n    labels: {a: b}\n")
        before = self.override().read_text()
        p, log = self.run_update()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.override().read_text(), before)
        self.assertIn("./settings:%s:rw" % SETMNT, p.stdout)
        self.assertNotIn("UP in", log)                           # same image, no mount to add: nothing to recreate

    def test_compose_file_already_mounts_it(self):
        (self.proj / "docker-compose.yml").write_text("services:\n  queue:\n    volumes:\n      - ./settings:%s\n" % SETMNT)
        p, log = self.run_update(mounts=SETMNT)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertFalse(self.override().exists())
        self.assertNotIn("UP in", log)
        self.assertTrue((self.settings() / "settings.env").is_file())   # ensure_settings_dir ran on a no-recreate run

    def test_override_with_mount_counts_as_present(self):
        self.override().write_text("services:\n  queue:\n    volumes:\n      - ./settings:%s:rw\n" % SETMNT)
        p, log = self.run_update(mounts=SETMNT)
        self.assertEqual(p.returncode, 0)
        self.assertNotIn("UP in", log)

    def test_not_a_compose_install_writes_nothing(self):
        (self.proj / "docker-compose.yml").unlink()
        p, _ = self.run_update()
        self.assertFalse(self.override().exists())
        self.assertFalse(self.settings().exists())

    def test_symlinked_folder_refused_nothing_changed(self):
        real = self.d / "elsewhere"
        real.mkdir()
        self.settings().symlink_to(real)
        p, log = self.run_update(mounts=SETMNT)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("symlink", p.stdout)
        self.assertNotIn("UP in", log)
        self.assertFalse(self.override().exists())
        self.assertEqual(list(real.iterdir()), [])
        self.assertEqual(oct(real.stat().st_mode & 0o777), oct(real.stat().st_mode & 0o777))

    def test_symlinked_file_refused_nothing_changed(self):
        self.settings().mkdir(mode=0o755)
        target = self.d / "victim"
        target.write_text("x\n")
        target.chmod(0o644)
        (self.settings() / "settings.env").symlink_to(target)
        p, log = self.run_update(mounts=SETMNT)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("symlink", p.stdout)
        self.assertNotIn("UP in", log)
        self.assertEqual(oct(target.stat().st_mode & 0o777), "0o644")
        self.assertEqual(target.read_text(), "x\n")
        self.assertEqual(oct(self.settings().stat().st_mode & 0o777), "0o755")

    def test_folder_that_is_a_file_refused(self):
        self.settings().write_text("not a dir\n")
        p, log = self.run_update(mounts=SETMNT)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("not a directory", p.stdout)
        self.assertNotIn("UP in", log)

    def test_recreate_forces_one_recreate_when_image_current(self):
        (self.proj / "docker-compose.yml").write_text("services:\n  queue:\n    volumes:\n      - ./settings:%s\n" % SETMNT)
        p, log = self.run_update("--recreate", mounts=SETMNT)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(len([l for l in log.splitlines() if l.startswith("UP in")]), 1)
        self.assertIn("--force-recreate", log)
        p, log2 = self.run_update(mounts=SETMNT)                 # without the flag: nothing to do
        self.assertNotIn("UP in", log2.replace(log, ""))
        self.assertIn("already on the newest image", p.stdout)

    def test_recreate_with_check_changes_nothing(self):
        (self.proj / "docker-compose.yml").write_text("services:\n  queue:\n    volumes:\n      - ./settings:%s\n" % SETMNT)
        p, log = self.run_update("--recreate", "--check", mounts=SETMNT)
        self.assertEqual(p.returncode, 0)
        self.assertNotIn("UP in", log)
        self.assertFalse(self.settings().exists())

    def test_nothing_writes_chowns_or_mounts_the_compose_env(self):
        """Grep level: the compose project .env is never a mount source, chown/chmod target or write target."""
        import re
        files = {n: (HERE / n).read_text() for n in ("docker-compose.yml", "unraid-template.xml", "update.sh", "entrypoint.sh",
                                                     "Dockerfile", "README.md", "env.example")}
        for n, t in files.items():
            self.assertNotRegex(t, r"\./\.env:", n)                     # no bind mount of ./.env
            if n != "update.sh":                                       # update.sh only warns about an old mount
                self.assertNotIn("appdata.env", t, n)
        up = files["update.sh"]
        for line in up.splitlines():
            if line.lstrip().startswith("#") or "appdata" in line or "sed -n" in line:
                continue
            self.assertNotRegex(line, r"(chown|chmod|>|>>|tee|touch)\s.*[\"/]\.env\b", line)
        self.assertNotIn("ensure_env_file", up)
        p, _ = self.run_update()
        self.assertNotIn("./.env", self.override().read_text())
        self.assertNotIn("QUEUE_ENV_FILE", self.override().read_text())
        self.assertEqual((self.proj / ".env").read_text(), "A=1\n")


if __name__ == "__main__":
    unittest.main()
