"""Exercise the executable with local, synthetic fleet pins."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

CLI = Path(__file__).resolve().parents[1] / "siso-versions"


class Versions(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.manifest = self.base / "fleet.json"
        self.doc = {"targets": [{"name": "sample", "path": "app"}],
                    "latest": {"bedrock": "v3.42.0", "agent-os": "hooks-v0.6.2", "agency-os": "1.2.6"}}

    def write(self, path, data):
        file = self.base / "app" / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(data if isinstance(data, str) else json.dumps(data))

    def run_cli(self, *options, code=0):
        self.manifest.write_text(json.dumps(self.doc))
        args = [] if "--repos" in options else ["--manifest", self.manifest]
        run = subprocess.run([CLI, *args, *options], text=True, capture_output=True)
        self.assertEqual(run.returncode, code, run.stderr)
        return run.stdout

    def rows(self, *args, **kwargs):
        return {row["component"]: row for row in json.loads(self.run_cli("--json", *args, **kwargs))}

    def test_current_real_layouts(self):
        sha = "a" * 40
        self.write(".github/workflows/ci.yml",
                   f"jobs:\n  check:\n    uses: siso-os/siso-ecosystem/.github/workflows/ci-fast.yml@{sha} # v3.42.0\n"
                   f"    with:\n      ref: {sha} # v3.42.0\n  other:\n    uses: actions/checkout@v4.0.0\n")
        self.write(".siso/ecosystem.lock.json", {"kit": {"version": "3.42.0"}})
        self.write("kit/agent-os.lock", {"version": "hooks-v0.6.2"})
        self.write("package.json", {"name": "sample", "version": "1.2.6"})
        rows = self.rows("--fail-behind")
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(row["status"] == "current" and row["lag"] == 0 for row in rows.values()))
        self.assertIn("TARGET", self.run_cli())
        self.assertEqual(self.run_cli().count("current"), 3)

    def test_patch_minor_and_release_history(self):
        self.write("bedrock-ci.json", {"bedrock": {"tag": "v3.39.1"}})
        self.write("kit/agent-os.lock", {"version": "0.6.0"})
        self.write("RELEASE.json", {"tag": "v1.0.9"})
        self.doc["history"] = {"agency-os": ["v1.2.6", "v1.2.3", "v1.1.0", "v1.0.9"]}
        rows = self.rows("--fail-behind", code=1)
        self.assertEqual(rows["bedrock"]["status"], "3 behind")
        self.assertEqual(rows["bedrock"]["unit"], "minor")
        self.assertEqual(rows["agent-os"]["lag"], 2)
        self.assertEqual(rows["agency-os"]["lag"], 3)
        self.assertIn("2 behind (patch)", self.run_cli())

    def test_internal_drift_and_ignored_comment(self):
        self.write(".github/workflows/basics.yml",
                   "# uses: siso-os/bedrock/build@v3.30.0\nuses: siso-os/bedrock/build@v3.42.0\n")
        self.write("ecosystem.lock.json", {"bedrock": "3.41.0"})
        self.write("package.json", {"version": "1.2.6"})
        self.write("RELEASE.json", {"version": "1.2.5"})
        rows = self.rows("--fail-behind", code=1)
        self.assertEqual(rows["bedrock"]["pins"], ["v3.41.0", "v3.42.0"])
        self.assertEqual(rows["bedrock"]["status"], "drift")
        self.assertEqual(rows["agency-os"]["status"], "drift")

    def test_disagreeing_sha_with_same_label(self):
        self.write("basics.yml", f"uses: siso-os/bedrock/check@{'a'*40} # v3.42.0\n"
                                 f"  with:\n    ref: {'b'*40} # v3.42.0\n")
        self.assertEqual(self.rows("--fail-behind", code=1)["bedrock"]["status"], "drift")

    def test_repository_commit_lock_requires_release_mapping(self):
        commit = "d" * 40
        self.write(".siso/ecosystem.lock.json", {"repos": [{"id": "agent-os", "pinned_sha": commit}]})
        self.assertEqual(self.rows()["agent-os"]["status"], "unknown")
        self.doc["releases"] = {commit: "hooks-v0.6.1"}
        self.assertEqual(self.rows()["agent-os"]["status"], "1 behind")
        self.write("kit/agent-os.lock", {"version": "v0.6.2"})
        self.assertEqual(self.rows()["agent-os"]["status"], "drift")

    def test_missing_unparseable_and_no_baseline(self):
        self.assertTrue(all(row["status"] == "unknown" for row in self.rows("--fail-behind").values()))
        self.write("kit/agent-os.lock", "{")
        self.write("package.json", {"version": "1.2.3-rc.1"})
        self.write("bedrock-ci.json", {"version": "3.42.0"})
        root = self.base / "app"
        self.assertTrue(all(row["status"] == "unknown" for row in self.rows("--repos", root).values()))
        rows = self.rows("--repos", root, "--latest", "bedrock=v3.42.0")
        self.assertEqual(rows["bedrock"]["status"], "current")
        self.assertEqual(rows["bedrock"]["target"], "app")
        self.run_cli("--latest", "bedrock=latest", code=2)


if __name__ == "__main__":
    unittest.main()
