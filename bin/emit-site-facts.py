#!/usr/bin/env python3
"""Emit or verify deterministic site-facts.json (schema siso.site-facts/1) in <2s with $0 tokens.

    emit-site-facts.py             write site-facts.json at the repo root
    emit-site-facts.py --check     exit 0 if site-facts.json matches live repo facts byte-for-byte
    emit-site-facts.py --stdout    print JSON to stdout without writing
    emit-site-facts.py --status    print concise human-readable status (used by `bin/agent-os status`)
"""
from __future__ import annotations

import argparse
from collections import Counter
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys

SCHEMA = "siso.site-facts/1"
OUTPUT_NAME = "site-facts.json"

TEST_NAME = re.compile(
    r"(?:^|/)(?:test_[^/]+\.(?:py|mjs|cjs|js|ts|mts|sh|bash)|"
    r"[^/]+[._-]test\.(?:py|mjs|cjs|js|ts|mts|sh|bash)|"
    r"[^/]+_test\.py)$"
)
NOT_TESTS = re.compile(r"(?:^|/)(?:fixtures|node_modules|_archive)/")


def tracked_files(root: Path) -> list[str]:
    done = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        capture_output=True,
        text=True,
    )
    if done.returncode == 0:
        files = {name for name in done.stdout.split("\0") if name and os.path.lexists(root / name)}
    else:
        files = {
            p.relative_to(root).as_posix()
            for p in root.rglob("*")
            if p.is_file() and ".git" not in p.relative_to(root).parts
        }
    files = {f for f in files if "/__pycache__/" not in f and not f.startswith("__pycache__/") and not f.endswith(".pyc")}
    files.add(OUTPUT_NAME)
    return sorted(files)


def is_test_file(rel: str) -> bool:
    if NOT_TESTS.search(rel):
        return False
    return bool(TEST_NAME.search(rel))


def load_agent_os_parts(root: Path) -> list[str]:
    agent_os_path = root / "bin" / "agent-os"
    if not agent_os_path.is_file():
        return []
    prev_bytecode = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        loader = importlib.machinery.SourceFileLoader("agent_os_cli_inspect", str(agent_os_path))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        if spec is None:
            return []
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        return sorted(getattr(module, "PARTS", {}).keys())
    finally:
        sys.dont_write_bytecode = prev_bytecode


def load_cli_verbs(root: Path) -> list[str]:
    siso_path = root / "bin" / "siso"
    if not siso_path.is_file():
        return load_agent_os_parts(root)
    prev_bytecode = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        loader = importlib.machinery.SourceFileLoader("siso_umbrella_cli_inspect", str(siso_path))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        if spec is None:
            return load_agent_os_parts(root)
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        verbs = getattr(module, "VERBS", {})
        return sorted(verbs.keys()) if verbs else load_agent_os_parts(root)
    finally:
        sys.dont_write_bytecode = prev_bytecode


def load_skill_packs(root: Path) -> list[str]:
    index_path = root / "runtime" / "skills" / "index.json"
    if not index_path.is_file():
        return []
    data = json.loads(index_path.read_text(encoding="utf-8"))
    return sorted(row["id"] for row in data.get("packs", []) if isinstance(row, dict) and isinstance(row.get("id"), str))


def count_eval_jobs(root: Path, contract: dict) -> dict:
    jobs_file = root / "work" / "evals" / contract.get("jobs_file", "jobs.jsonl")
    frozen = 0
    if jobs_file.is_file():
        frozen = sum(1 for line in jobs_file.read_text(encoding="utf-8").splitlines() if line.strip())
    target = int(contract.get("jobs", 40))
    contract_status = str(contract.get("status", "not_run"))
    is_pending = contract_status != "measured" or frozen == 0
    status = "PENDING" if is_pending else "MEASURED"
    completed = 0 if is_pending else frozen
    min_imp = round(float(contract.get("min_improvement", 0.20)) * 100)
    return {
        "status": status,
        "contract_schema": str(contract.get("schema", "siso.beat-stock/1")),
        "contract_status": contract_status,
        "jobs_completed": completed,
        "jobs_frozen": frozen,
        "jobs_target": target,
        "min_improvement_pct": min_imp,
        "summary": f"PENDING ({completed}/{target} run yet)" if is_pending else f"MEASURED ({completed}/{target})",
    }


def collect_facts(root: Path) -> dict:
    root = root.resolve()
    files = tracked_files(root)
    layers = json.loads((root / "layers.json").read_text(encoding="utf-8"))
    sources = json.loads((root / "SOURCES.json").read_text(encoding="utf-8"))
    manifest_path = root / "runtime" / "hooks" / "hooks.manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.is_file() else {}
    contract_path = root / "work" / "evals" / "contract.json"
    contract = json.loads(contract_path.read_text(encoding="utf-8")) if contract_path.is_file() else {}

    top_folders = sorted({name.split("/")[0] for name in files if "/" in name} - {".github"})
    test_files = [rel for rel in files if is_test_file(rel)]
    ext_counts = Counter(Path(rel).suffix or "none" for rel in test_files)

    modules = []
    for row in sources.get("sources", []):
        prefix = row["path"].rstrip("/") + "/"
        mod_files = [f for f in files if f.startswith(prefix)]
        modules.append(
            {
                "path": row["path"],
                "name": row["name"],
                "kind": "source",
                "license": row.get("license", "MIT"),
                "files": len(mod_files),
                "test_files": sum(1 for f in mod_files if is_test_file(f)),
            }
        )
    for row in sources.get("original", []):
        prefix = row["path"].rstrip("/") + "/"
        mod_files = [f for f in files if f.startswith(prefix)]
        modules.append(
            {
                "path": row["path"],
                "name": Path(row["path"]).name,
                "kind": "original",
                "license": "MIT",
                "files": len(mod_files),
                "test_files": sum(1 for f in mod_files if is_test_file(f)),
            }
        )
    modules.sort(key=lambda item: item["path"])

    hooks_list = manifest.get("hooks", [])
    hook_profiles = sorted((manifest.get("profiles") or {}).keys())
    cli_verbs = load_cli_verbs(root)
    agent_os_parts = load_agent_os_parts(root)
    skill_packs = load_skill_packs(root)
    evals = count_eval_jobs(root, contract)

    return {
        "schema": SCHEMA,
        "repo": "siso-os/agent-os",
        "domain": "agent-os",
        "site": "https://agent-os.sisolabs.space",
        "license": "MIT",
        "ships_to_clients": bool(layers.get("shipsToClients", False)),
        "evals_status": evals["status"],
        "top_level_folders": top_folders,
        "counts": {
            "tracked_files": len(files),
            "modules": len(modules),
            "hooks": len(hooks_list),
            "hook_profiles": len(hook_profiles),
            "skill_packs": len(skill_packs),
            "eval_jobs": evals["jobs_frozen"],
            "cli_verbs": len(cli_verbs),
            "agent_os_parts": len(agent_os_parts),
            "test_files": len(test_files),
            "test_files_by_ext": dict(sorted(ext_counts.items())),
        },
        "hook_profiles": hook_profiles,
        "skill_packs": skill_packs,
        "cli_verbs": cli_verbs,
        "agent_os_parts": agent_os_parts,
        "modules": modules,
        "receipts": {
            "transcript_forensics": {
                "transcripts": 700,
                "model_calls": 219630,
                "verify_land_wait_pct": 51.8,
                "github_polling_pct": 18.4,
                "github_polling_calls": 74392,
                "github_polls_per_pr_avg": 76,
                "context_reread_pct": 95.7,
                "source": "SISO 700-transcript forensic study (foundations-verdict)",
            },
            "codegraphd": {
                "index_seconds": 2.44,
                "reindex_ms": 69,
                "find_ms": 1.1,
                "callers_ms": 0.9,
                "source": "siso-codegraphd README benchmark receipt",
            },
            "evals": evals,
        },
    }


def render_json(facts: dict) -> str:
    return json.dumps(facts, indent=2) + "\n"


def format_status(facts: dict) -> str:
    c = facts["counts"]
    tf = facts["receipts"]["transcript_forensics"]
    cg = facts["receipts"]["codegraphd"]
    ev = facts["receipts"]["evals"]
    lines = [
        f"SISO Agent OS ({facts['repo']}) · {facts['license']} · ships_to_clients={str(facts['ships_to_clients']).lower()}",
        f"  layout   : {len(facts['top_level_folders'])} folders ({', '.join(facts['top_level_folders'])})",
        f"  inventory: {c['tracked_files']} files · {c['modules']} modules · {c['skill_packs']} skill packs · {c['eval_jobs']} frozen eval jobs · {c['test_files']} test files · {c['cli_verbs']} CLI verbs",
        f"  hooks    : {c['hooks']} canonical hooks across {c['hook_profiles']} composable profiles ({', '.join(facts['hook_profiles'])})",
        f"  receipts : {tf['transcripts']} transcripts / {tf['model_calls']:,} calls -> {tf['verify_land_wait_pct']}% verify-land-wait, {tf['github_polling_pct']}% ({tf['github_polling_calls']:,} calls, ~{tf['github_polls_per_pr_avg']}/PR) GH polling",
        f"  codegraph: {cg['index_seconds']} s cold index · {cg['reindex_ms']} ms reindex · {cg['find_ms']} ms find · {cg['callers_ms']} ms callers",
        f"  40-job   : {ev['summary']} (target >= {ev['min_improvement_pct']}% lower cost/surviving change)",
        f"  site     : {facts['site']}",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Emit or verify deterministic site-facts.json.")
    parser.add_argument("--root", default=Path(__file__).resolve().parents[1], type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="verify committed site-facts.json matches live facts")
    mode.add_argument("--stdout", action="store_true", help="print JSON to stdout instead of writing")
    mode.add_argument("--status", action="store_true", help="print concise human-readable status")
    args = parser.parse_args(argv)

    facts = collect_facts(args.root)
    payload = render_json(facts)

    if args.status:
        print(format_status(facts))
        return 0
    if args.stdout:
        sys.stdout.write(payload)
        return 0

    target = args.root.resolve() / OUTPUT_NAME
    if args.check:
        if not target.is_file():
            print(f"site-facts: MISSING {target} (run `python3 bin/emit-site-facts.py`)", file=sys.stderr)
            return 1
        actual = target.read_text(encoding="utf-8")
        if actual != payload:
            print(
                f"site-facts: DRIFT detected in {OUTPUT_NAME} (run `python3 bin/emit-site-facts.py` to refresh)",
                file=sys.stderr,
            )
            return 1
        c = facts["counts"]
        print(
            f"site-facts: OK ({c['tracked_files']} files, {c['modules']} modules, "
            f"{c['hooks']} hooks, {c['test_files']} test files, evals={facts['evals_status']})"
        )
        return 0

    target.write_text(payload, encoding="utf-8")
    c = facts["counts"]
    print(
        f"site-facts: wrote {OUTPUT_NAME} ({c['tracked_files']} files, {c['modules']} modules, "
        f"{c['hooks']} hooks, {c['test_files']} test files, evals={facts['evals_status']})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
