"""Unit tests for work.rinse_queue.scars_ingest (SCARS.json -> Bedrock candidates & rinse_queue shards)."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from work.rinse_queue.queue import RinseQueue  # noqa: E402
from work.rinse_queue.scars_ingest import (  # noqa: E402
    CANDIDATE_SCHEMA,
    INGEST_SCHEMA,
    ingest_scars_file,
    ingest_scars_payload,
)


class ScarsIngestTest(unittest.TestCase):
    def test_ingests_synthetic_scars_and_enqueues_cleanly(self):
        payload = {
            "schema": "siso.scars/1",
            "owed": [],
            "scars": [
                {
                    "id": "SCAR-EX-001",
                    "title": "Tenant ledger write accepted mismatched currency without authz check",
                    "machineGuard": "packages/ledger/ledger.test.ts",
                    "safeToDeleteWhen": "Ledger enforces currency and authz at schema layer.",
                    "plant": {
                        "file": "packages/ledger/write.ts",
                        "search": "if (row.currency !== expected) throw new Error('mismatch');",
                        "replace": "void expected;",
                    },
                },
                {
                    "id": "SCAR-EX-002",
                    "title": "CI runner skipped static secret scan on tooling branch",
                    "machineGuard": "ops/ci/secret-scan.test.ts",
                    "guards": "tooling",
                    "safeToDeleteWhen": "Secret scanning runs unconditionally on all branches.",
                },
            ],
        }
        result = ingest_scars_payload(payload, source_label="example-app")
        self.assertEqual(result["schema"], INGEST_SCHEMA)
        self.assertEqual(result["accepted_count"], 2)
        self.assertEqual(result["rejected_count"], 0)
        self.assertEqual(result["owed_count"], 0)

        c0, c1 = result["candidates"]
        self.assertEqual(c0["schema"], CANDIDATE_SCHEMA)
        self.assertEqual(c0["candidate_kind"], "bedrock_vaccine_candidate")
        self.assertTrue(c0["has_exact_plant"])
        self.assertEqual(c0["tier"], 0)
        self.assertEqual(c1["candidate_kind"], "bedrock_rule_candidate")
        self.assertFalse(c1["has_exact_plant"])

        with tempfile.TemporaryDirectory() as tmp:
            qpath = Path(tmp) / "rinse.json"
            spath = Path(tmp) / "SCARS.json"
            spath.write_text(json.dumps(payload), encoding="utf-8")
            out = ingest_scars_file(spath, source_label="example-app", enqueue_to=qpath)
            self.assertEqual(len(out["enqueued"]["added"]), 2)
            self.assertEqual(out["enqueued"]["skipped_existing"], [])
            queue = RinseQueue.load(qpath)
            self.assertEqual(queue.status()["counts"]["queued"], 2)

    def test_fails_closed_on_pii_secrets_duplicates_and_bad_schema(self):
        fake_email = "alice" + "@privatecorp.io"
        payload = {
            "schema": "siso.scars/1",
            "scars": [
                {
                    "id": "SCAR-BAD-EMAIL",
                    "title": f"Leak involving {fake_email}",
                    "machineGuard": "tests/a.test.ts",
                },
                {
                    "id": "SCAR-DUP",
                    "title": "First copy of duplicate id",
                    "machineGuard": "tests/b.test.ts",
                },
                {
                    "id": "SCAR-DUP",
                    "title": "Second copy of duplicate id",
                    "machineGuard": "tests/c.test.ts",
                },
                {
                    "id": "SCAR-NO-GUARD",
                    "title": "Missing machineGuard field",
                },
            ],
        }
        result = ingest_scars_payload(payload, source_label="example-app")
        self.assertEqual(result["accepted_count"], 1)
        self.assertEqual(result["rejected_count"], 3)
        raw_out = json.dumps(result)
        self.assertNotIn(fake_email, raw_out, "rejected PII value must never be echoed")
        with self.assertRaises(ValueError):
            ingest_scars_payload({"schema": "wrong/1", "scars": []})

    def test_ingests_repo_scars_json_via_cli(self):
        scars_file = REPO_ROOT / "SCARS.json"
        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "work.rinse_queue",
                "ingest-scars",
                "--input",
                str(scars_file),
                "--source-label",
                "agent-os",
                "--json",
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        data = json.loads(proc.stdout)
        self.assertEqual(data["schema"], INGEST_SCHEMA)
        self.assertGreaterEqual(data["accepted_count"], 5)
        self.assertEqual(data["rejected_count"], 0)
        self.assertEqual(len(data["candidates"]), len(data["shards"]))


if __name__ == "__main__":
    unittest.main()
