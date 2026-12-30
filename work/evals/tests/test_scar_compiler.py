"""Unit and planted-bug tests for work/evals/scar_compiler.py and frozen 40-job suite."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

EVALS_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(EVALS_DIR))
import scar_compiler  # noqa: E402
import score  # noqa: E402


class FrozenEvalSuiteTest(unittest.TestCase):
    def test_live_jobs_jsonl_passes_verifier_and_score_contract(self):
        jobs_path = EVALS_DIR / "jobs.jsonl"
        scars_path = EVALS_DIR / "scars.json"
        contract_path = EVALS_DIR / "contract.json"

        report = scar_compiler.verify_jobs(jobs_path, contract_path=contract_path, scars_path=scars_path)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["jobs_count"], 40)
        self.assertEqual(report["target_jobs"], 40)
        self.assertEqual(
            report["domain_counts"],
            {"bedrock": 10, "agency-os": 10, "agent-os": 10, "great-library": 10},
        )
        self.assertEqual(report["eval_status"], "measured")
        self.assertEqual(report["measured_runs"], 80)
        self.assertEqual(report["suite_id"], "siso.eval-suite/3")
        self.assertEqual(len(report["unique_bases"]), 5)
        self.assertFalse(
            any(b["repo"] == "siso-os/agency-os" for b in report["unique_bases"]),
            "unreachable 404 siso-os/agency-os base must not remain in frozen jobs",
        )

        contract = json.loads(contract_path.read_text(encoding="utf-8"))
        self.assertEqual(contract["provenance"]["previous_suite_version"], 2)
        self.assertEqual(
            contract["provenance"]["version_1"]["replaced_unreachable_base"]["to_repo"],
            "siso-os/bedrock",
        )
        jobs = score.rows(jobs_path)
        self.assertEqual(score.job_gaps(contract, jobs), [])

        # No rows, no verdict
        unrun = score.judge(contract, jobs, [])
        self.assertEqual(unrun["verdict"], "UNPROVEN")
        self.assertEqual(unrun["status"], "not_run")
        self.assertEqual(unrun["measured_runs"], 0)
        self.assertEqual(unrun["jobs_frozen"], 40)
        self.assertEqual(unrun["jobs_completed"], 0)

    def test_verify_bases_passes_for_all_200_and_fails_on_planted_404(self):
        jobs_path = EVALS_DIR / "jobs.jsonl"
        contract_path = EVALS_DIR / "contract.json"
        scars_path = EVALS_DIR / "scars.json"

        seen = []

        def ok_fetcher(repo: str, base: str):
            seen.append((repo, base))
            return True, 200, "ok"

        ok_report = scar_compiler.verify_jobs(
            jobs_path,
            contract_path=contract_path,
            scars_path=scars_path,
            check_bases=True,
            base_fetcher=ok_fetcher,
        )
        self.assertTrue(ok_report["ok"], ok_report)
        self.assertEqual(len(seen), 5)
        self.assertEqual(len(ok_report["bases_checked"]), 5)
        self.assertTrue(all(row["ok"] and row["status"] == 200 for row in ok_report["bases_checked"]))

        def missing_fetcher(repo: str, base: str):
            if repo == "siso-os/bedrock":
                return False, 404, "HTTP 404"
            return True, 200, "ok"

        bad_report = scar_compiler.verify_jobs(
            jobs_path,
            contract_path=contract_path,
            scars_path=scars_path,
            check_bases=True,
            base_fetcher=missing_fetcher,
        )
        self.assertFalse(bad_report["ok"])
        self.assertIn("evals/unreachable-base", [f["rule"] for f in bad_report["findings"]])

    def test_compile_is_byte_for_byte_deterministic(self):
        scars_doc = json.loads((EVALS_DIR / "scars.json").read_text(encoding="utf-8"))
        rendered = scar_compiler.render_jobs_jsonl(scar_compiler.compile_scars(scars_doc))
        actual = (EVALS_DIR / "jobs.jsonl").read_text(encoding="utf-8")
        self.assertEqual(rendered, actual)

    def test_export_harbor_and_inspect_views(self):
        for fmt, expected_license, count_key, items_key in (
            ("harbor", "Apache-2.0", "task_count", "tasks"),
            ("inspect", "MIT", "sample_count", "samples"),
        ):
            with self.subTest(fmt=fmt):
                done = subprocess.run(
                    [sys.executable, str(EVALS_DIR / "scar_compiler.py"), "--export", fmt],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(done.returncode, 0, done.stderr)
                data = json.loads(done.stdout)
                self.assertEqual(data["export_format"], fmt)
                self.assertEqual(data["format_license"], expected_license)
                self.assertEqual(data["dataset_license"], "MIT")
                self.assertEqual(data["eval_status"], "measured")
                self.assertEqual(data["measured_runs"], 80)
                self.assertEqual(data[count_key], 40)
                self.assertEqual(len(data[items_key]), 40)

    def test_cli_verify_json(self):
        done = subprocess.run(
            [sys.executable, str(EVALS_DIR / "scar_compiler.py"), "--verify", "--json"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        payload = json.loads(done.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["jobs_count"], 40)


class ScarCompilerPlantedBugTest(unittest.TestCase):
    def _live_jobs(self) -> list[dict]:
        return scar_compiler.load_jobs_jsonl(EVALS_DIR / "jobs.jsonl")

    def _verify_mutated(self, jobs: list[dict], *, deny_terms: list[str] | None = None) -> dict:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "jobs.jsonl"
            p.write_text(scar_compiler.render_jobs_jsonl(jobs), encoding="utf-8")
            return scar_compiler.verify_jobs(p, contract_path=EVALS_DIR / "contract.json", deny_terms=deny_terms)

    def test_tampered_fixture_hash_fails_closed(self):
        jobs = self._live_jobs()
        jobs[0]["task"] = jobs[0]["task"] + " (silent edit)"
        res = self._verify_mutated(jobs)
        self.assertFalse(res["ok"])
        self.assertIn("evals/fixture-sha-mismatch", [f["rule"] for f in res["findings"]])

    def test_missing_results_file_is_a_finding_and_not_a_crash(self):
        contract = json.loads((EVALS_DIR / "contract.json").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as tmp:
            contract_path = Path(tmp) / "contract.json"
            contract_path.write_text(json.dumps({**contract, "results_file": "gone.jsonl"}), encoding="utf-8")
            report = scar_compiler.verify_jobs(EVALS_DIR / "jobs.jsonl", contract_path=contract_path)
        self.assertFalse(report["ok"])
        self.assertEqual(report["measured_runs"], 0)
        self.assertEqual([f["rule"] for f in report["findings"]], ["evals/missing-results"])

    def test_wrong_count_and_skewed_domain_balance_fail_closed(self):
        jobs = self._live_jobs()[:-1]
        res = self._verify_mutated(jobs)
        self.assertFalse(res["ok"])
        rules = [f["rule"] for f in res["findings"]]
        self.assertIn("evals/job-count", rules)
        self.assertIn("evals/domain-balance", rules)

    def test_duplicate_id_fails_closed(self):
        jobs = self._live_jobs()
        jobs[1]["id"] = jobs[0]["id"]
        jobs[1]["fixture_sha256"] = scar_compiler.compute_fixture_sha256(jobs[1])
        res = self._verify_mutated(jobs)
        self.assertFalse(res["ok"])
        self.assertIn("evals/duplicate-id", [f["rule"] for f in res["findings"]])

    def test_missing_required_scar_fields_fail_closed(self):
        for field in ("planted_fault", "expected_gate", "stock_baseline_check"):
            with self.subTest(field=field):
                jobs = self._live_jobs()
                del jobs[0][field]
                res = self._verify_mutated(jobs)
                self.assertFalse(res["ok"])
                self.assertIn("evals/missing-keys", [f["rule"] for f in res["findings"]])

    def test_non_mit_license_fails_closed(self):
        jobs = self._live_jobs()
        jobs[0]["license"] = "GPL-3.0"
        jobs[0]["fixture_sha256"] = scar_compiler.compute_fixture_sha256(jobs[0])
        res = self._verify_mutated(jobs)
        self.assertFalse(res["ok"])
        self.assertIn("license/non-mit", [f["rule"] for f in res["findings"]])

    def test_private_leaks_and_external_deny_terms_fail_closed(self):
        # Constructed from pieces so this test file stays clean under check-repo and gitleaks.
        cases = [
            ("/Use%s/person/app" % "rs", "privacy/home-path"),
            ("100.%d.5.9" % 101, "privacy/cgnat-ip"),
            ("node.priv.%s.net" % "ts", "privacy/tailnet-host"),
            ("gh%s_" % "p" + "A1" * 18, "privacy/secret-token"),
        ]
        for leaked, rule in cases:
            with self.subTest(rule=rule):
                jobs = self._live_jobs()
                jobs[0]["task"] = f"Inspect {leaked} and patch."
                jobs[0]["fixture_sha256"] = scar_compiler.compute_fixture_sha256(jobs[0])
                res = self._verify_mutated(jobs)
                self.assertFalse(res["ok"])
                self.assertIn(rule, [f["rule"] for f in res["findings"]])

        jobs = self._live_jobs()
        jobs[0]["task"] = "Fix onboarding for AcmecorpPrivateClient billing."
        jobs[0]["fixture_sha256"] = scar_compiler.compute_fixture_sha256(jobs[0])
        res = self._verify_mutated(jobs, deny_terms=["AcmecorpPrivateClient"])
        self.assertFalse(res["ok"])
        self.assertIn("privacy/deny-term", [f["rule"] for f in res["findings"]])


if __name__ == "__main__":
    unittest.main()
