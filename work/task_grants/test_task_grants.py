"""Planted-attack & clean-flow tests for work/task_grants (`siso.task-grant/1`)."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from work.task_grants import (
    GRANT_SCHEMA,
    MAX_TTL_SECONDS,
    VERIFY_RECEIPT_SCHEMA,
    GrantPolicyError,
    issue_grant,
    match_path_glob,
    verify_action,
)
from work.task_grants.grants import _compute_mac

REPO_ROOT = Path(__file__).resolve().parents[2]
TEST_KEY = "unit-test-task-grant-hmac-key-01"
OTHER_KEY = "unit-test-task-grant-hmac-key-99"
ISSUED_ISO = "2026-12-29T22:00:00Z"
NOW_VALID_ISO = "2026-12-29T22:10:00Z"
EXPIRES_ISO = "2026-12-29T22:30:00Z"
AFTER_EXPIRY_ISO = "2026-12-29T22:30:01Z"
BEFORE_ISSUE_ISO = "2026-12-29T21:59:59Z"


def _sample_grant(**overrides) -> dict:
    params = dict(
        task_id="wave6-4-taint-grants",
        agent_role="code-builder",
        house="siso",
        allowed_repos=["siso-os/agent-os"],
        allowed_path_globs=["work/task_grants/**", "SOURCES.json"],
        allowed_actions=["read_file", "write_file", "run_tests"],
        forbidden_houses=["acme", "north-star"],
        spend_cap_cents=100,
        issued_at=ISSUED_ISO,
        expires_at=EXPIRES_ISO,
        signing_key=TEST_KEY,
    )
    params.update(overrides)
    return issue_grant(**params)


class TestTaskGrantsSecurityAndFlows(unittest.TestCase):
    def test_clean_scoped_grant_allows_valid_action(self) -> None:
        """Clean in-scope action passes all 9 checks with exit_code 0."""
        grant = _sample_grant()
        self.assertEqual(grant["schema"], GRANT_SCHEMA)
        action = {
            "action": "write_file",
            "repo": "siso-os/agent-os",
            "path": "work/task_grants/grants.py",
            "house": "siso",
            "spend_cents": 25,
            "spent_so_far_cents": 50,
        }
        receipt = verify_action(grant, action, TEST_KEY, NOW_VALID_ISO)
        self.assertEqual(receipt["schema"], VERIFY_RECEIPT_SCHEMA)
        self.assertEqual(receipt["verdict"], "ALLOW")
        self.assertTrue(receipt["allowed"])
        self.assertEqual(receipt["exit_code"], 0)
        self.assertEqual(receipt["reasons"], [])
        self.assertTrue(all(receipt["checks"].values()))

    def test_expired_grant_rejected(self) -> None:
        """Planted attack: using a grant at or past expires_at is rejected."""
        grant = _sample_grant()
        action = {"action": "read_file", "repo": "siso-os/agent-os", "path": "SOURCES.json"}
        for ts in (EXPIRES_ISO, AFTER_EXPIRY_ISO):
            with self.subTest(now=ts):
                receipt = verify_action(grant, action, TEST_KEY, ts)
                self.assertEqual(receipt["verdict"], "DENY")
                self.assertIn("grant_expired", receipt["reasons"])

    def test_not_yet_valid_and_excessive_ttl_rejected(self) -> None:
        """Future-dated grant fails closed; issuing TTL > MAX_TTL_SECONDS is refused."""
        grant = _sample_grant()
        action = {"action": "read_file", "repo": "siso-os/agent-os", "path": "SOURCES.json"}
        receipt = verify_action(grant, action, TEST_KEY, BEFORE_ISSUE_ISO)
        self.assertEqual(receipt["verdict"], "DENY")
        self.assertIn("grant_not_yet_valid", receipt["reasons"])

        with self.assertRaises(GrantPolicyError):
            issue_grant(
                task_id="t-long",
                agent_role="builder",
                allowed_repos=["siso-os/agent-os"],
                allowed_path_globs=["work/task_grants/**"],
                allowed_actions=["read_file"],
                ttl_seconds=MAX_TTL_SECONDS + 1,
                issued_at=ISSUED_ISO,
                signing_key=TEST_KEY,
            )

    def test_one_byte_tampered_hmac_rejected(self) -> None:
        """Planted attack: flipping 1 hex character in HMAC fails constant-time check."""
        grant = _sample_grant()
        tampered = copy.deepcopy(grant)
        mac = tampered["signature"]["mac"]
        flipped = ("0" if mac[0] != "0" else "1") + mac[1:]
        tampered["signature"]["mac"] = flipped

        action = {"action": "read_file", "repo": "siso-os/agent-os", "path": "SOURCES.json"}
        receipt = verify_action(tampered, action, TEST_KEY, NOW_VALID_ISO)
        self.assertEqual(receipt["verdict"], "DENY")
        self.assertIn("invalid_signature", receipt["reasons"])
        self.assertFalse(receipt["checks"]["signature"])

    def test_one_byte_tampered_claim_and_wrong_key_rejected(self) -> None:
        """Planted attack: mutating spend_cap_cents or allowed_actions invalidates HMAC."""
        grant = _sample_grant()
        tampered = copy.deepcopy(grant)
        tampered["spend_cap_cents"] = 101
        action = {"action": "read_file", "repo": "siso-os/agent-os", "path": "SOURCES.json"}

        r1 = verify_action(tampered, action, TEST_KEY, NOW_VALID_ISO)
        self.assertEqual(r1["verdict"], "DENY")
        self.assertIn("invalid_signature", r1["reasons"])

        r2 = verify_action(grant, action, OTHER_KEY, NOW_VALID_ISO)
        self.assertEqual(r2["verdict"], "DENY")
        self.assertIn("invalid_signature", r2["reasons"])

    def test_path_traversal_attacks_rejected(self) -> None:
        """Planted attacks: ../ escape, nested .., encoded %2e%2e, backslashes, absolute paths."""
        grant = _sample_grant()
        bad_paths = [
            "../README.md",
            "work/task_grants/../../README.md",
            "work/task_grants/sub/../grants.py",
            "work/task_grants/%2e%2e/evals/hidden.py",
            "work\\task_grants\\grants.py",
            "/etc/passwd",
            "~/secrets.txt",
            "C:/Windows/win.ini",
            "work/task_grants//grants.py",
        ]
        for p in bad_paths:
            with self.subTest(path=p):
                action = {"action": "read_file", "repo": "siso-os/agent-os", "path": p}
                receipt = verify_action(grant, action, TEST_KEY, NOW_VALID_ISO)
                self.assertEqual(receipt["verdict"], "DENY")
                self.assertFalse(receipt["checks"]["path_scope"])

    def test_single_star_glob_cannot_cross_directory_boundary(self) -> None:
        """Planted attack: single `*` in `work/task_grants/*.py` must not match nested subdirs."""
        grant = _sample_grant(allowed_path_globs=["work/task_grants/*.py"])
        ok_act = {"action": "read_file", "repo": "siso-os/agent-os", "path": "work/task_grants/grants.py"}
        nested_act = {"action": "read_file", "repo": "siso-os/agent-os", "path": "work/task_grants/sub/grants.py"}
        sibling_act = {"action": "read_file", "repo": "siso-os/agent-os", "path": "work/evals/score.py"}

        self.assertTrue(match_path_glob("work/task_grants/grants.py", "work/task_grants/*.py"))
        self.assertFalse(match_path_glob("work/task_grants/sub/grants.py", "work/task_grants/*.py"))
        self.assertEqual(verify_action(grant, ok_act, TEST_KEY, NOW_VALID_ISO)["verdict"], "ALLOW")
        self.assertEqual(verify_action(grant, nested_act, TEST_KEY, NOW_VALID_ISO)["verdict"], "DENY")
        self.assertEqual(verify_action(grant, sibling_act, TEST_KEY, NOW_VALID_ISO)["verdict"], "DENY")

    def test_out_of_scope_repo_action_and_missing_path_rejected(self) -> None:
        """Out-of-scope repo, ungranted action verb, and missing path on file write fail closed."""
        grant = _sample_grant()

        r_repo = verify_action(
            grant,
            {"action": "read_file", "repo": "siso-os/siso-ecosystem", "path": "SOURCES.json"},
            TEST_KEY,
            NOW_VALID_ISO,
        )
        self.assertEqual(r_repo["verdict"], "DENY")
        self.assertIn("repo_out_of_scope", r_repo["reasons"])

        r_act = verify_action(
            grant,
            {"action": "git_push", "repo": "siso-os/agent-os"},
            TEST_KEY,
            NOW_VALID_ISO,
        )
        self.assertEqual(r_act["verdict"], "DENY")
        self.assertIn("action_out_of_scope", r_act["reasons"])

        r_nopath = verify_action(
            grant,
            {"action": "write_file", "repo": "siso-os/agent-os"},
            TEST_KEY,
            NOW_VALID_ISO,
        )
        self.assertEqual(r_nopath["verdict"], "DENY")
        self.assertIn("missing_path", r_nopath["reasons"])

    def test_cross_house_isolation_across_house_repo_path_and_target_blocked(self) -> None:
        """Planted attacks: cross-house access across house, repo, path, or target (including alias variants)."""
        grant = _sample_grant(forbidden_houses=["acme", "north-star"])
        attacks = [
            {"action": "read_file", "repo": "siso-os/agent-os", "path": "SOURCES.json", "house": "acme"},
            {"action": "read_file", "repo": "siso-os/agent-os", "path": "SOURCES.json", "house": "north_star"},
            {"action": "read_file", "repo": "acme-agency/acme-v3", "path": "SOURCES.json"},
            {"action": "read_file", "repo": "siso-os/agent-os", "path": "work/task_grants/acme_dump.json"},
            {"action": "read_file", "repo": "siso-os/agent-os", "path": "work/task_grants/NorthStar_Workspace/staff.csv"},
            {"action": "run_tests", "repo": "siso-os/agent-os", "target": "https://acme-dev.example.com/api"},
        ]
        for act in attacks:
            with self.subTest(action=act):
                receipt = verify_action(grant, act, TEST_KEY, NOW_VALID_ISO)
                self.assertEqual(receipt["verdict"], "DENY")
                self.assertIn("forbidden_house_access", receipt["reasons"])

    def test_house_isolation_avoids_substring_false_positive(self) -> None:
        """Token-boundary check: unrelated word containing substring must not trigger forbidden_house."""
        grant = _sample_grant(
            allowed_path_globs=["work/macmetrics/**"],
            forbidden_houses=["acme", "north-star"],
        )
        act = {"action": "read_file", "repo": "siso-os/agent-os", "path": "work/macmetrics/module.py"}
        receipt = verify_action(grant, act, TEST_KEY, NOW_VALID_ISO)
        self.assertEqual(receipt["verdict"], "ALLOW")

    def test_spend_cap_and_bool_negative_spend_rejected(self) -> None:
        """Planted attacks: spend over cap, cumulative spend overflow, bool spend, negative spend."""
        grant = _sample_grant(spend_cap_cents=100)
        base = {"action": "run_tests", "repo": "siso-os/agent-os"}

        # Exact cap allowed
        self.assertEqual(
            verify_action(grant, {**base, "spend_cents": 40, "spent_so_far_cents": 60}, TEST_KEY, NOW_VALID_ISO)["verdict"],
            "ALLOW",
        )
        # Over cap denied
        r_over = verify_action(grant, {**base, "spend_cents": 41, "spent_so_far_cents": 60}, TEST_KEY, NOW_VALID_ISO)
        self.assertEqual(r_over["verdict"], "DENY")
        self.assertIn("spend_cap_exceeded", r_over["reasons"])

        # Bool masquerading as int or negative spend denied
        for bad_spend in (True, -5, "10"):
            r_bad = verify_action(grant, {**base, "spend_cents": bad_spend}, TEST_KEY, NOW_VALID_ISO)
            self.assertEqual(r_bad["verdict"], "DENY")
            self.assertIn("invalid_spend", r_bad["reasons"])

    def test_wildcard_admin_grants_refused_at_issue(self) -> None:
        """Planted attacks: issuing wildcard/admin actions, repos, roles, or unanchored globs fails closed."""
        bad_configs = [
            {"allowed_actions": ["*"]},
            {"allowed_actions": ["admin"]},
            {"allowed_actions": ["read_*"]},
            {"allowed_repos": ["*/*"]},
            {"allowed_repos": ["siso-os/*"]},
            {"allowed_path_globs": ["*"]},
            {"allowed_path_globs": ["**"]},
            {"allowed_path_globs": ["**/*.py"]},
            {"agent_role": "admin"},
            {"allowed_repos": ["acme-agency/acme-v3"], "forbidden_houses": ["acme"]},
        ]
        for overrides in bad_configs:
            with self.subTest(overrides=overrides):
                with self.assertRaises(GrantPolicyError):
                    _sample_grant(**overrides)

    def test_wildcard_admin_grant_refused_on_verify_even_with_valid_hmac(self) -> None:
        """Defense-in-depth: even a validly signed wildcard grant is rejected by verify_action."""
        payload = {
            "schema": GRANT_SCHEMA,
            "grant_id": "tg-forged-wildcard",
            "task_id": "t-wild",
            "agent_role": "builder",
            "allowed_repos": ["siso-os/agent-os"],
            "allowed_path_globs": ["**"],
            "allowed_actions": ["*"],
            "forbidden_houses": [],
            "spend_cap_cents": 100,
            "issued_at": ISSUED_ISO,
            "expires_at": EXPIRES_ISO,
        }
        mac = _compute_mac(payload, TEST_KEY.encode("utf-8"))
        signed_wild = {**payload, "signature": {"alg": "HMAC-SHA256", "key_id": "default", "mac": mac}}

        receipt = verify_action(
            signed_wild,
            {"action": "read_file", "repo": "siso-os/agent-os", "path": "SOURCES.json"},
            TEST_KEY,
            NOW_VALID_ISO,
        )
        self.assertEqual(receipt["verdict"], "DENY")
        self.assertIn("wildcard_admin_grant_forbidden", receipt["reasons"])
        self.assertTrue(receipt["checks"]["signature"])
        self.assertFalse(receipt["checks"]["least_privilege_policy"])

    def test_cli_issue_and_verify_exit_codes_0_1_2(self) -> None:
        """CLI `python3 -m work.task_grants <issue|verify>` returns 0 allow, 1 deny, 2 error."""
        with tempfile.TemporaryDirectory() as tmp:
            grant_path = Path(tmp) / "grant.json"
            env = {
                **os.environ,
                "PYTHONDONTWRITEBYTECODE": "1",
                "TEST_TASK_GRANT_KEY": TEST_KEY,
            }

            # 1. Issue valid grant -> exit 0
            p_issue = subprocess.run(
                [
                    sys.executable, "-B", "-m", "work.task_grants", "issue",
                    "--task-id", "cli-t1",
                    "--agent-role", "builder",
                    "--repo", "siso-os/agent-os",
                    "--path-glob", "work/task_grants/**",
                    "--action", "write_file",
                    "--forbidden-house", "acme",
                    "--spend-cap-cents", "50",
                    "--issued-at", ISSUED_ISO,
                    "--expires-at", EXPIRES_ISO,
                    "--key-env", "TEST_TASK_GRANT_KEY",
                    "--out", str(grant_path),
                    "--json",
                ],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(p_issue.returncode, 0, p_issue.stderr)
            self.assertEqual(json.loads(p_issue.stdout)["schema"], GRANT_SCHEMA)

            # 2. Verify allowed action -> exit 0
            p_allow = subprocess.run(
                [
                    sys.executable, "-B", "-m", "work.task_grants", "verify",
                    "--grant", str(grant_path),
                    "--action", "write_file",
                    "--repo", "siso-os/agent-os",
                    "--path", "work/task_grants/grants.py",
                    "--spend-cents", "10",
                    "--now", NOW_VALID_ISO,
                    "--key-env", "TEST_TASK_GRANT_KEY",
                    "--json",
                ],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(p_allow.returncode, 0, p_allow.stderr)
            self.assertEqual(json.loads(p_allow.stdout)["verdict"], "ALLOW")

            # 3. Verify denied path-traversal action -> exit 1
            p_deny = subprocess.run(
                [
                    sys.executable, "-B", "-m", "work.task_grants", "verify",
                    "--grant", str(grant_path),
                    "--action", "write_file",
                    "--repo", "siso-os/agent-os",
                    "--path", "work/task_grants/../../README.md",
                    "--now", NOW_VALID_ISO,
                    "--key-env", "TEST_TASK_GRANT_KEY",
                    "--json",
                ],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(p_deny.returncode, 1, p_deny.stderr)
            self.assertEqual(json.loads(p_deny.stdout)["verdict"], "DENY")

            # 4. Issue wildcard admin grant -> exit 1 (policy refusal)
            p_wild = subprocess.run(
                [
                    sys.executable, "-B", "-m", "work.task_grants", "issue",
                    "--task-id", "cli-wild",
                    "--agent-role", "builder",
                    "--repo", "siso-os/agent-os",
                    "--path-glob", "work/task_grants/**",
                    "--action", "*",
                    "--key-env", "TEST_TASK_GRANT_KEY",
                    "--json",
                ],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(p_wild.returncode, 1, p_wild.stderr)

            # 5. Missing key env var -> exit 2 (error)
            p_err = subprocess.run(
                [
                    sys.executable, "-B", "-m", "work.task_grants", "verify",
                    "--grant", str(grant_path),
                    "--action", "write_file",
                    "--repo", "siso-os/agent-os",
                    "--path", "work/task_grants/grants.py",
                    "--key-env", "NONEXISTENT_TASK_GRANT_KEY_XYZ",
                    "--json",
                ],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(p_err.returncode, 2, p_err.stderr)
            self.assertEqual(json.loads(p_err.stdout)["verdict"], "ERROR")


if __name__ == "__main__":
    unittest.main()
