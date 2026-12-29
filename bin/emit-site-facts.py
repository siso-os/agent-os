#!/usr/bin/env python3
"""Regenerate the tracked inspection, site facts, boot page and README inventory."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from inspect_ecosystem import OUTPUTS, InspectionError, Tree, check_tree, collect, drift


def collect_facts(root: Path) -> dict:
    """Native site-facts/1 adapter for existing callers."""
    return collect(Tree(root))[0]


def format_status(facts: dict) -> str:
    c = facts["counts"]
    tf = facts["receipts"]["transcript_forensics"]
    cg = facts["receipts"]["codegraphd"]
    ev = facts["receipts"]["evals"]
    skills = facts["receipts"]["skills"]
    lines = [
        f"SISO Agent OS ({facts['repo']}) · {facts['license']} · ships_to_clients={str(facts['ships_to_clients']).lower()}",
        f"  layout   : {len(facts['top_level_folders'])} folders ({', '.join(facts['top_level_folders'])})",
        f"  inventory: {c['tracked_files']} files · {c['modules']} modules · {c['skill_packs']} skill packs · {c['eval_jobs']} frozen eval jobs · {c['test_files']} test files · {c['cli_verbs']} CLI verbs",
        f"  skills   : {skills['signature_status']} ({c['skills_unsigned_count']}/{c['skill_packs']} without signatures)",
        f"  hooks    : {c['hooks']} canonical hooks across {c['hook_profiles']} composable profiles ({', '.join(facts['hook_profiles'])})",
        f"  receipts : {tf['transcripts']} transcripts / {tf['model_calls']:,} calls -> {tf['verify_land_wait_pct']}% verify-land-wait, {tf['github_polling_pct']}% ({tf['github_polling_calls']:,} calls, ~{tf['github_polls_per_pr_avg']}/PR) GH polling",
        f"  codegraph: {cg['index_seconds']} s cold index · {cg['reindex_ms']} ms reindex · {cg['find_ms']} ms find · {cg['callers_ms']} ms callers",
        f"  40-job   : {ev['summary']} (target >= {ev['min_improvement_pct']}% lower cost/surviving change)",
        f"  site     : {facts['site']}",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=Path(__file__).resolve().parents[1], type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--write", action="store_true", help="regenerate all four tracked outputs")
    mode.add_argument("--check", action="store_true", help="compare all four outputs byte for byte")
    mode.add_argument("--check-tree", action="store_true",
                      help="render the tree and check the committed outputs agree; counts and digests may be old")
    mode.add_argument("--stdout", action="store_true", help="print the public site facts")
    mode.add_argument("--status", action="store_true", help="show native inventory and eval status")
    parser.add_argument("--native", action="store_true", help="with --stdout, emit site-facts/1 detail")
    args = parser.parse_args(argv)
    if args.native and not args.stdout:
        parser.error("--native requires --stdout")
    try:
        tree = Tree(args.root)
        facts, outputs = collect(tree)
        if args.status:
            print(format_status(facts))
            return 0
        if args.stdout:
            if args.native:
                print(json.dumps(facts, indent=2))
            else:
                sys.stdout.buffer.write(outputs["site-facts.json"])
            return 0
        if args.check or args.check_tree:
            problems = drift(tree, outputs) if args.check else check_tree(args.root, tree, outputs)
            if problems:
                print(*problems, "Run python3 bin/emit-site-facts.py to refresh.", sep="\n", file=sys.stderr)
                return 1
        else:
            for path in OUTPUTS:
                if tree.files.get(path) != outputs[path]:
                    (args.root / path).write_bytes(outputs[path])
        counts = facts["counts"]
        print(f"site-facts: {'OK' if args.check or args.check_tree else 'wrote'} ({len(outputs)} outputs, "
              f"{counts['tracked_files']} files, {counts['cli_verbs']} verbs, evals={facts['evals_status']})")
        return 0
    except InspectionError as exc:
        print(f"site-facts: {exc}", file=sys.stderr)
        return exc.exit_code
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, SyntaxError, OSError):
        print("site-facts: invalid tracked input", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
