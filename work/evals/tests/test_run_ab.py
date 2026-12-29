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
from work.evals import run_ab, scar_compiler, score  # noqa: E402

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
            verdict = self.cli(self.start)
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
            self.assertEqual((ours.pop("arm"), stock.pop("arm")), ("ours", "stock"))
            self.assertEqual(ours, stock)
            self.assertEqual(ours["task"], job["task"])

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
            result = self.cli(self.resume, 1)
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
