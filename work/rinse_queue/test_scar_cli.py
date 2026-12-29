#!/usr/bin/env python3
"""siso-scar: what it records, what it compiles, and that `verify` tells a real guard from a fake one."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "bin/siso-scar"
REF = "a" * 40


class Case(unittest.TestCase):
    def setUp(self) -> None:
        place = tempfile.TemporaryDirectory()
        self.addCleanup(place.cleanup)
        self.home = Path(place.name).resolve()
        self.events = self.home / "state/edge-cases.jsonl"
        self.env = {"PATH": os.environ["PATH"], "HOME": str(self.home), "TMPDIR": str(self.home), "SISO_EDGE_CASES_FILE": str(self.events)}

    def scar(self, *args: str, cwd: Path | None = None, **env: str) -> tuple[int, dict]:
        done = subprocess.run([sys.executable, "-B", str(CLI), *args, "--json"], capture_output=True, text=True,
                              cwd=cwd or self.home, env={**self.env, **env}, timeout=120)
        self.raw = done.stdout + done.stderr
        self.assertNotIn("Traceback", done.stderr)
        return done.returncode, json.loads(done.stdout)

    def capture(self, symptom: str = "a Linux server was read as the laptop", fault: str = "linux-host-misnamed", *more: str, **env: str):
        return self.scar("capture", "--class", fault, "--owner", "agent-os", "--symptom", symptom, "--repro", "siso-room --json",
                         "--ref", REF, *more, **env)

    def rows(self) -> list[dict]:
        return [json.loads(line) for line in self.events.read_text().splitlines()]


class Capture(Case):
    def test_an_event_is_kept_private_and_names_its_session(self) -> None:
        code, said = self.capture("host misnamed", "linux-host-misnamed", "--evidence", "fleet/room.py:142", CLAUDE_CODE_SESSION_ID="s1")
        self.assertEqual(code, 0, said)
        [row] = self.rows()
        self.assertEqual(row, said["event"])
        self.assertEqual((row["schema"], row["session_id"], row["repo"]), ("siso.failure-event/1", "s1", "agent-os"))
        self.assertEqual((row["evidence"], row["affected_paths"]), ("fleet/room.py:142", ["fleet/room.py"]))
        self.assertEqual(stat.S_IMODE(self.events.stat().st_mode), 0o600)
        self.events.chmod(0o644)
        self.capture()
        self.assertEqual(stat.S_IMODE(self.events.stat().st_mode), 0o600)

    def test_secrets_and_personal_data_are_refused_unsaid_and_unwritten(self) -> None:
        for leak in ("password=" + "swordfish" * 2, "mail " + "someone" + chr(64) + "corp.test-mail.co", "ring 555 010 0199"):
            with self.subTest(leak):
                code, said = self.capture(f"login failed {leak}")
                self.assertEqual(code, 1)
                self.assertIn("blocked", " ".join(said["reasons"]))
                self.assertNotIn(leak, self.raw)
                self.assertFalse(self.events.exists())

    def test_bad_input_is_refused(self) -> None:
        self.assertEqual(self.capture(fault="Not A Slug")[0], 1)
        self.assertEqual(self.capture("two\nlines")[0], 1)
        base = ("capture", "--class", "x-fault", "--symptom", "it broke", "--repro", "make")
        self.assertEqual(self.scar(*base, "--owner", "somewhere", "--ref", REF)[0], 1)
        code, said = self.scar(*base, "--owner", "agent-os")   # no checkout here, so no commit
        self.assertEqual(code, 1)
        self.assertIn("--ref", " ".join(said["reasons"]))
        self.assertFalse(self.events.exists())

    def test_parallel_captures_keep_every_line_and_a_torn_line_is_stepped_over(self) -> None:
        self.events.parent.mkdir()
        self.events.write_text('{"torn": ')
        with ThreadPoolExecutor(8) as pool:
            codes = list(pool.map(lambda n: subprocess.run(
                [sys.executable, "-B", str(CLI), "capture", "--class", "race", "--owner", "agent-os", "--symptom", f"run {n}", "--repro", "make",
                 "--ref", REF], cwd=self.home, env=self.env, capture_output=True).returncode, range(16)))
        self.assertEqual(codes, [0] * 16)
        torn, *rows = self.events.read_text().splitlines()
        self.assertEqual(torn, '{"torn": ')
        self.assertEqual({json.loads(row)["summary"] for row in rows}, {f"run {n}" for n in range(16)})

    def test_the_callers_folder_cannot_replace_our_modules(self) -> None:
        (self.home / "json.py").write_text("raise SystemExit('hijacked')\n")
        self.assertEqual(self.capture()[0], 0)


class Compile(Case):
    def test_one_class_makes_one_gate_and_a_template_that_is_not_yet_a_scar(self) -> None:
        self.capture("a Linux server was read as the laptop", "linux-host-misnamed", "--evidence", "fleet/room.py:142")
        self.capture("room checks think the build box is a desktop")
        self.capture("the relay leaves its socket open", "socket-left-open")
        code, said = self.scar("compile")
        self.assertEqual((code, len(said["compiled"])), (0, 2), said)
        row = next(row for row in said["compiled"] if row["fault_classes"] == ["linux-host-misnamed"])
        self.assertEqual((row["spec"]["schema"], row["spec"]["target_repo"], row["spec"]["occurrence_count"]), ("siso.gate-spec/1", "agent-os", 2))
        self.assertEqual(len(row["symptoms"]), 2)
        self.assertEqual(row["scar"]["plant"]["file"], "fleet/room.py")
        self.assertEqual(set(row["scar"]), {"id", "title", "machineGuard", "safeToDeleteWhen", "plant"})
        self.assertTrue(row["scar"]["plant"]["search"].startswith("TODO:"))

    def test_out_writes_a_gate_once_and_again_when_the_fault_comes_back(self) -> None:
        self.capture()
        out = self.home / "gates"
        first = self.scar("compile", "--out", str(out))[1]
        gate = first["compiled"][0]["spec"]["gate_id"]
        self.assertEqual(sorted(path.name for path in out.iterdir()), [f"{gate}.json", f"{gate}.scar.json"])
        again = self.scar("compile", "--out", str(out))[1]
        self.assertEqual((again["compiled"], again["up_to_date"]), ([], [gate]))
        self.capture("seen again")
        self.assertEqual(self.scar("compile", "--out", str(out))[1]["compiled"][0]["spec"]["gate_id"], gate)
        self.assertEqual(json.loads((out / f"{gate}.json").read_text())["occurrence_count"], 2)

    def test_bad_lines_are_reported_and_do_not_stop_the_good_ones(self) -> None:
        self.capture()
        with self.events.open("a") as file:
            file.write('not json\n{"schema": "siso.failure-event/1"}\n[1]\n')
        code, said = self.scar("compile")
        self.assertEqual((code, len(said["compiled"]), len(said["rejected"])), (1, 1, 3))

    def test_nothing_captured_is_fine_and_a_named_file_that_is_missing_is_not(self) -> None:
        self.assertEqual(self.scar("compile")[0], 0)
        self.assertEqual(self.scar("compile", "--input", str(self.home / "none.jsonl"))[0], 2)


class Verify(Case):
    """A small repo with one function, and guards that do and do not watch it."""

    def setUp(self) -> None:
        super().setUp()
        self.repo = self.home / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True, env=self.env)
        self.put("limit.py", "LIMIT = 340\nSPARE = 1\nTWICE = 1\n")
        self.put("test_real.py", "import unittest, limit\nclass T(unittest.TestCase):\n    def test_it(self): self.assertEqual(limit.LIMIT, 340)\n")
        self.put("test_fake.py", "import unittest, limit\nclass T(unittest.TestCase):\n    def test_it(self): self.assertTrue(limit.LIMIT)\n")
        self.put("test_red.py", "import unittest\nclass T(unittest.TestCase):\n    def test_it(self): self.fail()\n")
        self.put("test_skip.py", "import unittest\nclass T(unittest.TestCase):\n    @unittest.skip('x')\n    def test_it(self): pass\n")
        self.put("test_slow.py", "import time, unittest, limit\nclass T(unittest.TestCase):\n    def test_it(self): time.sleep(0 if limit.LIMIT == 340 else 60)\n")
        self.put("test_env.py", "import os, unittest, limit\nclass T(unittest.TestCase):\n    def test_it(self):\n        self.assertNotIn('SISO_HOST', os.environ)\n        self.assertEqual(limit.LIMIT, 340)\n")
        self.put("limit.mjs", "export const LIMIT = 340;\n")
        self.put("limit.test.mjs", "import test from 'node:test'; import assert from 'node:assert'; import { LIMIT } from './limit.mjs';\ntest('it', () => assert.equal(LIMIT, 340));\n")

    def put(self, name: str, text: str) -> None:
        (self.repo / name).write_text(text)

    def verify(self, guard: str = "test_real.py", *more: str, file: str = "limit.py", search: str = "LIMIT = 340",
               replace: str = "LIMIT = 120", **env: str) -> tuple[int, dict]:
        self.put("SCARS.json", json.dumps({"schema": "siso.scars/1", "scars": [{
            "id": "SCAR-1", "title": "limit too low", "machineGuard": guard, "safeToDeleteWhen": "never",
            "plant": {"file": file, "search": search, "replace": replace}}]}))
        code, said = self.scar("verify", str(self.repo), *more, **env)
        return code, said["results"][0] if "results" in said else said

    def refused(self, words: str, *args: str, **kwargs: str) -> None:
        code, row = self.verify(*args, **kwargs)
        self.assertEqual((code, row["noticed"]), (1, False), row)
        self.assertIn(words, " ".join(row["reasons"]))

    def test_a_real_guard_is_noticed_and_the_checkout_is_only_read(self) -> None:
        before = None
        for guard, file in (("test_real.py", "limit.py"), ("limit.test.mjs", "limit.mjs"), ("test_env.py", "limit.py")):
            with self.subTest(guard):
                code, row = self.verify(guard, file=file, SISO_HOST="laptop")
                self.assertEqual((code, row["clean"], row["planted"], row["noticed"]), (0, "pass", "fail", True), row)
                files = {path.name: path.read_bytes() for path in self.repo.iterdir() if path.is_file() and path.name != "SCARS.json"}
                self.assertEqual(files, before or files)
                before = files
        self.assertFalse(list(self.home.glob("siso-scar-*")), "the copies are removed")

    def test_a_guard_that_misses_the_bug_is_fake(self) -> None:
        self.refused("fake guard", "test_fake.py")

    def test_a_guard_that_is_red_skipped_or_hung_proves_nothing(self) -> None:
        self.refused("does not pass on clean code", "test_red.py")
        self.refused("does not pass on clean code", "test_skip.py")
        self.refused("no test failed", "test_slow.py", "--timeout", "3")

    def test_a_stale_or_loose_plant_is_refused(self) -> None:
        self.refused("found 0 times", search="LIMIT = 999")
        self.refused("found 2 times", search=" = 1\n")
        self.refused("does not parse", replace="LIMIT = (")
        self.refused("are the same", replace="LIMIT = 340")
        self.refused("edits the guard itself", file="test_real.py", search="340", replace="1")
        self.refused("still a TODO", search="TODO: the fixed code")
        self.refused("inside the repo", file="../outside.py")
        self.refused("does not exist", "test_gone.py")
        self.refused("no runner", "SCARS.json")

    def test_only_and_unusable_files(self) -> None:
        self.assertEqual(self.verify("test_real.py", "--only", "SCAR-1")[0], 0)
        self.assertEqual(self.verify("test_real.py", "--only", "SCAR-2")[0], 2)
        for text in ("{", '{"schema": "other", "scars": []}', '{"schema": "siso.scars/1", "scars": []}'):
            self.put("SCARS.json", text)
            self.assertEqual(self.scar("verify", str(self.repo))[0], 2, text)


class Seeds(unittest.TestCase):
    def test_every_scar_in_this_repo_is_usable(self) -> None:
        from work.rinse_queue.scar_cli import load_scars, scar_problems
        scars = load_scars(ROOT)
        self.assertGreaterEqual(len(scars), 5)
        for scar in scars:
            self.assertEqual(scar_problems(scar, ROOT), [], scar["id"])


if __name__ == "__main__":
    unittest.main()
