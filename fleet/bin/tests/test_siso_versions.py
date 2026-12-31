"""Exercise the executable with local, synthetic fleet pins."""
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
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
                    "latest": {"bedrock": "v3.43.2", "agent-os": "hooks-v0.6.2", "agency-os": "1.2.6"}}

    def write(self, path, data):
        file = self.base / "app" / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(data if isinstance(data, str) else json.dumps(data))

    def run_cli(self, *options, code=0):
        self.manifest.write_text(json.dumps(self.doc))
        args = [] if "--repos" in options else ["--manifest", self.manifest]
        run = subprocess.run([CLI, *args, *options], text=True, capture_output=True)
        self.assertEqual(run.returncode, code, run.stderr)
        if code != 2:
            self.assertEqual(run.stderr, "")
        return run.stdout

    def rows(self, *args, **kwargs):
        return {row["component"]: row for row in json.loads(self.run_cli("--json", *args, **kwargs))}

    def test_current_real_layouts(self):
        sha = "a" * 40
        self.write(".github/workflows/ci.yml",
                   f"jobs:\n  check:\n    uses: siso-os/siso-ecosystem/.github/workflows/ci-fast.yml@{sha} # v3.43.2\n"
                   f"    with:\n      ref: {sha} # v3.43.2\n  other:\n    uses: actions/checkout@v4.0.0\n")
        self.write(".siso/ecosystem.lock.json", {"kit": {"version": "3.43.2"}})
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
        self.assertEqual(rows["bedrock"]["status"], "4 behind")
        self.assertEqual(rows["bedrock"]["unit"], "minor")
        self.assertEqual(rows["agent-os"]["lag"], 2)
        self.assertEqual(rows["agency-os"]["lag"], 3)
        self.assertIn("2 behind (patch)", self.run_cli())

    def test_manifest_checks_all_workflows_and_gate_across_repositories(self):
        latest, old = "0994ba8267f9dfbfe2aa50d52ba77b9a51a16cda", "b" * 40
        self.doc["targets"].append({"name": "other", "path": "other"})
        self.doc["releases"] = {latest: "v3.43.2", old: "v3.43.1"}
        self.write(".github/workflows/build.yaml",
                   f"uses: siso-os/bedrock/check@{latest}\nwith:\n  ref: {latest}\n")
        self.write("wiring-gate.config.json", {"pins": {"latest": latest}})
        other = self.base / "other/.github/workflows"
        other.mkdir(parents=True)
        workflow = other / "verify.yml"
        workflow.write_text(f"uses: siso-os/siso-ecosystem/check@{old}\n")
        report = self.run_cli("--json", "--fail-behind", code=1)
        self.assertEqual(report, self.run_cli("--json"))
        rows = json.loads(report)
        self.assertEqual(len(rows), 6)
        self.assertEqual([(r["target"], r["status"], r["lag"]) for r in rows if r["component"] == "bedrock"],
                         [("sample", "current", 0), ("other", "1 behind", 1)])
        workflow.write_text(f"uses: siso-os/siso-ecosystem/check@{latest}\n")
        self.run_cli("--json", "--fail-behind")
        self.write("wiring-gate.config.json", {"pins": {"latest": old}})
        drift = json.loads(self.run_cli("--json", "--fail-behind", code=1))[0]
        self.assertEqual((drift["status"], drift["commits"]), ("drift", sorted([old, latest])))

    def test_public_estate_checks_required_sources_and_stale_pins(self):
        # Read from the shipped manifest, newest first, so a Bedrock release does not break this test.
        estate = json.loads((CLI.parent / "manifests/public-estate.json").read_text())
        version = estate["latest"]["bedrock"]
        latest, old = list(estate["releases"])[:2]
        self.assertEqual(estate["releases"][latest], version)
        publisher = self.base / "siso-ecosystem"
        publisher.mkdir()
        (publisher / "package.json").write_text(json.dumps({"name": "@siso/ecosystem", "version": version.removeprefix("v")}))

        def consumer(name, sha, ref=True):
            root = self.base / name
            workflows = root / ".github/workflows"
            workflows.mkdir(parents=True, exist_ok=True)
            machine = name == "bedrock-machine"
            file = workflows / ("basics.yml" if machine else "ci.yml")
            prefix = "siso-os/siso-ecosystem/.github/workflows"
            calls = f"  basics:\n    uses: {prefix}/basics.yml@{sha}\n" if machine else ""
            calls += f"  gate:\n    uses: {prefix}/ci-fast.yml@{sha}\n"
            if ref:
                calls += f"    with:\n      ref: {sha}\n"
            file.write_text("jobs:\n" + calls)
            (root / "wiring-gate.config.json").write_text(json.dumps({"pins": {"latest": sha}}))

        def check(code):
            result = subprocess.run([CLI, "--check-local-roots", self.base, "--json", "--fail-behind"],
                                    text=True, capture_output=True)
            self.assertEqual(result.returncode, code, result.stderr or result.stdout)
            return {row["target"]: row for row in json.loads(result.stdout)}

        for repo in ("agent-os", "great-library", "bedrock-machine"):
            consumer(repo, latest)
        rows = check(0)
        self.assertEqual(set(rows), {"siso-os/siso-ecosystem", "siso-os/agent-os",
                                     "siso-os/great-library", "siso-os/bedrock-machine"})
        self.assertTrue(all(row["status"] == "current" for row in rows.values()))
        consumer("great-library", old)
        self.assertEqual(check(1)["siso-os/great-library"]["status"], "1 behind")
        consumer("great-library", latest, ref=False)
        self.assertEqual(check(1)["siso-os/great-library"]["missing"], ["ci.yml:ci-fast.yml@ref"])
        consumer("great-library", "a" * 40)
        self.assertIn("ci.yml:ci-fast.yml@uses", check(1)["siso-os/great-library"]["unmapped"])
        consumer("great-library", latest)
        (self.base / "agent-os/wiring-gate.config.json").unlink()
        self.assertEqual(check(1)["siso-os/agent-os"]["missing"], ["wiring-gate.config.json:pins.latest"])

    def test_internal_drift_and_ignored_comment(self):
        self.write(".github/workflows/basics.yml",
                   "# uses: siso-os/bedrock/build@v3.30.0\nuses: siso-os/bedrock/build@v3.43.2\n")
        self.write("ecosystem.lock.json", {"bedrock": "3.41.0"})
        self.write("package.json", {"version": "1.2.6"})
        self.write("RELEASE.json", {"version": "1.2.5"})
        rows = self.rows("--fail-behind", code=1)
        self.assertEqual(rows["bedrock"]["pins"], ["v3.41.0", "v3.43.2"])
        self.assertEqual(rows["bedrock"]["status"], "drift")
        self.assertEqual(rows["agency-os"]["status"], "drift")

    def test_disagreeing_sha_with_same_label(self):
        self.write("basics.yml", f"uses: siso-os/bedrock/check@{'a'*40} # v3.43.2\n"
                                 f"with:\n  ref: {'b'*40} # v3.43.2\n")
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
        self.write("bedrock-ci.json", {"version": "3.43.2"})
        root = self.base / "app"
        self.assertTrue(all(row["status"] == "unknown" for row in self.rows("--repos", root).values()))
        rows = self.rows("--repos", root, "--latest", "bedrock=v3.43.2")
        self.assertEqual(rows["bedrock"]["status"], "current")
        self.assertEqual(rows["bedrock"]["target"], "app")
        self.run_cli("--latest", "bedrock=latest", code=2)

    def test_a_new_release_goes_first_and_nothing_else_in_the_file_moves(self):
        # The kit rollout moved the pins and nobody named the release here: the front page showed twelve letters of a commit, and CI was red.
        loader = SourceFileLoader("siso_versions", str(CLI))
        tool = module_from_spec(spec_from_loader(loader.name, loader))
        loader.exec_module(tool)
        estate, sha = self.base / "estate.json", "e" * 40
        shipped = (CLI.parent / "manifests/public-estate.json").read_text()
        estate.write_text(shipped)
        was = json.loads(shipped)
        for _ in range(2):  # asked twice, it is there once
            tool.released(sha, "v99.0.0", estate)
            now = json.loads(estate.read_text())
            self.assertEqual((now["latest"]["bedrock"], list(now["releases"])), ("v99.0.0", [sha, *was["releases"]]))
        self.assertEqual({**now, "latest": was["latest"], "releases": was["releases"]}, was)
        for bad in ((sha, "v99.0.1"), ("e" * 12, "v99.0.0"), ("f" * 40, "latest")):
            with self.assertRaises(ValueError):
                tool.released(*bad, estate)
        self.assertEqual(json.loads(estate.read_text()), now)


if __name__ == "__main__":
    unittest.main()
