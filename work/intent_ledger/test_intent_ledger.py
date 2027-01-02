"""Unit and planted-fault tests for work/intent_ledger (`siso.intent-ledger/1`)."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from work.intent_ledger import (
    DRIFT_REPORT_SCHEMA,
    SLA_REPORT_SCHEMA,
    SUMMARY_SCHEMA,
    AskNotFoundError,
    CorruptLedgerError,
    DuplicateAskError,
    IntentLedger,
    InvalidTransitionError,
    LedgerError,
    check_drift,
    check_sla,
    make_ask_id,
    summarize,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
T0 = "2027-01-01T10:00:00Z"
T1 = "2027-01-01T10:30:00Z"
T2 = "2027-01-01T11:30:00Z"
T_DUE = "2027-01-01T12:00:00Z"
T_BEFORE_DUE_WARN = "2027-01-01T11:45:00Z"
T_AFTER_DUE = "2027-01-01T12:00:01Z"


class TestIntentLedger(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="intent-ledger-test-")
        self.addCleanup(self._tmp.cleanup)
        self.ledger_path = Path(self._tmp.name) / "asks.jsonl"
        self.ledger = IntentLedger(self.ledger_path)

    def _run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-B", "-m", "work.intent_ledger", *args],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_deterministic_ask_ids_and_idempotency(self) -> None:
        id_a = make_ask_id("ops-chat", "Ship status page", T0, requester="alice", source_ref="msg-42")
        id_b = make_ask_id("  OPS-CHAT ", "ship   status page", T2, requester="ALICE", source_ref="MSG-42")
        self.assertEqual(id_a, id_b)
        self.assertTrue(id_a.startswith("ask-") and len(id_a) == 16)

        id_t0 = make_ask_id("ops-chat", "Ship status page", T0, requester="alice")
        id_t1 = make_ask_id("ops-chat", "Ship status page", T1, requester="alice")
        self.assertNotEqual(id_t0, id_t1)

        rec = self.ledger.add(
            title="Ship status page",
            channel="ops-chat",
            requester="alice",
            source_ref="msg-42",
            owner="worker-1",
            created_at=T0,
            due_at=T_DUE,
        )
        self.assertEqual(rec.ask_id, id_a)
        with self.assertRaises(DuplicateAskError):
            self.ledger.add(
                title="Ship status page",
                channel="ops-chat",
                requester="alice",
                source_ref="msg-42",
                created_at=T1,
            )
        same = self.ledger.add(
            title="Ship status page",
            channel="ops-chat",
            requester="alice",
            source_ref="msg-42",
            created_at=T1,
            idempotent=True,
        )
        self.assertEqual(same.ask_id, rec.ask_id)
        self.assertEqual(len(self.ledger.load_events()), 1)

    def test_happy_lifecycle_and_explicit_drop(self) -> None:
        a = self.ledger.add(
            title="Fix webhook retry",
            channel="github",
            owner="worker-1",
            requester="alice",
            created_at=T0,
            due_at=T_DUE,
        )
        b = self.ledger.add(
            title="Duplicate feature request",
            channel="ops-chat",
            owner="worker-2",
            created_at=T0,
        )
        self.ledger.update(a.ask_id, state="in_progress", note="Reproduced locally", updated_at=T1)
        self.ledger.update(a.ask_id, state="blocked", note="Waiting on upstream fixture", updated_at=T2)
        done = self.ledger.update(
            a.ask_id,
            state="done",
            resolution="Merged fix and verified tests",
            updated_at=T_BEFORE_DUE_WARN,
        )
        self.assertEqual(done.state, "done")
        self.assertEqual(done.events, 4)

        dropped = self.ledger.update(
            b.ask_id,
            state="dropped_explicit",
            drop_reason="Merged into ask " + a.ask_id,
            updated_at=T1,
        )
        self.assertEqual(dropped.state, "dropped_explicit")
        self.assertIn("Merged into", dropped.drop_reason or "")
        self.assertTrue(self.ledger.verify_integrity()["ok"])
        self.assertEqual(self.ledger.list(open_only=True), [])

    def test_planted_fault_invalid_state_transitions_must_fail(self) -> None:
        rec = self.ledger.add(title="Audit cache eviction", channel="ops-chat", created_at=T0)
        # Unknown state
        with self.assertRaises(InvalidTransitionError):
            self.ledger.update(rec.ask_id, state="deleted", updated_at=T1)
        # Silent drop without reason
        with self.assertRaises(InvalidTransitionError):
            self.ledger.update(rec.ask_id, state="dropped_explicit", updated_at=T1)
        with self.assertRaises(InvalidTransitionError):
            self.ledger.update(rec.ask_id, state="dropped_explicit", drop_reason="   ", updated_at=T1)
        # in_progress without owner
        with self.assertRaises(InvalidTransitionError):
            self.ledger.update(rec.ask_id, state="in_progress", updated_at=T1)
        # No-op update rejected
        with self.assertRaises(InvalidTransitionError):
            self.ledger.update(rec.ask_id, state="open", updated_at=T1)
        # Unknown ask_id
        with self.assertRaises(AskNotFoundError):
            self.ledger.update("ask-000000000000", state="done", updated_at=T1)
        # Complete, then attempt illegal transition out of terminal state
        self.ledger.update(rec.ask_id, state="done", resolution="Done", updated_at=T1)
        with self.assertRaises(InvalidTransitionError):
            self.ledger.update(rec.ask_id, state="open", updated_at=T2)
        with self.assertRaises(InvalidTransitionError):
            self.ledger.update(rec.ask_id, note="late edit", updated_at=T2)

    def test_planted_fault_silently_dropped_ask_line_deletion_must_fail(self) -> None:
        first = self.ledger.add(title="First ask", channel="ops-chat", owner="worker-1", created_at=T0)
        second = self.ledger.add(title="Second ask", channel="ops-chat", owner="worker-1", created_at=T1)
        self.ledger.update(second.ask_id, state="in_progress", updated_at=T2)

        # Plant fault: silently excise the first ask line from JSONL
        lines = self.ledger_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 3)
        self.ledger_path.write_text("\n".join(lines[1:]) + "\n", encoding="utf-8")

        with self.assertRaises(CorruptLedgerError):
            self.ledger.load_asks()

        drift = check_drift(self.ledger, now=T2)
        self.assertFalse(drift["ok"])
        self.assertEqual(drift["counts"]["corrupt_ledger"], 1)
        self.assertEqual(drift["violations"][0]["kind"], "corrupt_ledger")

        # Also verify tampering a single byte in the middle fails hash verification
        self.ledger_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.assertTrue(self.ledger.verify_integrity()["ok"])
        tampered = json.loads(lines[0])
        tampered["title"] = "Tampered title"
        self.ledger_path.write_text(
            "\n".join([json.dumps(tampered, sort_keys=True), *lines[1:]]) + "\n",
            encoding="utf-8",
        )
        with self.assertRaises(CorruptLedgerError):
            self.ledger.verify_integrity()
        self.assertEqual(first.state, "open")

    def test_planted_fault_silently_dropped_expected_ask_must_fail(self) -> None:
        present = self.ledger.add(title="Tracked ask", channel="ops-chat", owner="worker-1", created_at=T0)
        missing_id = make_ask_id("ops-chat", "Dropped intake ask", T0, source_ref="msg-999")
        drift = check_drift(
            self.ledger,
            now=T1,
            stale_after_seconds=3600,
            active_owners=["worker-1"],
            expected_ids=[present.ask_id, missing_id],
        )
        self.assertEqual(drift["schema"], DRIFT_REPORT_SCHEMA)
        self.assertFalse(drift["ok"])
        self.assertEqual(drift["counts"]["silently_dropped"], 1)
        self.assertEqual(drift["violations"][0]["ask_id"], missing_id)

    def test_drift_detects_stale_progress_and_dead_owner(self) -> None:
        stale = self.ledger.add(
            title="Stale migration",
            channel="github",
            owner="worker-dead",
            created_at=T0,
        )
        fresh = self.ledger.add(
            title="Active task",
            channel="github",
            owner="worker-live",
            created_at=T1,
        )
        drift = check_drift(
            self.ledger,
            now=T2,  # 90 min after T0, 60 min after T1
            stale_after_seconds=3600,
            active_owners=["worker-live"],
        )
        self.assertFalse(drift["ok"])
        kinds = {(v["ask_id"], v["kind"]) for v in drift["violations"]}
        self.assertIn((stale.ask_id, "stale_ask"), kinds)
        self.assertIn((stale.ask_id, "orphaned_ask"), kinds)
        self.assertNotIn((fresh.ask_id, "stale_ask"), kinds)
        self.assertNotIn((fresh.ask_id, "orphaned_ask"), kinds)

    def test_planted_fault_expired_sla_must_fail_and_warning_reported(self) -> None:
        ask = self.ledger.add(
            title="Publish security advisory",
            channel="ops-chat",
            owner="worker-1",
            priority="p0",
            created_at=T0,
            due_at=T_DUE,
        )
        # Healthy well before deadline
        ok_report = check_sla(self.ledger, now=T1, warn_before_seconds=1800)
        self.assertEqual(ok_report["schema"], SLA_REPORT_SCHEMA)
        self.assertTrue(ok_report["ok"])
        self.assertEqual(ok_report["counts"]["breaches"], 0)
        self.assertEqual(ok_report["counts"]["warnings"], 0)

        # Within warning window
        warn_report = check_sla(self.ledger, now=T_BEFORE_DUE_WARN, warn_before_seconds=1800)
        self.assertTrue(warn_report["ok"])
        self.assertEqual(warn_report["counts"]["warnings"], 1)
        strict_warn = check_sla(
            self.ledger, now=T_BEFORE_DUE_WARN, warn_before_seconds=1800, strict_warnings=True
        )
        self.assertFalse(strict_warn["ok"])

        # Planted fault: expired SLA MUST fail
        breach_report = check_sla(self.ledger, now=T_AFTER_DUE, warn_before_seconds=1800)
        self.assertFalse(breach_report["ok"])
        self.assertEqual(breach_report["counts"]["breaches"], 1)
        self.assertEqual(breach_report["breaches"][0]["ask_id"], ask.ask_id)
        self.assertEqual(breach_report["breaches"][0]["overdue_seconds"], 1)

        # Once done, no longer breaches active SLA, tracked in done_late
        self.ledger.update(ask.ask_id, state="done", resolution="Published", updated_at=T_AFTER_DUE)
        after_done = check_sla(self.ledger, now=T_AFTER_DUE, warn_before_seconds=1800)
        self.assertTrue(after_done["ok"])
        self.assertEqual(after_done["counts"]["done_late"], 1)

    def test_non_monotonic_timestamp_and_invalid_inputs_rejected(self) -> None:
        rec = self.ledger.add(title="Check timestamp monotonicity", channel="ops-chat", created_at=T1)
        with self.assertRaises(LedgerError):
            self.ledger.update(rec.ask_id, note="backdated", updated_at=T0)
        with self.assertRaises(LedgerError):
            self.ledger.add(title="Bad ts", channel="ops-chat", created_at="2027-01-01 10:00:00")

    def test_cli_end_to_end_and_exit_codes(self) -> None:
        p = str(self.ledger_path)
        add_res = self._run_cli(
            "add",
            "--ledger", p,
            "--title", "Wire health alert",
            "--channel", "ops-chat",
            "--owner", "worker-1",
            "--requester", "alice",
            "--source-ref", "msg-7",
            "--created-at", T0,
            "--due-at", T_DUE,
            "--json",
        )
        self.assertEqual(add_res.returncode, 0, add_res.stderr)
        added = json.loads(add_res.stdout)
        ask_id = added["ask_id"]

        # Illegal silent drop via CLI exits 1
        bad_drop = self._run_cli(
            "update", "--ledger", p, "--id", ask_id, "--state", "dropped_explicit", "--updated-at", T1, "--json"
        )
        self.assertEqual(bad_drop.returncode, 1)

        # Valid update
        upd = self._run_cli(
            "update", "--ledger", p, "--id", ask_id, "--state", "in_progress", "--note", "Working", "--updated-at", T1, "--json"
        )
        self.assertEqual(upd.returncode, 0, upd.stderr)

        # List
        lst = self._run_cli("list", "--ledger", p, "--open-only", "--json")
        self.assertEqual(lst.returncode, 0, lst.stderr)
        self.assertEqual(len(json.loads(lst.stdout)), 1)

        # Drift clean at T1 with live owner
        ok_drift = self._run_cli(
            "check-drift", "--ledger", p, "--now", T1, "--active-owner", "worker-1", "--expected-id", ask_id, "--json"
        )
        self.assertEqual(ok_drift.returncode, 0, ok_drift.stdout)

        # Drift fails when expected ask is missing (silent drop)
        bad_drift = self._run_cli(
            "check-drift", "--ledger", p, "--now", T1, "--expected-id", "ask-deadbeef0000", "--json"
        )
        self.assertEqual(bad_drift.returncode, 1)
        self.assertFalse(json.loads(bad_drift.stdout)["ok"])

        # SLA fails past due_at
        bad_sla = self._run_cli("check-sla", "--ledger", p, "--now", T_AFTER_DUE, "--json")
        self.assertEqual(bad_sla.returncode, 1)
        self.assertEqual(json.loads(bad_sla.stdout)["counts"]["breaches"], 1)

        # Summary JSON
        summ = self._run_cli("summary", "--ledger", p, "--now", T1, "--active-owner", "worker-1", "--json")
        self.assertEqual(summ.returncode, 0, summ.stderr)
        summary_data = json.loads(summ.stdout)
        self.assertEqual(summary_data["schema"], SUMMARY_SCHEMA)
        self.assertTrue(summary_data["ok"])
        self.assertEqual(summary_data["counts"]["in_progress"], 1)
        self.assertEqual(summary_data["by_owner"], {"worker-1": 1})

    def test_bin_agent_os_entrypoint(self) -> None:
        done = subprocess.run(
            [str(REPO_ROOT / "bin" / "agent-os"), "intent-ledger", "--help"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("check-drift", done.stdout)
        self.assertIn("check-sla", done.stdout)

    def test_summary_handles_corrupt_ledger_cleanly(self) -> None:
        self.ledger.add(title="Will corrupt", channel="ops-chat", created_at=T0)
        self.ledger_path.write_text("{not valid json\n", encoding="utf-8")
        res = summarize(self.ledger, now=T1)
        self.assertFalse(res["ok"])
        self.assertFalse(res["integrity"]["ok"])


if __name__ == "__main__":
    unittest.main()
