"""Unit tests for SISO_RELEASES_OUT external state path handling in fleet/bin/releases.py."""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

BIN_DIR = Path(__file__).resolve().parent.parent
RELEASES_PY = BIN_DIR / "releases.py"
OVERLAY_PY = BIN_DIR / "fleet_overlay.py"


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _install_fake_gh(fakebin: Path, merged_at: str, head_sha: str) -> None:
    fakebin.mkdir(parents=True, exist_ok=True)
    gh = fakebin / "gh"
    gh.write_text(
        f"""#!{sys.executable}
import json, sys

args = sys.argv[1:]
if args[:2] == ["pr", "list"]:
    print(json.dumps([{{"number": 42, "mergedAt": {merged_at!r}, "mergeCommit": {{"oid": {head_sha!r}}}}}]))
elif args[:1] == ["api"] and "/compare/" in args[1]:
    print(json.dumps({{"status": "ahead", "total_commits": 1, "commits": [{{"sha": {head_sha!r}}}]}}))
else:
    sys.stderr.write("unexpected gh args: " + repr(args) + "\\n")
    sys.exit(2)
""",
        encoding="utf-8",
    )
    gh.chmod(0o755)


class TestReleasesOut(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="releases-out-"))
        self.root = self.tmp / "repo"
        self.bin_dir = self.root / "bin"
        self.factory_dir = self.root / "factory"
        self.home_dir = self.tmp / "home"
        self.bin_dir.mkdir(parents=True)
        self.factory_dir.mkdir(parents=True)
        self.home_dir.mkdir(parents=True)
        shutil.copy2(RELEASES_PY, self.bin_dir / "releases.py")
        shutil.copy2(OVERLAY_PY, self.bin_dir / "fleet_overlay.py")
        self.default_out = self.factory_dir / "releases.json"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, env_extra=None, args=()):
        env = {
            **os.environ,
            "HOME": str(self.home_dir),
            "SISO_OVERLAY": "0",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        env.pop("SISO_RELEASES_OUT", None)
        if env_extra:
            for k, v in env_extra.items():
                if v is None:
                    env.pop(k, None)
                else:
                    env[k] = v
        return subprocess.run(
            [sys.executable, "-B", str(self.bin_dir / "releases.py"), *args],
            cwd=str(self.root),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_external_out_seeds_from_factory_and_never_modifies_tracked_file(self):
        seed_payload = {
            "measured_at": "2026-12-01T00:00:00Z",
            "houses": {
                "Beta": {
                    "repo": "example-org/beta",
                    "measured_at": "2026-12-01T00:00:00Z",
                    "swapped": 3,
                    "live": {},
                    "releases": [],
                    "broke": [],
                    "not_live_yet": [],
                }
            },
        }
        # Deliberate indentation + trailing newline to verify strict byte-for-byte preservation.
        seed_raw = (json.dumps(seed_payload, indent=2) + "\n").encode("utf-8")
        self.default_out.write_bytes(seed_raw)

        now = datetime.now(timezone.utc)
        t_base = _iso(now - timedelta(hours=4))
        t_merged = _iso(now - timedelta(hours=2))
        t_head = _iso(now - timedelta(hours=1))
        sha_base = "1111111111111111111111111111111111111111"
        sha_head = "2222222222222222222222222222222222222222"

        row_file = self.tmp / "acme-rows.log"
        row_file.write_text(
            f"PASS released {sha_base} {t_base}\n"
            f"SUITE {sha_head} {t_merged} {t_head} PASS\n"
            f"PASS released {sha_head} {t_head}\n",
            encoding="utf-8",
        )
        overlay = self.tmp / "bin-releases.json"
        overlay.write_text(
            json.dumps(
                {
                    "houses": {
                        "ACME": {
                            "source": "row-file",
                            "repo": "example-org/acme",
                            "path": str(row_file),
                            "written_by": "test-fixture",
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        fakebin = self.tmp / "fakebin"
        _install_fake_gh(fakebin, t_merged, sha_head)

        state_out = self.tmp / "state" / "nested" / "releases.json"
        self.assertFalse(state_out.parent.exists())

        res = self._run(
            env_extra={
                "SISO_RELEASES_OUT": str(state_out),
                "SISO_OVERLAY": str(overlay),
                "PATH": f"{fakebin}{os.pathsep}{os.environ.get('PATH', '')}",
            },
            args=("30",),
        )
        self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
        self.assertEqual(res.stdout.strip().splitlines()[-1], str(state_out))

        # Tracked factory/releases.json must be byte-for-byte untouched.
        self.assertEqual(self.default_out.read_bytes(), seed_raw)

        # External state path must exist with no leftover temp files.
        self.assertTrue(state_out.is_file())
        self.assertEqual([p.name for p in state_out.parent.iterdir()], ["releases.json"])

        written = json.loads(state_out.read_text(encoding="utf-8"))
        self.assertIn("Beta", written["houses"])
        self.assertEqual(written["houses"]["Beta"]["swapped"], 3)
        self.assertIn("ACME", written["houses"])
        self.assertIn("42", written["houses"]["ACME"]["live"])
        self.assertEqual(written["houses"]["ACME"]["swapped"], 2)
        self.assertEqual(len(written.get("suites", {}).get("ACME", [])), 1)
        self.assertNotEqual(written["measured_at"], seed_payload["measured_at"])

    def test_existing_external_out_takes_precedence_over_older_seed(self):
        older_seed = {
            "measured_at": "2026-01-01T00:00:00Z",
            "houses": {
                "Beta": {
                    "repo": "example-org/beta",
                    "measured_at": "2026-01-01T00:00:00Z",
                    "swapped": 1,
                    "source_tag": "older-seed",
                }
            },
        }
        seed_raw = (json.dumps(older_seed, indent=2) + "\n").encode("utf-8")
        self.default_out.write_bytes(seed_raw)

        state_out = self.tmp / "external" / "releases.json"
        state_out.parent.mkdir(parents=True)
        newer_state = {
            "measured_at": "2026-12-20T00:00:00Z",
            "houses": {
                "Beta": {
                    "repo": "example-org/beta",
                    "measured_at": "2026-12-20T00:00:00Z",
                    "swapped": 9,
                    "source_tag": "existing-state",
                }
            },
        }
        state_out.write_text(json.dumps(newer_state), encoding="utf-8")

        res = self._run(env_extra={"SISO_RELEASES_OUT": str(state_out)})
        self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
        self.assertEqual(res.stdout.strip().splitlines()[-1], str(state_out))

        # Must preserve existing state data instead of regressing to older seed.
        written = json.loads(state_out.read_text(encoding="utf-8"))
        self.assertEqual(written["houses"]["Beta"]["swapped"], 9)
        self.assertEqual(written["houses"]["Beta"]["source_tag"], "existing-state")
        self.assertNotEqual(written["measured_at"], newer_state["measured_at"])

        # Seed file remains untouched.
        self.assertEqual(self.default_out.read_bytes(), seed_raw)

    def test_unset_or_blank_env_preserves_default_factory_behavior(self):
        for label, value in (("unset", None), ("blank", "   ")):
            with self.subTest(label):
                prior = {
                    "measured_at": "2026-11-01T00:00:00Z",
                    "houses": {"Gamma": {"repo": "example-org/gamma", "swapped": 4}},
                }
                self.default_out.write_text(json.dumps(prior), encoding="utf-8")

                res = self._run(env_extra={"SISO_RELEASES_OUT": value})
                self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
                self.assertEqual(res.stdout.strip().splitlines()[-1], str(self.default_out))

                written = json.loads(self.default_out.read_text(encoding="utf-8"))
                self.assertEqual(written["houses"]["Gamma"]["swapped"], 4)
                self.assertNotEqual(written["measured_at"], prior["measured_at"])

    def test_tilde_expansion_and_missing_seed(self):
        self.assertFalse(self.default_out.exists())
        res = self._run(env_extra={"SISO_RELEASES_OUT": "~/state/releases.json"})
        self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)

        expected = self.home_dir / "state" / "releases.json"
        self.assertEqual(res.stdout.strip().splitlines()[-1], str(expected))
        self.assertTrue(expected.is_file())
        self.assertFalse(self.default_out.exists())
        written = json.loads(expected.read_text(encoding="utf-8"))
        self.assertEqual(written["houses"], {})
        self.assertIn("measured_at", written)

    def test_atomic_write_preserves_existing_file_and_cleans_temp_on_failure(self):
        spec = importlib.util.spec_from_file_location("releases_under_test", RELEASES_PY)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        target = self.tmp / "atomic" / "releases.json"
        target.parent.mkdir(parents=True)
        original = b'{"houses": {"Keep": {"swapped": 7}}}'
        target.write_bytes(original)

        with self.assertRaises(TypeError):
            mod.write_json_atomic(str(target), {"bad": object()})

        self.assertEqual(target.read_bytes(), original)
        self.assertEqual([p.name for p in target.parent.iterdir()], ["releases.json"])


if __name__ == "__main__":
    unittest.main()
