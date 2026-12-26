"""Tests for the thin umbrella CLI `bin/siso`."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

BIN_DIR = Path(__file__).resolve().parents[1]
REPO = BIN_DIR.parent
SISO_BIN = BIN_DIR / "siso"
EXPECTED_VERBS = ("where", "have", "bench", "check", "ship", "ui", "site", "inspect", "map", "ops", "eval")


def run_siso(*args: str, env: dict[str, str] | None = None, exe: Path = SISO_BIN) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    return subprocess.run([str(exe), *args], capture_output=True, text=True, env=merged_env)


class SisoUmbrellaCliTest(unittest.TestCase):
    def test_top_level_help_and_json_list_exact_verbs(self):
        help_run = run_siso("--help")
        self.assertEqual(help_run.returncode, 0, help_run.stderr)
        for verb in EXPECTED_VERBS:
            self.assertIn(verb, help_run.stdout)

        json_run = run_siso("--json")
        self.assertEqual(json_run.returncode, 0, json_run.stderr)
        data = json.loads(json_run.stdout)
        self.assertEqual(tuple(data["verbs"]), EXPECTED_VERBS)
        self.assertEqual(len(data["verbs"]), len(EXPECTED_VERBS))

    def test_every_verb_supports_help(self):
        for verb in EXPECTED_VERBS:
            with self.subTest(verb=verb):
                done = run_siso(verb, "--help")
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertIn(f"usage: siso {verb}", done.stdout)

    def test_unknown_verb_returns_non_zero(self):
        plain = run_siso("not-a-real-verb")
        self.assertEqual(plain.returncode, 2)
        self.assertIn("unknown verb", plain.stderr)

        as_json = run_siso("not-a-real-verb", "--json")
        self.assertEqual(as_json.returncode, 2)
        payload = json.loads(as_json.stdout)
        self.assertFalse(payload["ok"])

    def test_symlink_invocation_resolves_repo_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            link = Path(tmp) / "siso-link"
            link.symlink_to(SISO_BIN)
            done = run_siso("where", "agent-os", "--json", exe=link)
            self.assertEqual(done.returncode, 0, done.stderr)
            payload = json.loads(done.stdout)
            self.assertEqual(payload["verb"], "where")
            self.assertTrue(any(d["id"] == "agent-os" for d in payload["domains"]))
            self.assertGreaterEqual(len(payload["skill_packs"]), 1)

    def test_where_verb_json_and_domain_filter(self):
        all_res = run_siso("where", "--json")
        self.assertEqual(all_res.returncode, 0, all_res.stderr)
        data = json.loads(all_res.stdout)
        self.assertEqual([d["id"] for d in data["domains"]], ["bedrock", "agency-os", "agent-os", "great-library"])
        self.assertEqual(len(data["layers"]), 6)
        self.assertEqual(len(data["skill_packs"]), 6)

        filtered = run_siso("where", "great-library", "--json")
        self.assertEqual(filtered.returncode, 0, filtered.stderr)
        fdata = json.loads(filtered.stdout)
        self.assertEqual([d["id"] for d in fdata["domains"]], ["great-library"])

    def test_have_verb_search_and_abstention(self):
        found = run_siso("have", "bedrock-quality", "--json")
        self.assertEqual(found.returncode, 0, found.stderr)
        fdata = json.loads(found.stdout)
        self.assertFalse(fdata["abstained"])
        self.assertTrue(any(m["id"] == "bedrock-quality" and m["kind"] == "skill-pack" for m in fdata["matches"]))

        empty = run_siso("have", "definitely-no-such-capability-xyz999", "--json")
        self.assertEqual(empty.returncode, 0, empty.stderr)
        edata = json.loads(empty.stdout)
        self.assertTrue(edata["abstained"])
        self.assertEqual(edata["matches"], [])

    def test_bench_verb_dry_run_absent_and_custom_bin(self):
        clean_env = {"PATH": "/usr/bin:/bin", "SISO_BEDROCK_BIN": ""}
        dry = run_siso("bench", "--dry-run", "--json", env=clean_env)
        self.assertEqual(dry.returncode, 0, dry.stderr)
        ddata = json.loads(dry.stdout)
        self.assertTrue(ddata["dry_run"])
        self.assertEqual(ddata["command"][:2], ["bedrock", "bench"])

        absent = run_siso("bench", "--json", env=clean_env)
        self.assertEqual(absent.returncode, 2)
        adata = json.loads(absent.stdout)
        self.assertFalse(adata["installed"])
        self.assertIn("siso-ecosystem", adata["install_hint"])

        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "fake-bedrock"
            fake.write_text("#!/bin/sh\necho \"FAKE_BEDROCK:$*\"\n", encoding="utf-8")
            fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
            live = run_siso("bench", "--json", "--", "--quick", env={"SISO_BEDROCK_BIN": str(fake)})
            self.assertEqual(live.returncode, 0, live.stderr)
            ldata = json.loads(live.stdout)
            self.assertTrue(ldata["ok"])
            self.assertIn("FAKE_BEDROCK:bench --quick", ldata["stdout"])

    def test_check_verb_runs_all_three_integrity_gates(self):
        dry = run_siso("check", "--dry-run", "--json")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertEqual([c["name"] for c in json.loads(dry.stdout)["checks"]], ["repo", "skills", "evals"])

        live = run_siso("check", "--json")
        self.assertEqual(live.returncode, 0, live.stderr)
        data = json.loads(live.stdout)
        self.assertTrue(data["ok"], data)
        self.assertEqual([c["name"] for c in data["checks"]], ["repo", "skills", "evals"])
        self.assertTrue(all(c["ok"] for c in data["checks"]))

    def test_ship_verb_dry_run_and_lander_flag(self):
        dry_ship = run_siso("ship", "--dry-run", "--json")
        self.assertEqual(dry_ship.returncode, 0, dry_ship.stderr)
        sdata = json.loads(dry_ship.stdout)
        self.assertEqual(sdata["delegate"], "bin/ship")
        self.assertTrue(sdata["target_exists"])

        dry_lander = run_siso("ship", "--lander", "--dry-run", "--json", "--", "--once")
        self.assertEqual(dry_lander.returncode, 0, dry_lander.stderr)
        ldata = json.loads(dry_lander.stdout)
        self.assertEqual(ldata["delegate"], "bin/siso-lander")
        self.assertEqual(ldata["command"][-1], "--once")

    def test_ui_verb_inspect_and_dry_run(self):
        inspect = run_siso("ui", "--json")
        self.assertEqual(inspect.returncode, 0, inspect.stderr)
        data = json.loads(inspect.stdout)
        self.assertTrue(data["ok"])
        self.assertEqual(data["skill_pack"]["id"], "agency-builder")
        self.assertEqual(data["entry_points"]["promote_mit_only"], "uihub promote --mit-only <component>")

        dry = run_siso("ui", "--dry-run", "--json")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertEqual(json.loads(dry.stdout)["command"][-2:], ["promote", "--mit-only"])

    def test_site_verb_json_and_dry_run(self):
        dry = run_siso("site", "--check", "--dry-run", "--json")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertEqual(json.loads(dry.stdout)["mode"], "check")

        live_json = run_siso("site", "--json")
        self.assertEqual(live_json.returncode, 0, live_json.stderr)
        self.assertEqual(live_json.stdout.encode(), (REPO / "site-facts.json").read_bytes())
        self.assertEqual(json.loads(live_json.stdout)["schema"], "siso.site-facts/2")
        native = run_siso("site", "--native", "--json")
        self.assertEqual(native.returncode, 0, native.stderr)
        facts = json.loads(native.stdout)
        self.assertEqual(facts["schema"], "siso.site-facts/1")
        self.assertEqual(facts["counts"]["cli_verbs"], len(EXPECTED_VERBS))
        self.assertEqual(facts["counts"]["skill_packs"], 6)
        self.assertEqual(facts["counts"]["eval_jobs"], 40)

    def test_inspect_and_map_agree_with_dispatch_and_committed_facts(self):
        result = run_siso("inspect", "--json")
        alias = run_siso("map", "--json")
        self.assertEqual((result.returncode, alias.returncode), (0, 0), result.stdout)
        self.assertEqual(result.stdout, alias.stdout)
        data = json.loads(result.stdout)
        self.assertTrue(data["complete"])
        self.assertIsNone(data["gateway"])
        self.assertEqual(len(data["repos"]), 1)
        row = data["repos"][0]
        self.assertEqual(row["inspection"], json.loads((REPO / "ECOSYSTEM.json").read_bytes())["inspection"])
        self.assertEqual(row["facts"], json.loads((REPO / "site-facts.json").read_bytes()))
        verbs = [item["id"] for item in row["inspection"]["capabilities"] if item["kind"] == "cli"]
        self.assertEqual(verbs, sorted(EXPECTED_VERBS))

    def test_inspection_missing_ref_leaks_no_local_path_or_git_error(self):
        result = run_siso("inspect", "--ref", "no-such-revision", "--json")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stdout)["status"], "incomplete")
        self.assertNotIn(str(REPO), result.stdout + result.stderr)
        self.assertNotIn("no-such-revision", result.stdout + result.stderr)

    def test_ops_verb_local_and_dry_run(self):
        dry = run_siso("ops", "--dry-run", "--json")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertTrue(json.loads(dry.stdout)["dry_run"])

        local = run_siso("ops", "--json")
        self.assertEqual(local.returncode, 0, local.stderr)
        data = json.loads(local.stdout)
        self.assertTrue(data["ok"])
        self.assertTrue(data["fleet_tools"]["leases"])

        absent_machine = run_siso("ops", "--machine", "--json", env={"PATH": "/usr/bin:/bin", "SISO_BEDROCK_MACHINE_BIN": ""})
        self.assertEqual(absent_machine.returncode, 2)

    def test_eval_verb_status_verify_and_export(self):
        status = run_siso("eval", "--json")
        self.assertEqual(status.returncode, 0, status.stderr)
        sdata = json.loads(status.stdout)
        self.assertTrue(sdata["ok"])
        self.assertEqual(sdata["jobs_frozen"], 40)
        self.assertEqual(sdata["verdict"], "UNPROVEN")
        self.assertEqual(sdata["status"], "not_run")
        self.assertEqual(sdata["measured_runs"], 0)

        ver = run_siso("eval", "--verify", "--json")
        self.assertEqual(ver.returncode, 0, ver.stderr)
        self.assertTrue(json.loads(ver.stdout)["ok"])

        exp = run_siso("eval", "--export", "inspect")
        self.assertEqual(exp.returncode, 0, exp.stderr)
        self.assertEqual(json.loads(exp.stdout)["sample_count"], 40)


if __name__ == "__main__":
    unittest.main()
