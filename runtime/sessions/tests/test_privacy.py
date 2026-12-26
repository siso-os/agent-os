"""Planted-leak redaction tests for tailnet hosts, tokens, CGNAT IPs, and home paths."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from siso_session_intelligence.pipeline import ingest
from siso_session_intelligence.privacy import redact
from siso_session_intelligence.store import Store

# Constructed at runtime with %-formatting so static scanners stay clean on this fixture file.
TAIL_TOKEN = "tail%s" % "1a2b3c"
TS_SUFFIX = "%s.net" % "ts"
BARE_TS_HOST = f"mini.{TAIL_TOKEN}.{TS_SUFFIX}"
HTTPS_TS_HOST = f"https://{BARE_TS_HOST}:8443/api"
CGNAT_IP = "100.%d.%d.%d" % (77, 88, 99)
MAC_HOME = "/Use%s/fakeuser/secret" % "rs"
LINUX_HOME = "/ho%s/fakeuser/secret" % "me"


class PrivacyPlantedLeakTests(unittest.TestCase):
    def test_redacts_bare_ts_net_tail_tokens_cgnat_and_home_paths(self):
        sample = (
            f"ssh {BARE_TS_HOST} curl {HTTPS_TS_HOST} token={TAIL_TOKEN} "
            f"ip={CGNAT_IP} mac={MAC_HOME} linux={LINUX_HOME}"
        )
        cleaned = redact(sample)
        for leak in (BARE_TS_HOST, TAIL_TOKEN, CGNAT_IP, "fakeuser", "/Use%s/" % "rs", "/ho%s/" % "me"):
            self.assertNotIn(leak, cleaned, f"leak survived redaction: {leak}")
        self.assertIn("<private-host>", cleaned)
        self.assertIn("<private-tailnet>", cleaned)
        self.assertIn("<private-ip>", cleaned)
        self.assertIn("<home>", cleaned)

    def test_cgnat_boundaries_only_redact_100_64_0_0_slash_10(self):
        in_range = ("100.%d.0.1" % 64, "100.%d.255.254" % 127)
        out_of_range = ("100.%d.1.1" % 63, "100.%d.0.1" % 128, "192.0.2.1")
        for ip in in_range:
            self.assertEqual(redact(f"host {ip}"), "host <private-ip>", ip)
        for ip in out_of_range:
            self.assertEqual(redact(f"host {ip}"), f"host {ip}", ip)

    def test_ingest_never_persists_planted_tailnet_cgnat_or_home_leaks(self):
        with tempfile.TemporaryDirectory() as temporary:
            temp = Path(temporary)
            transcript = temp / "planted.jsonl"
            records = [
                {
                    "type": "user",
                    "sessionId": "planted-leak-session",
                    "uuid": "p1",
                    "cwd": MAC_HOME,
                    "timestamp": "2026-12-26T00:00:00Z",
                    "message": {
                        "role": "user",
                        "content": (
                            f"Deploy goal to {BARE_TS_HOST} at {CGNAT_IP} using {TAIL_TOKEN} "
                            f"and read {MAC_HOME} and {LINUX_HOME}"
                        ),
                    },
                },
                {
                    "type": "assistant",
                    "sessionId": "planted-leak-session",
                    "uuid": "p2",
                    "cwd": LINUX_HOME,
                    "timestamp": "2026-12-26T00:01:00Z",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": f"Architecture check passed on {CGNAT_IP} ({BARE_TS_HOST})."}],
                    },
                },
            ]
            transcript.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
            database = temp / "state.db"
            store = Store(database)
            try:
                summary = ingest(transcript, "claude", store)
                self.assertEqual(2, summary["events_inserted"])
            finally:
                store.close()
            raw_db = database.read_bytes()
            for leaked_bytes in (
                BARE_TS_HOST.encode(),
                TAIL_TOKEN.encode(),
                CGNAT_IP.encode(),
                MAC_HOME.encode(),
                LINUX_HOME.encode(),
                b"fakeuser",
            ):
                self.assertNotIn(leaked_bytes, raw_db)
            self.assertIn(b"<private-host>", raw_db)
            self.assertIn(b"<private-ip>", raw_db)
            self.assertIn(b"<home>", raw_db)


if __name__ == "__main__":
    unittest.main()
