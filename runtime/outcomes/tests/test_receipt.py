import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

CLI = Path(__file__).resolve().parents[1] / "receipt.py"
sys.path.insert(0, str(CLI.parent))
import receipt


def sample(number, **changes):
    return dict({"schema": "siso.outcome-receipt/1", "receipt_id": str(number),
                 "timestamp": "2026-01-01T00:00:00Z", "pillar": "agent-os", "target_id": "example",
                 "release_sha": "a" * 40, "signal_class": "quality", "cause_id": None,
                 "attribution_granularity": 1, "outcome": "pass", "detail": "fixture"}, **changes)


class Router(unittest.TestCase):
    def test_only_attributable_quality_changes_rank(self):
        good = sample(0)
        baseline = receipt.summarize([good], 1)["targets"]
        self.assertEqual(baseline[0]["rank_delta"], 1)
        for signal in ("environmental", "contract_defect", "binding_defect", "correlated"):
            with self.subTest(signal=signal):
                failures = [sample(i, signal_class=signal, outcome="fail", cause_id="outage") for i in range(1, 6)]
                result = receipt.summarize([good, *failures], 1)
                self.assertEqual(result["receipts_by_signal"][signal], 5)
                self.assertEqual(result["events"], 2)
                self.assertEqual(result["targets"], baseline)
        bad = sample(1, outcome="fail", attribution_granularity=2)
        self.assertEqual(receipt.summarize([good, bad], 1)["targets"], baseline)
        self.assertEqual(receipt.summarize([good, bad], 2)["targets"][0]["failures"], 1)

    def test_shared_cause_is_one_event_across_targets_in_any_order(self):
        rows = [sample(i, target_id=f"part-{i}", signal_class="correlated", cause_id="rollback", outcome="fail")
                for i in range(5)]
        answer = receipt.summarize(rows, 1)
        self.assertEqual(answer, receipt.summarize(reversed(rows), 1))
        self.assertEqual(answer["events"], 1)
        self.assertEqual([t["rank_delta"] for t in answer["targets"]], [0] * 5)
        faults = [sample(i, cause_id="one", outcome="fail") for i in range(5)]
        self.assertEqual(receipt.summarize(faults, 1)["targets"][0]["failures"], 1)
        faults[0]["target_id"] = "another"
        self.assertTrue(all(t["status"] == "unproven" for t in receipt.summarize(faults, 1)["targets"]))

    def test_silence_and_expired_failures_never_retire(self):
        empty = receipt.summarize([], 0, target=("agent-os", "example"))
        old = receipt.summarize([sample(1, outcome="fail")], 1, since=receipt.instant("2026-02-01T00:00:00Z"))
        self.assertEqual(empty, old)
        self.assertEqual((old["targets"][0]["status"], old["targets"][0]["rank_delta"]), ("unproven", 0))

    def test_schema_rejects_ambiguous_or_unauthorized_fields(self):
        for patch in ({"schema": "future"}, {"signal_class": "unknown"}, {"release_sha": "abc"},
                      {"signal_class": "correlated"}, {"declared_attribution_class": 99}, {"outcome": "maybe"},
                      {"attribution_granularity": True}, {"attribution_granularity": -1}, {"timestamp": "yesterday"}):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                receipt.validate(sample(1, **patch))

    def test_cli_retries_append_only_and_refuses_corruption(self):
        with tempfile.TemporaryDirectory() as folder:
            ledger = Path(folder) / "events.jsonl"

            def run(command, *args, row=None, ok=True):
                proc = subprocess.run([sys.executable, str(CLI), command, str(ledger), *args],
                                      input=json.dumps(row), capture_output=True, text=True)
                self.assertEqual(proc.returncode == 0, ok, proc.stderr)
                return json.loads(proc.stdout) if ok else None

            self.assertTrue(run("record", row=sample(1))["appended"])
            first = ledger.read_bytes()
            self.assertFalse(run("record", row=sample(1))["appended"])
            run("record", row=sample(1, detail="changed"), ok=False)
            self.assertEqual(ledger.read_bytes(), first)
            run("record", row=sample(2, signal_class="environmental", outcome="fail"))
            self.assertTrue(ledger.read_bytes().startswith(first))
            self.assertEqual(run("verify")["receipts"], 2)
            args = ("--declared-attribution-class", "1")
            self.assertEqual(run("summarize", *args)["targets"][0]["rank_delta"], 1)
            for damage in (first, b"{", b"{}\n"):
                ledger.write_bytes(first + damage)
                run("verify", ok=False)
                run("record", row=sample(3), ok=False)
                run("summarize", *args, ok=False)
                self.assertEqual(ledger.read_bytes(), first + damage)

    def test_hook_receipt_format_validates_verifies_and_summarizes(self):
        hook_pass = {
            "schema": "siso.outcome-receipt/1",
            "ts": "2026-01-01T00:00:00.123Z",
            "hook": "verify-stop",
            "repo": "siso-os/agent-os",
            "verdict": "pass",
            "reason": "verified",
            "duration_ms": 14,
        }
        hook_block = {
            **hook_pass,
            "ts": "2026-01-01T00:00:02.000Z",
            "hook": "merge-guard",
            "verdict": "block",
            "reason": "failed_checks",
            "duration_ms": 82,
        }
        self.assertEqual(receipt.validate(hook_pass), hook_pass)
        self.assertEqual(receipt.validate(hook_block), hook_block)
        for bad in (
            {**hook_pass, "verdict": "maybe"},
            {**hook_pass, "duration_ms": -1},
            {**hook_pass, "duration_ms": True},
            {**hook_pass, "ts": "not-utc"},
            {**hook_pass, "hook": "BAD HOOK!"},
            {**hook_pass, "extra": "nope"},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                receipt.validate(bad)

        with tempfile.TemporaryDirectory() as folder:
            ledger = Path(folder) / "receipts.jsonl"
            ledger.write_text(json.dumps(hook_pass) + "\n" + json.dumps(hook_block) + "\n", encoding="utf-8")
            verified = subprocess.run([sys.executable, str(CLI), "verify", str(ledger)], capture_output=True, text=True)
            self.assertEqual(verified.returncode, 0, verified.stderr)
            self.assertEqual(json.loads(verified.stdout), {"receipts": 2, "valid": True})
            summarized = subprocess.run(
                [sys.executable, str(CLI), "summarize", str(ledger), "--declared-attribution-class", "1"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(summarized.returncode, 0, summarized.stderr)
            out = json.loads(summarized.stdout)
            self.assertEqual(out["events"], 2)
            self.assertEqual(
                [(t["target_id"], t["passes"], t["failures"]) for t in out["targets"]],
                [("hook:merge-guard", 0, 1), ("hook:verify-stop", 1, 0)],
            )
