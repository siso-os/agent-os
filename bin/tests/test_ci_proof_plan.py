"""Tests for observation-mode CI proof planner (`bin/ci-proof-plan.py`)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.machinery
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

BIN = Path(__file__).resolve().parents[1]
REPO = BIN.parent


def _load_planner():
    loader = importlib.machinery.SourceFileLoader("ci_proof_plan", str(BIN / "ci-proof-plan.py"))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(mod)
    return mod


planner = _load_planner()
FIXED_NOW = datetime(2026, 12, 26, 18, 0, 0, tzinfo=timezone.utc)
VOICE_IMG = "macos-15-xcode-16.2-sha256-verified"
FLEET_IMG = "ubuntu-24.04-20261220.1"


class CiProofPlanTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "repo"
        self.root.mkdir()
        self._write(
            ".github/workflows/ci.yml",
            (
                "name: ci\n"
                "jobs:\n"
                "  fleet:\n"
                "    runs-on: ubuntu-24.04\n"
                "    steps:\n"
                "      - uses: actions/setup-python@pin\n"
                "        with:\n"
                "          python-version: '3.12'\n"
                "      - uses: actions/setup-node@pin\n"
                "        with:\n"
                "          node-version: '22'\n"
                "  voice:\n"
                "    runs-on: macos-15\n"
                "    steps:\n"
                "      - run: make -C runtime/voice check\n"
            ),
        )
        self._write("layers.json", '{"schema":"siso.layers/1"}\n')
        self._write("SOURCES.json", '{"sources":[]}\n')
        self._write("bin/ci-proof-plan.py", (BIN / "ci-proof-plan.py").read_text("utf-8"))
        self._write("runtime/voice/Makefile", "swiftc -target $(ARCH)-apple-macosx13.0\n")
        self._write("runtime/voice/Sources/AppName.swift", "let app = 'SISO Voice'\n")
        self._write("runtime/hooks/hooks.manifest.json", '{"hooks":[]}\n')
        self._write("fleet/bin/ci-run", "#!/usr/bin/env python3\nprint('ok')\n")
        self._write("docs/notes.md", "baseline doc\n")
        subprocess.run(["git", "-C", str(self.root), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)

        self.receipt_path = Path(self._tmp.name) / "receipt.json"
        self._write_trusted_receipt()

    def _write(self, rel: str, content: str) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def _write_trusted_receipt(self, patch: dict | None = None) -> dict:
        doc = planner.build_receipt(
            self.root,
            repository="siso-os/agent-os",
            source_trusted=True,
            generated_at="2026-12-26T17:00:00Z",
            voice_image_id=VOICE_IMG,
            fleet_image_id=FLEET_IMG,
        )
        if patch:
            doc.update(patch)
        self.receipt_path.write_text(json.dumps(doc, indent=2), encoding="utf-8")
        return doc

    def _plan(self, **overrides):
        kwargs = {
            "event_name": "pull_request",
            "head_repo": "siso-os/agent-os",
            "base_repo": "siso-os/agent-os",
            "trust_scope": "auto",
            "receipt_path": self.receipt_path,
            "now_utc": FIXED_NOW,
            "voice_image_id": VOICE_IMG,
            "fleet_image_id": FLEET_IMG,
        }
        kwargs.update(overrides)
        return planner.plan_ci_proof(self.root, **kwargs)

    def test_unrelated_edit_with_trusted_receipt_is_observation_only_eligible_hit(self):
        self._write("docs/notes.md", "edited unrelated doc\n")
        plan = self._plan()
        self.assertEqual(plan["schema"], planner.PLAN_SCHEMA)
        self.assertEqual(plan["mode"], "observation")
        self.assertTrue(plan["never_skip"])
        for suite in ("voice", "fleet"):
            row = plan["suites"][suite]
            self.assertEqual(row["decision"], "eligible_verified_hit", row)
            self.assertEqual(row["reason"], "verified_trusted_receipt_match")
            self.assertTrue(row["execute"])
            self.assertTrue(row["observation_only"])
            self.assertTrue(row["receipt_matched"])

    def test_voice_only_edit_forces_voice_must_run_while_fleet_digest_holds(self):
        self._write("runtime/voice/Sources/AppName.swift", "let app = 'SISO Voice v2'\n")
        plan = self._plan()
        self.assertEqual(plan["suites"]["voice"]["decision"], "must_run")
        self.assertEqual(plan["suites"]["voice"]["reason"], "input_digest_changed")
        self.assertTrue(plan["suites"]["voice"]["execute"])
        self.assertEqual(plan["suites"]["fleet"]["decision"], "eligible_verified_hit")
        self.assertTrue(plan["suites"]["fleet"]["execute"])

    def test_shared_workflow_or_config_edit_forces_both_must_run(self):
        for rel, content in (
            (".github/workflows/ci.yml", (self.root / ".github/workflows/ci.yml").read_text() + "# touch\n"),
            ("layers.json", '{"schema":"siso.layers/1","updated":true}\n'),
            ("SOURCES.json", '{"sources":[],"updated":true}\n'),
        ):
            with self.subTest(changed=rel):
                saved = (self.root / rel).read_text("utf-8")
                self._write(rel, content)
                try:
                    plan = self._plan()
                    self.assertEqual(plan["suites"]["voice"]["decision"], "must_run")
                    self.assertEqual(plan["suites"]["voice"]["reason"], "input_digest_changed")
                    self.assertEqual(plan["suites"]["fleet"]["decision"], "must_run")
                    self.assertEqual(plan["suites"]["fleet"]["reason"], "input_digest_changed")
                finally:
                    self._write(rel, saved)

    def test_mismatched_platform_or_toolchain_forces_must_run(self):
        p_voice_os = self._plan(voice_platform="macos-14")
        self.assertEqual(p_voice_os["suites"]["voice"]["decision"], "must_run")
        self.assertEqual(p_voice_os["suites"]["voice"]["reason"], "platform_or_toolchain_mismatch")

        p_voice_tc = self._plan(voice_toolchain="swiftc-macosx14.0;cmd=make -C runtime/voice check")
        self.assertEqual(p_voice_tc["suites"]["voice"]["decision"], "must_run")
        self.assertEqual(p_voice_tc["suites"]["voice"]["reason"], "platform_or_toolchain_mismatch")

        p_fleet_tc = self._plan(fleet_toolchain="python=3.13;node=22;cmd=fleet/bin/ci-run")
        self.assertEqual(p_fleet_tc["suites"]["fleet"]["decision"], "must_run")
        self.assertEqual(p_fleet_tc["suites"]["fleet"]["reason"], "platform_or_toolchain_mismatch")

        p_voice_img = self._plan(voice_image_id="macos-15-xcode-16.3-different")
        self.assertEqual(p_voice_img["suites"]["voice"]["decision"], "must_run")
        self.assertEqual(p_voice_img["suites"]["voice"]["reason"], "platform_or_toolchain_mismatch")

    def test_unverified_macos_image_identity_and_fresh_policy_never_skip_voice(self):
        for bad_img in (None, "", "unknown", "unverified"):
            with self.subTest(voice_image_id=bad_img):
                plan = self._plan(voice_image_id=bad_img)
                self.assertEqual(plan["suites"]["voice"]["decision"], "must_run")
                self.assertEqual(plan["suites"]["voice"]["reason"], "unverified_macos_image_identity")
                self.assertTrue(plan["suites"]["voice"]["execute"])

        for event in ("push", "merge_group"):
            with self.subTest(event=event):
                plan = self._plan(event_name=event)
                self.assertEqual(plan["suites"]["voice"]["decision"], "must_run")
                self.assertEqual(plan["suites"]["voice"]["reason"], "policy_requires_fresh_run")
                self.assertEqual(plan["suites"]["fleet"]["decision"], "must_run")
                self.assertEqual(plan["suites"]["fleet"]["reason"], "policy_requires_fresh_run")

        forced = self._plan(require_fresh=True)
        self.assertEqual(forced["suites"]["voice"]["reason"], "policy_requires_fresh_run")
        self.assertEqual(forced["suites"]["fleet"]["reason"], "policy_requires_fresh_run")

    def test_missing_or_corrupted_receipt_fails_closed(self):
        missing = self._plan(receipt_path=Path(self._tmp.name) / "nope.json")
        self.assertEqual(missing["receipt"]["status"], "missing")
        for suite in ("voice", "fleet"):
            self.assertEqual(missing["suites"][suite]["decision"], "must_run")
            self.assertEqual(missing["suites"][suite]["reason"], "missing_receipt")

        for label, payload in (
            ("truncated_json", "{not-json"),
            ("duplicate_key", '{"schema":"siso.ci-proof-receipt/1","schema":"siso.ci-proof-receipt/1"}'),
            ("wrong_schema", json.dumps({"schema": "other/1", "suites": {}, "generated_at": "2026-12-26T17:00:00Z", "source_trusted": True})),
            ("bad_digest", json.dumps({
                "schema": planner.RECEIPT_SCHEMA,
                "repository": "siso-os/agent-os",
                "source_trusted": True,
                "generated_at": "2026-12-26T17:00:00Z",
                "suites": {
                    "voice": {"verdict": "pass", "platform": "macos-15", "toolchain": "x", "input_digest": "short", "policy_digest": "a" * 64, "combined_digest": "a" * 64},
                    "fleet": {"verdict": "pass", "platform": "ubuntu-24.04", "toolchain": "x", "input_digest": "short", "policy_digest": "a" * 64, "combined_digest": "a" * 64},
                },
            })),
        ):
            with self.subTest(case=label):
                self.receipt_path.write_text(payload, encoding="utf-8")
                plan = self._plan()
                for suite in ("voice", "fleet"):
                    self.assertEqual(plan["suites"][suite]["decision"], "must_run")
                    self.assertEqual(plan["suites"][suite]["reason"], "corrupted_receipt")

        # Expired receipt also fails closed
        old_ts = (FIXED_NOW - timedelta(hours=200)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._write_trusted_receipt({"generated_at": old_ts})
        expired = self._plan()
        self.assertEqual(expired["suites"]["voice"]["reason"], "expired_receipt")
        self.assertEqual(expired["suites"]["fleet"]["reason"], "expired_receipt")

    def test_untrusted_pr_source_and_untrusted_receipt_fail_closed(self):
        fork = self._plan(head_repo="stranger/agent-os", base_repo="siso-os/agent-os")
        self.assertFalse(fork["trust"]["trusted"])
        for suite in ("voice", "fleet"):
            self.assertEqual(fork["suites"][suite]["decision"], "must_run")
            self.assertEqual(fork["suites"][suite]["reason"], "untrusted_source")

        missing_head = self._plan(head_repo="", base_repo="siso-os/agent-os")
        self.assertFalse(missing_head["trust"]["trusted"])
        self.assertEqual(missing_head["suites"]["fleet"]["reason"], "untrusted_source")

        self._write_trusted_receipt({"source_trusted": False})
        untrusted_rec = self._plan()
        self.assertEqual(untrusted_rec["suites"]["voice"]["reason"], "untrusted_source")
        self.assertEqual(untrusted_rec["suites"]["fleet"]["reason"], "untrusted_source")

    def test_cli_runs_against_real_repo_and_never_skips_voice_without_image_id(self):
        out_file = Path(self._tmp.name) / "plan.json"
        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                str(BIN / "ci-proof-plan.py"),
                "--root",
                str(REPO),
                "--event-name",
                "pull_request",
                "--head-repo",
                "siso-os/agent-os",
                "--base-repo",
                "siso-os/agent-os",
                "--out",
                str(out_file),
                "--summary",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("mode=observation, never_skip=true", proc.stdout)
        data = json.loads(out_file.read_text("utf-8"))
        self.assertEqual(data["schema"], planner.PLAN_SCHEMA)
        self.assertEqual(data["suites"]["voice"]["decision"], "must_run")
        self.assertEqual(data["suites"]["voice"]["reason"], "unverified_macos_image_identity")
        self.assertGreater(data["suites"]["voice"]["input_file_count"], 5)
        self.assertGreater(data["suites"]["fleet"]["input_file_count"], 10)


if __name__ == "__main__":
    unittest.main()
