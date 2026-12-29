"""Tests for observation-mode CI proof planner (`bin/ci-proof-plan.py`)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.machinery
import importlib.util
import json
import os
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
HEAD_SHA = "1" * 40
OTHER_HEAD_SHA = "2" * 40
TREE_SHA = "3" * 40
OTHER_TREE_SHA = "4" * 40
HMAC_KEY = "test-ci-proof-receipt-signing-key-not-secret"
OTHER_HMAC_KEY = "wrong-ci-proof-receipt-signing-key-not-secret"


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

    def _write_trusted_receipt(self, patch: dict | None = None, *, head_sha: str | None = HEAD_SHA, tree_sha: str | None = TREE_SHA, hmac_key: str | None = None) -> dict:
        doc = planner.build_receipt(
            self.root,
            repository="siso-os/agent-os",
            source_trusted=True,
            generated_at="2026-12-26T17:00:00Z",
            head_sha=head_sha,
            tree_sha=tree_sha,
            voice_image_id=VOICE_IMG,
            fleet_image_id=FLEET_IMG,
            hmac_key=hmac_key,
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
            "head_sha": HEAD_SHA,
            "tree_sha": TREE_SHA,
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
            env={"PATH": os.environ.get("PATH", "")},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("mode=observation, never_skip=true", proc.stdout)
        data = json.loads(out_file.read_text("utf-8"))
        self.assertEqual(data["schema"], planner.PLAN_SCHEMA)
        self.assertEqual(data["suites"]["voice"]["decision"], "must_run")
        self.assertEqual(data["suites"]["voice"]["reason"], "unverified_macos_image_identity")
        self.assertGreater(data["suites"]["voice"]["input_file_count"], 5)
        self.assertGreater(data["suites"]["fleet"]["input_file_count"], 10)

    def test_trusted_mode_reuses_sha_workflow_and_hmac_verified_receipt(self):
        self._write_trusted_receipt(hmac_key=HMAC_KEY)
        for event in ("pull_request", "merge_group", "push"):
            with self.subTest(event=event):
                plan = self._plan(
                    mode="trusted",
                    event_name=event,
                    hmac_key=HMAC_KEY,
                    require_signature=True,
                )
                self.assertEqual(plan["mode"], "trusted")
                self.assertFalse(plan["never_skip"])
                self.assertEqual(plan["bindings"]["head_sha"], HEAD_SHA)
                self.assertEqual(plan["bindings"]["tree_sha"], TREE_SHA)
                self.assertTrue(plan["bindings"]["signature_checked"])
                self.assertEqual(plan["bindings"]["signature_status"], "verified")
                for suite in ("voice", "fleet"):
                    row = plan["suites"][suite]
                    self.assertEqual(row["decision"], "reuse_verified_receipt")
                    self.assertEqual(row["reason"], "verified_trusted_receipt_reuse")
                    self.assertFalse(row["execute"])
                    self.assertFalse(row["observation_only"])
                    self.assertTrue(row["receipt_matched"])

    def test_trusted_mode_fails_closed_on_sha_tree_workflow_digest_and_signature_mismatches(self):
        # Head SHA mismatch
        self._write_trusted_receipt(hmac_key=HMAC_KEY)
        bad_head = self._plan(mode="trusted", head_sha=OTHER_HEAD_SHA, hmac_key=HMAC_KEY)
        for suite in ("voice", "fleet"):
            self.assertEqual(bad_head["suites"][suite]["decision"], "must_run")
            self.assertTrue(bad_head["suites"][suite]["execute"])
            self.assertEqual(bad_head["suites"][suite]["reason"], "head_sha_mismatch")

        # Tree SHA mismatch
        bad_tree = self._plan(mode="trusted", tree_sha=OTHER_TREE_SHA, hmac_key=HMAC_KEY)
        for suite in ("voice", "fleet"):
            self.assertEqual(bad_tree["suites"][suite]["decision"], "must_run")
            self.assertEqual(bad_tree["suites"][suite]["reason"], "tree_sha_mismatch")

        # Missing head SHA in receipt
        no_head = self._write_trusted_receipt(head_sha=None)
        no_head["head_sha"] = None
        no_head["receipt_digest"] = planner.compute_receipt_digest(no_head)
        self.receipt_path.write_text(json.dumps(no_head), encoding="utf-8")
        missing_head_plan = self._plan(mode="trusted")
        for suite in ("voice", "fleet"):
            self.assertEqual(missing_head_plan["suites"][suite]["decision"], "must_run")
            self.assertEqual(missing_head_plan["suites"][suite]["reason"], "missing_head_sha")

        # Missing workflow_digest in trusted mode
        no_wf = self._write_trusted_receipt()
        no_wf["workflow_digest"] = None
        no_wf["receipt_digest"] = planner.compute_receipt_digest(no_wf)
        self.receipt_path.write_text(json.dumps(no_wf), encoding="utf-8")
        missing_wf_plan = self._plan(mode="trusted")
        for suite in ("voice", "fleet"):
            self.assertEqual(missing_wf_plan["suites"][suite]["decision"], "must_run")
            self.assertEqual(missing_wf_plan["suites"][suite]["reason"], "workflow_digest_mismatch")

        # Tampered receipt digest
        tampered = self._write_trusted_receipt()
        tampered["generated_at"] = "2026-12-26T17:01:00Z"
        self.receipt_path.write_text(json.dumps(tampered), encoding="utf-8")
        tampered_plan = self._plan(mode="trusted")
        for suite in ("voice", "fleet"):
            self.assertEqual(tampered_plan["suites"][suite]["decision"], "must_run")
            self.assertEqual(tampered_plan["suites"][suite]["reason"], "receipt_digest_mismatch")

        # Wrong HMAC key
        self._write_trusted_receipt(hmac_key=HMAC_KEY)
        wrong_key = self._plan(mode="trusted", hmac_key=OTHER_HMAC_KEY, require_signature=True)
        for suite in ("voice", "fleet"):
            self.assertEqual(wrong_key["suites"][suite]["decision"], "must_run")
            self.assertEqual(wrong_key["suites"][suite]["reason"], "invalid_signature")

        # Signed receipt without supplying key in trusted mode fails closed
        no_key = self._plan(mode="trusted")
        for suite in ("voice", "fleet"):
            self.assertEqual(no_key["suites"][suite]["decision"], "must_run")
            self.assertEqual(no_key["suites"][suite]["reason"], "missing_signing_key")

        # Unsigned receipt when --require-signature is set fails closed
        self._write_trusted_receipt(hmac_key=None)
        unsigned_req = self._plan(mode="trusted", hmac_key=HMAC_KEY, require_signature=True)
        for suite in ("voice", "fleet"):
            self.assertEqual(unsigned_req["suites"][suite]["decision"], "must_run")
            self.assertEqual(unsigned_req["suites"][suite]["reason"], "missing_signature")

        # Key ID mismatch
        self._write_trusted_receipt(hmac_key=HMAC_KEY)
        wrong_kid = self._plan(mode="trusted", hmac_key=HMAC_KEY, hmac_key_id="rotated-k2")
        for suite in ("voice", "fleet"):
            self.assertEqual(wrong_kid["suites"][suite]["decision"], "must_run")
            self.assertEqual(wrong_kid["suites"][suite]["reason"], "invalid_signature")

        # Input edit after signing invalidates both suites or affected suite
        self._write_trusted_receipt(hmac_key=HMAC_KEY)
        self._write("runtime/voice/Sources/AppName.swift", "let app = 'SISO Voice v3'\n")
        voice_dirty = self._plan(mode="trusted", hmac_key=HMAC_KEY, require_signature=True)
        self.assertEqual(voice_dirty["suites"]["voice"]["decision"], "must_run")
        self.assertEqual(voice_dirty["suites"]["voice"]["reason"], "input_digest_changed")
        self.assertEqual(voice_dirty["suites"]["fleet"]["decision"], "reuse_verified_receipt")

        # Workflow edit invalidates workflow_digest and input_digest
        wf_saved = (self.root / ".github/workflows/ci.yml").read_text("utf-8")
        self._write(".github/workflows/ci.yml", wf_saved + "# mutated\n")
        wf_dirty = self._plan(mode="trusted", hmac_key=HMAC_KEY, require_signature=True)
        self.assertEqual(wf_dirty["suites"]["voice"]["decision"], "must_run")
        self.assertEqual(wf_dirty["suites"]["fleet"]["decision"], "must_run")

    def test_cli_emit_and_verify_receipt_exit_codes(self):
        receipt_out = Path(self._tmp.name) / "signed-receipt.json"
        clean_base_env = {"PATH": os.environ.get("PATH", "")}
        env = {**clean_base_env, "TEST_CI_HMAC_KEY": HMAC_KEY}
        no_key_env = dict(clean_base_env)
        emit = subprocess.run(
            [
                sys.executable,
                "-B",
                str(BIN / "ci-proof-plan.py"),
                "--root",
                str(self.root),
                "--emit-receipt",
                "--head-sha",
                HEAD_SHA,
                "--tree-sha",
                TREE_SHA,
                "--base-repo",
                "siso-os/agent-os",
                "--voice-image-id",
                VOICE_IMG,
                "--fleet-image-id",
                FLEET_IMG,
                "--hmac-key-env",
                "TEST_CI_HMAC_KEY",
                "--hmac-key-id",
                "k1",
                "--out",
                str(receipt_out),
            ],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(emit.returncode, 0, emit.stderr)

        verify_ok = subprocess.run(
            [
                sys.executable,
                "-B",
                str(BIN / "ci-proof-plan.py"),
                "--root",
                str(self.root),
                "--verify-receipt",
                str(receipt_out),
                "--event-name",
                "merge_group",
                "--head-sha",
                HEAD_SHA,
                "--tree-sha",
                TREE_SHA,
                "--base-repo",
                "siso-os/agent-os",
                "--voice-image-id",
                VOICE_IMG,
                "--fleet-image-id",
                FLEET_IMG,
                "--hmac-key-env",
                "TEST_CI_HMAC_KEY",
                "--hmac-key-id",
                "k1",
                "--require-signature",
                "--summary",
            ],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(verify_ok.returncode, 0, verify_ok.stderr + verify_ok.stdout)
        self.assertIn("mode=trusted, never_skip=false", verify_ok.stdout)
        self.assertIn("decision=reuse_verified_receipt execute=false", verify_ok.stdout)

        # Wrong HEAD SHA must exit 1 (fail closed)
        verify_bad_sha = subprocess.run(
            [
                sys.executable,
                "-B",
                str(BIN / "ci-proof-plan.py"),
                "--root",
                str(self.root),
                "--verify-receipt",
                str(receipt_out),
                "--event-name",
                "merge_group",
                "--head-sha",
                OTHER_HEAD_SHA,
                "--tree-sha",
                TREE_SHA,
                "--base-repo",
                "siso-os/agent-os",
                "--voice-image-id",
                VOICE_IMG,
                "--fleet-image-id",
                FLEET_IMG,
                "--hmac-key-env",
                "TEST_CI_HMAC_KEY",
                "--hmac-key-id",
                "k1",
                "--require-signature",
            ],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(verify_bad_sha.returncode, 1)
        bad_plan = json.loads(verify_bad_sha.stdout)
        self.assertEqual(bad_plan["suites"]["voice"]["reason"], "head_sha_mismatch")
        self.assertEqual(bad_plan["suites"]["fleet"]["reason"], "head_sha_mismatch")

        # Missing env var must fail closed (never emit or verify unsigned silently)
        verify_no_env = subprocess.run(
            [
                sys.executable,
                "-B",
                str(BIN / "ci-proof-plan.py"),
                "--root",
                str(self.root),
                "--verify-receipt",
                str(receipt_out),
                "--event-name",
                "merge_group",
                "--head-sha",
                HEAD_SHA,
                "--tree-sha",
                TREE_SHA,
                "--base-repo",
                "siso-os/agent-os",
                "--hmac-key-env",
                "UNSET_KEY_NAME",
                "--require-signature",
                "--voice-image-id",
                VOICE_IMG,
                "--fleet-image-id",
                FLEET_IMG,
            ],
            capture_output=True,
            text=True,
            env=no_key_env,
        )
        self.assertEqual(verify_no_env.returncode, 1)
        no_env_plan = json.loads(verify_no_env.stdout)
        self.assertEqual(no_env_plan["suites"]["voice"]["reason"], "missing_signing_key")
        self.assertEqual(no_env_plan["suites"]["fleet"]["reason"], "missing_signing_key")


class VoiceGateTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.workflow = self.root / ".github/workflows/ci.yml"
        self.workflow.parent.mkdir(parents=True)
        self.original = (REPO / ".github/workflows/ci.yml").read_bytes()
        self.workflow.write_bytes(self.original)
        self.git("init", "-q")
        self.base = self.commit()

    def git(self, *args):
        return subprocess.check_output(["git", "-c", "user.name=test", "-c", "user.email=test",
                                        "-c", "commit.gpgsign=false", *args], cwd=self.root).decode().strip()

    def commit(self):
        self.git("add", ".")
        self.git("commit", "-qm", "fixture")
        return self.git("rev-parse", "HEAD")

    def gate(self, base):
        return subprocess.check_output([sys.executable, BIN / "voice-gate.py", base],
                                       cwd=self.root, text=True).strip()

    def test_only_the_reusable_workflow_pin_changed(self):
        pin = b"ci-fast.yml@"
        self.assertIn(pin, self.original)
        start = self.original.index(pin) + len(pin)
        old = self.original[start:start + 40]
        self.workflow.write_bytes(self.original.replace(old, b"f" * 40))
        self.commit()
        self.assertEqual(self.gate(self.base), "voice=no")

    def test_edits_that_cannot_reach_the_voice_job_do_not_start_a_mac(self):
        for before, after in [(b"merge_group:", b"workflow_dispatch:"), (b"contents: read", b"contents: write"),
                              (b"cancel-in-progress: ", b"cancel-in-progress: true # "),
                              (b"python3 bin/check-repo.py", b"true")]:
            with self.subTest(before=before):
                self.assertIn(before, self.original)
                self.workflow.write_bytes(self.original.replace(before, after, 1))
                self.commit()
                self.assertEqual(self.gate(self.base), "voice=no")
        for rel in ("layers.json", "SOURCES.json", "README.md"):
            (self.root / rel).write_text("changed")
        self.commit()
        self.assertEqual(self.gate(self.base), "voice=no")

    def test_voice_jobs_globals_and_ambiguous_blocks_require_voice(self):
        for before, after in [(b"make -C runtime/voice check", b"make -C runtime/voice build"),
                              (b"voice-touched:", b"voice-touched: # edit"),
                              (b"TZ: UTC", b"TZ: GMT"), (b"\njobs:", b"\ndefaults:\n  run:\n    shell: sh\njobs:"),
                              (b"runs-on: macos-15-intel", b"runs-on: macos-15"),
                              (b"\n  voice:", b"\n  renamed:"), (b"\n  voice:", b"\n  voice:\n  voice:"),
                              (b"\n  voice:", b"\n   voice:")]:
            with self.subTest(before=before, after=after):
                self.assertIn(before, self.original)
                self.workflow.write_bytes(self.original.replace(before, after, 1))
                self.commit()
                self.assertEqual(self.gate(self.base), "voice=yes")

    def test_direct_inputs_require_voice(self):
        for rel in ("runtime/voice/main.swift", "bin/voice-gate.py"):
            with self.subTest(rel=rel):
                path = self.root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("changed")
                head = self.commit()
                self.assertEqual(self.gate(self.base), "voice=yes")
                self.base = head

    def test_missing_or_invalid_base_requires_voice(self):
        for base in ("", "no-such-base", "0" * 40):
            self.assertEqual(self.gate(base), "voice=yes")


if __name__ == "__main__":
    unittest.main()
