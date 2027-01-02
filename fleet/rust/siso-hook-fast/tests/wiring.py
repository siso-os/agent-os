"""What siso-seats and siso-hooks write for a seat when siso-hook-fast is there, and what the seat does with it: every line is run
as the host runs it. Started by wiring.rs, with the program to test as its argument."""
import importlib.machinery
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HOOKS = Path(__file__).resolve().parents[4] / "runtime/hooks"
PROGRAM = Path(sys.argv.pop(1) if len(sys.argv) > 1 else "siso-hook-fast").resolve()
FOLD = '''
import json
def fold(manifest, hooks_dir, fleet_only=False):
    claude = manifest["profiles"]["claude"]
    row = {"hook": "all", "matcher": "Bash|Read", "timeout": 60}
    return {**manifest, "hooks": [*manifest["hooks"], {"id": "all", "file": "all.mjs"}],
            "profiles": {**manifest["profiles"], "claude": {**claude, "events": {**claude["events"], "PreToolUse": [row]}}}}
def unwire(events, manifest, kit): return events
'''


def seats():
    loader = importlib.machinery.SourceFileLoader("siso_seats", str(HOOKS / "bin/siso-seats"))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("siso_seats", loader))
    was, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    loader.exec_module(module)
    sys.dont_write_bytecode = was
    return module


class Wiring(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.home)
        self.kit = self.home / ".siso/kit/one/hooks"
        shutil.copytree(HOOKS, self.kit, ignore=shutil.ignore_patterns("tests"))
        (self.home / ".siso/agent-hooks").mkdir()
        (self.home / ".siso/agent-hooks/0.1.0").symlink_to(self.kit)
        self.native = self.home / ".siso/native/bin/siso-hook-fast"
        self.native.parent.mkdir(parents=True)
        self.native.symlink_to(PROGRAM)
        # Says when Node is started.
        self.node = self.home / "node/node"
        self.node.parent.mkdir()
        self.node.write_text(f'#!/bin/sh\necho "$1" >> {self.home}/node.log\nexec {shutil.which("node")} "$@"\n')
        self.node.chmod(0o755)
        self.env = {"HOME": str(self.home), "PATH": f"{self.node.parent}:/usr/bin:/bin", "SISO_OVERLAY": "none"}
        env = mock.patch.dict(os.environ, self.env, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.seats = seats()

    def lines(self, host, event):
        manifest = self.seats.read_manifest(self.kit / "hooks.manifest.json")
        files = {h["id"]: h["file"] for h in manifest["hooks"]}
        merged = self.seats.merge_hooks({}, manifest["profiles"][host], files, self.home)
        self.assertEqual(self.seats.merge_hooks(merged, manifest["profiles"][host], files, self.home), merged, "wired twice is wired once")
        return [line["command"] for group in merged[event] for line in group.get("hooks", [group])]

    def one(self, host, event, *names):
        [line] = [line for line in self.lines(host, event) if all(name in line for name in names)]
        return line

    def call(self, line, command, tool="Bash"):
        """(what the hook said, whether Node ran)"""
        log = self.home / "node.log"
        log.unlink(missing_ok=True)
        ask = {"tool_name": tool, "tool_input": {"command": command}} if tool != "agy" else {"toolCall": {"name": "run_command", "args": {"CommandLine": command}}}
        ran = subprocess.run(["sh", "-c", line], input=json.dumps(ask), capture_output=True, text=True, env=self.env, cwd=self.home)
        self.assertEqual((ran.returncode, ran.stderr), (0, ""))
        return ran.stdout, log.exists()

    def test_a_claude_line_starts_node_only_in_doubt(self):
        line = self.one("claude", "PreToolUse", "hooks/merge-guard.mjs")
        self.assertEqual(self.call(line, "git status"), ("", False))
        said, node = self.call(line, "git stash")
        self.assertTrue(node and "W12" in said, said)
        guard = next(l for l in self.lines("claude", "PreToolUse") if "hooks/safety-guard.mjs" in l)
        said, node = self.call(guard, "git push --force")
        self.assertTrue('"deny"' in said and not node)

    def test_antigravity_lines_answer_without_node(self):
        for hook in ("diet-router", "watch-guard", "model-guard"):
            line = self.one("antigravity", "PreToolUse", f"hooks/{hook}.mjs")
            self.assertTrue(line.startswith("sh -c "))
            self.assertEqual(self.call(line, "mkdir x", "agy"), ("{}", False), hook)

    def test_a_program_that_goes_away_leaves_the_guard(self):
        line = self.one("claude", "PreToolUse", "hooks/merge-guard.mjs")
        self.native.unlink()
        said, node = self.call(line, "git stash")
        self.assertTrue(node and "W12" in said)
        self.assertTrue(self.one("claude", "PreToolUse", "hooks/merge-guard.mjs").startswith("node "))

    def test_another_release_goes_to_node(self):
        line = self.one("claude", "PreToolUse", "hooks/merge-guard.mjs")
        other = self.home / ".siso/kit/two/hooks"
        shutil.copytree(self.kit, other)
        link = self.home / ".siso/agent-hooks/0.1.0"
        link.unlink()
        link.symlink_to(other)
        self.assertEqual(self.call(line, "git status"), ("", True))

    def test_a_changed_hook_is_not_answered_for(self):
        with (self.kit / "hooks/lib/safety.mjs").open("a") as fh:
            fh.write("// a new rule\n")
        self.assertTrue(self.one("claude", "PreToolUse", "hooks/merge-guard.mjs").startswith("node "))
        self.assertTrue(self.one("antigravity", "PreToolUse", "hooks/diet-router.mjs").startswith("sh -c "))

    def test_switched_off_and_events_it_does_not_know(self):
        self.assertTrue(all(line.startswith("node ") for line in self.lines("claude", "Stop")))
        with mock.patch.dict(os.environ, SISO_NATIVE_DISABLE="1"):
            self.assertTrue(all(line.startswith("node ") for line in self.lines("claude", "PreToolUse")))
        with mock.patch.dict(os.environ, SISO_NATIVE_DISABLE_IDS="other, siso-hook-fast"):
            self.assertTrue(all(line.startswith("node ") for line in self.lines("claude", "PreToolUse")))

    def test_siso_native_bin_dir_engages_for_seats_and_hooks_installer(self):
        self.native.unlink()
        custom = self.home / "custom-native-bin"
        custom.mkdir()
        custom_bin = custom / "siso-hook-fast"
        custom_bin.symlink_to(PROGRAM)
        with mock.patch.dict(os.environ, SISO_NATIVE_BIN_DIR=str(custom)):
            line = self.one("claude", "PreToolUse", "hooks/merge-guard.mjs")
            self.assertIn(str(custom_bin), line)
            self.assertEqual(self.call(line, "git status"), ("", False))
        # Also verify siso-hooks.mjs honors SISO_NATIVE_BIN_DIR and SISO_NATIVE_DISABLE_IDS
        (self.home / ".siso/agent-hooks/0.1.0").unlink()
        env_custom = {**self.env, "SISO_NATIVE_BIN_DIR": str(custom)}
        run = lambda env, *a: subprocess.run(
            ["node", str(HOOKS / "bin/siso-hooks.mjs"), *a, "--profile", "all"],
            capture_output=True, text=True, env=env,
        )
        self.assertEqual(run(env_custom, "install", "--native").returncode, 0)
        self.assertEqual(run(env_custom, "doctor", "--native").returncode, 0)
        events = json.loads((self.home / ".claude/settings.json").read_text())["hooks"]["PreToolUse"]
        guard = next(line["command"] for g in events for line in g["hooks"] if "hooks/safety-guard.mjs" in line["command"])
        self.assertIn(str(custom_bin), guard)
        # Kill-switch disables native wiring even when --native is passed
        env_off = {**env_custom, "SISO_NATIVE_DISABLE_IDS": "other, siso-hook-fast"}
        self.assertEqual(run(env_off, "install", "--native").returncode, 0)
        events_off = json.loads((self.home / ".claude/settings.json").read_text())["hooks"]["PreToolUse"]
        guard_off = next(line["command"] for g in events_off for line in g["hooks"] if "hooks/safety-guard.mjs" in line["command"])
        self.assertTrue(guard_off.startswith("node "), guard_off)

    def test_a_folded_kit_gets_one_line_for_all(self):
        (self.kit / "fold.py").write_text(FOLD)
        (self.kit / "dispatch.json").write_text('{"retired": {"context-guard": "x"}}')
        (self.kit / "all.mjs").write_text("process.stdout.write('all of them');\n")
        [line] = self.lines("claude", "PreToolUse")
        self.assertIn("--on Bash=safety-guard,diet-router,merge-guard,model-guard,watch-guard ", line)
        self.assertEqual(self.call(line, "git status"), ("", False))
        self.assertEqual(self.call(line, "git stash"), ("all of them", True))

    def test_codex_lines_never_change(self):
        rows = self.seats.codex_rows(self.home, self.seats.read_manifest(self.kit / "hooks.manifest.json"))
        self.assertTrue(rows and all(group["hooks"][0]["command"].startswith("node ") for _, group in rows))

    def test_the_installer_wires_all_hosts_when_asked(self):
        (self.home / ".siso/agent-hooks/0.1.0").unlink()
        (self.home / ".gemini").mkdir()
        run = lambda *a: subprocess.run(["node", str(HOOKS / "bin/siso-hooks.mjs"), *a, "--profile", "all"], capture_output=True, text=True, env=self.env)
        for flags, native in ((["--native"], True), ([], False)):
            self.assertEqual(run("install", *flags).returncode, 0)
            checked = run("doctor", *flags)
            self.assertEqual(checked.returncode, 0, checked.stderr)
            events = json.loads((self.home / ".codex/hooks.json").read_text())["hooks"]["PreToolUse"]
            wall = next(line["command"] for g in events for line in g["hooks"] if "codex-wall" in line["command"])
            self.assertEqual(wall.startswith("["), native)
            self.assertEqual(self.call(wall, "git status"), ("", not native))
            self.assertIn("W12", self.call(wall, "git stash")[0])


if __name__ == "__main__":
    unittest.main()
