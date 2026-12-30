#!/usr/bin/env python3
"""Planted-fault tests for fleet/watchdog.py: all 4 detectors, org routing, cooldown dedup, safe --heal, and CLI."""
import contextlib
import copy
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

FLEET_DIR = Path(__file__).resolve().parents[2]
if str(FLEET_DIR) not in sys.path:
    sys.path.insert(0, str(FLEET_DIR))

import org as fleet_org  # noqa: E402
import watchdog as wd  # noqa: E402

EXAMPLE_ORG = json.loads(fleet_org.EXAMPLE.read_text(encoding="utf-8"))
NOW_ISO = "2026-12-29T12:00:00Z"
NOW = wd.parse_time(NOW_ISO, "now")


def host_receipt(
    host: str = "build-host",
    *,
    status: str = "OK",
    checked_at: str = "2026-12-29T11:57:00Z",
    escalate: bool = False,
    schema: str = wd.MACHINE_AUTONOMIC_SCHEMA,
    **more,
) -> dict:
    return {
        "schema": schema,
        "host": host,
        "checked_at": checked_at,
        "status": status,
        "escalate": escalate,
        **more,
    }


def thread_row(thread_id: str = "t1", **more) -> dict:
    return {
        "threadId": thread_id,
        "status": "running",
        "updatedAt": "2026-12-29T11:59:00Z",
        "usedTokens": 12_000,
        "itemCount": 10,
        "pendingRequestCount": 0,
        "delegatedFrom": None,
        "settledAt": None,
        **more,
    }


def ci_run(
    run_id: int,
    *,
    repo: str = "example-org/agent-os",
    workflow: str = "ci",
    head_branch: str = "main",
    event: str = "push",
    status: str = "in_progress",
    created_at: str = "2026-12-29T11:55:00Z",
    run_started_at: str = "2026-12-29T11:56:00Z",
    **more,
) -> dict:
    return {
        "id": run_id,
        "repo": repo,
        "workflow": workflow,
        "head_branch": head_branch,
        "event": event,
        "status": status,
        "created_at": created_at,
        "run_started_at": run_started_at,
        **more,
    }


def fault_kinds(result: dict) -> list[str]:
    return [f["kind"] for f in result["faults"]]


class TestHostAutonomicReceipts(unittest.TestCase):
    def test_healthy_receipts_pass_clean(self):
        res = wd.evaluate(
            {
                "now": NOW_ISO,
                "required_hosts": ["build-host", "client-host"],
                "host_receipts": {
                    "build-host": host_receipt("build-host", status="OK", checked_at="2026-12-29T11:50:00Z"),  # 600s exact
                    "client-host": host_receipt("client-host", status="HEALTHY", checked_at="2026-12-29T11:58:00Z"),
                },
            }
        )
        self.assertEqual(res["schema"], "siso.fleet-watchdog/1")
        self.assertEqual(res["status"], "OK")
        self.assertEqual(res["exit_code"], 0)
        self.assertEqual(res["faults"], [])
        self.assertEqual(res["summary"]["hosts_checked"], 2)

    def test_missing_corrupt_stale_degraded_critical_and_escalated_fail_closed(self):
        cases = [
            (
                "missing required host",
                {"required_hosts": ["build-host", "client-host"], "host_receipts": {"build-host": host_receipt("build-host")}},
                "host_receipt_missing",
                "CRITICAL",
                2,
            ),
            (
                "corrupt json string",
                {"host_receipts": {"build-host": "{not-json"}},
                "host_receipt_corrupt",
                "CRITICAL",
                2,
            ),
            (
                "wrong schema",
                {"host_receipts": {"build-host": host_receipt("build-host", schema="other/1")}},
                "host_receipt_corrupt",
                "CRITICAL",
                2,
            ),
            (
                "missing timestamp",
                {"host_receipts": {"build-host": {"schema": wd.MACHINE_AUTONOMIC_SCHEMA, "host": "build-host", "status": "OK"}}},
                "host_receipt_corrupt",
                "CRITICAL",
                2,
            ),
            (
                "unknown status",
                {"host_receipts": {"build-host": host_receipt("build-host", status="MYSTERY")}},
                "host_receipt_corrupt",
                "CRITICAL",
                2,
            ),
            (
                "stale heartbeat 601s",
                {"host_receipts": {"build-host": host_receipt("build-host", checked_at="2026-12-29T11:49:59Z")}},
                "host_heartbeat_stale",
                "CRITICAL",
                2,
            ),
            (
                "degraded status",
                {"host_receipts": {"build-host": host_receipt("build-host", status="DEGRADED", summary="disk 88%")}},
                "host_degraded",
                "DEGRADED",
                1,
            ),
            (
                "degraded with escalate upgrades to critical",
                {"host_receipts": {"build-host": host_receipt("build-host", status="DEGRADED", escalate=True)}},
                "host_degraded",
                "CRITICAL",
                2,
            ),
            (
                "critical status",
                {"host_receipts": {"build-host": host_receipt("build-host", status="CRITICAL")}},
                "host_critical",
                "CRITICAL",
                2,
            ),
            (
                "ok status but escalate=true fails closed",
                {"host_receipts": {"build-host": host_receipt("build-host", status="OK", escalate=True)}},
                "host_escalated",
                "CRITICAL",
                2,
            ),
        ]
        for label, snap, want_kind, want_sev, want_exit in cases:
            with self.subTest(label):
                res = wd.evaluate({"now": NOW_ISO, **snap})
                self.assertIn(want_kind, fault_kinds(res))
                matching = [f for f in res["faults"] if f["kind"] == want_kind]
                self.assertEqual(matching[0]["severity"], want_sev)
                self.assertEqual(res["exit_code"], want_exit)

    def test_load_from_hosts_dir_supports_flat_nested_and_corrupt_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "build-host.json").write_text(json.dumps(host_receipt("build-host")), encoding="utf-8")
            nested = root / "client-host"
            nested.mkdir()
            (nested / "autonomic-health.json").write_text("{broken", encoding="utf-8")

            res = wd.evaluate(
                {"now": NOW_ISO},
                hosts_dir=root,
                required_hosts=["build-host", "client-host", "missing-host"],
            )
            by_target = {f["target"]: f["kind"] for f in res["faults"]}
            self.assertEqual(by_target, {"client-host": "host_receipt_corrupt", "missing-host": "host_receipt_missing"})
            self.assertEqual(res["exit_code"], 2)


class TestThreadDetectors(unittest.TestCase):
    def test_reuses_thread_health_findings_and_unmeasured(self):
        snap = {
            "now": NOW_ISO,
            "threads": [
                thread_row("big", usedTokens=400_000, repo="example-org/agent-os"),
                thread_row("child-stuck", delegatedFrom={"threadId": "lead"}, updatedAt="2026-12-29T11:20:00Z"),
                thread_row("owner-1", standingOwnerOf=["bedrock"]),
                thread_row("owner-2", standingOwnerOf=["bedrock"]),
                {"threadId": "blind", "status": "running", "delegatedFrom": {"threadId": "lead"}},
            ],
            "leases": [
                {"id": "l1", "owner": "agent-a", "repo": "example-org/agent-os", "paths": ["docs/decisions/**"], "expires_at_iso": "2026-12-29T13:00:00Z"},
                {"id": "l2", "owner": "agent-b", "repo": "example-org/agent-os", "paths": ["docs/decisions/001.md"], "expires_at_iso": "2026-12-29T13:00:00Z"},
            ],
        }
        res = wd.evaluate(snap, org_data=EXAMPLE_ORG)
        kinds = set(fault_kinds(res))
        self.assertEqual(kinds, {"uncompacted", "frozen_child", "duplicate_owner", "lease_overlap"})
        self.assertEqual(res["unmeasured"][0]["thread"], "blind")
        # Verify org routing for lease_overlap (docs/decisions/** -> chief-architect) and duplicate_owner (bedrock -> bedrock-owner)
        by_kind = {f["kind"]: f for f in res["faults"]}
        self.assertEqual(by_kind["lease_overlap"]["owner"], "chief-architect")
        self.assertEqual(by_kind["duplicate_owner"]["owner"], "bedrock-owner")
        self.assertEqual(by_kind["uncompacted"]["owner"], "agent-os-library-owner")

    def test_premature_relay_thrash_threshold_and_window(self):
        # 2 hops in 60m -> clean
        clean = wd.evaluate(
            {
                "now": NOW_ISO,
                "relay_events": [
                    {"taskId": "task-1", "threadId": "t1", "at": "2026-12-29T11:20:00Z", "usedTokens": 118_000},
                    {"taskId": "task-1", "threadId": "t2", "at": "2026-12-29T11:45:00Z", "usedTokens": 119_000},
                ],
            }
        )
        self.assertEqual(clean["faults"], [])

        # 3 hops but 1 is older than 60m -> clean
        spread = wd.evaluate(
            {
                "now": NOW_ISO,
                "relay_events": [
                    {"taskId": "task-1", "threadId": "t0", "at": "2026-12-29T10:55:00Z"},
                    {"taskId": "task-1", "threadId": "t1", "at": "2026-12-29T11:20:00Z"},
                    {"taskId": "task-1", "threadId": "t2", "at": "2026-12-29T11:45:00Z"},
                ],
            }
        )
        self.assertEqual(spread["faults"], [])

        # 3 hops within 60m -> CRITICAL premature_relay_thrash
        thrash = wd.evaluate(
            {
                "now": NOW_ISO,
                "threads": [
                    thread_row("t1", taskId="task-120k", relayedFrom="t0", relayedAt="2026-12-29T11:10:00Z", usedTokens=119_500, repo="example-org/agent-os"),
                    thread_row("t2", taskId="task-120k", relayedFrom="t1", relayedAt="2026-12-29T11:30:00Z", usedTokens=120_100, repo="example-org/agent-os"),
                    thread_row("t3", taskId="task-120k", relayedFrom="t2", relayedAt="2026-12-29T11:50:00Z", usedTokens=119_900, repo="example-org/agent-os"),
                ],
            },
            org_data=EXAMPLE_ORG,
        )
        self.assertEqual(fault_kinds(thrash), ["premature_relay_thrash"])
        self.assertEqual(thrash["faults"][0]["severity"], "CRITICAL")
        self.assertEqual(thrash["faults"][0]["owner"], "agent-os-library-owner")
        self.assertEqual(thrash["faults"][0]["details"]["hop_count"], 3)
        self.assertEqual(thrash["exit_code"], 2)

    def test_zero_progress_spin_triggers_and_exemptions(self):
        # 40 new items, 0 outputs, no awaited child -> DEGRADED
        spin_items = wd.evaluate(
            {
                "now": NOW_ISO,
                "threads": [thread_row("spin-items", newItemCount=40, commits=0, prs=0, artifacts=0)],
            }
        )
        self.assertEqual(fault_kinds(spin_items), ["zero_progress_spin"])
        self.assertEqual(spin_items["faults"][0]["severity"], "DEGRADED")

        # 20 min runtime, 0 outputs -> DEGRADED
        spin_time = wd.evaluate(
            {
                "now": NOW_ISO,
                "threads": [thread_row("spin-time", startedAt="2026-12-29T11:40:00Z", commits=0, prs=0, artifacts=0)],
            }
        )
        self.assertEqual(fault_kinds(spin_time), ["zero_progress_spin"])

        # Below thresholds (39 items, 19m runtime) -> clean
        below = wd.evaluate(
            {
                "now": NOW_ISO,
                "threads": [thread_row("ok-early", newItemCount=39, startedAt="2026-12-29T11:41:00Z", commits=0, prs=0, artifacts=0)],
            }
        )
        self.assertEqual(below["faults"], [])

        # Has output (1 commit or 1 PR or 1 artifact) -> clean
        for output_field in ({"commits": 1}, {"prs": 1}, {"artifacts": ["report.md"]}):
            with self.subTest(output_field):
                res = wd.evaluate(
                    {
                        "now": NOW_ISO,
                        "threads": [thread_row("productive", newItemCount=80, startedAt="2026-12-29T11:00:00Z", **output_field)],
                    }
                )
                self.assertEqual(res["faults"], [])

        # Awaits an active child thread or background task -> clean
        with_child = wd.evaluate(
            {
                "now": NOW_ISO,
                "threads": [
                    thread_row("coordinator", newItemCount=60, startedAt="2026-12-29T11:20:00Z", commits=0),
                    thread_row("subagent-1", delegatedFrom={"threadId": "coordinator"}, status="running"),
                ],
            }
        )
        self.assertEqual(with_child["faults"], [])

        with_bg = wd.evaluate(
            {
                "now": NOW_ISO,
                "threads": [thread_row("bg-waiter", newItemCount=60, startedAt="2026-12-29T11:20:00Z", backgroundTasks=1)],
            }
        )
        self.assertEqual(with_bg["faults"], [])


class TestCiDetectorsAndHeal(unittest.TestCase):
    def test_runner_offline_when_runs_queued_for_label(self):
        snap = {
            "now": NOW_ISO,
            "ci": {
                "runs": [
                    ci_run(501, workflow="ci", status="queued", created_at="2026-12-29T11:44:00Z", labels=["self-hosted", "linux-arm64"]),
                    ci_run(502, workflow="docs", status="queued", labels=["ubuntu-24.04"]),
                ],
                "runners": [
                    {"id": 1, "name": "arm-box-1", "repo": "example-org/agent-os", "status": "offline", "labels": [{"name": "self-hosted"}, {"name": "linux-arm64"}]},
                ],
            },
        }
        res = wd.evaluate(snap, org_data=EXAMPLE_ORG)
        self.assertEqual(fault_kinds(res), ["runner_offline"])
        self.assertEqual(res["faults"][0]["severity"], "CRITICAL")
        self.assertEqual(res["faults"][0]["owner"], "agent-os-library-owner")
        self.assertEqual(res["faults"][0]["details"]["offline_runners"], ["arm-box-1"])
        self.assertEqual(res["exit_code"], 2)

        # Online runner for same label -> clean
        snap["ci"]["runners"][0]["status"] = "online"
        self.assertEqual(wd.evaluate(snap)["faults"], [])

        # Explicitly required runner offline even with another runner online -> still flags runner_offline
        snap["ci"]["runners"].append(
            {"id": 2, "name": "arm-box-required", "repo": "example-org/agent-os", "status": "offline", "required": True, "labels": ["self-hosted", "linux-arm64"]}
        )
        res_req = wd.evaluate(snap)
        self.assertEqual(fault_kinds(res_req), ["runner_offline"])

    def test_a_runner_made_on_demand_is_offline_only_once_a_run_waited_too_long(self):
        def faults(*ages, **runner):
            box = {"id": 1, "name": "on-demand-1", "repo": "example-org/agent-os", "status": "offline", "labels": ["self-hosted", "linux-x64"], **runner}
            runs = [ci_run(n, status="queued", event="pull_request", head_branch=f"t/{n}", created_at=at, labels=["self-hosted", "linux-x64"]) for n, at in enumerate(ages, 1)]
            return fault_kinds(wd.evaluate({"now": NOW_ISO, "ci": {"runs": runs, "runners": [box] if runner.get("status") != "none" else []}}))

        young, limit, old = "2026-12-29T11:59:00Z", "2026-12-29T11:45:00Z", "2026-12-29T11:44:59Z"
        self.assertEqual(faults(young, limit), [])
        self.assertEqual(faults(young, old), ["runner_offline"])
        self.assertEqual(faults(young, ""), ["runner_offline"], "a run of unknown age counts as old")
        self.assertEqual(faults(young, required=True), ["runner_offline"], "one that must always be there is missed at once")
        self.assertEqual(faults(young, status="none"), ["runner_offline"], "no runner was ever registered for these labels")

    def test_ci_queue_jam_backlog_and_long_running_job(self):
        # 2 queued > 15m -> clean; 3 queued at 15m exact -> clean
        clean = wd.evaluate(
            {
                "now": NOW_ISO,
                "ci": {
                    "runs": [
                        ci_run(1, head_branch="feat/a", event="pull_request", status="queued", created_at="2026-12-29T11:45:00Z"),
                        ci_run(2, head_branch="feat/b", event="pull_request", status="queued", created_at="2026-12-29T11:45:00Z"),
                        ci_run(3, head_branch="feat/c", event="pull_request", status="queued", created_at="2026-12-29T11:45:00Z"),
                        ci_run(4, head_branch="feat/d", event="pull_request", status="in_progress", jobs=[{"id": 10, "name": "test", "status": "in_progress", "started_at": "2026-12-29T11:15:00Z"}]),
                    ],
                    "runners": [],
                },
            }
        )
        self.assertEqual(clean["faults"], [])

        # 3 queued > 15m AND 1 job running > 45m -> both flagged as ci_queue_jam
        jammed = wd.evaluate(
            {
                "now": NOW_ISO,
                "ci": {
                    "runs": [
                        ci_run(1, head_branch="feat/a", event="pull_request", status="queued", created_at="2026-12-29T11:40:00Z"),
                        ci_run(2, head_branch="feat/b", event="pull_request", status="queued", created_at="2026-12-29T11:42:00Z"),
                        ci_run(3, head_branch="feat/c", event="pull_request", status="queued", created_at="2026-12-29T11:44:00Z"),
                        ci_run(4, head_branch="feat/d", event="pull_request", status="in_progress", jobs=[{"id": 10, "name": "fleet-shard-1", "status": "in_progress", "started_at": "2026-12-29T11:10:00Z"}]),
                    ],
                    "runners": [],
                },
            }
        )
        self.assertEqual(fault_kinds(jammed), ["ci_queue_jam", "ci_queue_jam"])
        reasons = {f["details"]["reason"] for f in jammed["faults"]}
        self.assertEqual(reasons, {"queued_backlog", "long_running_job"})
        self.assertEqual(jammed["exit_code"], 1)

    def test_superseded_main_runs_safe_heal_never_cancels_latest_or_prs(self):
        snap = {
            "now": NOW_ISO,
            "ci": {
                "runs": [
                    # Three active runs on main for workflow "ci": 101 & 102 are superseded; 103 is latest (MUST KEEP)
                    ci_run(101, workflow="ci", head_branch="main", event="push", status="in_progress", created_at="2026-12-29T11:50:00Z"),
                    ci_run(102, workflow="ci", head_branch="main", event="push", status="queued", created_at="2026-12-29T11:53:00Z"),
                    ci_run(103, workflow="ci", head_branch="main", event="push", status="queued", created_at="2026-12-29T11:58:00Z"),
                    # Solo run on main for another workflow "release" (MUST KEEP)
                    ci_run(301, workflow="release", head_branch="main", event="push", status="in_progress", created_at="2026-12-29T11:52:00Z"),
                    # Active PR runs for same workflow "ci" (MUST NEVER CANCEL)
                    ci_run(201, workflow="ci", head_branch="feat/pr-one", event="pull_request", status="in_progress", created_at="2026-12-29T11:51:00Z"),
                    ci_run(202, workflow="ci", head_branch="feat/pr-two", event="pull_request", status="queued", created_at="2026-12-29T11:54:00Z"),
                    # Defensive edge case: pull_request event claiming main branch (MUST NEVER CANCEL)
                    ci_run(203, workflow="ci", head_branch="main", event="pull_request", status="queued", created_at="2026-12-29T11:49:00Z"),
                ],
                "runners": [],
            },
        }

        called_without_heal: list[tuple[str, int]] = []
        planned = wd.evaluate(
            snap,
            org_data=EXAMPLE_ORG,
            heal=False,
            heal_runner=lambda r, i: (called_without_heal.append((r, i)) or True, 0, "", ""),
        )
        self.assertEqual(called_without_heal, [])
        self.assertEqual([a["run_id"] for a in planned["auto_heal_plan"]], [101, 102])
        self.assertTrue(all(a["kind"] == "cancel_run" and a["superseded_by"] == 103 for a in planned["auto_heal_plan"]))
        self.assertEqual(planned["exit_code"], 1)  # degraded / healed-needed
        self.assertEqual(len(planned["alerts"]["emitted"]), 2)

        # Now pass heal=True: cancels ONLY 101 and 102, NEVER 103, 201, 202, 203, 301
        cancelled: list[tuple[str, int]] = []

        def fake_cancel(repo: str, run_id: int):
            cancelled.append((repo, run_id))
            return True, 0, f"cancelled {run_id}", ""

        healed = wd.evaluate(snap, org_data=EXAMPLE_ORG, heal=True, heal_runner=fake_cancel)
        self.assertEqual(cancelled, [("example-org/agent-os", 101), ("example-org/agent-os", 102)])
        self.assertNotIn(("example-org/agent-os", 103), cancelled)
        self.assertNotIn(("example-org/agent-os", 201), cancelled)
        self.assertNotIn(("example-org/agent-os", 202), cancelled)
        self.assertNotIn(("example-org/agent-os", 203), cancelled)
        self.assertNotIn(("example-org/agent-os", 301), cancelled)
        self.assertEqual(healed["summary"]["auto_heals_executed"], 2)
        self.assertEqual(healed["alerts"]["emitted"], [])
        self.assertEqual(healed["status"], "OK")
        self.assertEqual(healed["exit_code"], 0)

        # Failed heal keeps fault unhealed and escalates
        failed_heal = wd.evaluate(
            snap,
            org_data=EXAMPLE_ORG,
            heal=True,
            heal_runner=lambda r, i: (False, 1, "", "HTTP 403"),
        )
        self.assertEqual(failed_heal["exit_code"], 1)
        self.assertEqual(len(failed_heal["alerts"]["emitted"]), 2)

    def test_validate_cancel_action_rejects_unsafe_targets(self):
        for bad in (
            {"kind": "delete_repo", "repo": "example-org/agent-os", "run_id": 1, "branch": "main", "superseded_by": 2},
            {"kind": "cancel_run", "repo": "example-org/agent-os", "run_id": 1, "branch": "feat/pr", "superseded_by": 2},
            {"kind": "cancel_run", "repo": "example-org/agent-os", "run_id": 2, "branch": "main", "superseded_by": 2},
            {"kind": "cancel_run", "repo": "bad repo; rm -rf", "run_id": 1, "branch": "main", "superseded_by": 2},
        ):
            with self.subTest(bad):
                self.assertIsNotNone(wd._validate_cancel_action(bad))


class TestRoutingAndCooldown(unittest.TestCase):
    def test_owner_routing_and_platform_fallback_never_drops_faults(self):
        snap = {
            "now": NOW_ISO,
            "host_receipts": {
                "build-host": host_receipt("build-host", status="DEGRADED"),  # shared host -> platform fallback
            },
            "threads": [
                thread_row("unmapped-repo", usedTokens=500_000, repo="other-org/mystery"),
                thread_row("decisions-edit", usedTokens=500_000, repo="example-org/agent-os", path="docs/decisions/adr.md"),
                thread_row("agency-edit", usedTokens=500_000, repo="example-org/agency-os", path="app/page.tsx"),
            ],
        }
        res = wd.evaluate(snap, org_data=EXAMPLE_ORG)
        owners_by_target = {f["target"]: f["owner"] for f in res["faults"]}
        self.assertEqual(owners_by_target["decisions-edit"], "chief-architect")
        self.assertEqual(owners_by_target["agency-edit"], "agency-os-owner")
        self.assertEqual(owners_by_target["unmapped-repo"], "platform")
        self.assertEqual(owners_by_target["build-host"], "platform")
        self.assertEqual(len(res["faults"]), 4)
        self.assertIn("platform", res["routes"])

    def test_invalid_org_registry_fails_closed_and_falls_back_to_platform(self):
        bad_org = copy.deepcopy(EXAMPLE_ORG)
        bad_org["repos"].append("example-org/unowned")
        res = wd.evaluate(
            {"now": NOW_ISO, "threads": [thread_row("t1", usedTokens=500_000, repo="example-org/agent-os")]},
            org_data=bad_org,
        )
        self.assertIn("org_registry_invalid", fault_kinds(res))
        self.assertTrue(all(f["owner"] == "platform" for f in res["faults"]))
        self.assertEqual(res["exit_code"], 2)

    def test_alert_cooldown_suppresses_and_reescalates_on_upgrade_or_expiry(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "watchdog-state.json"

            # T=0: DEGRADED host -> emitted (new)
            r0 = wd.evaluate(
                {"now": "2026-12-29T12:00:00Z", "host_receipts": {"build-host": host_receipt("build-host", status="DEGRADED", checked_at="2026-12-29T11:59:00Z")}},
                state_path=state_file,
                cooldown_sec=1800,
            )
            self.assertEqual(len(r0["alerts"]["emitted"]), 1)
            self.assertEqual(r0["alerts"]["emitted"][0]["reason"], "new")
            self.assertEqual(r0["alerts"]["suppressed"], [])

            # T+5m: still DEGRADED -> suppressed (cooldown_active)
            r1 = wd.evaluate(
                {"now": "2026-12-29T12:05:00Z", "host_receipts": {"build-host": host_receipt("build-host", status="DEGRADED", checked_at="2026-12-29T12:04:00Z")}},
                state_path=state_file,
                cooldown_sec=1800,
            )
            self.assertEqual(r1["alerts"]["emitted"], [])
            self.assertEqual(len(r1["alerts"]["suppressed"]), 1)
            self.assertEqual(r1["alerts"]["suppressed"][0]["reason"], "cooldown_active")
            self.assertEqual(r1["alerts"]["suppressed"][0]["cooldown_remaining_sec"], 1500.0)

            # T+10m: upgrades DEGRADED -> CRITICAL -> emitted (severity_upgrade)
            r2 = wd.evaluate(
                {"now": "2026-12-29T12:10:00Z", "host_receipts": {"build-host": host_receipt("build-host", status="CRITICAL", checked_at="2026-12-29T12:09:00Z")}},
                state_path=state_file,
                cooldown_sec=1800,
            )
            self.assertEqual(len(r2["alerts"]["emitted"]), 1)
            self.assertEqual(r2["alerts"]["emitted"][0]["reason"], "severity_upgrade")
            self.assertEqual(r2["alerts"]["emitted"][0]["previous_severity"], "DEGRADED")

            # T+15m: stays CRITICAL -> suppressed
            r3 = wd.evaluate(
                {"now": "2026-12-29T12:15:00Z", "host_receipts": {"build-host": host_receipt("build-host", status="CRITICAL", checked_at="2026-12-29T12:14:00Z")}},
                state_path=state_file,
                cooldown_sec=1800,
            )
            self.assertEqual(r3["alerts"]["emitted"], [])
            self.assertEqual(len(r3["alerts"]["suppressed"]), 1)

            # T+40m (30m since last emit at 12:10): cooldown expired -> re-emitted
            r4 = wd.evaluate(
                {"now": "2026-12-29T12:40:00Z", "host_receipts": {"build-host": host_receipt("build-host", status="CRITICAL", checked_at="2026-12-29T12:39:00Z")}},
                state_path=state_file,
                cooldown_sec=1800,
            )
            self.assertEqual(len(r4["alerts"]["emitted"]), 1)
            self.assertEqual(r4["alerts"]["emitted"][0]["reason"], "cooldown_expired")

            # T+45m: host recovers -> active_alerts cleared
            r5 = wd.evaluate(
                {"now": "2026-12-29T12:45:00Z", "host_receipts": {"build-host": host_receipt("build-host", status="OK", checked_at="2026-12-29T12:44:00Z")}},
                state_path=state_file,
                cooldown_sec=1800,
            )
            self.assertEqual(r5["status"], "OK")
            saved = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertEqual(saved["active_alerts"], {})

            # T+50m: fault recurs -> immediately emitted as "new"
            r6 = wd.evaluate(
                {"now": "2026-12-29T12:50:00Z", "host_receipts": {"build-host": host_receipt("build-host", status="DEGRADED", checked_at="2026-12-29T12:49:00Z")}},
                state_path=state_file,
                cooldown_sec=1800,
            )
            self.assertEqual(r6["alerts"]["emitted"][0]["reason"], "new")


class TestCLI(unittest.TestCase):
    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch.dict(os.environ):
            os.environ.pop("SISO_FLEET_ORG", None)  # the machine's own fleet, which a test must not read
            rc = wd.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_cli_check_exit_codes_json_and_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hosts = root / "hosts"
            hosts.mkdir()
            (hosts / "build-host.json").write_text(json.dumps(host_receipt("build-host")), encoding="utf-8")
            state = root / "state.json"

            # Clean -> exit 0
            clean_snap = root / "clean.json"
            clean_snap.write_text(json.dumps({"now": NOW_ISO, "threads": [thread_row()], "leases": []}), encoding="utf-8")
            rc, out, err = self._run_cli(
                ["--input", str(clean_snap), "--hosts-dir", str(hosts), "--org", str(fleet_org.EXAMPLE), "--state", str(state), "--json", "--check"]
            )
            self.assertEqual(rc, 0, err)
            payload = json.loads(out)
            self.assertEqual(payload["schema"], "siso.fleet-watchdog/1")
            self.assertEqual(payload["status"], "OK")

            # Degraded / healed-needed -> exit 1
            deg_snap = root / "deg.json"
            deg_snap.write_text(
                json.dumps(
                    {
                        "now": NOW_ISO,
                        "ci": {
                            "runs": [
                                ci_run(10, workflow="ci", head_branch="main", created_at="2026-12-29T11:50:00Z"),
                                ci_run(11, workflow="ci", head_branch="main", created_at="2026-12-29T11:55:00Z"),
                            ],
                            "runners": [],
                        },
                    }
                ),
                encoding="utf-8",
            )
            rc, out, _ = self._run_cli(["--input", str(deg_snap), "--org", str(fleet_org.EXAMPLE), "--state", str(state), "--check"])
            self.assertEqual(rc, 1)
            self.assertIn("AUTO-HEAL PLAN:", out)
            self.assertIn("PLANNED (pass --heal to execute)", out)

            # Critical -> exit 2
            crit_snap = root / "crit.json"
            crit_snap.write_text(
                json.dumps({"now": NOW_ISO, "required_hosts": ["build-host", "silent-host"]}),
                encoding="utf-8",
            )
            rc, out, _ = self._run_cli(
                ["--input", str(crit_snap), "--hosts-dir", str(hosts), "--json", "--check"]
            )
            self.assertEqual(rc, 2)
            self.assertEqual(json.loads(out)["status"], "CRITICAL")

            # Invalid input / --live without --repos -> exit 2
            bad_snap = root / "bad.json"
            bad_snap.write_text("{corrupt", encoding="utf-8")
            rc, _, err = self._run_cli(["--input", str(bad_snap), "--check"])
            self.assertEqual(rc, 2)
            self.assertIn("siso-fleet-watchdog:", err)

            rc, _, err = self._run_cli(["--live", "--check"])
            self.assertEqual(rc, 2)
            self.assertIn("--repos", err)

    def test_corrupt_state_file_recovers_and_still_emits_alerts(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "corrupt-state.json"
            state.write_text("{corrupt", encoding="utf-8")
            res = wd.evaluate(
                {"now": NOW_ISO, "host_receipts": {"build-host": host_receipt("build-host", status="CRITICAL")}},
                state_path=state,
            )
            self.assertEqual(len(res["alerts"]["emitted"]), 1)
            self.assertEqual(res["exit_code"], 2)
            self.assertTrue(any("valid_state" in u.get("missing", []) for u in res["unmeasured"]))
            # State file is now rewritten cleanly
            repaired = json.loads(state.read_text(encoding="utf-8"))
            self.assertEqual(repaired["schema"], wd.STATE_SCHEMA)

    def test_live_mode_collects_runs_and_records_runner_403_in_unmeasured(self):
        def fake_run(cmd, **_kwargs):
            endpoint = cmd[2]
            if endpoint.endswith("actions/runs?per_page=50"):
                payload = {
                    "workflow_runs": [
                        {"id": 901, "name": "ci", "head_branch": "main", "event": "push", "status": "in_progress", "created_at": "2026-12-29T11:50:00Z"},
                        {"id": 902, "name": "ci", "head_branch": "main", "event": "push", "status": "queued", "created_at": "2026-12-29T11:55:00Z"},
                    ]
                }
                return mock.Mock(returncode=0, stdout=json.dumps(payload), stderr="")
            if "/jobs?" in endpoint:
                return mock.Mock(returncode=0, stdout=json.dumps({"jobs": []}), stderr="")
            if endpoint.endswith("actions/runners"):
                return mock.Mock(returncode=1, stdout="", stderr="HTTP 403: Must have admin rights")
            raise AssertionError(f"unexpected gh cmd: {cmd}")

        with mock.patch.object(wd.subprocess, "run", side_effect=fake_run):
            res = wd.evaluate(now=NOW, live_repos=["example-org/agent-os"], org_data=EXAMPLE_ORG)
        self.assertEqual(fault_kinds(res), ["superseded_main_runs"])
        self.assertEqual([a["run_id"] for a in res["auto_heal_plan"]], [901])
        self.assertEqual(res["faults"][0]["owner"], "agent-os-library-owner")
        self.assertTrue(any("runners" in u.get("missing", []) for u in res["unmeasured"]))


if __name__ == "__main__":
    unittest.main()
