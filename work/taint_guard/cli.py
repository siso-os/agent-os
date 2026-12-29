#!/usr/bin/env python3
"""CLI for the Cross-Tool & Memory Prompt-Taint Tracker (`siso.taint-trace/1`).

Usage:
    python3 -m work.taint_guard check <trace.json|-> [--json]
        [--approval-key-env ENV | --approval-key-file PATH] [--now ISO]

Exit codes:
    0  ALLOW
    1  BLOCK
    2  ERROR
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from work.taint_guard.tracker import TraceSchemaError, evaluate_trace
else:
    from .tracker import TraceSchemaError, evaluate_trace


def _load_trace(source: str) -> dict[str, Any]:
    if source == "-":
        raw = sys.stdin.read()
    else:
        path = Path(source)
        if not path.is_file():
            raise TraceSchemaError(f"trace file not found: {source}")
        raw = path.read_text(encoding="utf-8")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise TraceSchemaError(f"invalid JSON trace: {exc}") from exc
    if not isinstance(data, dict):
        raise TraceSchemaError("trace root must be a JSON object")
    return data


def _resolve_approval_key(args: argparse.Namespace) -> str | None:
    if args.approval_key_file is not None:
        p = Path(args.approval_key_file)
        if not p.is_file():
            raise TraceSchemaError(f"approval key file not found: {p}")
        return p.read_text(encoding="utf-8").strip()
    if args.approval_key_env:
        val = os.environ.get(args.approval_key_env)
        if not val:
            raise TraceSchemaError(f"approval key env var {args.approval_key_env!r} is unset or empty")
        return val.strip()
    return None


def _format_human(receipt: dict[str, Any]) -> str:
    s = receipt["summary"]
    lines = [
        f"taint-guard verdict={receipt['verdict']} trace={receipt['trace_id']} "
        f"steps={s['steps_evaluated']} violations={s['violations_total']} "
        f"overrides={s['approved_overrides_total']}"
    ]
    for v in receipt["violations"]:
        lines.append(
            f"  [BLOCK] {v['rule_id']} step={v['step_id']} tool={v['tool']} "
            f"target={v['target']!r} reason={v['reason']} taint={','.join(v['taint_labels'])}"
        )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="taint-guard",
        description="Cross-Tool & Memory Prompt-Taint Tracker (Rule of Two + Memory Poisoning Wall).",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    check_cmd = sub.add_parser("check", help="Evaluate an agent execution trace JSON file or stdin ('-').")
    check_cmd.add_argument("trace", help="Path to siso.taint-trace/1 JSON file, or '-' for stdin.")
    check_cmd.add_argument("--json", action="store_true", help="Emit siso.taint-receipt/1 JSON to stdout.")
    key_group = check_cmd.add_mutually_exclusive_group()
    key_group.add_argument("--approval-key-env", default=None, help="Env var holding HMAC key for signed approvals.")
    key_group.add_argument("--approval-key-file", default=None, help="File holding HMAC key for signed approvals.")
    check_cmd.add_argument("--now", default=None, help="Override UTC ISO-8601 timestamp for deterministic expiry checks.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        return 0 if code == 0 else 2

    if args.command == "check":
        try:
            trace = _load_trace(args.trace)
            key = _resolve_approval_key(args)
            receipt = evaluate_trace(trace, approval_signing_key=key, now_iso=args.now)
        except (TraceSchemaError, OSError, ValueError) as exc:
            err_payload = {
                "schema": "siso.taint-receipt/1",
                "verdict": "ERROR",
                "allowed": False,
                "exit_code": 2,
                "error": str(exc),
            }
            if args.json:
                print(json.dumps(err_payload, indent=2, sort_keys=True, ensure_ascii=False))
            else:
                print(f"taint-guard ERROR: {exc}", file=sys.stderr)
            return 2

        if args.json:
            print(json.dumps(receipt, indent=2, sort_keys=True, ensure_ascii=False))
        else:
            print(_format_human(receipt))
        return int(receipt["exit_code"])

    return 2


if __name__ == "__main__":
    sys.exit(main())
