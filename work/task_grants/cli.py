#!/usr/bin/env python3
"""CLI for Scoped Per-Task Ephemeral Agent Grants (`siso.task-grant/1`).

Usage:
    python3 -m work.task_grants issue --task-id T1 --agent-role builder \
        --repo siso-os/agent-os --path-glob 'work/task_grants/**' \
        --action read_file --action write_file \
        --forbidden-house tenant-alpha --forbidden-house north-star \
        --spend-cap-cents 100 --ttl-seconds 900 \
        --key-env TASK_GRANT_KEY --json

    python3 -m work.task_grants verify --grant grant.json \
        --action write_file --repo siso-os/agent-os --path work/task_grants/a.py \
        --key-env TASK_GRANT_KEY --json

Exit codes:
    0  ALLOW / ISSUED
    1  DENY / POLICY REFUSAL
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
    from work.task_grants.grants import (
        DEFAULT_TTL_SECONDS,
        GrantPolicyError,
        GrantSchemaError,
        issue_grant,
        verify_action,
    )
else:
    from .grants import (
        DEFAULT_TTL_SECONDS,
        GrantPolicyError,
        GrantSchemaError,
        issue_grant,
        verify_action,
    )


def _resolve_signing_key(args: argparse.Namespace) -> str:
    if args.key_file is not None:
        p = Path(args.key_file)
        if not p.is_file():
            raise GrantSchemaError(f"signing key file not found: {p}")
        return p.read_text(encoding="utf-8").strip()
    if args.key_env:
        val = os.environ.get(args.key_env)
        if not val:
            raise GrantSchemaError(f"signing key env var {args.key_env!r} is unset or empty")
        return val.strip()
    raise GrantSchemaError("provide --key-env or --key-file")


def _load_json_source(source: str, *, label: str) -> dict[str, Any]:
    if source == "-":
        raw = sys.stdin.read()
    else:
        p = Path(source)
        if not p.is_file():
            raise GrantSchemaError(f"{label} file not found: {source}")
        raw = p.read_text(encoding="utf-8")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise GrantSchemaError(f"invalid JSON in {label}: {exc}") from exc
    if not isinstance(data, dict):
        raise GrantSchemaError(f"{label} must be a JSON object")
    return data


def _add_key_args(cmd: argparse.ArgumentParser) -> None:
    grp = cmd.add_mutually_exclusive_group(required=True)
    grp.add_argument("--key-env", default=None, help="Env var holding HMAC-SHA256 signing key (>=16 bytes).")
    grp.add_argument("--key-file", default=None, help="File holding HMAC-SHA256 signing key (>=16 bytes).")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="task-grants",
        description="Scoped Per-Task Ephemeral Agent Grants (HMAC-SHA256 least-privilege tokens).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    issue_cmd = sub.add_parser("issue", help="Mint a signed siso.task-grant/1 capability token.")
    issue_cmd.add_argument("--task-id", required=True)
    issue_cmd.add_argument("--agent-role", required=True)
    issue_cmd.add_argument("--house", default=None)
    issue_cmd.add_argument("--repo", dest="repos", action="append", required=True, help="Repeatable org/repo.")
    issue_cmd.add_argument("--path-glob", dest="path_globs", action="append", required=True, help="Repeatable repo-relative glob.")
    issue_cmd.add_argument("--action", dest="actions", action="append", required=True, help="Repeatable least-privilege verb.")
    issue_cmd.add_argument("--forbidden-house", dest="forbidden_houses", action="append", default=[])
    issue_cmd.add_argument("--spend-cap-cents", type=int, default=0)
    issue_cmd.add_argument("--ttl-seconds", type=int, default=None)
    issue_cmd.add_argument("--issued-at", default=None)
    issue_cmd.add_argument("--expires-at", default=None)
    issue_cmd.add_argument("--key-id", default="default")
    issue_cmd.add_argument("--out", type=Path, default=None, help="Optional output path for grant JSON.")
    issue_cmd.add_argument("--json", action="store_true", help="Emit grant JSON to stdout.")
    _add_key_args(issue_cmd)

    verify_cmd = sub.add_parser("verify", help="Verify an agent action against a signed siso.task-grant/1 token.")
    verify_cmd.add_argument("--grant", required=True, help="Path to grant JSON file, or '-' for stdin.")
    verify_cmd.add_argument("--action-json", default=None, help="Path to action JSON file (or '-' if --grant is not '-').")
    verify_cmd.add_argument("--action", default=None, help="Action verb (when not using --action-json).")
    verify_cmd.add_argument("--repo", default=None, help="Target org/repo.")
    verify_cmd.add_argument("--path", default=None, help="Target repo-relative path.")
    verify_cmd.add_argument("--house", default=None, help="Target house/tenant boundary label.")
    verify_cmd.add_argument("--target", default=None, help="Optional external target/URL.")
    verify_cmd.add_argument("--spend-cents", type=int, default=0)
    verify_cmd.add_argument("--spent-so-far-cents", type=int, default=0)
    verify_cmd.add_argument("--now", default=None, help="Override UTC ISO-8601 timestamp.")
    verify_cmd.add_argument("--json", action="store_true", help="Emit siso.task-grant-verify/1 JSON to stdout.")
    _add_key_args(verify_cmd)

    return parser


def _emit(payload: dict[str, Any], *, as_json: bool, human_text: str) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False))
    else:
        print(human_text)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        return 0 if code == 0 else 2

    as_json = bool(getattr(args, "json", False))

    if args.command == "issue":
        try:
            key = _resolve_signing_key(args)
            ttl = args.ttl_seconds if (args.ttl_seconds is not None or args.expires_at is not None) else DEFAULT_TTL_SECONDS
            grant = issue_grant(
                task_id=args.task_id,
                agent_role=args.agent_role,
                house=args.house,
                allowed_repos=args.repos,
                allowed_path_globs=args.path_globs,
                allowed_actions=args.actions,
                forbidden_houses=args.forbidden_houses,
                spend_cap_cents=args.spend_cap_cents,
                ttl_seconds=ttl,
                issued_at=args.issued_at,
                expires_at=args.expires_at,
                key_id=args.key_id,
                signing_key=key,
            )
        except GrantPolicyError as exc:
            err = {"verdict": "DENY", "exit_code": 1, "error": str(exc)}
            if as_json:
                print(json.dumps(err, indent=2, sort_keys=True))
            else:
                print(f"task-grants DENY: {exc}", file=sys.stderr)
            return 1
        except (GrantSchemaError, OSError, ValueError) as exc:
            err = {"verdict": "ERROR", "exit_code": 2, "error": str(exc)}
            if as_json:
                print(json.dumps(err, indent=2, sort_keys=True))
            else:
                print(f"task-grants ERROR: {exc}", file=sys.stderr)
            return 2

        if args.out is not None:
            args.out.write_text(json.dumps(grant, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        _emit(
            grant,
            as_json=as_json,
            human_text=(
                f"task-grants ISSUED grant_id={grant['grant_id']} task={grant['task_id']} "
                f"role={grant['agent_role']} expires_at={grant['expires_at']}"
            ),
        )
        return 0

    if args.command == "verify":
        try:
            key = _resolve_signing_key(args)
            if args.grant == "-" and args.action_json == "-":
                raise GrantSchemaError("--grant and --action-json cannot both read from stdin ('-')")
            grant = _load_json_source(args.grant, label="grant")
            if args.action_json is not None:
                action = _load_json_source(args.action_json, label="action")
            else:
                if not args.action:
                    raise GrantSchemaError("provide either --action-json or --action")
                action = {
                    "action": args.action,
                    "repo": args.repo,
                    "path": args.path,
                    "house": args.house,
                    "target": args.target,
                    "spend_cents": args.spend_cents,
                    "spent_so_far_cents": args.spent_so_far_cents,
                }
            receipt = verify_action(grant, action, key, args.now)
        except (GrantSchemaError, OSError, ValueError) as exc:
            err = {"verdict": "ERROR", "allowed": False, "exit_code": 2, "error": str(exc)}
            if as_json:
                print(json.dumps(err, indent=2, sort_keys=True))
            else:
                print(f"task-grants ERROR: {exc}", file=sys.stderr)
            return 2

        _emit(
            receipt,
            as_json=as_json,
            human_text=(
                f"task-grants verdict={receipt['verdict']} grant_id={receipt['grant_id']} "
                f"reasons={','.join(receipt['reasons']) or 'none'}"
            ),
        )
        return int(receipt["exit_code"])

    return 2


if __name__ == "__main__":
    sys.exit(main())
