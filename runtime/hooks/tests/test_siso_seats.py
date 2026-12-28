"""The kit installer with a pinned release, in a throwaway home: it installs, refuses a release whose guard no longer
refuses, keeps the old one running, and goes back."""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

HOOKS = Path(__file__).resolve().parents[1]
SEATS = HOOKS / "bin/siso-seats"


class PinnedRelease(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(self.clean)
        self.home, self.src = self.dir / "home", self.dir / "src"
        for path, body in {
            "kit/text/core.md": "core\n", "kit/text/machines/laptop.md": "laptop\n", "kit/text/owner.md": "owner\n",
            "kit/skills/one/SKILL.md": "one\n", "kit/agents/claude/a.md": "a\n", "kit/agents/codex/a.toml": "a\n",
        }.items():
            (self.src / path).parent.mkdir(parents=True, exist_ok=True)
            (self.src / path).write_text(body)
        overlay = self.src / "factory/overlay"
        overlay.mkdir(parents=True)
        shutil.copy(HOOKS / "tests/fixtures/overlay/kit-hooks.json", overlay)
        (self.home / ".claude").mkdir(parents=True)
        (self.home / ".claude/settings.json").write_text("{}")
        for profile in (".profile", ".zprofile"):  # a login shell that finds ~/.local/bin, as a set-up machine's does
            (self.home / profile).write_text('PATH="$HOME/.local/bin:$PATH"\n')
        self.command = self.home / ".local/bin/siso-seats"
        self.git("init", "-q", "-b", "main")

    def clean(self):
        for found, _, _ in os.walk(self.dir):
            os.chmod(found, 0o700)
        shutil.rmtree(self.dir, ignore_errors=True)

    def git(self, *args):
        subprocess.run(["git", "-C", str(self.src), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                        "-c", "core.hooksPath=/dev/null", *args], check=True, capture_output=True)

    def pin(self, version, broken=None, sha=None):
        """Release this folder's hooks, one of them emptied, and pin the archive in the private repo."""
        tree = self.dir / version / "runtime/hooks"
        shutil.copytree(HOOKS, tree)
        if broken:
            (tree / "hooks" / broken).write_text("#!/usr/bin/env node\n")
        archive = self.dir / f"{version}.tar.gz"
        with tarfile.open(archive, "w:gz") as tf:
            tf.add(tree, "runtime/hooks")
        lock = {"version": version, "url": archive.as_uri(), "sha256": sha or hashlib.sha256(archive.read_bytes()).hexdigest()}
        (self.src / "kit/agent-os.lock").write_text(json.dumps(lock))
        self.git("add", "-A")
        self.git("commit", "-q", "-m", version)

    def seats(self, *args):
        env = {**os.environ, "HOME": str(self.home)}
        env.pop("SISO_OVERLAY", None)
        return subprocess.run([sys.executable, str(SEATS), *args, "--home", str(self.home), "--source", str(self.src),
                               "--machine", "laptop"], capture_output=True, text=True, env=env, timeout=300,
                              cwd=self.dir)  # a throwaway folder: the recorded inputs must answer the same from here

    def test_install_refuse_and_back(self):
        self.pin("v1")
        first = self.seats("install")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("agent-os v1", self.seats("version").stdout)

        self.pin("v2", broken="merge-guard.mjs")
        refused = self.seats("update")
        self.assertEqual(refused.returncode, 1, refused.stdout)
        self.assertIn("recorded input 'force push'", refused.stdout)
        self.assertIn("current:  agent-os v1", self.seats("version").stdout)

        self.pin("v3", sha="0" * 64)
        self.assertIn("does not match its checksum", self.seats("update").stderr)
        self.assertIn("current:  agent-os v1", self.seats("version").stdout)

        self.pin("v4")
        self.assertEqual(self.seats("update").returncode, 0)
        self.assertEqual(self.seats("back").returncode, 0)
        said = self.seats("version").stdout
        self.assertIn("current:  agent-os v1", said)
        self.assertIn("previous: agent-os v4", said)

        self.pin("v5")  # a later kit change must not undo the way back
        self.assertIn("went back by hand", self.seats("update").stdout)
        self.assertIn("current:  agent-os v1", self.seats("version").stdout)
        self.assertEqual(self.seats("update", "--retry").returncode, 0)
        self.assertIn("current:  agent-os v5", self.seats("version").stdout)

    def typed(self, *args):
        """`siso-seats ...` as a person types it, from a login shell."""
        return subprocess.run(["sh", "-lc", 'exec siso-seats "$@"', "sh", *args, "--home", str(self.home)],
                              capture_output=True, text=True, env={"HOME": str(self.home), "PATH": "/usr/bin:/bin"}, timeout=300)

    def test_command_is_typeable_and_follows_back(self):
        self.pin("v1")
        self.assertEqual(self.seats("install").returncode, 0)
        self.assertEqual(os.readlink(self.command), str(self.home / ".siso/kit/current/bin/siso-seats"))
        self.pin("v2")
        self.assertEqual(self.seats("update").returncode, 0)
        self.assertIn("rolled back", self.typed("back").stdout)
        self.assertIn("current:  agent-os v1", self.typed("version").stdout)
        self.assertEqual(self.seats("uninstall").returncode, 0)
        self.assertFalse(os.path.lexists(self.command))

    def test_command_name_taken_or_off_the_path(self):
        self.command.parent.mkdir(parents=True)
        self.command.write_text("mine\n")
        self.pin("v1")
        taken = self.seats("install")
        self.assertEqual(taken.returncode, 0, taken.stderr)
        self.assertIn("something else has that name", taken.stdout)
        self.assertEqual(self.command.read_text(), "mine\n")

        self.command.unlink()
        for profile in (".profile", ".zprofile"):
            (self.home / profile).write_text("PATH=/usr/bin:/bin\n")
        self.pin("v2")
        lost = self.seats("update")
        self.assertEqual(lost.returncode, 1, lost.stdout)
        self.assertIn("not found from a login shell", lost.stdout)
        self.assertIn("current:  agent-os v2", self.seats("version").stdout)  # the hooks are fine, so they stay


if __name__ == "__main__":
    unittest.main()
