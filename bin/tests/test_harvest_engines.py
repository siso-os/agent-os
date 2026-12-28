"""Unit tests for Wave 3B clean-room Task OS engines:
- work/task-os/trunk_fts.py
- work/task-os/truth_alarms.py
- work/task-os/why_locate.py
- work/task-os/module_scorecard.py
"""
from __future__ import annotations

import datetime as dt
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
TASK_OS = REPO / "work" / "task-os"


def _load_module(filename: str):
    name = f"task_os_{filename.removesuffix('.py')}"
    path = TASK_OS / filename
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    loader.exec_module(mod)
    return mod


trunk_fts = _load_module("trunk_fts.py")
truth_alarms = _load_module("truth_alarms.py")
why_locate = _load_module("why_locate.py")
module_scorecard = _load_module("module_scorecard.py")


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Alice Dev",
        "GIT_AUTHOR_EMAIL": "alice@example.com",
        "GIT_COMMITTER_NAME": "Alice Dev",
        "GIT_COMMITTER_EMAIL": "alice@example.com",
        "GIT_TERMINAL_PROMPT": "0",
        "TZ": "UTC",
    }
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    return proc.stdout.strip()


def _init_git_repo(root: Path, files: dict[str, str], message: str = "init") -> str:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    for rel, content in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", message)
    return _git(root, "rev-parse", "HEAD")


class TrunkFtsTests(unittest.TestCase):
    def test_indexes_head_blobs_and_ignores_dirty_working_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            db = Path(tmp) / "index.sqlite"
            sha1 = _init_git_repo(
                root,
                {
                    "docs/guide.md": "# Deployment Guide\n\nUse atomicblue canary rollouts.\n\n## Recovery\n\nRollback cleanly.\n",
                    "src/router.py": "def route_request(name: str) -> str:\n    return f'atomicblue:{name}'\n",
                },
            )

            # Dirty working tree edits + untracked file must NEVER appear in trunk FTS5
            (root / "docs" / "guide.md").write_text("# Mutated\n\ndirtyworkingtreeonly secretword\n", encoding="utf-8")
            (root / "docs" / "untracked.md").write_text("# Untracked\n\nuntrackedghosttoken\n", encoding="utf-8")

            res_committed = trunk_fts.search(root, db, "atomicblue", ref="HEAD")
            self.assertEqual(res_committed["commitSha"], sha1)
            self.assertFalse(res_committed["cacheHit"])
            self.assertTrue(res_committed["reindexed"])
            self.assertGreaterEqual(res_committed["totalHits"], 2)
            paths = {h["path"] for h in res_committed["hits"]}
            self.assertEqual(paths, {"docs/guide.md", "src/router.py"})

            res_dirty = trunk_fts.search(root, db, "dirtyworkingtreeonly", ref="HEAD")
            self.assertEqual(res_dirty["totalHits"], 0)
            self.assertTrue(res_dirty["cacheHit"])
            self.assertFalse(res_dirty["reindexed"])

            res_untracked = trunk_fts.search(root, db, "untrackedghosttoken", ref="HEAD")
            self.assertEqual(res_untracked["totalHits"], 0)

    def test_fts5_ranking_and_incremental_ref_sha_cache_reuse(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            db = Path(tmp) / "index.sqlite"
            sha1 = _init_git_repo(
                root,
                {
                    "docs/alpha.md": "# Quartz Scheduler\n\nQuartz scheduler handles cron cadence cleanly.\n",
                    "docs/beta.md": "# Notes\n\nOne passing mention of quartz in passing notes.\n",
                },
            )

            first = trunk_fts.search(root, db, "quartz scheduler", ref="HEAD")
            self.assertTrue(first["reindexed"])
            self.assertFalse(first["cacheHit"])
            self.assertEqual(first["hits"][0]["path"], "docs/alpha.md")

            # Second call with same ref SHA must skip read_blobs_batch completely
            with mock.patch.object(trunk_fts, "read_blobs_batch", side_effect=AssertionError("should use cache")):
                second = trunk_fts.search(root, db, "quartz", ref="HEAD")
            self.assertTrue(second["cacheHit"])
            self.assertFalse(second["reindexed"])
            self.assertEqual(second["commitSha"], sha1)
            self.assertEqual(second["hits"][0]["path"], "docs/alpha.md")

            # Committing a new file advances HEAD SHA and invalidates cache
            (root / "docs" / "gamma.md").write_text("# Cobalt Pipeline\n\nCobalt pipeline builds artifacts.\n", encoding="utf-8")
            _git(root, "add", "docs/gamma.md")
            _git(root, "commit", "-q", "-m", "add gamma")
            sha2 = _git(root, "rev-parse", "HEAD")
            self.assertNotEqual(sha1, sha2)

            third = trunk_fts.search(root, db, "cobalt pipeline", ref="HEAD")
            self.assertTrue(third["reindexed"])
            self.assertFalse(third["cacheHit"])
            self.assertEqual(third["commitSha"], sha2)
            self.assertEqual(third["totalHits"], 1)
            self.assertEqual(third["hits"][0]["path"], "docs/gamma.md")


class TruthAlarmsTests(unittest.TestCase):
    FIXED_NOW = dt.datetime(2026, 12, 28, 12, 0, 0, tzinfo=dt.timezone.utc)

    def _clean_repo_files(self, sha_placeholder: str = "PLACEHOLDER_SHA") -> dict[str, str]:
        return {
            "README.md": "# Example Repo\n\nSee [architecture](docs/arch.md) and `src/app.py`.\n",
            "docs/arch.md": "updated: 2026-12-25\n\n# Architecture\n\nCore module lives in `src/app.py`.\n",
            "src/app.py": "def run() -> int:\n    return 0\n",
            "flags.json": json.dumps({"featureFlags": {"new_checkout": True}}, indent=2),
            "tasks.json": json.dumps({
                "tasks": [
                    {
                        "id": "TASK-1",
                        "title": "Ship new checkout",
                        "status": "done",
                        "commit": sha_placeholder,
                        "flag": "new_checkout",
                    },
                    {
                        "id": "TASK-2",
                        "title": "Add metrics exporter",
                        "status": "in_progress",
                        "owner": "alice",
                        "lastActivityAt": "2026-12-28T06:00:00Z",
                    },
                ]
            }, indent=2),
            "falsified-dead-ends.json": json.dumps({
                "falsifiedDeadEnds": [
                    {
                        "id": "DE-1",
                        "tried": "busy-loop polling every 100ms",
                        "why": "exhausts rate limits and CPU",
                        "instead": "use webhook push events",
                        "keywords": ["busy-loop", "polling"],
                    }
                ]
            }, indent=2),
        }

    def _make_clean_repo(self, root: Path) -> str:
        # Commit initial files, then update tasks.json with a real commit SHA
        sha = _init_git_repo(root, self._clean_repo_files("0000000"))
        tasks_path = root / "tasks.json"
        tasks_path.write_text(tasks_path.read_text(encoding="utf-8").replace("0000000", sha), encoding="utf-8")
        _git(root, "add", "tasks.json")
        _git(root, "commit", "-q", "-m", "record real commit receipt")
        return sha

    def test_clean_repo_passes_with_zero_alarms(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            self._make_clean_repo(root)
            report = truth_alarms.scan_repo(root, now=self.FIXED_NOW)
            self.assertTrue(report["clean"], report)
            self.assertEqual(report["totalAlerts"], 0)
            self.assertEqual(report["checkedAlarms"], 7)

    def test_alarm_1_dead_path_citation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            self._make_clean_repo(root)
            (root / "docs" / "arch.md").write_text(
                "updated: 2026-12-25\n\nSee `src/missing_module.py` and `src/app.py`.\n",
                encoding="utf-8",
            )
            report = truth_alarms.scan_repo(root, now=self.FIXED_NOW)
            self.assertEqual(set(report["counts"]), {"DEAD_PATH_CITATION"})
            self.assertEqual(report["alerts"][0]["detail"]["citedPath"], "src/missing_module.py")

    def test_alarm_2_stale_and_unreferenced_doc(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            self._make_clean_repo(root)
            orphan = root / "docs" / "forgotten.md"
            orphan.write_text("updated: 2026-01-10\n\n# Forgotten Spec\n", encoding="utf-8")
            report = truth_alarms.scan_repo(root, now=self.FIXED_NOW)
            self.assertEqual(set(report["counts"]), {"STALE_OR_UNREFERENCED_DOC"})
            self.assertEqual(report["alerts"][0]["ref"], "docs/forgotten.md")
            self.assertEqual(report["alerts"][0]["reasons"], ["stale", "unreferenced"])

    def test_alarm_3_claimed_done_no_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            self._make_clean_repo(root)
            data = json.loads((root / "tasks.json").read_text(encoding="utf-8"))
            data["tasks"].append({"id": "TASK-3", "title": "Claimed done without proof", "status": "done"})
            (root / "tasks.json").write_text(json.dumps(data, indent=2), encoding="utf-8")
            report = truth_alarms.scan_repo(root, now=self.FIXED_NOW)
            self.assertEqual(set(report["counts"]), {"CLAIMED_DONE_NO_RECEIPT"})
            self.assertEqual(report["alerts"][0]["ref"], "TASK-3")

    def test_alarm_4_flag_off_hidden_done(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            self._make_clean_repo(root)
            (root / "flags.json").write_text(json.dumps({"featureFlags": {"new_checkout": False}}), encoding="utf-8")
            report = truth_alarms.scan_repo(root, now=self.FIXED_NOW)
            self.assertEqual(set(report["counts"]), {"FLAG_OFF_HIDDEN_DONE"})
            self.assertEqual(report["alerts"][0]["ref"], "TASK-1:new_checkout")

    def test_alarm_5_conflicting_status_across_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            self._make_clean_repo(root)
            (root / "STATUS.md").write_text(
                "| TASK-1 | blocked | alice | waiting on signoff |\n",
                encoding="utf-8",
            )
            report = truth_alarms.scan_repo(root, now=self.FIXED_NOW)
            self.assertEqual(set(report["counts"]), {"CONFLICTING_STATUS"})
            self.assertEqual(report["alerts"][0]["ref"], "TASK-1")

    def test_alarm_6_orphaned_active_work(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            self._make_clean_repo(root)
            data = json.loads((root / "tasks.json").read_text(encoding="utf-8"))
            data["tasks"].append({
                "id": "TASK-6",
                "title": "Stuck migration",
                "status": "in_progress",
                "owner": "",
                "lastActivityAt": "2026-12-20T00:00:00Z",
                "leaseExpired": True,
            })
            (root / "tasks.json").write_text(json.dumps(data, indent=2), encoding="utf-8")
            report = truth_alarms.scan_repo(root, now=self.FIXED_NOW)
            self.assertEqual(set(report["counts"]), {"ORPHANED_ACTIVE_WORK"})
            self.assertEqual(report["alerts"][0]["reasons"], ["expired-lease", "no-owner", "stale-activity"])

    def test_alarm_7_falsified_dead_end_reattempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            self._make_clean_repo(root)
            data = json.loads((root / "tasks.json").read_text(encoding="utf-8"))
            data["tasks"].append({
                "id": "TASK-7",
                "title": "Try busy-loop polling for status updates",
                "status": "open",
            })
            (root / "tasks.json").write_text(json.dumps(data, indent=2), encoding="utf-8")
            report = truth_alarms.scan_repo(root, now=self.FIXED_NOW)
            self.assertEqual(set(report["counts"]), {"FALSIFIED_DEAD_END_REATTEMPT"})
            self.assertEqual(report["alerts"][0]["severity"], "critical")
            self.assertEqual(report["alerts"][0]["ref"], "TASK-7->DE-1")


class WhyLocateTests(unittest.TestCase):
    def _custom_rules(self) -> tuple:
        return (
            why_locate.FailureRule(
                id="host_memory_pressure",
                hop="host",
                caused_by=(),
                suspects=(
                    why_locate.Suspect(
                        file="src/limits.py",
                        anchor="MEMORY_HIGH_MB = 2048",
                        why="controls worker memory ceiling",
                    ),
                ),
                fix=why_locate.Fix(run="free -m", next_step="Raise MEMORY_HIGH_MB."),
                find=why_locate._match_host_memory,
            ),
            why_locate.FailureRule(
                id="worker_queue_stall",
                hop="worker",
                caused_by=("host_memory_pressure",),
                suspects=(
                    why_locate.Suspect(
                        file="src/worker.py",
                        anchor="STALL_MS = 5000",
                        why="worker heartbeat timeout",
                    ),
                ),
                fix=why_locate.Fix(run="ps -ef", next_step="Restart worker."),
                find=why_locate._match_worker_stall,
            ),
            why_locate.FailureRule(
                id="gateway_upstream_timeout",
                hop="gateway",
                caused_by=("worker_queue_stall", "host_memory_pressure"),
                suspects=(
                    why_locate.Suspect(
                        file="src/gateway.py",
                        anchor="UPSTREAM_TIMEOUT = 10",
                        why="gateway proxy timeout",
                    ),
                ),
                fix=why_locate.Fix(run="curl -i http://127.0.0.1/health", next_step="Inspect worker."),
                find=why_locate._match_gateway_timeout,
            ),
        )

    def _write_synthetic_repo(self, root: Path) -> None:
        (root / "src").mkdir(parents=True, exist_ok=True)
        (root / "src" / "limits.py").write_text(
            "# header\n# comment\nMEMORY_HIGH_MB = 2048\n",
            encoding="utf-8",
        )
        (root / "src" / "worker.py").write_text("STALL_MS = 5000\n", encoding="utf-8")
        (root / "src" / "gateway.py").write_text("UPSTREAM_TIMEOUT = 10\n", encoding="utf-8")

    def test_separates_root_cause_from_cascade_and_resolves_live_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            self._write_synthetic_repo(root)
            bundle = {
                "signals": [
                    {"at": "2026-12-28T10:00:00Z", "hop": "host", "kind": "memory", "stallPct": 42},
                    {"at": "2026-12-28T10:00:15Z", "hop": "worker", "kind": "heartbeat", "stallMs": 8500},
                    {"at": "2026-12-28T10:00:20Z", "hop": "gateway", "kind": "http", "status": 504},
                ]
            }
            res = why_locate.answer(bundle, root, rules=self._custom_rules())
            self.assertEqual(res["verdict"], "explained")
            self.assertEqual(res["failure"], "host_memory_pressure")
            self.assertEqual(res["hop"], "host")
            self.assertEqual(res["hopsThatSaid"], 3)
            self.assertEqual(res["where"][0]["at"], "src/limits.py:3")

            cascades = {row["failure"]: row["followedFrom"] for row in res["also"]}
            self.assertEqual(cascades["worker_queue_stall"], "host_memory_pressure")
            self.assertEqual(cascades["gateway_upstream_timeout"], "host_memory_pressure")

            # Moving anchor line down dynamically resolves the new live line number
            (root / "src" / "limits.py").write_text(
                "# line 1\n# line 2\n# line 3\n# line 4\nMEMORY_HIGH_MB = 2048\n",
                encoding="utf-8",
            )
            moved = why_locate.answer(bundle, root, rules=self._custom_rules())
            self.assertEqual(moved["where"][0]["at"], "src/limits.py:5")

    def test_locate_throws_drift_error_when_anchor_line_deleted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            self._write_synthetic_repo(root)
            (root / "src" / "limits.py").write_text("# anchor deleted completely\n", encoding="utf-8")
            bundle = {
                "signals": [
                    {"at": "2026-12-28T10:00:00Z", "hop": "host", "kind": "memory", "stallPct": 55},
                ]
            }
            with self.assertRaises(why_locate.DriftError):
                why_locate.answer(bundle, root, rules=self._custom_rules())

    def test_returns_unknown_on_quiet_or_empty_bundle(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            self._write_synthetic_repo(root)
            quiet = {
                "signals": [
                    {"at": "2026-12-28T10:00:00Z", "hop": "host", "kind": "memory", "stallPct": 2},
                    {"at": "2026-12-28T10:00:05Z", "hop": "worker", "kind": "heartbeat", "stallMs": 120},
                ]
            }
            res = why_locate.answer(quiet, root, rules=self._custom_rules())
            self.assertEqual(res["verdict"], "unknown")
            self.assertEqual(res["where"], [])
            self.assertIn("gateway", res["silentHops"])

            empty = why_locate.answer({"signals": []}, root, rules=self._custom_rules())
            self.assertEqual(empty["verdict"], "unknown")
            self.assertIn("host", empty["silentHops"])

    def test_invariant_under_shuffled_input_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            self._write_synthetic_repo(root)
            signals = [
                {"at": "2026-12-28T10:00:00Z", "hop": "host", "kind": "memory", "stallPct": 35},
                {"at": "2026-12-28T10:00:05Z", "hop": "host", "kind": "memory", "stallPct": 50},
                {"at": "2026-12-28T10:00:12Z", "hop": "worker", "kind": "heartbeat", "stallMs": 7200},
                {"at": "2026-12-28T10:00:18Z", "hop": "gateway", "kind": "http", "status": 502},
                {"at": "2026-12-28T10:00:25Z", "hop": "client", "kind": "request", "failed": 4},
            ]
            baseline = why_locate.answer({"signals": list(signals)}, root, rules=self._custom_rules())
            rng = random.Random(42)
            for _ in range(10):
                shuffled = list(signals)
                rng.shuffle(shuffled)
                got = why_locate.answer({"signals": shuffled}, root, rules=self._custom_rules())
                self.assertEqual(got, baseline)


class ModuleScorecardTests(unittest.TestCase):
    def test_grades_clean_vs_bloated_untested_modules_deterministically(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            # Clean backend module: lean files, high test ratio, zero escapes, real artifacts
            clean = root / "services" / "billing"
            (clean / "src").mkdir(parents=True)
            (clean / "tests").mkdir(parents=True)
            (clean / "fixtures").mkdir(parents=True)
            (clean / "README.md").write_text("# Billing Service\n", encoding="utf-8")
            (clean / "schema.json").write_text('{"type":"object"}\n', encoding="utf-8")
            (clean / "fixtures" / "invoice.json").write_text('{"id":"inv-1"}\n', encoding="utf-8")
            (clean / "src" / "ledger.py").write_text(
                "def total(amounts: list[int]) -> int:\n    return sum(amounts)\n",
                encoding="utf-8",
            )
            (clean / "tests" / "test_ledger_contract.py").write_text(
                "def test_smoke_total():\n    assert 1 + 1 == 2\n",
                encoding="utf-8",
            )

            # Bloated, untested, escape-heavy frontend module
            bloated = root / "web" / "dashboard"
            (bloated / "src").mkdir(parents=True)
            giant_lines = ["export const x: any = 1; // @ts-ignore"] * 5 + ["const v = 1;"] * 650
            (bloated / "src" / "GiantPage.tsx").write_text("\n".join(giant_lines) + "\n", encoding="utf-8")

            specs = [
                module_scorecard.ModuleSpec(name="billing", path="services/billing", archetype="backend"),
                module_scorecard.ModuleSpec(name="dashboard", path="web/dashboard", archetype="frontend"),
            ]
            report1 = module_scorecard.grade_repo(root, specs, min_score=70.0)
            report2 = module_scorecard.grade_repo(root, specs, min_score=70.0)
            self.assertEqual(report1, report2)

            by_name = {m["name"]: m for m in report1["modules"]}
            self.assertGreaterEqual(by_name["billing"]["score"], 95.0)
            self.assertEqual(by_name["billing"]["grade"], "A")
            self.assertEqual(by_name["billing"]["metrics"]["escapeCount"], 0)

            self.assertLess(by_name["dashboard"]["score"], 30.0)
            self.assertEqual(by_name["dashboard"]["grade"], "F")
            self.assertGreater(by_name["dashboard"]["metrics"]["escapeCount"], 0)
            self.assertTrue(by_name["dashboard"]["metrics"]["oversizedFiles"])
            self.assertFalse(report1["summary"]["passed"])

            md = module_scorecard.render_markdown(report1)
            self.assertIn("# Module Scorecard", md)
            self.assertIn("`billing`", md)
            self.assertIn("`dashboard`", md)

    def test_shared_and_infra_archetypes_and_cli_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            shared = root / "packages" / "shared"
            (shared / "tests").mkdir(parents=True)
            (shared / "README.md").write_text("# Shared\n", encoding="utf-8")
            (shared / "schema.json").write_text("{}\n", encoding="utf-8")
            (shared / "golden.json").write_text("{}\n", encoding="utf-8")
            (shared / "core.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
            (shared / "tests" / "test_core.py").write_text("def test_add():\n    assert 1 + 1 == 2\n", encoding="utf-8")

            infra = root / "ops" / "infra"
            infra.mkdir(parents=True)
            (infra / "deploy.sh").write_text("#!/bin/sh\nset +e\ncurl -s example.com || true\n", encoding="utf-8")

            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(TASK_OS / "module_scorecard.py"),
                    "--repo",
                    str(root),
                    "--module",
                    "packages/shared:shared",
                    "--module",
                    "ops/infra:infra",
                    "--format",
                    "json",
                    "--check",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 1)
            parsed = json.loads(proc.stdout)
            by_name = {m["name"]: m for m in parsed["modules"]}
            self.assertEqual(by_name["shared"]["archetype"], "shared")
            self.assertEqual(by_name["shared"]["grade"], "A")
            self.assertEqual(by_name["infra"]["archetype"], "infra")
            self.assertGreaterEqual(by_name["infra"]["metrics"]["escapeCount"], 2)


class CliSmokeTests(unittest.TestCase):
    def test_why_locate_and_truth_alarms_cli_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle_path = Path(tmp) / "quiet.json"
            bundle_path.write_text(json.dumps({"signals": []}), encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, "-B", str(TASK_OS / "why_locate.py"), "--bundle", str(bundle_path), "--repo", str(REPO), "--json"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 3)
            self.assertEqual(json.loads(proc.stdout)["verdict"], "unknown")

            root = Path(tmp) / "repo"
            _init_git_repo(
                root,
                {
                    "README.md": "# Repo\n",
                    "tasks.json": json.dumps({"tasks": [{"id": "TASK-9", "status": "done", "commit": "deadbeef1234"}]}),
                },
            )
            proc2 = subprocess.run(
                [sys.executable, "-B", str(TASK_OS / "truth_alarms.py"), "--repo", str(root), "--json", "--check"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc2.returncode, 1)
            rep = json.loads(proc2.stdout)
            self.assertIn("CLAIMED_DONE_NO_RECEIPT", rep["counts"])
            self.assertEqual(rep["alerts"][0]["reasons"], ["unverified-commit"])

            db = Path(tmp) / "cli.sqlite"
            proc3 = subprocess.run(
                [sys.executable, "-B", str(TASK_OS / "trunk_fts.py"), "search", "Repo", "--repo", str(root), "--db", str(db), "--ref", "HEAD", "--json"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc3.returncode, 0, proc3.stderr)
            self.assertGreaterEqual(json.loads(proc3.stdout)["totalHits"], 1)


if __name__ == "__main__":
    unittest.main()
