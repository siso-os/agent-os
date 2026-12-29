"""Exercise the fleet CI driver through its public command line."""
import json
import os
import shlex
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

    def test_ranked_actions_preserve_plan_and_use_the_slowest_compute_job(self):
        cuts = [{"id": "compute", "action": "Split the suite.", "evidence": "slow (78s)", "estimatedCutPct": 28},
                {"id": "cache", "action": "Check hits.", "files": ["ci.yml"], "command": "review only"}]
        sample = report("slow", compute=15)
        sample["cutPlan"] = cuts
        sample["ec2"].update(queueWaitP50Sec=7, topJobs=[{"name": "other", "computeP50": 12}],
                             slowestJob={"name": "slow", "computeP50": 78})
        sample["ec6"] = {"zeroAssertions": ["a.ts", "b.ts"]}
        queued = report("queued", compute=12)
        queued["ec2"]["queueWaitP50Sec"] = 50
        self.benchmark([queued, sample], "--out-actions", "actions.json")
        queue = json.loads((self.root / "actions.json").read_text())
        self.assertEqual(queue["schema"], "siso.ci-fleet-actions/1")
        self.assertEqual([(a["rank"], a["repo"]) for a in queue["actions"]], [(1, "slow"), (2, "queued")])
        first, second = queue["actions"]
        self.assertEqual(first["cutPlan"], cuts)
        self.assertEqual(first["slowestJob"], sample["ec2"]["slowestJob"])
        self.assertEqual((first["smellCount"], first["zeroAssertionCount"], first["queueWaitP50Sec"]), (2, 2, 7))
        self.assertIn("Split the suite.", first["action"])
        self.assertIn("queue wait", second["action"])

    def test_actions_preserve_health_and_support_old_reports(self):
        old = report("old")
        old["ec2"]["topJobs"] = [{"name": "first", "computeP50": 10}, {"name": "unit", "computeP50": 90}]
        expected = self.benchmark([old])
        self.assertFalse((self.root / "actions.json").exists())
        self.assertEqual(self.benchmark([old], "--out-actions", "actions.json"), expected)
        item, = json.loads((self.root / "actions.json").read_text())["actions"]
        self.assertEqual(item["cutPlan"], [])
        self.assertIsNone(item["queueWaitP50Sec"])
        self.assertIsNone(item["zeroAssertionCount"])
        self.assertEqual(item["slowestJob"]["name"], "unit")
        self.assertIn("unit", item["action"])
        self.assertFalse(item["computeRegression"])

    def test_regression_actions_survive_drift_and_ties_are_stable(self):
        self.benchmark([report("new", compute=10)])
        baseline = self.output.read_bytes()
        self.benchmark([report("z"), report("a"), report("new", compute=12)], "--baseline", self.output,
                       "--fail-on-drift", "--out-actions", "actions.json", status=1)
        actions = json.loads((self.root / "actions.json").read_text())["actions"]
        self.assertEqual([a["repo"] for a in actions], ["new", "a", "z"])
        self.assertTrue(actions[0]["computeRegression"])
        self.assertEqual(actions[0]["baselineComputeP50Sec"], 10)
        self.assertEqual(self.output.read_bytes(), baseline)

    def test_action_estimates_break_ties_and_invalid_plans_fail_closed(self):
        a, b = report("a"), report("b")
        for sample, estimate in ((a, 5), (b, 20)):
            sample["cutPlan"] = [{"action": "Cache tools.", "estimatedCutPct": estimate}]
        self.benchmark([a, b], "--out-actions", "actions.json")
        path = self.root / "actions.json"
        saved = path.read_bytes()
        self.assertEqual([r["repo"] for r in json.loads(saved)["actions"]], ["b", "a"])
        for plan in ({"id": "compute"}, [{}], [{"action": "Cache", "estimatedCutPct": -1}]):
            a["cutPlan"] = plan
            self.benchmark([a], "--out-actions", path, status=2)
            self.assertEqual(path.read_bytes(), saved)

    def test_action_arguments_are_data(self):
        name = "team's repo | $(false)\nend"
        action = "Check 'unit' & \"docs\"; echo $HOME"
        sample = report(name)
        sample["cutPlan"] = [{"action": action, "command": "do not dispatch this"}]
        self.benchmark([sample], "--out-actions", "actions.json")
        item, = json.loads((self.root / "actions.json").read_text())["actions"]
        self.assertEqual(shlex.split(item["command"]),
                         ["siso-prompt", "compose", "--mission", "siso-ci-bench-and-cut", "--repo", name, "--goal", action])

    def test_actions_cannot_clobber_inputs_or_health(self):
        self.benchmark([report("busy")])
        alias = self.root / "alias"
        alias.symlink_to(self.output)
        for path in [alias, self.output, "fleet.json", "today.md", "result.json"]:
            self.benchmark([report("busy")], "--baseline", self.output, "--out-json", "result.json",
                           "--out-actions", path, status=2)
            self.assertIn("separate file", self.stderr)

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

    def test_nine_defaults_and_expanded_override(self):
        bench = self.root / "bench.py"
        bench.write_text("import json, sys\n"
                         "repos = sys.argv[2].split(',')\n"
                         f"template = {report('example')!r}\n"
                         "print(json.dumps({'schema':'siso.ci-bench-fleet/1',"
                         "'reports':[dict(template, repo=r) for r in repos]}))\n")
        env = os.environ.copy()
        env.pop("SISO_CI_FLEET_REPOS", None)
        def collect(*args, status=0):
            run = subprocess.run([DRIVER, "--bench-bin", "python3 bench.py", "--out-json", self.output, *args],
                                 cwd=self.root, env=env, capture_output=True, text=True)
            self.assertEqual(run.returncode, status, run.stderr)
            return {row["repo"] for row in json.loads(self.output.read_text())["repos"]}
        defaults = collect()
        self.assertEqual(len(defaults), 9)
        self.assertTrue({"agent-os", "siso-hosts", "siso-ecosystem"} <= defaults)
        expanded = [f"project-{n}" for n in range(12)]
        env["SISO_CI_FLEET_REPOS"] = ", ".join(expanded)
        self.assertEqual(collect(), set(expanded))
        self.assertEqual(collect("--repos", "a, b"), {"a", "b"})
        for bad in ("a, ./a", "a,,b", ""):
            collect("--repos", bad, status=2)
        bench.write_text(bench.read_text().replace("for r in repos]", "for r in repos[:-1]]"))
        self.assertEqual(collect(status=2), {"a", "b"})  # incomplete results cannot replace the snapshot

    def test_live_arguments_and_nulls(self):
        bench = self.root / "bench"
        data = {"schema": "siso.ci-bench-fleet/1", "reports": [report("one", None, 1, None, None), report("two", None, 1, None, None)]}
        bench.write_text("#!/usr/bin/env python3\nimport sys\n"
                         "assert sys.argv[1:] == ['--repos', 'one,two', '--mode', 'full', '--json', '--with-actions']\n"
                         f"print({json.dumps(data)!r})\n")
        bench.chmod(0o755)
        subprocess.run([DRIVER, "--repos", "one,two", "--mode", "full", "--with-actions",
                        "--bench-bin", bench, "--fail-on-drift"], cwd=self.root, check=True)
        result = json.loads((self.root / "FLEET-CI-HEALTH.json").read_text())
        self.assertIsNone(result["repos"][0]["computeP50Sec"])
        self.assertEqual(result["alerts"], [])

    def test_repos_file_and_global_fleet_and_optional_flags(self):
        bench = self.root / "bench_caps.py"
        bench.write_text(
            "import json, sys\n"
            "if '--help' in sys.argv:\n"
            "    print('usage: bench [--repos R] [--coverage] [--vs-oss]')\n"
            "    raise SystemExit(0)\n"
            "repos = sys.argv[sys.argv.index('--repos') + 1].split(',')\n"
            "assert '--coverage' in sys.argv and '--vs-oss' in sys.argv, sys.argv\n"
            f"template = {report('example')!r}\n"
            "print(json.dumps({'schema': 'siso.ci-bench-fleet/1', 'reports': [dict(template, repo=r) for r in repos]}))\n"
        )
        repos_file = self.root / "repos.txt"
        repos_file.write_text("# comment\nalpha\nbeta, gamma # inline\n\n")
        run = subprocess.run(
            [DRIVER, "--repos-file", repos_file, "--coverage", "--vs-oss",
             "--bench-bin", "python3 bench_caps.py", "--out-json", self.output, "--out-md", "today.md"],
            cwd=self.root, capture_output=True, text=True,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual({row["repo"] for row in json.loads(self.output.read_text())["repos"]}, {"alpha", "beta", "gamma"})

        # --global-fleet selects the expanded 16+ repo public fleet
        run_global = subprocess.run(
            [DRIVER, "--global-fleet", "--coverage", "--vs-oss",
             "--bench-bin", "python3 bench_caps.py", "--out-json", self.output, "--out-md", "today.md"],
            cwd=self.root, capture_output=True, text=True,
        )
        self.assertEqual(run_global.returncode, 0, run_global.stderr)
        global_repos = {row["repo"] for row in json.loads(self.output.read_text())["repos"]}
        self.assertGreaterEqual(len(global_repos), 16)
        self.assertTrue({"siso-ecosystem", "agent-os", "bedrock-machine", "great-library"} <= global_repos)

        # Older ci-bench without --coverage/--vs-oss in --help does not receive unsupported flags
        old_bench = self.root / "bench_old.py"
        old_bench.write_text(
            "import json, sys\n"
            "if '--help' in sys.argv:\n"
            "    print('usage: bench [--repos R]')\n"
            "    raise SystemExit(0)\n"
            "assert '--coverage' not in sys.argv and '--vs-oss' not in sys.argv, sys.argv\n"
            f"print(json.dumps({{'schema': 'siso.ci-bench-fleet/1', 'reports': [{report('alpha')!r}]}}))\n"
        )
        run_old = subprocess.run(
            [DRIVER, "--repos", "alpha", "--coverage", "--vs-oss",
             "--bench-bin", "python3 bench_old.py", "--out-json", self.output, "--out-md", "today.md"],
            cwd=self.root, capture_output=True, text=True,
        )
        self.assertEqual(run_old.returncode, 0, run_old.stderr)

    def test_uncovered_repos_surface_as_p0_actions(self):
        covered = report("covered", compute=120)
        missing_baseline = report("no-baseline", compute=5)
        missing_baseline["coverage"] = {"hasBaseline": False}
        source = self.root / "fleet.json"
        source.write_text(json.dumps({
            "schema": "siso.ci-bench-fleet/1",
            "reports": [covered, missing_baseline],
            "uncoveredRepos": ["orphan-repo"],
        }))
        run = subprocess.run(
            [DRIVER, "--input", source, "--out-json", self.output, "--out-md", "today.md", "--out-actions", "actions.json"],
            cwd=self.root, capture_output=True, text=True,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        actions = json.loads((self.root / "actions.json").read_text())["actions"]
        self.assertEqual([a["repo"] for a in actions], ["no-baseline", "orphan-repo", "covered"])
        self.assertEqual(actions[0]["priority"], "P0")
        self.assertTrue(actions[0]["uncovered"])
        self.assertEqual(actions[1]["priority"], "P0")
        self.assertTrue(actions[1]["uncovered"])
        self.assertNotIn("priority", actions[2])


if __name__ == "__main__":
    unittest.main()
