#!/usr/bin/env python3
"""CLI for the Anti-ToxicSkills Executable Quarantine Scanner.

Usage:
    python3 -m work.skill_guard scan <path...> [--json] [--strict]
        [--forbidden-pattern <regex>]... [--ignore-file <json>]
        [--allowlist <json>] [--quarantine-dir <dir>] [--apply-quarantine]

Exit codes:
    0  ALLOW
    1  QUARANTINE
    2  ERROR
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from work.skill_guard.scanner import ScanConfig, scan_paths
else:
    from .scanner import ScanConfig, scan_paths


def _format_human(receipt: dict[str, Any]) -> str:
    summary = receipt["summary"]
    sev = summary["counts_by_severity"]
    lines = [
        f"skill-guard verdict={receipt['verdict']} "
        f"files={summary['files_scanned']} symlinks={summary['symlinks_inspected']} "
        f"findings={summary['findings_total']} "
        f"(CRITICAL={sev['CRITICAL']} HIGH={sev['HIGH']} MEDIUM={sev['MEDIUM']}) "
        f"suppressed={summary['suppressed_total']} "
        f"quarantine_mode={receipt['quarantine_plan']['mode']}"
    ]
    for err in receipt["errors"]:
        lines.append(f"  ERROR: {err}")
    for inv in receipt["allowlist_invalidations"]:
        lines.append(
            f"  ALLOWLIST-INVALIDATED {inv['path']}: hash={inv['actual_sha256'][:12]} "
            f"(expected {','.join(h[:12] for h in inv['expected_sha256'])})"
        )
    for finding in receipt["findings"]:
        qtag = "QUARANTINE" if finding["quarantine"] else "WARN"
        lines.append(
            f"  [{finding['severity']}/{qtag}] {finding['rule_id']} "
            f"{finding['file']}:{finding['line']} -> {finding['evidence_excerpt']}"
        )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="skill-guard",
        description="Anti-ToxicSkills executable quarantine scanner (read-only by default).",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    scan_cmd = sub.add_parser("scan", help="Scan one or more skill files or directories.")
    scan_cmd.add_argument("paths", nargs="+", help="Skill directories or files to scan.")
    scan_cmd.add_argument("--json", action="store_true", help="Emit siso.skill-guard/1 JSON receipt to stdout.")
    scan_cmd.add_argument("--strict", action="store_true", help="Quarantine on MEDIUM+ findings (default: HIGH+).")
    scan_cmd.add_argument(
        "--forbidden-pattern",
        action="append",
        default=[],
        metavar="REGEX",
        help="Repeatable regex for cross-seat or forbidden boundary enforcement.",
    )
    scan_cmd.add_argument("--ignore-file", type=Path, default=None, help="JSON ignore-pattern file.")
    scan_cmd.add_argument(
        "--allowlist",
        type=Path,
        default=None,
        help="SHA-256 hash-pinned allowlist JSON (auto-invalidates on any byte mutation).",
    )
    scan_cmd.add_argument(
        "--quarantine-dir",
        type=Path,
        default=None,
        help="Quarantine destination directory (dry-run plan unless --apply-quarantine is set).",
    )
    scan_cmd.add_argument(
        "--apply-quarantine",
        action="store_true",
        help="Move quarantined files (or neutralize dangerous symlinks) into --quarantine-dir.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        return 0 if code == 0 else 2

    if args.command == "scan":
        config = ScanConfig(
            strict=bool(args.strict),
            forbidden_patterns=tuple(args.forbidden_pattern or ()),
            ignore_file=args.ignore_file,
            allowlist_file=args.allowlist,
            quarantine_dir=args.quarantine_dir,
            apply_quarantine=bool(args.apply_quarantine),
        )
        receipt = scan_paths(args.paths, config=config)
        if args.json:
            print(json.dumps(receipt, indent=2, sort_keys=True, ensure_ascii=False))
        else:
            print(_format_human(receipt))
        return int(receipt["exit_code"])

    return 2


if __name__ == "__main__":
    sys.exit(main())
