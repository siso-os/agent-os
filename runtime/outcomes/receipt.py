#!/usr/bin/env python3
"""Record one JSON receipt from stdin, verify a ledger, or summarize eligible quality evidence."""
import argparse
from collections import Counter, defaultdict
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sys

SCHEMA = "siso.outcome-receipt/1"
SIGNALS = ("quality", "environmental", "contract_defect", "binding_defect", "correlated")
PILLARS = ("bedrock", "agency-os", "agent-os", "great-library")
FIELDS = {"schema", "receipt_id", "timestamp", "pillar", "target_id", "release_sha", "signal_class",
          "cause_id", "attribution_granularity", "outcome", "detail"}
HOOK_FIELDS = {"schema", "ts", "hook", "repo", "verdict", "reason", "duration_ms"}
HOOK_VERDICTS = ("pass", "block", "deny")
HOOK_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def instant(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?Z", value):
        raise ValueError("expected a UTC timestamp ending in Z")
    return datetime.fromisoformat(value)


def is_hook_receipt(row):
    return isinstance(row, dict) and set(row) == HOOK_FIELDS


def validate_hook_receipt(row):
    if not is_hook_receipt(row) or row["schema"] != SCHEMA:
        raise ValueError(f"expected exactly the fields of {SCHEMA}")
    instant(row["ts"])
    if not isinstance(row["hook"], str) or not HOOK_NAME_RE.fullmatch(row["hook"]):
        raise ValueError("invalid hook")
    if not isinstance(row["repo"], str) or not row["repo"].strip() or len(row["repo"]) > 120:
        raise ValueError("invalid repo")
    if row["verdict"] not in HOOK_VERDICTS:
        raise ValueError("invalid verdict")
    if not isinstance(row["reason"], str) or len(row["reason"]) > 240:
        raise ValueError("invalid reason")
    dur = row["duration_ms"]
    if type(dur) is not int or dur < 0:
        raise ValueError("invalid duration_ms")
    return row


def hook_receipt_id(row, line_no=None):
    digest = hashlib.sha256(json.dumps(row, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]
    suffix = f":{line_no}" if line_no is not None else ""
    return f"hook:{row['hook']}:{row['ts']}:{digest}{suffix}"


def canonicalize(row, line_no=None):
    if not is_hook_receipt(row):
        return row
    return {
        "schema": SCHEMA,
        "receipt_id": hook_receipt_id(row, line_no),
        "timestamp": row["ts"],
        "pillar": "agent-os",
        "target_id": f"hook:{row['hook']}",
        "release_sha": "0" * 40,
        "signal_class": "quality",
        "cause_id": None,
        "attribution_granularity": 1,
        "outcome": "pass" if row["verdict"] == "pass" else "fail",
        "detail": row["reason"],
    }


def validate(row):
    if is_hook_receipt(row):
        return validate_hook_receipt(row)
    if not isinstance(row, dict) or set(row) != FIELDS or row["schema"] != SCHEMA:
        raise ValueError(f"expected exactly the fields of {SCHEMA}")
    for key in ("receipt_id", "pillar", "target_id", "release_sha", "signal_class", "outcome"):
        if not isinstance(row[key], str) or not row[key].strip():
            raise ValueError(f"invalid {key}")
    instant(row["timestamp"])
    if row["pillar"] not in PILLARS or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", row["release_sha"]):
        raise ValueError("invalid pillar or release_sha")
    if row["signal_class"] not in SIGNALS or row["outcome"] not in ("pass", "fail"):
        raise ValueError("invalid signal_class or outcome")
    cause = row["cause_id"]
    if cause is not None and (not isinstance(cause, str) or not cause.strip()):
        raise ValueError("invalid cause_id")
    if row["signal_class"] == "correlated" and not cause:
        raise ValueError("correlated events require a cause_id")
    level = row["attribution_granularity"]
    if type(level) is not int or level < 0 or not isinstance(row["detail"], str):
        raise ValueError("invalid attribution_granularity or detail")
    return row


def read_ledger(stream):
    receipts = {}
    for n, line in enumerate(stream, 1):
        try:
            if not line.endswith(b"\n"):
                raise ValueError("incomplete write")
            row = validate(json.loads(line))
            rid = hook_receipt_id(row, n) if is_hook_receipt(row) else row["receipt_id"]
            if rid in receipts:
                raise ValueError("duplicate receipt_id")
            receipts[rid] = row
        except ValueError as exc:
            raise ValueError(f"line {n}: {exc}") from exc
    return receipts


def record(path, row):
    validate(row)
    rid = hook_receipt_id(row) if is_hook_receipt(row) else row["receipt_id"]
    # One lock covers validation, retry detection and append, including simultaneous first writers.
    with open(os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600), "a+b") as ledger:
        fcntl.flock(ledger, fcntl.LOCK_EX)
        ledger.seek(0)
        existing = read_ledger(ledger)
        if is_hook_receipt(row):
            prior = next((v for v in existing.values() if v == row), None)
        else:
            prior = existing.get(rid)
        if prior is not None and prior != row:
            raise ValueError("receipt_id already has different content")
        if prior is None:
            ledger.write((json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n").encode())
            ledger.flush()
            os.fsync(ledger.fileno())
    return {"receipt_id": rid, "appended": prior is None}


def summarize(rows, declared_attribution_class, since=None, target=None):
    """The caller supplies the attribution ceiling. An observation cannot authorize itself."""
    if type(declared_attribution_class) is not int or declared_attribution_class < 0:
        raise ValueError("declared attribution class must be a nonnegative integer")
    evidence = defaultdict(Counter)
    events = set()
    signals = Counter()
    failures = defaultdict(set)
    if target:
        evidence[target] = Counter()
    for idx, raw_row in enumerate(rows, 1):
        row = canonicalize(raw_row, idx)
        key = (row["pillar"], row["target_id"])
        counts = evidence[key]  # Keep silent targets visible even when their last observation has aged out.
        if since and instant(row["timestamp"]) < since:
            continue
        signal = row["signal_class"]
        signals[signal] += 1
        failed = row["outcome"] == "fail"
        event = ("cause", row["cause_id"]) if failed and row["cause_id"] else ("receipt", row["receipt_id"])
        events.add(event)
        if signal != "quality" or row["attribution_granularity"] > declared_attribution_class:
            continue
        if failed:
            failures[event].add(key)
        else:
            counts["pass"] += 1
    # A single fault attributed to several targets has no uniquely supported ranking effect.
    for owners in failures.values():
        if len(owners) == 1:
            evidence[next(iter(owners))]["fail"] += 1
    targets = []
    for (pillar, name), counts in sorted(evidence.items()):
        if target and (pillar, name) != target:
            continue
        targets.append({"pillar": pillar, "target_id": name, "passes": counts["pass"], "failures": counts["fail"],
                        "status": "observed" if counts else "unproven",
                        "rank_delta": counts["pass"] - counts["fail"]})
    return {"events": len(events), "receipts_by_signal": dict(signals), "targets": targets}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    record_cmd = commands.add_parser("record")
    verify_cmd = commands.add_parser("verify")
    summary_cmd = commands.add_parser("summarize")
    for command in (record_cmd, verify_cmd, summary_cmd):
        command.add_argument("ledger", type=Path)
    summary_cmd.add_argument("--declared-attribution-class", type=int, required=True)
    summary_cmd.add_argument("--since", type=instant)
    summary_cmd.add_argument("--target", nargs=2, metavar=("PILLAR", "TARGET_ID"))
    args = parser.parse_args()
    try:
        if args.command == "record":
            result = record(args.ledger, json.load(sys.stdin))
        else:
            with args.ledger.open("rb") as ledger:
                fcntl.flock(ledger, fcntl.LOCK_SH)
                rows = read_ledger(ledger)
            if args.command == "verify":
                result = {"valid": True, "receipts": len(rows)}
            else:
                if args.target and args.target[0] not in PILLARS:
                    raise ValueError("invalid pillar")
                result = summarize(rows.values(), args.declared_attribution_class, args.since,
                                   tuple(args.target) if args.target else None)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
