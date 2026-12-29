"""Check process-tree scoping with synthetic process listings only."""
import json
import os
import shutil
from pathlib import Path
import subprocess
import tempfile
import unittest

SRC = Path(__file__).resolve().parents[2] / "native/mini_storm_guard.c"


def _fmt_storm_ps(rows):
    return "\n".join(f"{pid:6d} {ppid:6d} {comm}" for pid, ppid, comm in rows) + "\n"


class MiniStormGuardNativeTests(unittest.TestCase):
    _build_dir: Path
    _bin_path: Path

    @classmethod
    def setUpClass(cls) -> None:
        cls._build_dir = Path(tempfile.mkdtemp(prefix="mini_storm_guard_native_"))
        cls._bin_path = cls._build_dir / "mini-storm-guard"
        compiler = os.environ.get("CC", "cc")
        cmd = [
            compiler,
            "-std=c11",
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-o",
            str(cls._bin_path),
            str(SRC),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if res.returncode != 0:
            raise AssertionError(
                f"C11 compile failed ({res.returncode}):\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
            )

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls._build_dir, ignore_errors=True)

    def _run_native(self, args, env=None, check=False):
        e = dict(os.environ)
        if env:
            e.update(env)
        return subprocess.run(
            [str(self._bin_path), *args],
            env=e,
            capture_output=True,
            text=True,
            timeout=30,
            check=check,
        )

    def test_storm_root_pid_hides_every_chain_outside_that_tree(self):
        with tempfile.TemporaryDirectory() as td:
            ps = Path(td) / "ps.txt"
            ours = [(70000 + i, 69999 + i if i else 500, "/usr/bin/ours") for i in range(4)]
            theirs = [(80000 + i, 79999 + i if i else 500, "/opt/t3code") for i in range(6)]
            ps.write_text(_fmt_storm_ps(ours + theirs))
            env = {"STORM_PS": str(ps), "STORM_STATE": td, "STORM_FREE_PCT": "60", "RECURSION_CHAIN_MIN": "4"}
            log = Path(td) / "storm-guard.jsonl"

            self._run_native(["--mode", "storm", "--dry-run"], env=env, check=True)
            self.assertEqual(json.loads(log.read_text())["name"], "recursion:t3code")
            log.unlink()

            self._run_native(["--mode", "storm", "--dry-run"], env={**env, "STORM_ROOT_PID": "70000"}, check=True)
            row = json.loads(log.read_text())
            self.assertEqual(row["name"], "recursion:ours")
            self.assertEqual(row["would_stop"].split(), ["70000", "70001", "70002", "70003"])
            log.unlink()

            # A bad id must stop the run, never widen it back to every process.
            for bad in ("", "0", "1", "abc"):
                r = self._run_native(["--mode", "storm", "--dry-run"], env={**env, "STORM_ROOT_PID": bad})
                self.assertEqual(r.returncode, 2, bad)
                self.assertFalse(log.exists(), bad)


if __name__ == "__main__":
    unittest.main()
