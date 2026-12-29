"""Exercise the fleet CI driver through its public command line."""
import json
import os
import sys
import subprocess
import tempfile
import unittest
from pathlib import Path

DRIVER = Path(__file__).resolve().parents[1] / "ci-fleet-bench.py"


def report(repo, wait=10, smells=2, compute=100, flakes=0):
    return {"schema": "siso.ci-bench/1", "repo": repo, "ec1": {"smellCount": smells},
            "ec2": {"waitSharePct": wait, "computeP50Sec": compute}, "ec4": {"flakeRatePct": flakes},
            "ec7": {"topLevers": [{"action": f"Cache dependencies for {repo}."}]}}


class FleetBench(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.output = self.root / "today.json"

    def benchmark(self, reports, *flags, status=0, separate=False):
        source = self.root / "fleet.json"
        source.write_text(json.dumps({"schema": "siso.ci-bench-fleet/1", "reports": reports}))
        output = self.root / "result.json" if separate else self.output
        result = subprocess.run([DRIVER, "--input", source, "--out-json", output,
                                 "--out-md", "today.md", *flags], cwd=self.root, capture_output=True, text=True)
        self.assertEqual(result.returncode, status, result.stderr)
        self.stderr = result.stderr
        return json.loads(output.read_text())

    def test_rank(self):
        result = self.benchmark([report("small"), report("busy", 40, 4), report("medium", 40, 3)])
        self.assertEqual(result["schema"], "siso.fleet-ci-health/1")
        self.assertEqual([row["repo"] for row in result["repos"]], ["busy", "medium", "small"])
        self.assertEqual(result["nextDispatch"]["topLever"], "Cache dependencies for busy.")

    def test_all_alerts_and_exit(self):
        self.benchmark([report("other", smells=9), report("busy")])
        result = self.benchmark([report("busy", 51, 3, 125, 1)], "--baseline", self.output,
                                "--fail-on-drift", status=1, separate=True)
        codes = ["HIGH_QUEUE_WAIT", "SMELL_REGRESSION", "COMPUTE_REGRESSION", "FLAKE_DETECTED"]
        self.assertEqual(result["alerts"], [{"repo": "busy", "code": code} for code in codes])

    def test_improvement(self):
        self.benchmark([report("small", 75, 5, 200, 1)])
        result = self.benchmark([report("small")], "--baseline", self.output, "--fail-on-drift")
        self.assertEqual(result["alerts"], [])
        command = "siso-prompt compose --mission siso-ci-bench-and-cut --repo small"
        self.assertEqual(result["nextDispatch"]["command"], command)
        summary = (self.root / "today.md").read_text()
        self.assertIn("| small | 10 | — | 2 | 100 | 0 |", summary)
        self.assertIn(command, summary)

    def test_strict_boundaries_and_missing_samples(self):
        self.benchmark([report("busy"), report("unknown", None, 1, None, None)])
        result = self.benchmark([report("busy", 50, 2, 115), report("unknown", smells=1)],
                                "--baseline", self.output, "--fail-on-drift")
        self.assertEqual(result["alerts"], [])

    def test_preserve_baseline_on_repeated_drift(self):
        self.benchmark([report("busy")])
        original = self.output.read_bytes()
        alias = self.root / "baseline.json"
        alias.symlink_to(self.output)
        for baseline in (self.output, alias):
            self.benchmark([report("busy", compute=125)], "--baseline", baseline, "--fail-on-drift", status=1)
            self.assertIn("Baseline preserved", self.stderr)
            self.assertEqual(self.output.read_bytes(), original)
            self.assertIn("COMPUTE_REGRESSION", (self.root / "today.md").read_text())

    def test_probe_failures_and_severity(self):
        for stats, probes in [({"failCount": 2, "passCount": 0}, []), ({"brokenProbe": True}, []),
                              ({}, [{"exitCode": 0}, {"exitCode": 1}]), ({}, [{"coldExit": 2}])]:
            broken = report("broken", wait=0)
            broken["ec4"].update(stats)
            broken["ec3"] = {"probes": probes}
            result = self.benchmark([report("healthy", wait=1), report("flaky", wait=0, flakes=80), broken],
                                    "--fail-on-drift", status=1)
            self.assertEqual([r["repo"] for r in result["repos"]], ["broken", "flaky", "healthy"])
            self.assertEqual([a["code"] for a in result["alerts"]], ["PROBE_FAILED", "FLAKE_DETECTED"])
        result = self.benchmark([report("healthy", wait=1), report("flaky", wait=0, flakes=80)])
        self.assertEqual(result["nextDispatch"]["repo"], "flaky")

    def test_lost_telemetry(self):
        for key in ("computeP50Sec", "queueWaitP50Sec"):
            sample = report("busy")
            sample["ec2"]["queueWaitP50Sec"] = 0
            self.benchmark([sample])
            sample["ec2"][key] = None
            result = self.benchmark([sample], "--baseline", self.output, "--fail-on-drift", status=1, separate=True)
            self.assertEqual(result["alerts"], [{"repo": "busy", "code": "TELEMETRY_MISSING"}])

    def test_table_escaping(self):
        self.benchmark([report("a|b\nc")])
        self.assertIn(r"| a\|b<br>c |", (self.root / "today.md").read_text())

    def test_multiword_and_fallback(self):
        data = {"schema": "siso.ci-bench-fleet/1", "reports": [report("one")]}
        bench = self.root / "siso"
        bench.write_text(f"#!{sys.executable}\nimport sys\nassert sys.argv[1] == 'ci-bench'\nprint({json.dumps(data)!r})\n")
        bench.chmod(0o755)
        for flags in ([], ["--bench-bin", "siso 'ci-bench'"]):
            subprocess.run([sys.executable, DRIVER, "--repos", "one", *flags], cwd=self.root,
                           env=dict(os.environ, PATH=str(self.root)), check=True)

    def test_live_arguments_and_nulls(self):
        bench = self.root / "bench"
        data = {"schema": "siso.ci-bench-fleet/1", "reports": [report("one", None, 1, None, None)]}
        bench.write_text("#!/usr/bin/env python3\nimport sys\n"
                         "assert sys.argv[1:] == ['--repos', 'one,two', '--mode', 'full', '--json', '--with-actions']\n"
                         f"print({json.dumps(data)!r})\n")
        bench.chmod(0o755)
        subprocess.run([DRIVER, "--repos", "one,two", "--mode", "full", "--with-actions",
                        "--bench-bin", bench, "--fail-on-drift"], cwd=self.root, check=True)
        result = json.loads((self.root / "FLEET-CI-HEALTH.json").read_text())
        self.assertIsNone(result["repos"][0]["computeP50Sec"])
        self.assertEqual(result["alerts"], [])


if __name__ == "__main__":
    unittest.main()
