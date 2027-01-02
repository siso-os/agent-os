#!/usr/bin/env python3
"""CLI for the append-safe Ask / Intent Ledger (`work/intent_ledger`)."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Sequence

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from work.intent_ledger.ledger import (  # type: ignore[no-redef]
        DEFAULT_STALE_AFTER_SECONDS,
        DEFAULT_WARN_BEFORE_SECONDS,
        VALID_PRIORITIES,
        VALID_STATES,
        CorruptLedgerError,
        IntentLedger,
        InvalidTransitionError,
        LedgerError,
        check_drift,
        check_sla,
        summarize,
    )
else:
    from .ledger import (
        DEFAULT_STALE_AFTER_SECONDS,
        DEFAULT_WARN_BEFORE_SECONDS,
        VALID_PRIORITIES,
        VALID_STATES,
        CorruptLedgerError,
        IntentLedger,
        InvalidTransitionError,
        LedgerError,
        check_drift,
        check_sla,
        summarize,
    )


def _read_lines(path: str | None) -> list[str]:
    if not path:
        return []
    return [line.strip() for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]


def _emit(payload: object, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return
    if isinstance(payload, list):
        if not payload:
            print("(no asks)")
            return
        for row in payload:
            due = f" due={row['due_at']}" if row.get("due_at") else ""
            owner = row.get("owner") or "(unassigned)"
            print(f"{row['ask_id']}  [{row['state']}]  {row['priority']}  owner={owner}  ch={row['channel']}{due}  {row['title']}")
        return
    if isinstance(payload, dict):
        print(json.dumps(payload, indent=2, sort_keys=True))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="intent-ledger",
        description="Append-safe deterministic Ask / Intent Ledger with drift, orphan, and SLA checks.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_add = sub.add_parser("add", help="Append a new ask to the ledger")
    p_add.add_argument("--ledger", required=True, help="Path to JSONL ledger file")
    p_add.add_argument("--title", required=True, help="Short description of the ask")
    p_add.add_argument("--channel", required=True, help="Source channel (e.g. ops-chat, github, email)")
    p_add.add_argument("--owner", default="", help="Assigned owner or worker id")
    p_add.add_argument("--requester", default="", help="Who requested the ask")
    p_add.add_argument("--source-ref", default="", help="Stable upstream message/issue reference")
    p_add.add_argument("--priority", default="p2", choices=VALID_PRIORITIES)
    p_add.add_argument("--state", default="open", choices=("open", "in_progress"))
    p_add.add_argument("--due-at", default=None, help="SLA deadline in ISO-8601 UTC")
    p_add.add_argument("--created-at", default=None, help="Creation timestamp in ISO-8601 UTC")
    p_add.add_argument("--id", dest="ask_id", default=None, help="Explicit ask_id override")
    p_add.add_argument("--note", default=None, help="Optional initial note")
    p_add.add_argument("--idempotent", action="store_true", help="Return existing ask when identical ID/title/channel exists")
    p_add.add_argument("--json", action="store_true", dest="as_json")

    p_upd = sub.add_parser("update", help="Append a validated state or metadata update")
    p_upd.add_argument("--ledger", required=True, help="Path to JSONL ledger file")
    p_upd.add_argument("--id", dest="ask_id", required=True, help="Existing ask_id")
    p_upd.add_argument("--state", default=None, choices=VALID_STATES)
    p_upd.add_argument("--owner", default=None)
    p_upd.add_argument("--due-at", default=None)
    p_upd.add_argument("--priority", default=None, choices=VALID_PRIORITIES)
    p_upd.add_argument("--note", default=None)
    p_upd.add_argument("--resolution", default=None)
    p_upd.add_argument("--drop-reason", default=None, help="Required when transitioning to dropped_explicit")
    p_upd.add_argument("--updated-at", default=None, help="Update timestamp in ISO-8601 UTC")
    p_upd.add_argument("--json", action="store_true", dest="as_json")

    p_list = sub.add_parser("list", help="List materialized asks")
    p_list.add_argument("--ledger", required=True, help="Path to JSONL ledger file")
    p_list.add_argument("--state", default=None, choices=VALID_STATES)
    p_list.add_argument("--owner", default=None)
    p_list.add_argument("--channel", default=None)
    p_list.add_argument("--open-only", action="store_true")
    p_list.add_argument("--json", action="store_true", dest="as_json")

    p_drift = sub.add_parser("check-drift", help="Fail on silent drops, stale asks, or dead/orphaned owners")
    p_drift.add_argument("--ledger", required=True, help="Path to JSONL ledger file")
    p_drift.add_argument("--stale-seconds", type=int, default=DEFAULT_STALE_AFTER_SECONDS)
    p_drift.add_argument("--now", default=None, help="Reference timestamp in ISO-8601 UTC")
    p_drift.add_argument("--active-owner", action="append", default=None, help="Live owner id (repeatable)")
    p_drift.add_argument("--active-owners-file", default=None, help="File with one live owner id per line")
    p_drift.add_argument("--expected-id", action="append", default=None, help="Expected ask_id that must exist (repeatable)")
    p_drift.add_argument("--expected-ids-file", default=None, help="File with one expected ask_id per line")
    p_drift.add_argument("--json", action="store_true", dest="as_json")

    p_sla = sub.add_parser("check-sla", help="Fail on SLA breaches and report upcoming SLA warnings")
    p_sla.add_argument("--ledger", required=True, help="Path to JSONL ledger file")
    p_sla.add_argument("--warn-seconds", type=int, default=DEFAULT_WARN_BEFORE_SECONDS)
    p_sla.add_argument("--now", default=None, help="Reference timestamp in ISO-8601 UTC")
    p_sla.add_argument("--strict-warnings", action="store_true", help="Exit 1 on SLA warnings too")
    p_sla.add_argument("--json", action="store_true", dest="as_json")

    p_sum = sub.add_parser("summary", help="Emit ledger state, drift, and SLA summary")
    p_sum.add_argument("--ledger", required=True, help="Path to JSONL ledger file")
    p_sum.add_argument("--stale-seconds", type=int, default=DEFAULT_STALE_AFTER_SECONDS)
    p_sum.add_argument("--warn-seconds", type=int, default=DEFAULT_WARN_BEFORE_SECONDS)
    p_sum.add_argument("--now", default=None, help="Reference timestamp in ISO-8601 UTC")
    p_sum.add_argument("--active-owner", action="append", default=None)
    p_sum.add_argument("--expected-id", action="append", default=None)
    p_sum.add_argument("--json", action="store_true", dest="as_json")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    ledger = IntentLedger(args.ledger)

    try:
        if args.command == "add":
            rec = ledger.add(
                title=args.title,
                channel=args.channel,
                owner=args.owner,
                requester=args.requester,
                source_ref=args.source_ref,
                priority=args.priority,
                created_at=args.created_at,
                due_at=args.due_at,
                ask_id=args.ask_id,
                state=args.state,
                note=args.note,
                idempotent=args.idempotent,
            )
            _emit(rec.to_dict(), as_json=args.as_json)
            return 0

        if args.command == "update":
            rec = ledger.update(
                args.ask_id,
                state=args.state,
                owner=args.owner,
                due_at=args.due_at,
                priority=args.priority,
                note=args.note,
                resolution=args.resolution,
                drop_reason=args.drop_reason,
                updated_at=args.updated_at,
            )
            _emit(rec.to_dict(), as_json=args.as_json)
            return 0

        if args.command == "list":
            rows = [
                r.to_dict()
                for r in ledger.list(
                    state=args.state,
                    owner=args.owner,
                    channel=args.channel,
                    open_only=args.open_only,
                )
            ]
            _emit(rows, as_json=args.as_json)
            return 0

        if args.command == "check-drift":
            owners: list[str] | None = None
            if args.active_owner is not None or args.active_owners_file is not None:
                owners = [*(args.active_owner or []), *_read_lines(args.active_owners_file)]
            expected: list[str] | None = None
            if args.expected_id is not None or args.expected_ids_file is not None:
                expected = [*(args.expected_id or []), *_read_lines(args.expected_ids_file)]
            report = check_drift(
                ledger,
                now=args.now,
                stale_after_seconds=args.stale_seconds,
                active_owners=owners,
                expected_ids=expected,
            )
            _emit(report, as_json=args.as_json)
            return 0 if report["ok"] else 1

        if args.command == "check-sla":
            report = check_sla(
                ledger,
                now=args.now,
                warn_before_seconds=args.warn_seconds,
                strict_warnings=args.strict_warnings,
            )
            _emit(report, as_json=args.as_json)
            return 0 if report["ok"] else 1

        if args.command == "summary":
            report = summarize(
                ledger,
                now=args.now,
                stale_after_seconds=args.stale_seconds,
                warn_before_seconds=args.warn_seconds,
                active_owners=args.active_owner,
                expected_ids=args.expected_id,
            )
            _emit(report, as_json=args.as_json)
            return 0 if report["ok"] else 1

    except (InvalidTransitionError, CorruptLedgerError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, sort_keys=True), file=sys.stderr)
        return 1
    except LedgerError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, sort_keys=True), file=sys.stderr)
        return 2

    return 2


if __name__ == "__main__":
    sys.exit(main())
