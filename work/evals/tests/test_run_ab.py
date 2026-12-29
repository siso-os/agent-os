"""Offline adapter fixtures only. No paid calls or live test bundles."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from work.evals import run_ab, scar_compiler, score, task_bank  # noqa: E402

JOBS = score.rows(score.HERE / "jobs.jsonl")
BUNDLES = {job["id"]: job["hidden_tests_sha256"] for job in JOBS}


class Runner(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.file = self.root / "results.jsonl"
        self.journal = self.root / "results.jsonl.attempts"
        self.live = ["--model", "fixture", "--effort", "medium", "--agent-os-cmd", "agent",
                     "--stock-cmd", "stock", "--hidden-test-cmd", "test"]
        self.start = [*self.live, "--results", str(self.file)]
        self.resume = [*self.live, "--resume", str(self.file)]
        self.calls = []

    def cli(self, args, expected=0):
        output = io.StringIO()
        with redirect_stdout(output):
            code = run_ab.main(args)
        self.assertEqual(code, expected, output.getvalue())
        return json.loads(output.getvalue())

    def adapter(self, cmd, payload, stage):
        self.calls.append((stage, payload))
        if stage == "hidden test":
            self.assertEqual(cmd, ["test"])
            self.assertNotIn("arm", payload)
            return {**payload, "test_bundle_sha256": BUNDLES[payload["job"]],
                    "checkout_sha256": "a" * 64, "passed": True}
        self.assertEqual(cmd, ["agent" if stage == "ours" else "stock"])
        self.assertNotIn("test_bundle_sha256", payload)
        self.assertNotIn("hidden_tests_sha256", payload)
        reply = payload.copy()
        reply["task_sha256"] = scar_compiler.sha256_text(reply.pop("task"))
        return {**reply, "checkout_sha256": "a" * 64, "artifact_sha256": "b" * 64,
                "cost": 8 if stage == "ours" else 10, "tokens": 41, "passed": False}

    def test_dry_plan_verifies_all_jobs_without_commands_or_writes(self):
        with mock.patch.object(run_ab, "invoke", side_effect=AssertionError):
            for flag in ("--plan", "--dry-run"):
                plan = self.cli([flag, *self.start])
                self.assertEqual((plan["jobs"], plan["planned_rows"], plan["measured_runs"]), (40, 80, 0))
                self.assertEqual(plan["verdict"], "UNPROVEN")
                self.assertEqual(set(plan["result_fields"]), score.ROW_KEYS)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_public_bank_grades_all_frozen_cases_and_rejects_drift(self):
        cases = task_bank.load(task_bank.DEFAULT, JOBS)
        self.assertEqual(list(cases), [job["id"] for job in JOBS])
        for case in cases.values():
            with self.subTest(job=case["id"]):
                self.assertTrue(task_bank.grade(case, case["expected"]))
                self.assertFalse(task_bank.grade(case, case["regression"]))
                self.assertFalse(task_bank.grade(case, {}))
        self.assertFalse(task_bank.grade(cases["bedrock-06"], {"reuse": 0}))
        path = self.root / "tasks.jsonl"
        lines = task_bank.DEFAULT.read_bytes().splitlines(keepends=True)
        args = ["--tasks", str(path), "--dry-run", "--max-jobs", "40"]
        path.write_bytes(b"".join(lines))
        report = self.cli(args)
        self.assertEqual((report["schema"], report["batch_rows"], report["measured_runs"]),
                         ("siso.eval-plan/1", 80, 0))
        self.assertEqual(report["batch_jobs"], list(cases))
        self.assertEqual(report["verdict"], "UNPROVEN")
        contract = json.loads((score.HERE / "contract.json").read_text())
        for edit in ({"batch_rows": 81}, {"verdict": "BEATS_STOCK"}, {"result_fields": []}, {"jobs": True},
                     {"spent": "NaN"}, {"remaining_cost": "1"}, {"max_cost": 10, "remaining_cost": "9"}):
            with self.assertRaises(ValueError):
                run_ab.validate_plan({**report, **edit}, contract)
        for broken in (lines[:-1], lines[::-1], lines[:1] + lines[:-1], [lines[0].replace(b'replay', b'bad'), *lines[1:]]):
            path.write_bytes(b"".join(broken))
            self.assertEqual(self.cli(args, 2)["verdict"], "UNPROVEN")

    def test_grade_real_budget_cli_at_worker_boundary(self):
        case = task_bank.load(task_bank.DEFAULT, JOBS)["agent-os-04"]
        usage = {"input_tokens": case["input"]["tokens"]}
        sample = self.root / "usage.jsonl"
        sample.write_text(json.dumps({"message": {"usage": usage}}) + "\n")
        cmd = [sys.executable, "-B", score.HERE.parent / "lander/lander/budget.py", "--session-kind"]
        codes = [subprocess.run([*cmd, kind, sample], capture_output=True).returncode
                 for kind in case["input"]["sessions"]]
        for observed, status in (({"exit": codes}, 0), (case["regression"], 1)):
            run = subprocess.run([sys.executable, "-B", task_bank.__file__, case["id"]],
                                 input=json.dumps(observed), text=True, capture_output=True)
            self.assertEqual(run.returncode, status, run.stderr)
            self.assertEqual(json.loads(run.stdout), {"job": case["id"], "example_passed": status == 0,
                                                      "verdict": "UNPROVEN"})

    def test_resume_preview_enforces_budget_without_changing_journal(self):
        with mock.patch.object(run_ab, "invoke", self.adapter):
            self.cli([*self.start, "--max-cost", "8"], 2)
        before = self.file.read_bytes(), self.journal.read_bytes()
        preview = [*self.resume, "--tasks", str(task_bank.DEFAULT), "--dry-run"]
        self.assertIn("exhausted", self.cli(preview, 2)["error"])
        self.assertIn("exceeds", self.cli([*preview, "--max-cost", "7"], 2)["error"])
        plan = self.cli([*preview, "--max-cost", "18"])
        self.assertEqual((plan["batch_rows"], plan["spent"], plan["remaining_cost"]), (1, "8", "10.0"))
        self.assertEqual((self.file.read_bytes(), self.journal.read_bytes()), before)

    def test_modified_job_or_pin_never_starts(self):
        jobs = self.root / "jobs.jsonl"
        with mock.patch.object(run_ab, "invoke", side_effect=AssertionError):
            for edit in ({"base": "f" * 40}, {"task": "changed"}, {"hidden_tests_sha256": "a" * 64}):
                rows = [{**JOBS[0], **edit}, *JOBS[1:]]
                jobs.write_text(scar_compiler.render_jobs_jsonl(rows))
                self.assertEqual(self.cli([*self.start, "--jobs", str(jobs)], 2)["verdict"], "UNPROVEN")
        self.assertFalse(self.file.exists())

    def test_full_run_matches_score_and_resumes_without_repeating(self):
        with mock.patch.object(run_ab, "invoke", self.adapter):
            verdict = self.cli([*self.start, "--max-jobs", "40"])
            self.assertEqual(verdict["verdict"], "BEATS_STOCK")
            self.assertEqual(len(self.calls), 160)
            self.assertEqual(self.cli(self.resume), verdict)
            self.assertEqual(len(self.calls), 160)
        rows = score.rows(self.file)
        self.assertEqual(len(rows), 80)
        self.assertTrue(all(set(row) == score.ROW_KEYS and row["passed"] for row in rows))
        self.assertEqual([row["tokens"] for row in score.rows(self.journal)[1:]], [41] * 80)
        for i, job in enumerate(JOBS):
            ours, stock = self.calls[4*i][1].copy(), self.calls[4*i+2][1].copy()
            first = ("ours", "stock") if i % 2 == 0 else ("stock", "ours")
            self.assertEqual((ours.pop("arm"), stock.pop("arm")), first, "the arms take turns to go first")
            self.assertEqual(ours, stock)
            self.assertEqual(ours["task"], job["task"])

    def test_batches_resume_in_frozen_order_and_only_score_the_last_row(self):
        with mock.patch.object(run_ab, "invoke", self.adapter):
            with mock.patch.object(score, "main", side_effect=AssertionError):
                first = self.cli(self.start)
                self.assertEqual((first["verdict"], first["jobs_completed"], len(self.calls)), ("UNPROVEN", 1, 4))
                before = self.file.read_bytes(), self.journal.read_bytes()
                preview = self.cli([*self.resume, "--dry-run", "--max-jobs", "2"])
                self.assertEqual(preview["batch_jobs"], [j["id"] for j in JOBS[1:3]])
                self.assertEqual((preview["batch_rows"], preview["provider_calls"], len(self.calls)), (4, 4, 4))
                self.assertEqual((self.file.read_bytes(), self.journal.read_bytes()), before)
                next_batch = self.cli([*self.resume, "--max-jobs", "2"])
                self.assertEqual((next_batch["jobs_completed"], next_batch["measured_runs"]), (3, 6))
            self.assertEqual(self.cli([*self.resume, "--max-jobs", "37"])["jobs_completed"], 40)
        self.assertEqual([(p["job"], stage) for stage, p in self.calls if stage != "hidden test"],
                         [(j["id"], arm) for n, j in enumerate(JOBS) for arm in run_ab.ARMS[::1 if n % 2 == 0 else -1]])

    def test_invalid_limits_do_not_create_files_or_invoke_commands(self):
        with mock.patch.object(run_ab, "invoke", side_effect=AssertionError):
            for flag, value in (("--max-jobs", "0"), ("--max-jobs", "-1"), ("--max-jobs", "41"),
                                ("--max-cost", "0"), ("--max-cost", "inf"), ("--max-cost", "nan")):
                self.assertEqual(self.cli([*self.start, flag, value], 2)["verdict"], "UNPROVEN")
        self.assertEqual(list(self.root.iterdir()), [])

    def test_cost_ceiling_persists_across_resume_and_counts_partial_pairs(self):
        with mock.patch.object(run_ab, "invoke", self.adapter):
            self.cli([*self.start, "--max-cost", "8"], 2)
            self.assertEqual(self.calls[0][1]["remaining_cost"], "8.0")
            self.assertNotIn("remaining_cost", self.calls[1][1])
            self.assertIn("exhausted", self.cli(self.resume, 2)["error"])
            self.assertEqual(len(self.calls), 2)
            resumed = self.cli([*self.resume, "--max-cost", "18"])
            self.assertEqual((self.calls[2][0], self.calls[2][1]["remaining_cost"]), ("stock", "10.0"))
            self.assertEqual((resumed["jobs_completed"], len(self.calls)), (1, 4))

    def test_over_budget_attempt_is_saved_before_stopping(self):
        with mock.patch.object(run_ab, "invoke", self.adapter):
            self.assertIn("exceeded", self.cli([*self.start, "--max-cost", "7"], 2)["error"])
            self.cli(self.resume, 2)
            self.assertEqual(len(self.calls), 1)
            self.assertEqual(score.rows(self.journal)[1]["cost"], 8)
            self.assertEqual(self.file.read_bytes(), b"")
            self.cli([*self.resume, "--max-cost", "18"])
            self.assertEqual([s for s, _ in self.calls], ["ours", "hidden test", "stock", "hidden test"])

    def test_hidden_failure_counts_and_interruption_reuses_paid_attempt(self):
        def interrupted(cmd, payload, stage):
            reply = self.adapter(cmd, payload, stage)
            if stage == "hidden test" and len(self.calls) == 4:
                raise ValueError("unavailable")
            if stage == "hidden test":
                reply["passed"] = False
            return reply

        with mock.patch.object(run_ab, "invoke", interrupted):
            self.assertEqual(self.cli(self.start, 2)["verdict"], "UNPROVEN")
        self.assertEqual(len(score.rows(self.file)), 1)
        self.assertEqual(len(score.rows(self.journal)[1:]), 2)
        with mock.patch.object(run_ab, "invoke", self.adapter):
            result = self.cli([*self.resume, "--max-jobs", "40"], 1)
        self.assertEqual(self.calls[4][0], "hidden test")
        self.assertEqual(result["verdict"], "DOES_NOT_BEAT_STOCK")
        self.assertEqual(result["arms"]["ours"]["passed"], 39)
        self.assertEqual(result["arms"]["ours"]["cost"], 320)

    def test_adapter_interruption_keeps_same_idempotency_key(self):
        with mock.patch.object(run_ab, "invoke", side_effect=ValueError("lost response")) as invoke:
            self.cli(self.start, 2)
            request = invoke.call_args.args[1]
            self.cli(self.resume, 2)
            self.assertEqual(invoke.call_args.args[1], request)
            self.assertEqual(len(request["run_id"]), 32)
            self.assertEqual(self.file.read_bytes(), b"")

    def test_rejects_invalid_accounting_and_parity(self):
        for stage, field, bad in (("ours", "model", "other"), ("ours", "base_sha", "c" * 40),
                                  ("ours", "task_sha256", "d" * 64), ("ours", "tokens", True),
                                  ("ours", "cost", float("nan")), ("stock", "effort", "other"),
                                  ("stock", "checkout_sha256", "c" * 64),
                                  ("hidden test", "test_bundle_sha256", "f" * 64),
                                  ("hidden test", "artifact_sha256", "d" * 64),
                                  ("hidden test", "passed", 1)):
            def invalid(cmd, payload, current):
                reply = self.adapter(cmd, payload, current)
                if stage == current:
                    reply[field] = bad
                return reply

            with self.subTest(stage=stage, field=field), mock.patch.object(run_ab, "invoke", invalid):
                self.assertEqual(self.cli(self.start, 2)["verdict"], "UNPROVEN")
                self.assertLess(len(score.rows(self.file)), 2)
                self.file.unlink()
                self.journal.unlink()

    def test_resume_rejects_duplicate_truncated_or_mismatched_rows_before_calls(self):
        with mock.patch.object(run_ab, "invoke", self.adapter):
            self.cli(self.start)
        first = self.file.read_text().splitlines(keepends=True)[0]
        with mock.patch.object(run_ab, "invoke", side_effect=AssertionError):
            self.cli([*self.resume, "--model", "changed"], 2)
            for damaged in (first + first, first.rstrip(), '{"cost": 5,' + first[1:],
                            first.replace('"cost": 8', '"cost": 7'), "bad\n"):
                self.file.write_text(damaged)
                self.assertEqual(self.cli(self.resume, 2)["verdict"], "UNPROVEN")
                self.assertEqual(self.file.read_text(), damaged)

    def test_real_subprocess_json_protocol(self):
        cmd = [sys.executable, "-c", "import sys; print(sys.stdin.read())"]
        self.assertEqual(run_ab.invoke(cmd, {"x": 1}, "test"), {"x": 1})
        with self.assertRaises(ValueError):
            run_ab.invoke([sys.executable, "-c", "raise SystemExit(1)"], {}, "test")
        proc = subprocess.run([sys.executable, "-B", score.HERE / "run_ab.py", "--plan"],
                              cwd=self.root, capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(proc.stdout)["planned_rows"], 80)


if __name__ == "__main__":
    unittest.main()
