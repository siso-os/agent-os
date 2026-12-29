"""The kit installer with a pinned release, in a throwaway home: it installs, refuses a release whose guard no longer
refuses, keeps the old one running, and goes back."""
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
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
            tf.add(HOOKS.parents[1] / "fleet/bin/heavy", "fleet/bin/heavy")
            tf.add(HOOKS.parents[1] / "fleet/bin/siso-remote-offload.mjs", "fleet/bin/siso-remote-offload.mjs")
        lock = {"version": version, "url": archive.as_uri(), "sha256": sha or hashlib.sha256(archive.read_bytes()).hexdigest()}
        (self.src / "kit/agent-os.lock").write_text(json.dumps(lock))
        self.git("add", "-A")
        self.git("commit", "-q", "-m", version)

    def seats(self, *args):
        env = {**os.environ, "HOME": str(self.home)}
        if env.get("SISO_OVERLAY") != str(self.src):  # never the overlay of the machine the tests run on
            env.pop("SISO_OVERLAY", None)
        return subprocess.run([sys.executable, str(SEATS), *args, "--home", str(self.home), "--source", str(self.src),
                               "--machine", "laptop"], capture_output=True, text=True, env=env, timeout=300,
                              cwd=self.dir)  # a throwaway folder: the recorded inputs must answer the same from here

    def check_committed_files(self, tree):
        # Independent of the builder's roots and manifest, including in a shallow checkout.
        roots = ("runtime/hooks", "runtime/outcomes", "fleet/bin", "fleet/tools",
                 "fleet/native", "fleet/rust", "fleet/proofs")
        listing = subprocess.check_output(["git", "ls-tree", "-rz", "HEAD", "--", *roots], cwd=HOOKS.parents[1])
        expected = {}
        for entry in listing.rstrip(b"\0").split(b"\0"):
            metadata, name = entry.decode().split("\t", 1)
            mode, kind, oid = metadata.split()
            self.assertEqual(kind, "blob")
            expected[name] = (mode == "100755", oid)

        manifest = json.load(tree.extractfile("agent-os.sha256.json"))
        self.assertEqual(set(manifest), set(expected))
        self.assertEqual(set(tree.getnames()), set(expected) | {"agent-os.sha256.json"})
        for name, (executable, oid) in expected.items():
            member = tree.getmember(name)
            self.assertTrue(member.isfile(), name)
            self.assertEqual(bool(member.mode & 0o111), executable, name)
            data = tree.extractfile(member).read()
            self.assertEqual(hashlib.sha256(data).hexdigest(), manifest[name], name)
            blob = f"blob {len(data)}\0".encode() + data
            self.assertEqual(hashlib.sha1(blob, usedforsecurity=False).hexdigest(), oid, name)
        self.assertTrue(expected["fleet/bin/agy-pool"][0])
        self.assertIn("fleet/bin/tests/test_agy_pool.py", expected)

    def test_full_bundle_verifies_pinned_bytes_and_restores_overlay_on_back(self):
        archive = self.dir / "hooks-v0.7.0.tar.gz"
        builder = HOOKS / "scripts/bundle.py"

        def build():
            return subprocess.check_output([sys.executable, str(builder), str(archive)], cwd=self.dir, text=True)

        first = build()
        self.assertEqual(first, build())
        self.assertEqual(first, f"{hashlib.sha256(archive.read_bytes()).hexdigest()}  {archive.name}\n")
        with tarfile.open(archive) as tree:
            paths = tree.getnames()
            self.assertFalse(any(name.startswith(("overlay/", "factory/", "fleet/kit/")) for name in paths))
            self.assertEqual(len(paths), len(set(paths)))
            self.check_committed_files(tree)
        current = self.home / ".siso/kit/current"
        overlay = self.src / "factory/overlay"
        lock = {"version": "fixture", "url": archive.as_uri(), "sha256": first.split()[0]}

        def commit(value):
            (self.src / "kit/agent-os.lock").write_text(json.dumps(lock))
            (overlay / "bin-example.json").write_text(json.dumps({"value": value}))
            self.git("add", "-A")
            self.git("commit", "-qm", value)

        def read_overlay():
            env = {**os.environ, "HOME": str(self.home), "PYTHONDONTWRITEBYTECODE": "1"}
            env.pop("SISO_OVERLAY", None)
            probe = ("import fleet_overlay; from control_plane.overlay import load_overlay_json; "
                     "print(fleet_overlay.load('example')['value'], "
                     "load_overlay_json('factory/overlay/bin-example.json')['value'])")
            env["PYTHONPATH"] = os.pathsep.join(str(current / "fleet" / d) for d in ("bin", "tools"))
            return subprocess.check_output([sys.executable, "-c", probe], env=env, cwd=self.dir, text=True).strip()

        commit("one")
        (overlay / "bin-example.json").write_text("uncommitted")
        installed = self.seats("install")
        self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
        self.assertEqual(read_overlay(), "one one")
        for name in ("fleet/bin/heavy", "fleet/tools/control_plane/overlay.py", "fleet/native/native.manifest.json",
                     "fleet/rust/siso-room-fast/Cargo.toml", "runtime/outcomes/receipt.py"):
            self.assertTrue((current / name).is_file(), name)
        self.assertTrue(os.access(current / "fleet/bin/heavy", os.X_OK))
        old = current.resolve()
        lock["version"] = "hooks-v0.7.0"
        commit("two")
        updated = self.seats("update")
        self.assertEqual(updated.returncode, 0, updated.stdout + updated.stderr)
        self.assertNotEqual(current.resolve(), old)
        self.assertEqual(read_overlay(), "two two")
        self.assertIn("current:  agent-os hooks-v0.7.0", self.seats("version").stdout)
        self.assertTrue(os.access(current / "fleet/bin/agy-pool", os.X_OK))
        self.assertEqual(self.seats("back").returncode, 0)
        self.assertEqual(current.resolve(), old)
        self.assertIn("current:  agent-os fixture", self.seats("version").stdout)
        self.assertEqual(read_overlay(), "one one")

        damaged = self.home / ".siso/kit/previous/fleet/tools/control_plane/overlay.py"
        damaged.chmod(0o644)
        damaged.write_text("# corrupted")
        refused = self.seats("back")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("checksum mismatch", refused.stderr)
        self.assertEqual(current.resolve(), old)

        # Pin a valid outer digest for an archive with a stale per-file digest.
        bad = self.dir / "bad.tar.gz"
        with tarfile.open(archive) as tree, tarfile.open(bad, "w:gz") as out:
            for member in tree:
                data = tree.extractfile(member).read()
                if member.name == "fleet/bin/heavy":
                    self.assertTrue(data)
                    data = bytes([data[0] ^ 1]) + data[1:]
                out.addfile(member, io.BytesIO(data))
        lock.update(url=bad.as_uri(), sha256=hashlib.sha256(bad.read_bytes()).hexdigest())
        commit("three")
        refused = self.seats("update", "--retry")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("manifest mismatch", refused.stderr)
        self.assertEqual(current.resolve(), old)

    def test_install_refuse_and_back(self):
        self.pin("v1")
        first = self.seats("install")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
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

    def wired(self, seat):
        path = self.home / seat / "settings.json"
        return path.is_file() and "agent-hooks/0.1.0/hooks/merge-guard.mjs" in path.read_text()

    def test_a_fresh_seat_of_ours_is_wired_and_no_other(self):
        (self.src / "factory/overlay/kit-seats.json").write_text('{"forbidden": "otherhouse"}')
        os.environ["SISO_OVERLAY"] = str(self.src)
        self.addCleanup(os.environ.pop, "SISO_OVERLAY", None)
        fresh, empty, theirs = ".config/claude-fresh", ".config/claude-empty", ".config/claude-otherhouse"
        lock = ".config/claude-fresh.lock"  # a lock folder beside a seat: anything written in it stops its release
        for seat in (fresh, empty, theirs, lock):
            (self.home / seat).mkdir(parents=True)
        (self.home / empty / "settings.json").write_text("{}")
        self.pin("v1")
        self.assertEqual(self.seats("install").returncode, 0)
        done = self.seats("update")  # what switches hooks on, every two minutes on a machine
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(self.wired(fresh), done.stdout)
        self.assertTrue(self.wired(empty), done.stdout)
        self.assertFalse((self.home / theirs / "settings.json").exists())
        self.assertFalse((self.home / theirs / "CLAUDE.md").exists())
        self.assertEqual(list((self.home / lock).iterdir()), [])
        self.assertEqual(self.seats("uninstall").returncode, 0)
        self.assertFalse((self.home / fresh / "settings.json").exists())
        self.assertTrue((self.home / empty / "settings.json").is_file())

    def test_a_managed_seat_with_no_hooks_is_an_error(self):
        self.pin("v1")
        self.assertEqual(self.seats("install").returncode, 0)
        self.assertEqual(self.seats("update").returncode, 0)
        self.assertEqual(self.seats("status").returncode, 0)
        (self.home / ".claude/settings.json").write_text("not json")  # left as it is, so it runs nothing
        for command in ("status", "update"):
            said = self.seats(command)
            self.assertEqual(said.returncode, 1, said.stdout)
            self.assertIn("a managed seat with no hooks", said.stdout)
        self.assertEqual((self.home / ".claude/settings.json").read_text(), "not json")

    def commands(self, seat, name):
        data = json.loads((self.home / seat / name).read_text())
        return [line["command"] for groups in data["hooks"].values() for g in groups for line in g.get("hooks", [g])]

    def test_codex_seats_get_one_wall_line_after_their_own_and_claude_seats_the_overlays_hooks(self):
        gate = self.home / "gate.py"
        gate.write_text("")
        (self.src / "factory/overlay/kit-seats.json").write_text(json.dumps({"forbidden": "otherhouse", "seat_hooks": [
            {"event": "UserPromptSubmit", "command": "python3 '{home}/gate.py'", "timeout": 5, "needs": "gate.py"}]}))
        os.environ["SISO_OVERLAY"] = str(self.src)
        self.addCleanup(os.environ.pop, "SISO_OVERLAY", None)
        fresh, used, theirs = (f".config/siso-seat-hub/codex-{n}" for n in ("fresh", "used", "otherhouse"))
        for seat in (fresh, used, theirs):
            (self.home / seat).mkdir(parents=True)
        own = {"matcher": "^Bash$", "hooks": [{"type": "command", "command": "mine"}]}
        (self.home / used / "hooks.json").write_text(json.dumps({"hooks": {"PreToolUse": [own]}}))
        self.pin("v1")
        for command in ("install", "update", "update"):
            done = self.seats(command)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        wall = f"node '{self.home}/.siso/agent-hooks/0.1.0/hooks/codex-wall.mjs'"
        self.assertEqual(self.commands(fresh, "hooks.json"), [wall])
        self.assertEqual(self.commands(used, "hooks.json"), ["mine", wall])
        self.assertFalse((self.home / theirs / "hooks.json").exists())
        self.assertIn(f"python3 '{gate}'", self.commands(".claude", "settings.json"))
        self.assertEqual(self.commands(".claude", "settings.json").count(f"python3 '{gate}'"), 1)
        (self.home / used / "hooks.json").write_text("not json")
        said = self.seats("status")
        self.assertEqual(said.returncode, 1, said.stdout)
        self.assertIn("codex-used/hooks.json: a managed Codex seat without the force-push wall", said.stdout)
        (self.home / used / "hooks.json").unlink()
        self.assertEqual(self.seats("uninstall").returncode, 0)
        self.assertFalse((self.home / fresh / "hooks.json").exists())

    def test_the_release_carries_the_commands_the_overlay_claims_and_back_keeps_them(self):
        (self.src / "factory/overlay/kit-seats.json").write_text(json.dumps({"commands": ["heavy"]}))
        (self.src / "factory/overlay/bin-siso-remote-offload.json").write_text(json.dumps({"never_send": "fenced", "hosts": ["h"]}))
        bin_dir = self.home / ".local/bin"
        bin_dir.mkdir(parents=True)
        (bin_dir / "heavy").symlink_to("/gone/checkout/bin/heavy")  # the old home of the command
        for version in ("v1", "v2"):
            self.pin(version)
            for command in ("install", "update"):
                done = self.seats(command)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        target = self.home / ".siso/kit/current/fleet/bin/heavy"
        self.assertEqual(Path(os.readlink(bin_dir / "heavy")), target)
        help_line = lambda: subprocess.run([bin_dir / "heavy", "--help"], capture_output=True, text=True, check=True,
                                           env={**{k: v for k, v in os.environ.items() if k != "SISO_OVERLAY"}, "HOME": str(self.home)}).stdout
        self.assertIn("auto|h]", help_line(), "it reads the overlay its release carries")
        self.assertEqual(self.seats("back").returncode, 0)
        self.assertIn("auto|h]", help_line())
        self.assertEqual(self.seats("uninstall").returncode, 0)
        self.assertFalse((bin_dir / "heavy").is_symlink())

    def test_baseline_and_fleet_hooks_compose_without_stripping_compounding_hooks(self):
        (self.home / ".gemini/config").mkdir(parents=True)
        (self.home / ".gemini/config/hooks.json").write_text("{}")
        self.pin("v1")
        for command in ("install", "update", "update"):
            done = self.seats(command)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

        claude_data = json.loads((self.home / ".claude/settings.json").read_text())
        claude_cmds = self.commands(".claude", "settings.json")
        agy_data = json.loads((self.home / ".gemini/config/hooks.json").read_text())
        agy_events = agy_data["siso-agent-hooks"]
        agy_cmds = [
            line["command"]
            for groups in agy_events.values()
            for g in groups
            for line in g.get("hooks", [g])
        ]

        unwired = ("advisor", "session-cache-pin", "token-budget", "continual-learning")
        for hook_id in (
            "verify-stop",
            "safety-guard",
            "context-guard",
            "checkpoint",
            "verification-state",
            "pending-stop",
            "agent-state",
            "skill-events",
            "merge-guard",
            "diet-router",
            "session-guard",
        ):
            self.assertTrue(
                any(f"/hooks/{hook_id}.mjs'" in cmd for cmd in claude_cmds),
                f"expected {hook_id} in Claude settings.json",
            )
        for hook_id in unwired:   # shipped, but no host starts them
            for host, cmds in (("Claude", claude_cmds), ("Antigravity", agy_cmds)):
                self.assertFalse(any(f"/hooks/{hook_id}.mjs'" in cmd for cmd in cmds), f"{host} starts {hook_id}")
        for hook_id in ("diet-router", "ask-check", "end-check"):
            self.assertTrue(
                any(f"/hooks/{hook_id}.mjs'" in cmd for cmd in agy_cmds),
                f"expected {hook_id} in Gemini/Antigravity hooks.json",
            )
        # Host-native Antigravity format: flat command objects when no matcher, matcher+{hooks:[...]} when matcher set.
        self.assertTrue(all("command" in row and "hooks" not in row for row in agy_events["Stop"]))
        self.assertNotIn("PostToolUse", agy_events)
        self.assertTrue(all("matcher" in row and "hooks" in row for row in agy_events["PreToolUse"]))
        # No duplicate groups emitted per event on idempotent re-runs.
        for event, groups in claude_data["hooks"].items():
            serialized = [json.dumps(g, sort_keys=True) for g in groups]
            self.assertEqual(len(serialized), len(set(serialized)), f"duplicate Claude groups in {event}")
        for event, groups in agy_events.items():
            serialized = [json.dumps(g, sort_keys=True) for g in groups]
            self.assertEqual(len(serialized), len(set(serialized)), f"duplicate Antigravity groups in {event}")

        # Explicit opt-out (--fleet-only) strips baseline hooks on demand and leaves fleet hooks.
        opt_out = self.seats("update", "--fleet-only")
        self.assertEqual(opt_out.returncode, 0, opt_out.stdout + opt_out.stderr)
        # Verify composed manifest helper directly for fleet-only vs default (including Codex profile).
        probe = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import importlib.machinery, importlib.util, json; from pathlib import Path; "
                    f"p = Path({str(SEATS)!r}); "
                    "spec = importlib.util.spec_from_loader('siso_seats', importlib.machinery.SourceFileLoader('siso_seats', str(p))); "
                    "mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod); "
                    f"mf = Path({str(HOOKS / 'hooks.manifest.json')!r}); "
                    "both = mod.read_manifest(mf); "
                    "only = mod.read_manifest(mf, fleet_only=True); "
                    "print(json.dumps({"
                    "'both_ids': [h['id'] for h in both['hooks']], "
                    "'only_ids': [h['id'] for h in only['hooks']], "
                    "'codex_both': [r['hook'] for rows in both['profiles']['codex']['events'].values() for r in rows], "
                    "'codex_only': [r['hook'] for rows in only['profiles']['codex']['events'].values() for r in rows]"
                    "}))"
                ),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        res = json.loads(probe.stdout)
        for hook_id in ("verify-stop", "context-guard"):
            self.assertIn(hook_id, res["codex_both"])
            self.assertNotIn(hook_id, res["only_ids"])
            self.assertNotIn(hook_id, res["codex_only"])
        for hook_id in ("read-dedupe", *unwired):
            self.assertNotIn(hook_id, res["codex_both"])
        self.assertIn("merge-guard", res["only_ids"])


class Probes(unittest.TestCase):
    def setUp(self):
        was, sys.dont_write_bytecode = sys.dont_write_bytecode, True
        self.addCleanup(setattr, sys, "dont_write_bytecode", was)
        loader = importlib.machinery.SourceFileLoader("siso_seats_probes", str(SEATS))
        self.seats = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        sys.modules[loader.name] = self.seats
        self.addCleanup(sys.modules.pop, loader.name)
        loader.exec_module(self.seats)

    def test_probes_run_side_by_side_and_the_first_bad_one_in_the_list_is_named(self):
        gate = threading.Barrier(self.seats.PROBES, timeout=20)   # passes only when that many probes are running at once

        def check(item, _limit):
            if item < self.seats.PROBES:
                gate.wait()
            time.sleep(0.2 if item == 1 else 0)   # the first bad one answers last
            return ("broken", str(item)) if item in (1, 3, 9) else ("ok", "")

        self.assertEqual(self.seats.first_bad(check, list(range(12)), 1), ("broken", "1"))
        self.assertEqual(self.seats.first_bad(check, [4, 5, 6], 1), ("ok", ""))
        self.assertEqual(self.seats.first_bad(check, [], 1), ("ok", ""))

    def test_a_slow_probe_gets_its_longer_try_alone_and_every_probe_is_still_asked(self):
        for never, bad, want in ((None, None, ("ok", "")), (None, 9, ("broken", "9")), (0, 9, None)):
            lock, running, tries = threading.Lock(), [], []

            def check(item, limit):
                with lock:
                    running.append(item)
                    tries.append((item, limit, len(running)))
                time.sleep(0.02)
                with lock:
                    running.remove(item)
                if item == never or (item in (0, 2) and limit == 1):
                    raise subprocess.TimeoutExpired(["node", str(item)], limit)
                return ("broken", str(item)) if item == bad else ("ok", "")

            with self.subTest(never=never, bad=bad):
                if want is None:
                    with self.assertRaises(subprocess.TimeoutExpired):
                        self.seats.first_bad(check, list(range(12)), 1)
                else:
                    self.assertEqual(self.seats.first_bad(check, list(range(12)), 1), want)
                    self.assertLessEqual(set(range(12 if bad is None else bad + 1)), {t[0] for t in tries})
                    self.assertEqual([t[0] for t in tries if t[1] == 6], [0, 2])
                self.assertEqual({t[2] for t in tries if t[1] == 6}, {1}, "a longer try ran beside another probe")


if __name__ == "__main__":
    unittest.main()
