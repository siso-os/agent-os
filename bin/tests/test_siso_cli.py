"""Tests for the thin umbrella CLI `bin/siso` and its real producer bridges."""
from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

BIN_DIR = Path(__file__).resolve().parents[1]
REPO = BIN_DIR.parent
SISO_BIN = BIN_DIR / "siso"
sys.path.insert(0, str(BIN_DIR))
import inspect_ecosystem  # noqa: E402

EXPECTED_VERBS = ("where", "have", "bench", "check", "ship", "ui", "site", "inspect", "map", "ops", "eval")


def run_siso(*args: str, env: dict[str, str] | None = None, exe: Path = SISO_BIN) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    for key in (
        "SISO_BEDROCK_REPO",
        "SISO_BEDROCK_BENCH",
        "SISO_DISK_BIN",
        "SISO_BEDROCK_MACHINE_REPO",
        "SISO_GREAT_LIBRARY_REPO",
        "SISO_UIHUB_PROMOTE",
    ):
        merged_env.pop(key, None)
    if env:
        merged_env.update(env)
    return subprocess.run([str(exe), *args], capture_output=True, text=True, env=merged_env)


def _rendered(root: Path) -> dict[str, bytes]:
    return inspect_ecosystem.collect(inspect_ecosystem.Tree(root))[1]


def _refreshed_copy(root: Path) -> Path:
    """The tracked tree in a new Git repository, with its generated files up to date."""
    root = root.resolve()
    source = inspect_ecosystem.Tree(REPO)
    for name, data in source.files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        path.chmod(int(source.modes[name], 8))
    inspect_ecosystem.git(root, "init", "-q")
    inspect_ecosystem.git(root, "add", "-f", ".")
    for name, data in _rendered(root).items():
        (root / name).write_bytes(data)
    return root


def _make_clean_path(tmp_dir: Path) -> str:
    """Create a minimal PATH with the current python3 interpreter and standard system bins (no external SISO tools)."""
    bin_dir = tmp_dir / "clean-bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    py_link = bin_dir / "python3"
    if not py_link.exists():
        py_link.symlink_to(sys.executable)
    return f"{bin_dir}:/usr/bin:/bin"


def _write_exec(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _make_fake_bedrock_checkout(root: Path, *, mode: str = "pass") -> Path:
    """Create a synthetic pinned Bedrock checkout with bin/bedrock-bench.ts runnable by node."""
    script = root / "bin" / "bedrock-bench.ts"
    script.parent.mkdir(parents=True, exist_ok=True)
    if mode == "bad-schema":
        body = (
            "const out = { schema: 'wrong.schema/0', overall: 90, grade: 'A', dimensions: [] };\n"
            "process.stdout.write(JSON.stringify(out) + '\\n');\n"
        )
    else:
        body = """
const argv = process.argv.slice(2);
let minScore = null;
for (let i = 0; i < argv.length; i++) {
  if (argv[i] === '--min-score') minScore = Number(argv[++i]);
}
const overall = 82.5;
const card = {
  schema: 'siso.bench-scorecard/1',
  generatedAt: '2026-12-26T00:00:00.000Z',
  target: { name: 'demo-repo', path: '.', files: 10, tsFiles: 4, testFiles: 2 },
  mode: argv.includes('--full') ? 'full' : 'fast',
  elapsedMs: 12,
  rawOverall: overall,
  overall,
  grade: 'B+',
  ceilings: [],
  dimensions: [{ id: 'hygiene', status: 'MEASURED', score: overall }],
  agentPunchList: [],
  badges: { score: { schemaVersion: 1, label: 'bedrock score', message: '82.5/100', color: 'green' }, grade: { schemaVersion: 1, label: 'bedrock grade', message: 'B+', color: 'green' } },
  argv,
};
process.stdout.write(JSON.stringify(card, null, 2) + '\\n');
if (minScore !== null && overall < minScore) {
  process.stderr.write(`bedrock-bench: overall score ${overall.toFixed(2)} is below --min-score ${minScore}\\n`);
  process.exit(1);
}
"""
    script.write_text(body, encoding="utf-8")
    return root


def _make_fake_siso_disk(root: Path, *, exit_code: int = 0) -> Path:
    """Create a synthetic Bedrock Machine checkout with bin/siso-disk."""
    script = root / "bin" / "siso-disk"
    body = f"""#!{sys.executable}
import json, sys
argv = sys.argv[1:]
ok = ({exit_code} == 0)
payload = {{
    "schema": "siso-disk.cli.v1",
    "ok": ok,
    "elapsed_ms": 4,
    "data": {{
        "argv": argv,
        "admitted": ok,
        "reason": "ok" if ok else "deferred: disk floor breached",
    }},
    "hints": [],
}}
print(json.dumps(payload))
sys.exit({exit_code})
"""
    return _write_exec(script, body)


def _make_fake_great_library_promote(root: Path, *, omit_id: str | None = None, tamper_hash: bool = False) -> Path:
    """Create a synthetic Great Library checkout with engines/ui-hub/promote.py matching real CLI flags and receipt format."""
    script = root / "engines" / "ui-hub" / "promote.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    catalog = {
        "mit-button": {"id": "mit-button", "name": "mit-button", "license": "MIT"},
        "mit-card": {"id": "mit-card", "name": "mit-card", "license": "MIT"},
        "apache-table": {"id": "apache-table", "name": "apache-table", "license": "Apache-2.0"},
        "gpl-chart": {"id": "gpl-chart", "name": "gpl-chart", "license": "GPL-3.0"},
    }
    body = f"""#!{sys.executable}
import argparse, hashlib, json, sys
from pathlib import Path

CATALOG = {json.dumps(catalog)}
OMIT_ID = {omit_id!r}
TAMPER_HASH = {tamper_hash!r}

p = argparse.ArgumentParser()
p.add_argument("--mit-only", action="store_true")
p.add_argument("--out", required=True, type=Path)
p.add_argument("--source", type=Path, default=None)
p.add_argument("--allowlist", type=Path, required=True)
p.add_argument("--ids", action="append", default=[])
p.add_argument("--json", action="store_true")
p.add_argument("--fail-on-refusal", action="store_true")
args = p.parse_args()

allow_doc = json.loads(args.allowlist.read_text(encoding="utf-8"))
allowed = set(allow_doc["allowed"])

requested = []
for raw in args.ids:
    for part in raw.split(","):
        if part.strip():
            requested.append(part.strip())
if not requested:
    requested = sorted(CATALOG.keys())

all_items = []
registry_items = []
refused = 0
for cid in requested:
    if cid not in CATALOG:
        print(json.dumps({{"ok": False, "error": f"unknown id: {{cid}}"}}))
        sys.exit(1)
    if cid == OMIT_ID:
        continue
    item = CATALOG[cid]
    if item["license"] in allowed:
        all_items.append({{"id": item["id"], "name": item["name"], "status": "promoted", "license": item["license"]}})
        registry_items.append({{"name": item["name"], "type": "registry:component", "meta": {{"source_id": item["id"], "license": item["license"]}}}})
    else:
        refused += 1
        all_items.append({{"id": item["id"], "name": item["name"], "status": "refused", "license": item["license"], "reasons": ["NON_PERMISSIVE_LICENSE"]}})

args.out.mkdir(parents=True, exist_ok=True)
registry = {{"$schema": "https://ui.shadcn.com/schema/registry.json", "name": "siso-great-library", "items": registry_items}}
all_index = {{"schema": "siso.uihub-promotion-index/1", "mit_only": bool(args.mit_only), "allowed_spdx": sorted(allowed), "items": all_items}}
reg_text = json.dumps(registry, indent=2) + "\\n"
all_text = json.dumps(all_index, indent=2) + "\\n"
reg_sha = hashlib.sha256(reg_text.encode("utf-8")).hexdigest()
all_sha = hashlib.sha256(all_text.encode("utf-8")).hexdigest()
if TAMPER_HASH:
    reg_sha = "0" * 64
receipt = {{
    "schema": "siso.uihub-promotion-receipt/1",
    "mit_only": bool(args.mit_only),
    "total_count": len(all_items),
    "promoted_count": len(registry_items),
    "refused_count": refused,
    "refusal_breakdown": {{"NON_PERMISSIVE_LICENSE": refused}} if refused else {{}},
    "outputs_sha256": {{"registry.json": reg_sha, "all.json": all_sha}},
}}
(args.out / "registry.json").write_text(reg_text, encoding="utf-8")
(args.out / "all.json").write_text(all_text, encoding="utf-8")
(args.out / "PROMOTION-RECEIPT.json").write_text(json.dumps(receipt, indent=2) + "\\n", encoding="utf-8")
if args.json:
    print(json.dumps(receipt))
if args.fail_on_refusal and refused > 0:
    sys.exit(1)
sys.exit(0)
"""
    return _write_exec(script, body)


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
        self.assertEqual(len(data["skill_packs"]), 9)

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

    def test_bench_bridge_resolves_bedrock_bench_verifies_scorecard_and_propagates_threshold_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            clean_env = {"PATH": _make_clean_path(tmp_path), "SISO_BEDROCK_REPO": str(tmp_path / "missing-bedrock")}
            dry = run_siso("bench", "--dry-run", "--json", env=clean_env)
            self.assertEqual(dry.returncode, 0, dry.stderr)
            ddata = json.loads(dry.stdout)
            self.assertTrue(ddata["dry_run"])
            self.assertEqual(ddata["expected_schema"], "siso.bench-scorecard/1")
            self.assertTrue(any("bedrock-bench.ts" in tok for tok in ddata["command"]))

            absent = run_siso("bench", "--json", env=clean_env)
            self.assertEqual(absent.returncode, 2)
            adata = json.loads(absent.stdout)
            self.assertFalse(adata["installed"])
            self.assertIn("bedrock-bench.ts", adata["install_hint"])

            checkout = _make_fake_bedrock_checkout(tmp_path / "bedrock")
            # Happy path via --bedrock-repo
            ok_run = run_siso("bench", "--bedrock-repo", str(checkout), "--json", "--", "--min-score", "80")
            self.assertEqual(ok_run.returncode, 0, ok_run.stderr)
            odata = json.loads(ok_run.stdout)
            self.assertTrue(odata["ok"])
            self.assertTrue(odata["schema_verified"])
            self.assertEqual(odata["scorecard"]["schema"], "siso.bench-scorecard/1")
            self.assertEqual(odata["scorecard"]["overall"], 82.5)
            self.assertIn("--json", odata["scorecard"]["argv"])

            # Negative case: failed threshold propagates exit code 1
            fail_run = run_siso("bench", "--json", "--", "--min-score", "95", env={"SISO_BEDROCK_REPO": str(checkout)})
            self.assertEqual(fail_run.returncode, 1)
            fdata = json.loads(fail_run.stdout)
            self.assertFalse(fdata["ok"])
            self.assertEqual(fdata["exit_code"], 1)
            self.assertTrue(fdata["schema_verified"])
            self.assertIn("--min-score 95", fdata["stderr"])

            # Negative case: invalid scorecard schema fails closed even on exit 0
            bad_checkout = _make_fake_bedrock_checkout(tmp_path / "bedrock-bad", mode="bad-schema")
            bad_run = run_siso("bench", "--bedrock-repo", str(bad_checkout), "--json")
            self.assertEqual(bad_run.returncode, 1)
            bdata = json.loads(bad_run.stdout)
            self.assertFalse(bdata["ok"])
            self.assertFalse(bdata["schema_verified"])
            self.assertIn("siso.bench-scorecard/1", bdata["schema_error"])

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

    def test_ui_bridge_promote_mit_only_and_negative_failure_cases(self):
        inspect = run_siso("ui", "--json")
        self.assertEqual(inspect.returncode, 0, inspect.stderr)
        data = json.loads(inspect.stdout)
        self.assertTrue(data["ok"])
        self.assertEqual(data["skill_pack"]["id"], "agency-builder")
        self.assertIn("--mit-only --out <dir>", data["entry_points"]["promote_mit_only"])

        dry = run_siso("ui", "promote", "--mit-only", "--out", "/tmp/demo-out", "mit-button", "--dry-run", "--json")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        ddata = json.loads(dry.stdout)
        self.assertEqual(ddata["requested_ids"], ["mit-button"])
        self.assertIn("--ids", ddata["command"])
        self.assertIn("--mit-only", ddata["command"])

        # Negative case 1: missing --out fails closed with exit 2
        missing_out = run_siso("ui", "promote", "--mit-only", "mit-button", "--json")
        self.assertEqual(missing_out.returncode, 2)
        self.assertIn("--out", json.loads(missing_out.stdout)["error"])

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            gl_repo = tmp_path / "great-library"
            _make_fake_great_library_promote(gl_repo)

            # Happy path: MIT components promoted, hashes & IDs verified -> exit 0
            out_ok = tmp_path / "out-ok"
            ok_run = run_siso(
                "ui",
                "promote",
                "--mit-only",
                "--great-library-repo",
                str(gl_repo),
                "--out",
                str(out_ok),
                "mit-button",
                "mit-card",
                "--json",
            )
            self.assertEqual(ok_run.returncode, 0, ok_run.stdout + ok_run.stderr)
            odata = json.loads(ok_run.stdout)
            self.assertTrue(odata["ok"])
            self.assertTrue(odata["verified"])
            self.assertEqual(odata["requested_ids"], ["mit-button", "mit-card"])
            self.assertEqual(odata["receipt"]["promoted_count"], 2)
            self.assertTrue((out_ok / "registry.json").is_file())
            self.assertTrue((out_ok / "PROMOTION-RECEIPT.json").is_file())

            # Negative case 2: disallowed non-MIT licenses (Apache-2.0 and GPL-3.0) rejected under --mit-only
            for bad_id in ("apache-table", "gpl-chart"):
                with self.subTest(bad_id=bad_id):
                    out_bad = tmp_path / f"out-{bad_id}"
                    bad_lic = run_siso(
                        "ui",
                        "promote",
                        "--mit-only",
                        "--out",
                        str(out_bad),
                        bad_id,
                        "--json",
                        env={"SISO_GREAT_LIBRARY_REPO": str(gl_repo)},
                    )
                    self.assertNotEqual(bad_lic.returncode, 0)
                    self.assertFalse(json.loads(bad_lic.stdout)["ok"])

            # Negative case 3: omitted requested ID caught by adapter even when producer exits 0
            gl_omit = tmp_path / "great-library-omit"
            _make_fake_great_library_promote(gl_omit, omit_id="mit-card")
            out_omit = tmp_path / "out-omit"
            omit_run = run_siso(
                "ui",
                "promote",
                "--mit-only",
                "--great-library-repo",
                str(gl_omit),
                "--out",
                str(out_omit),
                "mit-button",
                "mit-card",
                "--json",
            )
            self.assertEqual(omit_run.returncode, 1)
            omit_data = json.loads(omit_run.stdout)
            self.assertFalse(omit_data["ok"])
            self.assertTrue(any("mit-card" in e for e in omit_data["errors"]), omit_data["errors"])

            # Negative case 4: output hash mismatch caught by adapter
            gl_tamper = tmp_path / "great-library-tamper"
            _make_fake_great_library_promote(gl_tamper, tamper_hash=True)
            out_tamper = tmp_path / "out-tamper"
            tamper_run = run_siso(
                "ui",
                "promote",
                "--mit-only",
                "--great-library-repo",
                str(gl_tamper),
                "--out",
                str(out_tamper),
                "mit-button",
                "--json",
            )
            self.assertEqual(tamper_run.returncode, 1)
            tamper_data = json.loads(tamper_run.stdout)
            self.assertFalse(tamper_data["ok"])
            self.assertTrue(any("hash mismatch" in e for e in tamper_data["errors"]), tamper_data["errors"])

    def test_site_verb_json_and_dry_run(self):
        dry = run_siso("site", "--check", "--dry-run", "--json")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertEqual(json.loads(dry.stdout)["mode"], "check")

        live_json = run_siso("site", "--json")
        self.assertEqual(live_json.returncode, 0, live_json.stderr)
        self.assertEqual(live_json.stdout.encode(), _rendered(REPO)["site-facts.json"])
        self.assertEqual(json.loads(live_json.stdout)["schema"], "siso.site-facts/2")
        native = run_siso("site", "--native", "--json")
        self.assertEqual(native.returncode, 0, native.stderr)
        facts = json.loads(native.stdout)
        self.assertEqual(facts["schema"], "siso.site-facts/1")
        self.assertEqual(facts["counts"]["cli_verbs"], len(EXPECTED_VERBS))
        self.assertEqual(facts["counts"]["skill_packs"], 9)
        self.assertEqual(facts["counts"]["eval_jobs"], 40)

    def test_inspect_and_map_agree_with_dispatch_and_committed_facts(self):
        # `inspect` reports generated files that lag the tree, so ask it about a refreshed copy.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo = _refreshed_copy(Path(tmp.name))
        result = run_siso("inspect", "--json", exe=repo / "bin/siso")
        alias = run_siso("map", "--json", exe=repo / "bin/siso")
        self.assertEqual((result.returncode, alias.returncode), (0, 0), result.stdout)
        self.assertEqual(result.stdout, alias.stdout)
        data = json.loads(result.stdout)
        self.assertTrue(data["complete"])
        self.assertIsNone(data["gateway"])
        self.assertEqual(len(data["repos"]), 1)
        row = data["repos"][0]
        self.assertEqual(row["inspection"], json.loads((repo / "ECOSYSTEM.json").read_bytes())["inspection"])
        self.assertEqual(row["facts"], json.loads((repo / "site-facts.json").read_bytes()))
        verbs = [item["id"] for item in row["inspection"]["capabilities"] if item["kind"] == "cli"]
        self.assertEqual(verbs, sorted(EXPECTED_VERBS))

    def test_inspection_missing_ref_leaks_no_local_path_or_git_error(self):
        result = run_siso("inspect", "--ref", "no-such-revision", "--json")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stdout)["status"], "incomplete")
        self.assertNotIn(str(REPO), result.stdout + result.stderr)
        self.assertNotIn("no-such-revision", result.stdout + result.stderr)

    def test_ops_bridge_capacity_json_and_exit_3_deferral(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            clean_env = {"PATH": _make_clean_path(tmp_path), "SISO_BEDROCK_MACHINE_REPO": str(tmp_path / "missing-bm")}
            dry = run_siso("ops", "--dry-run", "--json", env=clean_env)
            self.assertEqual(dry.returncode, 0, dry.stderr)
            ddata = json.loads(dry.stdout)
            self.assertTrue(ddata["dry_run"])
            self.assertEqual(ddata["capacity_command"][-2:], ["capacity", "--json"])

            local = run_siso("ops", "--json", env=clean_env)
            self.assertEqual(local.returncode, 0, local.stdout + local.stderr)
            data = json.loads(local.stdout)
            self.assertTrue(data["ok"])
            self.assertFalse(data["siso_disk_installed"])
            self.assertTrue(data["fleet_tools"]["leases"])

            absent_machine = run_siso("ops", "--machine", "--json", env=clean_env)
            self.assertEqual(absent_machine.returncode, 2)

            # Happy path: siso-disk capacity --json -> exit 0
            bm_ok = tmp_path / "bm-ok"
            _make_fake_siso_disk(bm_ok, exit_code=0)
            ok_cap = run_siso("ops", "--capacity", "--bedrock-machine-repo", str(bm_ok), "--json", "--", "--jobs", "2")
            self.assertEqual(ok_cap.returncode, 0, ok_cap.stdout + ok_cap.stderr)
            odata = json.loads(ok_cap.stdout)
            self.assertTrue(odata["ok"])
            self.assertTrue(odata["admitted"])
            self.assertFalse(odata["deferred"])
            self.assertEqual(odata["capacity"]["data"]["argv"], ["capacity", "--json", "--jobs", "2"])

            # Negative case: exit 3 deferral/refusal propagated verbatim
            bm_defer = tmp_path / "bm-defer"
            fake_disk = _make_fake_siso_disk(bm_defer, exit_code=3)
            defer_cap = run_siso("ops", "--machine", "--json", env={"SISO_DISK_BIN": str(fake_disk)})
            self.assertEqual(defer_cap.returncode, 3)
            fdata = json.loads(defer_cap.stdout)
            self.assertFalse(fdata["ok"])
            self.assertFalse(fdata["admitted"])
            self.assertTrue(fdata["deferred"])
            self.assertEqual(fdata["exit_code"], 3)
            self.assertEqual(fdata["capacity"]["data"]["argv"], ["capacity", "--json"])

    def test_eval_verb_status_verify_and_export(self):
        status = run_siso("eval", "--json")
        self.assertEqual(status.returncode, 0, status.stderr)
        sdata = json.loads(status.stdout)
        self.assertTrue(sdata["ok"])
        self.assertEqual(sdata["jobs_frozen"], 40)
        self.assertEqual(sdata["verdict"], "DOES_NOT_BEAT_STOCK")
        self.assertEqual(sdata["status"], "measured")
        self.assertEqual(sdata["measured_runs"], 80)

        ver = run_siso("eval", "--verify", "--json")
        self.assertEqual(ver.returncode, 0, ver.stderr)
        self.assertTrue(json.loads(ver.stdout)["ok"])

        exp = run_siso("eval", "--export", "inspect")
        self.assertEqual(exp.returncode, 0, exp.stderr)
        self.assertEqual(json.loads(exp.stdout)["sample_count"], 40)


if __name__ == "__main__":
    unittest.main()
