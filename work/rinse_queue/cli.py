#!/usr/bin/env python3
"""CLI for work.rinse_queue.

Usage:
    python3 -m work.rinse_queue <enqueue|next|admit|compile-failure|status> ... [--json]

Exit codes:
    0  pass / admit / clean abstention
    1  reject / fail-closed gate failure / tamper failure
    2  input, schema, file, or illegal state transition error
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from work.rinse_queue.failure_to_gate import compile_failure_batch
from work.rinse_queue.queue import RinseQueue, StateTransitionError, parse_utc
from work.rinse_queue.scars_ingest import ingest_scars_file


def _read_json_input(path_str: str) -> Any:
    if path_str == "-":
        raw = sys.stdin.read()
    else:
        raw = Path(path_str).read_text(encoding="utf-8")
    return json.loads(raw)


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        sys.stdout.write(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
        return
    # Compact human-readable fallback when --json is omitted.
    sys.stdout.write(json.dumps(payload, sort_keys=True, ensure_ascii=False) + "\n")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m work.rinse_queue",
        description="Self-Verifying Rinse Queue & Failure-to-Gate Compiler.",
    )
    parser.add_argument("--json", action="store_true", dest="global_json", help="Emit deterministic JSON output")
    sub = parser.add_subparsers(dest="command", required=True)

    p_enq = sub.add_parser("enqueue", help="Enqueue shards from siso.shard/1 or shard_compiler.py batch JSON")
    p_enq.add_argument("--queue", type=Path, required=True, help="Path to queue state JSON file")
    p_enq.add_argument("--input", required=True, help="Path to shard batch JSON (or - for stdin)")
    p_enq.add_argument("--now", default=None, help="Optional UTC ISO-8601 timestamp override")
    p_enq.add_argument("--json", action="store_true", help="Emit deterministic JSON output")

    p_next = sub.add_parser("next", help="Select next deterministic batch ordered by (tier, -priority_score, slug)")
    p_next.add_argument("--queue", type=Path, required=True, help="Path to queue state JSON file")
    p_next.add_argument("--limit", type=int, default=1, help="Maximum candidates to return (default: 1)")
    p_next.add_argument("--claim", action="store_true", help="Transition selected items queued -> in_progress")
    p_next.add_argument("--now", default=None, help="Optional UTC ISO-8601 timestamp override")
    p_next.add_argument("--json", action="store_true", help="Emit deterministic JSON output")

    p_admit = sub.add_parser("admit", help="Evaluate all 5 Anti-Goodhart gates and emit SHA-256 OutcomeReceipt")
    p_admit.add_argument("--queue", type=Path, required=True, help="Path to queue state JSON file")
    p_admit.add_argument("--slug", required=True, help="Queued/in_progress item slug")
    p_admit.add_argument("--evidence", required=True, help="Path to candidate admission evidence JSON (or - for stdin)")
    p_admit.add_argument("--start", action="store_true", help="Auto-transition queued -> in_progress before admitting")
    p_admit.add_argument("--now", default=None, help="Optional UTC ISO-8601 timestamp override")
    p_admit.add_argument("--max-age-hours", type=float, default=24.0, help="Max age for cross-family review receipt")
    p_admit.add_argument("--json", action="store_true", help="Emit deterministic JSON output")

    p_comp = sub.add_parser("compile-failure", help="Compile siso.failure-event/1 into deduplicated siso.gate-spec/1")
    p_comp.add_argument("--input", required=True, help="Path to failure event or batch JSON (or - for stdin)")
    p_comp.add_argument("--out", type=Path, default=None, help="Optional output file path for compiled gate specs")
    p_comp.add_argument("--json", action="store_true", help="Emit deterministic JSON output")

    p_ing = sub.add_parser("ingest-scars", help="Ingest a siso.scars/1 SCARS.json into Bedrock candidates and rinse_queue shards")
    p_ing.add_argument("--input", type=Path, required=True, help="Path to source SCARS.json (read-only)")
    p_ing.add_argument("--source-label", default=None, help="Label for source repo (defaults to parent directory name)")
    p_ing.add_argument("--target-repo", default=None, help="Optional ADR-0031 target repo override")
    p_ing.add_argument("--only-id", action="append", default=None, help="Restrict ingestion to specific scar id (repeatable)")
    p_ing.add_argument("--guards", default=None, help="Filter scars by guards value (e.g. tooling)")
    p_ing.add_argument("--limit", type=int, default=None, help="Maximum accepted candidates to emit")
    p_ing.add_argument("--enqueue-to", type=Path, default=None, help="Optional rinse_queue JSON path to enqueue emitted shards into")
    p_ing.add_argument("--out", type=Path, default=None, help="Optional output file path for ingestion report JSON")
    p_ing.add_argument("--json", action="store_true", help="Emit deterministic JSON output")

    p_status = sub.add_parser("status", help="Inspect queue counts, upcoming candidates, and verify receipt hashes")
    p_status.add_argument("--queue", type=Path, required=True, help="Path to queue state JSON file")
    p_status.add_argument("--json", action="store_true", help="Emit deterministic JSON output")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    as_json = bool(getattr(args, "json", False) or getattr(args, "global_json", False))

    try:
        now_dt = parse_utc(args.now) if getattr(args, "now", None) else None

        if args.command == "enqueue":
            payload = _read_json_input(args.input)
            queue = RinseQueue.load(args.queue)
            result = queue.enqueue(payload, now=now_dt)
            queue.save(args.queue)
            _emit({"status": "ok", **result}, as_json=as_json)
            return 0

        if args.command == "next":
            if not args.queue.exists():
                raise FileNotFoundError(f"queue file does not exist: {args.queue}")
            queue = RinseQueue.load(args.queue)
            items = queue.next_batch(limit=args.limit, claim=args.claim, now=now_dt)
            if args.claim and items:
                queue.save(args.queue)
            _emit(
                {
                    "status": "abstention_ok" if not items else "ok",
                    "abstention": not items,
                    "claimed": bool(args.claim and items),
                    "count": len(items),
                    "items": items,
                },
                as_json=as_json,
            )
            return 0

        if args.command == "admit":
            if not args.queue.exists():
                raise FileNotFoundError(f"queue file does not exist: {args.queue}")
            evidence = _read_json_input(args.evidence)
            queue = RinseQueue.load(args.queue)
            receipt = queue.admit(
                args.slug,
                evidence,
                auto_start=args.start,
                now=now_dt,
                max_age_hours=args.max_age_hours,
            )
            queue.save(args.queue)
            admitted = receipt["verdict"] == "admitted"
            _emit({"status": receipt["verdict"], "admitted": admitted, "receipt": receipt}, as_json=as_json)
            return 0 if admitted else 1

        if args.command == "compile-failure":
            raw = _read_json_input(args.input)
            if isinstance(raw, dict) and "events" in raw:
                events = raw["events"]
            elif isinstance(raw, dict):
                events = [raw]
            elif isinstance(raw, list):
                events = raw
            else:
                raise ValueError("compile-failure input must be a failure event object, list, or {events: [...]}")
            compiled = compile_failure_batch(events)
            if args.out is not None:
                args.out.parent.mkdir(parents=True, exist_ok=True)
                args.out.write_text(json.dumps(compiled, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
            _emit(compiled, as_json=as_json)
            return 0 if compiled["rejected_count"] == 0 else 1

        if args.command == "ingest-scars":
            ingested = ingest_scars_file(
                args.input,
                source_label=args.source_label,
                target_repo_override=args.target_repo,
                only_ids=set(args.only_id) if args.only_id else None,
                guards_filter=args.guards,
                limit=args.limit,
                enqueue_to=args.enqueue_to,
            )
            if args.out is not None:
                args.out.parent.mkdir(parents=True, exist_ok=True)
                args.out.write_text(json.dumps(ingested, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
            _emit(ingested, as_json=as_json)
            return 0 if ingested["rejected_count"] == 0 else 1

        if args.command == "status":
            if not args.queue.exists():
                raise FileNotFoundError(f"queue file does not exist: {args.queue}")
            queue = RinseQueue.load(args.queue)
            st = queue.status()
            _emit(st, as_json=as_json)
            return 0 if st["all_receipts_valid"] else 1

        raise ValueError(f"unknown command: {args.command}")
    except (OSError, json.JSONDecodeError, ValueError, KeyError, StateTransitionError) as exc:
        _emit({"status": "error", "error": str(exc)}, as_json=as_json)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
