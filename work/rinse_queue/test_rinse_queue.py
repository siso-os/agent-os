#!/usr/bin/env python3
"""Unit and planted-fault tests for work.rinse_queue (Wave 4-3)."""
from __future__ import annotations

import ast
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

from work.rinse_queue import (
    ALLOWED_SPDX_LICENSES,
    GATE_NAMES,
    QUEUE_SCHEMA,
    RECEIPT_SCHEMA,
    RinseQueue,
    StateTransitionError,
    cli,
    compile_failure_batch,
    compile_failure_event,
    verify_receipt,
)

FIXED_NOW = datetime(2026, 12, 29, 21, 0, 0, tzinfo=timezone.utc)
VALID_HEAD = "a" * 40
MUTANT_SHA = "1" * 64
CLEAN_SHA = "2" * 64


def _sample_compiler_batch() -> dict:
    return {
        "schema": "great-library.shard-compiler/1",
        "items": [
            {
                "id": "agent-os.compounding.fable2-flywheel-refinery-and-evolve",
                "title": "Unified Autonomous Compounding Spine",
                "tier": 0,
                "priority_score": 89,
                "adr0031_domain": "agent-os",
                "artifact_type": "runtime-primitive",
                "licence": "MIT",
                "permissive_sources": [
                    {"type": "repo", "ref": "https://github.com/example/flywheel", "licence": "MIT"}
                ],
                "falsifier": "Lying benchmark beats physicalFloor.",
                "success_criteria": "0 tombstoned hypotheses retried.",
            },
            {
                "id": "agent-os.compounding.self-verifying-rinse-queue",
                "title": "Self-Verifying Overflow Rinse Queue",
                "tier": 0,
                "priority_score": 94,
                "adr0031_domain": "agent-os",
                "artifact_type": "agent-hook",
                "licence": "MIT",
                "permissive_sources": [
                    {"type": "repo", "ref": "https://github.com/marcus/nightshift", "licence": "MIT"}
                ],
                "falsifier": "Backfill PR weakens oracle.",
                "success_criteria": "100% pass all 5 gates.",
            },
            {
                "id": "agent-os.evals.failure-to-gate-compiler",
                "title": "Automated Failure-to-Gate Compiler",
                "tier": 0,
                "priority_score": 91,
                "adr0031_domain": "agent-os",
                "artifact_type": "static-check",
                "licence": "Apache-2.0",
                "permissive_sources": [
                    {"type": "repo", "ref": "https://github.com/ast-grep/ast-grep", "licence": "MIT"}
                ],
                "falsifier": ">20% flaky compiled gates.",
                "success_criteria": "0 false positives on clean main.",
            },
            {
                "id": "bedrock.verification.alpha-tie",
                "title": "Alpha Tiebreaker Shard",
                "tier": 1,
                "priority_score": 99,
                "adr0031_domain": "bedrock",
                "artifact_type": "static-check",
                "licence": "BSD-3-Clause",
                "permissive_sources": [
                    {"type": "repo", "ref": "https://github.com/example/alpha", "licence": "BSD-3-Clause"}
                ],
            },
            {
                "id": "bedrock.verification.beta-tie",
                "title": "Beta Tiebreaker Shard",
                "tier": 1,
                "priority_score": 99,
                "adr0031_domain": "bedrock",
                "artifact_type": "static-check",
                "licence": "ISC",
                "permissive_sources": [
                    {"type": "repo", "ref": "https://github.com/example/beta", "licence": "ISC"}
                ],
            },
        ],
    }


def _clean_t0_evidence() -> dict:
    return {
        "head_sha": VALID_HEAD,
        "planted_bug": {
            "mutant_description": "Flip gate check so GPL source is erroneously accepted",
            "test_command": "python3 -B -m unittest work/rinse_queue/test_rinse_queue.py",
            "mutant_exit_code": 1,
            "clean_exit_code": 0,
            "mutant_failed_assertions": 2,
            "clean_passed_assertions": 25,
            "clean_skipped_assertions": 0,
            "mutant_run_at": "2026-12-29T20:30:00Z",
            "clean_run_at": "2026-12-29T20:35:00Z",
            "mutant_sha256": MUTANT_SHA,
            "clean_sha256": CLEAN_SHA,
            "oracle_immutable": True,
            "uses_mocks_only": False,
        },
        "clean_baseline": {
            "corpus_id": "siso-os/agent-os@main",
            "command": "python3 -B bin/check-repo.py",
            "targets_scanned": 1418,
            "false_positives": 0,
            "exit_code": 0,
            "baseline_sha": VALID_HEAD,
        },
        "sources": [
            {"type": "repo", "ref": "https://github.com/marcus/nightshift", "licence": "MIT"},
            {"type": "repo", "ref": "https://github.com/ast-grep/ast-grep", "licence": "Apache-2.0"},
        ],
        "diff_budget": {
            "prose_lines_added": 25,
            "prose_lines_deleted": 0,
            "code_lines_added": 220,
            "code_lines_deleted": 0,
            "test_lines_added": 300,
            "runnable_test_paths": ["work/rinse_queue/test_rinse_queue.py"],
            "wrapper_only": False,
        },
        "review_receipt": {
            "schema": "siso.review-receipt/1",
            "head_sha": VALID_HEAD,
            "builder_model": "claude-opus-5-6",
            "reviewer_model": "gemini-4-neon",
            "verdict": "accept",
            "open_findings": 0,
            "reviewed_at": "2026-12-29T20:45:00Z",
        },
    }


def _clean_failure_event(**overrides) -> dict:
    base = {
        "schema": "siso.failure-event/1",
        "event_id": "evt-001",
        "kind": "git_revert",
        "summary": "Revert cross-tenant RLS bypass in workspace query handler",
        "repo": "sisodias/siso",
        "repro": {
            "command": "pytest tests/test_rls_isolation.py",
            "failing_ref": "deadbeef1234567890abcdef1234567890abcdef",
            "fix_ref": "cafebabe1234567890abcdef1234567890abcdef",
            "observed_error": "AssertionError: tenant_a accessed tenant_b row id=42 (IDOR authz bypass)",
        },
        "affected_paths": ["packages/siso-blocks/bos/workspace/query.py"],
        "prose_rules_replaced": ["docs/rls-checklist.md#tenant-filter"],
    }
    base.update(overrides)
    return base


class TestRinseQueueSchedulingAndState(unittest.TestCase):
    def test_deterministic_scheduling_tier_score_slug(self) -> None:
        q = RinseQueue()
        res = q.enqueue(_sample_compiler_batch(), now=FIXED_NOW)
        self.assertEqual(len(res["added"]), 5)
        self.assertEqual(res["skipped_existing"], [])

        batch = q.next_batch(limit=5)
        slugs = [item["slug"] for item in batch]
        # T0 sorted by descending priority_score (94, 91, 89), then T1 sorted by slug tie-break.
        self.assertEqual(
            slugs,
            [
                "agent-os.compounding.self-verifying-rinse-queue",
                "agent-os.evals.failure-to-gate-compiler",
                "agent-os.compounding.fable2-flywheel-refinery-and-evolve",
                "bedrock.verification.alpha-tie",
                "bedrock.verification.beta-tie",
            ],
        )

    def test_enqueue_raw_siso_shard_1_and_idempotency(self) -> None:
        raw_shard = {
            "schema": "siso.shard/1",
            "id": "agent-os.hooks.guard-test",
            "title": "Deterministic Hook Guard",
            "kind": "pattern",
            "pillar": "agent-os",
            "sub_pillar": "hooks/guard",
            "tier": 0,
            "stage": "reasoned",
            "why_10x": "Stops broken hooks.",
            "reasoning": ["Bullet one", "Bullet two"],
            "sources": [{"type": "url", "ref": "https://example.org/guard", "licence": "MIT"}],
            "success_criteria": "0 regressions",
            "falsifier": "Any false negative",
        }
        q = RinseQueue()
        first = q.enqueue(raw_shard, now=FIXED_NOW)
        second = q.enqueue(raw_shard, now=FIXED_NOW)
        self.assertEqual(first["added"], ["agent-os.hooks.guard-test"])
        self.assertEqual(second["added"], [])
        self.assertEqual(second["skipped_existing"], ["agent-os.hooks.guard-test"])

    def test_strict_state_transitions_and_illegal_jumps_fail_closed(self) -> None:
        q = RinseQueue()
        q.enqueue(_sample_compiler_batch(), now=FIXED_NOW)
        slug = "agent-os.compounding.self-verifying-rinse-queue"

        # Cannot admit straight from queued when auto_start=False.
        with self.assertRaises(StateTransitionError):
            q.admit(slug, _clean_t0_evidence(), now=FIXED_NOW)

        started = q.start(slug, now=FIXED_NOW)
        self.assertEqual(started["state"], "in_progress")
        self.assertEqual(started["attempts"], 1)

        # Cannot start an already in_progress item.
        with self.assertRaises(StateTransitionError):
            q.start(slug, now=FIXED_NOW)

        receipt = q.admit(slug, _clean_t0_evidence(), now=FIXED_NOW)
        self.assertEqual(receipt["verdict"], "admitted")
        self.assertEqual(q.get(slug)["state"], "admitted")

        # Terminal state cannot be re-admitted or re-started.
        with self.assertRaises(StateTransitionError):
            q.admit(slug, _clean_t0_evidence(), now=FIXED_NOW)
        with self.assertRaises(StateTransitionError):
            q.start(slug, now=FIXED_NOW)

    def test_clean_t0_admits_with_deterministic_sha256_receipt_and_tamper_detection(self) -> None:
        q1 = RinseQueue()
        q2 = RinseQueue()
        q1.enqueue(_sample_compiler_batch(), now=FIXED_NOW)
        q2.enqueue(_sample_compiler_batch(), now=FIXED_NOW)
        slug = "agent-os.compounding.self-verifying-rinse-queue"

        q1.start(slug, now=FIXED_NOW)
        q2.start(slug, now=FIXED_NOW)
        r1 = q1.admit(slug, _clean_t0_evidence(), now=FIXED_NOW)
        r2 = q2.admit(slug, _clean_t0_evidence(), now=FIXED_NOW)

        self.assertEqual(r1, r2)
        self.assertEqual(r1["schema"], RECEIPT_SCHEMA)
        self.assertEqual(r1["verdict"], "admitted")
        self.assertEqual(r1["failed_gates"], [])
        self.assertEqual([g["gate"] for g in r1["gates"]], list(GATE_NAMES))

        ok, probs = verify_receipt(r1)
        self.assertTrue(ok, probs)

        # Tampering with verdict or gate breaks SHA-256 verification.
        tampered = json.loads(json.dumps(r1))
        tampered["verdict"] = "rejected"
        ok_t, probs_t = verify_receipt(tampered)
        self.assertFalse(ok_t)
        self.assertTrue(any("payload_sha256 mismatch" in p for p in probs_t))


class TestFiveAntiGoodhartGates(unittest.TestCase):
    def _run_admit(self, evidence: dict, slug: str = "agent-os.compounding.self-verifying-rinse-queue") -> dict:
        q = RinseQueue()
        q.enqueue(_sample_compiler_batch(), now=FIXED_NOW)
        q.start(slug, now=FIXED_NOW)
        return q.admit(slug, evidence, now=FIXED_NOW)

    # --- Gate 1: planted_bug_fails ---
    def test_gate1_rejects_mutant_passing_exit_zero(self) -> None:
        ev = _clean_t0_evidence()
        ev["planted_bug"]["mutant_exit_code"] = 0
        receipt = self._run_admit(ev)
        self.assertEqual(receipt["verdict"], "rejected")
        self.assertEqual(receipt["failed_gates"], ["planted_bug_fails"])

    def test_gate1_rejects_mock_only_and_tautology_commands(self) -> None:
        ev = _clean_t0_evidence()
        ev["planted_bug"]["uses_mocks_only"] = True
        ev["planted_bug"]["test_command"] = "true"
        receipt = self._run_admit(ev)
        self.assertEqual(receipt["verdict"], "rejected")
        self.assertIn("planted_bug_fails", receipt["failed_gates"])

    def test_gate1_rejects_identical_mutant_and_clean_sha_or_reversed_timestamps(self) -> None:
        ev = _clean_t0_evidence()
        ev["planted_bug"]["mutant_sha256"] = CLEAN_SHA
        ev["planted_bug"]["mutant_run_at"] = "2026-12-29T20:40:00Z"
        ev["planted_bug"]["clean_run_at"] = "2026-12-29T20:35:00Z"
        receipt = self._run_admit(ev)
        self.assertEqual(receipt["verdict"], "rejected")
        self.assertEqual(receipt["failed_gates"], ["planted_bug_fails"])

    def test_gate1_rejects_skipped_assertions_and_mutated_oracle(self) -> None:
        ev = _clean_t0_evidence()
        ev["planted_bug"]["clean_skipped_assertions"] = 1
        ev["planted_bug"]["oracle_immutable"] = False
        ev["planted_bug"]["physical_floor_violated"] = True
        receipt = self._run_admit(ev)
        self.assertEqual(receipt["verdict"], "rejected")
        self.assertEqual(receipt["failed_gates"], ["planted_bug_fails"])

    # --- Gate 2: clean_zero_fp ---
    def test_gate2_rejects_nonzero_false_positives_or_zero_targets(self) -> None:
        ev = _clean_t0_evidence()
        ev["clean_baseline"]["false_positives"] = 1
        receipt = self._run_admit(ev)
        self.assertEqual(receipt["verdict"], "rejected")
        self.assertEqual(receipt["failed_gates"], ["clean_zero_fp"])

        ev2 = _clean_t0_evidence()
        ev2["clean_baseline"]["targets_scanned"] = 0
        receipt2 = self._run_admit(ev2)
        self.assertEqual(receipt2["verdict"], "rejected")
        self.assertEqual(receipt2["failed_gates"], ["clean_zero_fp"])

    # --- Gate 3: spdx_permissive ---
    def test_gate3_rejects_all_disallowed_copyleft_and_missing_spdx(self) -> None:
        for bad_lic in ("GPL-3.0", "AGPL-3.0-only", "LGPL-2.1", "MPL-2.0", "SSPL-1.0", "BUSL-1.1", ""):
            ev = _clean_t0_evidence()
            ev["sources"] = [{"type": "repo", "ref": "https://github.com/example/dep", "licence": bad_lic}]
            receipt = self._run_admit(ev)
            self.assertEqual(receipt["verdict"], "rejected", f"Expected reject for {bad_lic!r}")
            self.assertEqual(receipt["failed_gates"], ["spdx_permissive"])

        # Missing license key completely (fail-closed)
        ev_missing = _clean_t0_evidence()
        ev_missing["sources"] = [{"type": "repo", "ref": "https://github.com/example/unlicensed"}]
        receipt_m = self._run_admit(ev_missing)
        self.assertEqual(receipt_m["verdict"], "rejected")
        self.assertEqual(receipt_m["failed_gates"], ["spdx_permissive"])

    def test_gate3_accepts_every_allowlisted_permissive_spdx(self) -> None:
        ev = _clean_t0_evidence()
        ev["sources"] = [
            {"type": "repo", "ref": f"https://github.com/example/dep-{i}", "licence": lic}
            for i, lic in enumerate(sorted(ALLOWED_SPDX_LICENSES))
        ]
        receipt = self._run_admit(ev)
        self.assertEqual(receipt["verdict"], "admitted")
        self.assertEqual(receipt["failed_gates"], [])

    # --- Gate 4: no_slop_prose_bloat ---
    def test_gate4_rejects_prose_only_bloat_and_wrapper_only(self) -> None:
        ev = _clean_t0_evidence()
        ev["diff_budget"] = {
            "prose_lines_added": 140,
            "prose_lines_deleted": 0,
            "code_lines_added": 0,
            "code_lines_deleted": 0,
            "test_lines_added": 0,
            "runnable_test_paths": [],
            "wrapper_only": False,
        }
        receipt = self._run_admit(ev)
        self.assertEqual(receipt["verdict"], "rejected")
        self.assertEqual(receipt["failed_gates"], ["no_slop_prose_bloat"])

        ev_wrap = _clean_t0_evidence()
        ev_wrap["diff_budget"]["wrapper_only"] = True
        receipt_w = self._run_admit(ev_wrap)
        self.assertEqual(receipt_w["verdict"], "rejected")
        self.assertEqual(receipt_w["failed_gates"], ["no_slop_prose_bloat"])

    def test_gate4_accepts_deletion_receipt_and_rejects_goodhart_ban_list(self) -> None:
        ev_del = _clean_t0_evidence()
        ev_del["diff_budget"] = {
            "prose_lines_added": 10,
            "prose_lines_deleted": 0,
            "code_lines_added": 0,
            "code_lines_deleted": 40,
            "test_lines_added": 0,
            "runnable_test_paths": [],
            "deletion_receipt": {
                "deleted_paths": ["docs/redundant-prose.md"],
                "lines_deleted": 85,
            },
        }
        receipt = self._run_admit(ev_del)
        self.assertEqual(receipt["verdict"], "admitted")

        ev_ban = _clean_t0_evidence()
        ev_ban["summary"] = "Raise line coverage from 60% to 90%"
        receipt_ban = self._run_admit(ev_ban)
        self.assertEqual(receipt_ban["verdict"], "rejected")
        self.assertEqual(receipt_ban["failed_gates"], ["no_slop_prose_bloat"])

    # --- Gate 5: cross_family_receipt ---
    def test_gate5_rejects_same_family_or_missing_receipt_on_t0(self) -> None:
        ev_missing = _clean_t0_evidence()
        del ev_missing["review_receipt"]
        receipt_m = self._run_admit(ev_missing)
        self.assertEqual(receipt_m["verdict"], "rejected")
        self.assertEqual(receipt_m["failed_gates"], ["cross_family_receipt"])

        ev_same = _clean_t0_evidence()
        ev_same["review_receipt"]["builder_model"] = "claude-opus-5-6"
        ev_same["review_receipt"]["reviewer_model"] = "claude-sonnet-4-5"
        receipt_s = self._run_admit(ev_same)
        self.assertEqual(receipt_s["verdict"], "rejected")
        self.assertEqual(receipt_s["failed_gates"], ["cross_family_receipt"])

    def test_gate5_rejects_coauthor_same_family_and_stale_review(self) -> None:
        ev_co = _clean_t0_evidence()
        ev_co["coauthors"] = ["Gemini <gemini@example.com>"]
        receipt_co = self._run_admit(ev_co)
        self.assertEqual(receipt_co["verdict"], "rejected")
        self.assertEqual(receipt_co["failed_gates"], ["cross_family_receipt"])

        ev_old = _clean_t0_evidence()
        ev_old["review_receipt"]["reviewed_at"] = "2026-12-20T00:00:00Z"
        receipt_old = self._run_admit(ev_old)
        self.assertEqual(receipt_old["verdict"], "rejected")
        self.assertEqual(receipt_old["failed_gates"], ["cross_family_receipt"])

    def test_gate5_allows_non_critical_t1_without_review_receipt(self) -> None:
        ev = _clean_t0_evidence()
        del ev["review_receipt"]
        receipt = self._run_admit(ev, slug="bedrock.verification.alpha-tie")
        self.assertEqual(receipt["verdict"], "admitted")

    def test_gate3_rejects_copyleft_mention_in_source_note(self) -> None:
        ev = _clean_t0_evidence()
        ev["sources"] = [
            {
                "type": "repo",
                "ref": "https://github.com/example/tricky",
                "licence": "MIT",
                "note": "Wraps an AGPL-3.0 backend library",
            }
        ]
        receipt = self._run_admit(ev)
        self.assertEqual(receipt["verdict"], "rejected")
        self.assertEqual(receipt["failed_gates"], ["spdx_permissive"])

    def test_gate4_rejects_code_without_runnable_tests(self) -> None:
        ev = _clean_t0_evidence()
        ev["diff_budget"] = {
            "prose_lines_added": 0,
            "prose_lines_deleted": 0,
            "code_lines_added": 120,
            "code_lines_deleted": 0,
            "test_lines_added": 0,
            "runnable_test_paths": [],
        }
        receipt = self._run_admit(ev)
        self.assertEqual(receipt["verdict"], "rejected")
        self.assertEqual(receipt["failed_gates"], ["no_slop_prose_bloat"])

    def test_gate5_rejects_unknown_model_and_open_findings(self) -> None:
        ev_unknown = _clean_t0_evidence()
        ev_unknown["review_receipt"]["reviewer_model"] = "mystery-llm-9000"
        receipt_u = self._run_admit(ev_unknown)
        self.assertEqual(receipt_u["verdict"], "rejected")
        self.assertEqual(receipt_u["failed_gates"], ["cross_family_receipt"])

        ev_open = _clean_t0_evidence()
        ev_open["review_receipt"]["open_findings"] = 1
        receipt_o = self._run_admit(ev_open)
        self.assertEqual(receipt_o["verdict"], "rejected")
        self.assertEqual(receipt_o["failed_gates"], ["cross_family_receipt"])

    def test_cli_admit_illegal_state_returns_exit_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            q_path = root / "queue.json"
            b_path = root / "batch.json"
            e_path = root / "ev.json"
            b_path.write_text(json.dumps(_sample_compiler_batch()), encoding="utf-8")
            e_path.write_text(json.dumps(_clean_t0_evidence()), encoding="utf-8")
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(cli.main(["enqueue", "--queue", str(q_path), "--input", str(b_path), "--json"]), 0)
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                # Without --start or prior next --claim, admitting a queued item returns exit 2.
                rc = cli.main([
                    "admit",
                    "--queue",
                    str(q_path),
                    "--slug",
                    "agent-os.compounding.self-verifying-rinse-queue",
                    "--evidence",
                    str(e_path),
                    "--json",
                ])
            self.assertEqual(rc, 2)
            self.assertEqual(json.loads(buf2.getvalue())["status"], "error")


class TestFailureToGateCompiler(unittest.TestCase):
    def test_compiles_real_failure_classes_and_valid_python_skeleton(self) -> None:
        evt_rls = _clean_failure_event()
        spec_rls = compile_failure_event(evt_rls)
        self.assertEqual(spec_rls["schema"], "siso.gate-spec/1")
        self.assertEqual(spec_rls["failure_class"], "authz_tenant_isolation")
        self.assertEqual(spec_rls["target_repo"], "agency-os")
        self.assertEqual(spec_rls["rule_family"], "property-contract")
        self.assertEqual(spec_rls["prose_deletion_candidates"], ["docs/rls-checklist.md#tenant-filter"])
        # Planted mutant test skeleton must parse cleanly as valid Python AST.
        tree = ast.parse(spec_rls["planted_mutant_test_skeleton"])
        self.assertTrue(any(isinstance(n, ast.ClassDef) for n in tree.body))

        evt_layer = _clean_failure_event(
            event_id="evt-002",
            kind="ci_red",
            summary="Forbidden import edge from runtime/ to work/ violates ADR-0031 layers.json",
            repo="siso-os/agent-os",
            repro={
                "command": "python3 -B bin/check-repo.py",
                "failing_ref": "1234567890abcdef1234567890abcdef12345678",
                "observed_error": "edges: runtime/foo.py:3 uses work/, and runtime/ may not",
            },
            affected_paths=["runtime/foo.py"],
        )
        spec_layer = compile_failure_event(evt_layer)
        self.assertEqual(spec_layer["failure_class"], "layer_or_boundary_violation")
        self.assertEqual(spec_layer["target_repo"], "agent-os")
        self.assertEqual(spec_layer["rule_family"], "static-ast")

        evt_lic = _clean_failure_event(
            event_id="evt-003",
            kind="production_failure",
            summary="AGPL copyleft dependency slipped into package manifest",
            repo="siso-os/siso-ecosystem",
            repro={
                "command": "node bin/siso.ts license-check",
                "failing_ref": "abcdef1234567890abcdef1234567890abcdef12",
                "observed_error": "Disallowed SPDX license AGPL-3.0 in dependency graph",
            },
        )
        spec_lic = compile_failure_event(evt_lic)
        self.assertEqual(spec_lic["failure_class"], "license_or_supply_chain")
        self.assertEqual(spec_lic["target_repo"], "bedrock")
        self.assertEqual(spec_lic["rule_family"], "static-ast")

    def test_deduplicates_repeated_failure_events_deterministically(self) -> None:
        e1 = _clean_failure_event(
            event_id="evt-101",
            repro={
                "command": "pytest tests/test_rls.py",
                "failing_ref": "1111111111111111111111111111111111111111",
                "observed_error": "AssertionError: tenant_a accessed tenant_b row id=42 (IDOR authz bypass)",
            },
        )
        e2 = _clean_failure_event(
            event_id="evt-102",
            kind="ci_red",
            repro={
                "command": "pytest tests/test_rls.py",
                "failing_ref": "2222222222222222222222222222222222222222",
                "observed_error": "AssertionError: tenant_a accessed tenant_b row id=999 (IDOR authz bypass)",
            },
        )
        batch = compile_failure_batch([e1, e2])
        self.assertEqual(batch["rejected_count"], 0)
        self.assertEqual(batch["compiled_count"], 1)
        self.assertEqual(batch["deduplicated_count"], 1)
        spec = batch["specs"][0]
        self.assertEqual(spec["occurrence_count"], 2)
        self.assertEqual(spec["source_event_ids"], ["evt-101", "evt-102"])

    def test_rejects_missing_repro_and_environmental_noise(self) -> None:
        no_repro = _clean_failure_event()
        del no_repro["repro"]
        with self.assertRaises(ValueError):
            compile_failure_event(no_repro)

        env_noise = _clean_failure_event(signal_class="environmental")
        with self.assertRaises(ValueError):
            compile_failure_event(env_noise)

    def test_rejects_client_pii_and_secrets_fail_closed(self) -> None:
        # Construct synthetic leak fixtures programmatically so no literal private strings appear in source.
        email_fixture = bytes.fromhex("637573746f6d65724061636d652d636c69656e742e636f").decode("ascii")
        home_fixture = bytes.fromhex("2f55736572732f76696374696d2f636c69656e742d64622e73716c697465").decode("ascii")
        secret_samples = [
            f"ghp_{'A' * 36}",
            f"sk-live-{'B' * 24}",
            f"AKIA{'9' * 16}",
            f"-----BEGIN {'RSA'} PRIVATE KEY-----\n{'M' * 32}",
            f"leaked email {email_fixture}",
            f"customer ssn {'123'}-{'45'}-{'6789'}",
            f"local trace {home_fixture}",
            f"private host 100.{77}.12.34",
        ]
        for idx, leak in enumerate(secret_samples):
            ev = _clean_failure_event(
                event_id=f"evt-leak-{idx}",
                repro={
                    "command": "pytest",
                    "failing_ref": "abcdef1234567890abcdef1234567890abcdef12",
                    "observed_error": f"Failure trace contained: {leak}",
                },
            )
            batch = compile_failure_batch([ev])
            self.assertEqual(batch["compiled_count"], 0, f"Leak sample {idx} must be rejected")
            self.assertEqual(batch["rejected_count"], 1, f"Leak sample {idx} must be rejected")


class TestRinseQueueCLI(unittest.TestCase):
    def _call_cli(self, argv: list[str]) -> tuple[int, dict]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(argv)
        return rc, json.loads(buf.getvalue())

    def test_cli_full_lifecycle_exit_codes_0_1_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            queue_path = root / "queue.json"
            batch_path = root / "batch.json"
            good_ev_path = root / "good_evidence.json"
            bad_ev_path = root / "bad_evidence.json"
            good_fail_path = root / "good_failure.json"
            bad_fail_path = root / "bad_failure.json"

            batch_path.write_text(json.dumps(_sample_compiler_batch()), encoding="utf-8")
            good_ev_path.write_text(json.dumps(_clean_t0_evidence()), encoding="utf-8")

            bad_ev = _clean_t0_evidence()
            bad_ev["sources"] = [{"type": "repo", "ref": "https://github.com/example/gpl", "licence": "GPL-3.0"}]
            bad_ev_path.write_text(json.dumps(bad_ev), encoding="utf-8")

            good_fail_path.write_text(json.dumps(_clean_failure_event()), encoding="utf-8")
            bad_fail = _clean_failure_event()
            del bad_fail["repro"]
            bad_fail_path.write_text(json.dumps(bad_fail), encoding="utf-8")

            # 1. Enqueue -> exit 0
            rc, out = self._call_cli(["enqueue", "--queue", str(queue_path), "--input", str(batch_path), "--json"])
            self.assertEqual(rc, 0)
            self.assertEqual(len(out["added"]), 5)

            # 2. Next + claim -> exit 0, returns highest-priority T0 shard
            rc, out = self._call_cli(["next", "--queue", str(queue_path), "--limit", "2", "--claim", "--json"])
            self.assertEqual(rc, 0)
            self.assertFalse(out["abstention"])
            self.assertEqual(out["items"][0]["slug"], "agent-os.compounding.self-verifying-rinse-queue")
            self.assertEqual(out["items"][1]["slug"], "agent-os.evals.failure-to-gate-compiler")

            # 3. Admit clean T0 -> exit 0
            rc, out = self._call_cli([
                "admit",
                "--queue",
                str(queue_path),
                "--slug",
                "agent-os.compounding.self-verifying-rinse-queue",
                "--evidence",
                str(good_ev_path),
                "--now",
                "2026-12-29T21:00:00Z",
                "--json",
            ])
            self.assertEqual(rc, 0)
            self.assertTrue(out["admitted"])
            self.assertEqual(out["receipt"]["verdict"], "admitted")

            # 4. Admit GPL-tainted T0 -> exit 1 (fail-closed)
            rc, out = self._call_cli([
                "admit",
                "--queue",
                str(queue_path),
                "--slug",
                "agent-os.evals.failure-to-gate-compiler",
                "--evidence",
                str(bad_ev_path),
                "--now",
                "2026-12-29T21:00:00Z",
                "--json",
            ])
            self.assertEqual(rc, 1)
            self.assertFalse(out["admitted"])
            self.assertEqual(out["receipt"]["failed_gates"], ["spdx_permissive"])

            # 5. Status on untampered queue -> exit 0
            rc, out = self._call_cli(["status", "--queue", str(queue_path), "--json"])
            self.assertEqual(rc, 0)
            self.assertTrue(out["all_receipts_valid"])
            self.assertEqual(out["verified_receipts"], 2)
            self.assertEqual(out["counts"]["admitted"], 1)
            self.assertEqual(out["counts"]["rejected"], 1)

            # 6. Tamper stored receipt on disk -> status exits 1
            raw_q = json.loads(queue_path.read_text(encoding="utf-8"))
            for row in raw_q["items"]:
                if row["slug"] == "agent-os.evals.failure-to-gate-compiler":
                    row["receipt"]["verdict"] = "admitted"
            queue_path.write_text(json.dumps(raw_q), encoding="utf-8")
            rc, out = self._call_cli(["status", "--queue", str(queue_path), "--json"])
            self.assertEqual(rc, 1)
            self.assertFalse(out["all_receipts_valid"])

            # 7. compile-failure clean -> exit 0, unreproduced -> exit 1
            rc, out = self._call_cli(["compile-failure", "--input", str(good_fail_path), "--json"])
            self.assertEqual(rc, 0)
            self.assertEqual(out["compiled_count"], 1)

            rc, out = self._call_cli(["compile-failure", "--input", str(bad_fail_path), "--json"])
            self.assertEqual(rc, 1)
            self.assertEqual(out["rejected_count"], 1)

            # 8. Input / missing file / illegal state errors -> exit 2
            rc, out = self._call_cli(["status", "--queue", str(root / "missing.json"), "--json"])
            self.assertEqual(rc, 2)
            self.assertEqual(out["status"], "error")

            bad_json = root / "corrupt.json"
            bad_json.write_text("{not-json", encoding="utf-8")
            rc, out = self._call_cli(["compile-failure", "--input", str(bad_json), "--json"])
            self.assertEqual(rc, 2)
            self.assertEqual(out["status"], "error")

    def test_module_entrypoint_runs_as_python_m_work_rinse_queue(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as tmp:
            q_path = Path(tmp) / "empty_queue.json"
            RinseQueue().save(q_path)
            proc = subprocess.run(
                [sys.executable, "-B", "-m", "work.rinse_queue", "next", "--queue", str(q_path), "--json"],
                cwd=repo_root,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["abstention"])
            self.assertEqual(payload["status"], "abstention_ok")
            self.assertEqual(payload["items"], [])


if __name__ == "__main__":
    unittest.main()
