#!/usr/bin/env python3
"""siso-fleet-watchdog: zero-token fleet, host, and CI autonomic watchdog (schema siso.fleet-watchdog/1).

Detects cross-host autonomic receipt failures, agent stalls/loops/token thrash (composing fleet/thread_health.py),
and GitHub Actions queue/runner bottlenecks, plans safe auto-healing for superseded `main` CI runs, routes unhealed
faults to standing owners via fleet/org.py (falling back to "platform"), and deduplicates alerts via a local cooldown
state file. Python 3.11+ standard library only.

    siso-fleet-watchdog --input snapshot.json [--hosts-dir DIR] [--org org.json] [--state state.json] [--json] [--check]
    siso-fleet-watchdog --live --repos owner/repo[,owner/repo2] [--heal] [--org org.json] [--state state.json] [--check]

Exit codes with --check: 0 clean, 1 degraded or heal needed, 2 critical or invalid input.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any, Callable, Iterable

TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from fleet_watchdog import org as fleet_org  # noqa: E402
from fleet_watchdog import thread_health  # noqa: E402

SCHEMA = "siso.fleet-watchdog/1"
STATE_SCHEMA = "siso.fleet-watchdog-state/1"
MACHINE_AUTONOMIC_SCHEMA = "siso.machine-autonomic/1"

DEFAULT_MAX_HEARTBEAT_AGE_SEC = 600
DEFAULT_COOLDOWN_SEC = 1800
DEFAULT_RELAY_THRASH_HOPS = 3
DEFAULT_RELAY_THRASH_WINDOW_MIN = 60
DEFAULT_SPIN_ITEMS_THRESHOLD = 40
DEFAULT_SPIN_RUNTIME_MIN = 20.0
DEFAULT_SPIN_CRITICAL_ITEMS = 120
DEFAULT_SPIN_CRITICAL_RUNTIME_MIN = 60.0
DEFAULT_CI_QUEUE_JAM_COUNT = 3
DEFAULT_CI_QUEUE_JAM_WAIT_MIN = 15.0
DEFAULT_CI_JOB_MAX_RUNTIME_MIN = 45.0
DEFAULT_FUTURE_SKEW_SEC = 300

FALLBACK_OWNER = "platform"
SEVERITY_RANK = {"OK": 0, "DEGRADED": 1, "CRITICAL": 2}
QUEUED_RUN_STATUSES = frozenset({"queued", "waiting", "pending", "requested"})
ACTIVE_RUN_STATUSES = QUEUED_RUN_STATUSES | frozenset({"in_progress"})
GITHUB_HOSTED_PREFIXES = ("ubuntu-", "macos-", "windows-")
SAFE_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class WatchdogInputError(ValueError):
    """Raised when CLI inputs, snapshots, or directories cannot be read or parsed."""


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(value: Any, label: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise WatchdogInputError(f"{label} is not a timestamp: {value!r}")
    try:
        dt = datetime.fromisoformat(re.sub(r"Z$", "+00:00", value.strip()))
    except ValueError:
        raise WatchdogInputError(f"{label} is not a valid ISO-8601 timestamp: {value!r}") from None
    if dt.tzinfo is None:
        raise WatchdogInputError(f"{label} must include a timezone: {value!r}")
    return dt.astimezone(timezone.utc)


def _try_parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return parse_time(value, "timestamp")
    except WatchdogInputError:
        return None


def _nonneg_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return value
    return None


def _collection_or_count(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return value
    if isinstance(value, (list, tuple, set)):
        return len(value)
    return None


def _max_severity(a: str, b: str) -> str:
    return a if SEVERITY_RANK.get(a, 0) >= SEVERITY_RANK.get(b, 0) else b


def _normalize_labels(raw: Any) -> list[str]:
    if not isinstance(raw, (list, tuple, set)):
        return []
    out: list[str] = []
    for item in raw:
        if isinstance(item, str) and item.strip():
            out.append(item.strip().lower())
        elif isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"].strip():
            out.append(item["name"].strip().lower())
    return sorted(set(out))


def _first_str(row: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        val = row.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _make_fault(
    *,
    fault_id: str,
    detector: str,
    kind: str,
    severity: str,
    target: str,
    why: str,
    repo: str | None = None,
    path: str | None = None,
    host: str | None = None,
    domain: str | None = None,
    details: dict[str, Any] | None = None,
    auto_heal_action: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": fault_id,
        "detector": detector,
        "kind": kind,
        "severity": severity,
        "target": target,
        "repo": repo,
        "path": path,
        "host": host,
        "domain": domain,
        "owner": FALLBACK_OWNER,
        "owner_host": None,
        "why": why,
        "details": details or {},
        "auto_heal_action": auto_heal_action,
        "healed": False,
    }


# ---------------------------------------------------------------------------
# 1. Cross-Host Autonomic Receipt Aggregator
# ---------------------------------------------------------------------------


def load_host_receipts_from_dir(hosts_dir: Path) -> dict[str, Any]:
    """Load per-host autonomic-health.json receipts from a directory.

    Supports `<dir>/<host>.json`, `<dir>/<host>.autonomic-health.json`,
    `<dir>/<host>/autonomic-health.json`, and `<dir>/autonomic-health.json`.
    Unreadable or corrupt files are preserved as raw strings so the checker fails closed.
    """
    if not hosts_dir.exists() or not hosts_dir.is_dir():
        raise WatchdogInputError(f"hosts directory does not exist or is not a directory: {hosts_dir}")

    files: list[tuple[str | None, Path]] = []
    for entry in sorted(hosts_dir.iterdir(), key=lambda p: p.name):
        if entry.is_file() and entry.suffix == ".json":
            stem = entry.stem
            if stem == "autonomic-health":
                inferred = None
            elif stem.endswith(".autonomic-health"):
                inferred = stem[: -len(".autonomic-health")]
            else:
                inferred = stem
            files.append((inferred, entry))
        elif entry.is_dir():
            nested = entry / "autonomic-health.json"
            if nested.exists():
                files.append((entry.name, nested))

    receipts: dict[str, Any] = {}
    for inferred_host, fpath in files:
        try:
            raw_text = fpath.read_text(encoding="utf-8")
        except OSError as exc:
            host_key = inferred_host or fpath.stem
            receipts[host_key] = {"_read_error": str(exc), "_source_file": fpath.name}
            continue
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError:
            host_key = inferred_host or fpath.stem
            receipts[host_key] = raw_text
            continue
        if isinstance(parsed, dict):
            declared = _first_str(parsed, "host", "machine", "hostname")
            host_key = declared or inferred_host or fpath.stem
        else:
            host_key = inferred_host or fpath.stem
        receipts[host_key] = parsed
    return receipts


def check_hosts(
    host_receipts: dict[str, Any] | list[Any] | None,
    *,
    now: datetime,
    required_hosts: Iterable[str] | None = None,
    max_heartbeat_age_sec: int = DEFAULT_MAX_HEARTBEAT_AGE_SEC,
) -> tuple[list[dict[str, Any]], int]:
    """Validate per-host siso.machine-autonomic/1 receipts; fail closed on missing, corrupt, stale, or escalated."""
    normalized: dict[str, Any] = {}
    if isinstance(host_receipts, dict):
        for host, val in host_receipts.items():
            normalized[str(host)] = val
    elif isinstance(host_receipts, list):
        for idx, item in enumerate(host_receipts):
            if isinstance(item, dict):
                host = _first_str(item, "host", "machine", "hostname") or f"unknown-host-{idx}"
            else:
                host = f"unknown-host-{idx}"
            normalized[host] = item
    elif host_receipts is not None:
        return (
            [
                _make_fault(
                    fault_id="host:receipts:host_receipt_corrupt",
                    detector="host_autonomic",
                    kind="host_receipt_corrupt",
                    severity="CRITICAL",
                    target="host_receipts",
                    why="host_receipts must be an object or list of receipts",
                )
            ],
            0,
        )

    req_set = sorted({str(h).strip() for h in (required_hosts or ()) if str(h).strip()})
    all_hosts = sorted(set(normalized.keys()) | set(req_set))
    faults: list[dict[str, Any]] = []

    for host in all_hosts:
        if host not in normalized or normalized[host] is None:
            faults.append(
                _make_fault(
                    fault_id=f"host:{host}:host_receipt_missing",
                    detector="host_autonomic",
                    kind="host_receipt_missing",
                    severity="CRITICAL",
                    target=host,
                    host=host,
                    why=f"required host {host!r} has no autonomic-health.json receipt",
                    details={"required": host in req_set},
                )
            )
            continue

        raw = normalized[host]
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except json.JSONDecodeError as exc:
                faults.append(
                    _make_fault(
                        fault_id=f"host:{host}:host_receipt_corrupt",
                        detector="host_autonomic",
                        kind="host_receipt_corrupt",
                        severity="CRITICAL",
                        target=host,
                        host=host,
                        why=f"host {host!r} receipt is corrupt JSON: {exc.msg}",
                    )
                )
                continue

        if not isinstance(raw, dict):
            faults.append(
                _make_fault(
                    fault_id=f"host:{host}:host_receipt_corrupt",
                    detector="host_autonomic",
                    kind="host_receipt_corrupt",
                    severity="CRITICAL",
                    target=host,
                    host=host,
                    why=f"host {host!r} receipt is not a JSON object",
                )
            )
            continue

        if "_read_error" in raw:
            faults.append(
                _make_fault(
                    fault_id=f"host:{host}:host_receipt_corrupt",
                    detector="host_autonomic",
                    kind="host_receipt_corrupt",
                    severity="CRITICAL",
                    target=host,
                    host=host,
                    why=f"host {host!r} receipt could not be read: {raw['_read_error']}",
                )
            )
            continue

        schema = raw.get("schema")
        if schema != MACHINE_AUTONOMIC_SCHEMA:
            faults.append(
                _make_fault(
                    fault_id=f"host:{host}:host_receipt_corrupt",
                    detector="host_autonomic",
                    kind="host_receipt_corrupt",
                    severity="CRITICAL",
                    target=host,
                    host=host,
                    why=f"host {host!r} receipt has unexpected schema {schema!r} (expected {MACHINE_AUTONOMIC_SCHEMA!r})",
                    details={"schema": schema},
                )
            )
            continue

        ts_raw = _first_str(raw, "checked_at", "generated_at", "timestamp", "updated_at", "at")
        ts = _try_parse_time(ts_raw)
        if ts is None:
            faults.append(
                _make_fault(
                    fault_id=f"host:{host}:host_receipt_corrupt",
                    detector="host_autonomic",
                    kind="host_receipt_corrupt",
                    severity="CRITICAL",
                    target=host,
                    host=host,
                    why=f"host {host!r} receipt is missing a valid timezone-aware timestamp",
                    details={"timestamp": ts_raw},
                )
            )
            continue

        age_sec = (now - ts).total_seconds()
        if age_sec > max_heartbeat_age_sec:
            faults.append(
                _make_fault(
                    fault_id=f"host:{host}:host_heartbeat_stale",
                    detector="host_autonomic",
                    kind="host_heartbeat_stale",
                    severity="CRITICAL",
                    target=host,
                    host=host,
                    why=f"host {host!r} heartbeat is stale ({age_sec:.0f}s old > {max_heartbeat_age_sec}s limit)",
                    details={"age_sec": round(age_sec, 1), "max_heartbeat_age_sec": max_heartbeat_age_sec, "checked_at": _iso_utc(ts)},
                )
            )
        elif age_sec < -DEFAULT_FUTURE_SKEW_SEC:
            faults.append(
                _make_fault(
                    fault_id=f"host:{host}:host_receipt_corrupt",
                    detector="host_autonomic",
                    kind="host_receipt_corrupt",
                    severity="CRITICAL",
                    target=host,
                    host=host,
                    why=f"host {host!r} receipt timestamp is {-age_sec:.0f}s in the future (clock skew)",
                    details={"age_sec": round(age_sec, 1), "checked_at": _iso_utc(ts)},
                )
            )

        status_raw = raw.get("status")
        if not isinstance(status_raw, str) or status_raw.strip().upper() not in ("OK", "HEALTHY", "DEGRADED", "CRITICAL"):
            faults.append(
                _make_fault(
                    fault_id=f"host:{host}:host_receipt_corrupt",
                    detector="host_autonomic",
                    kind="host_receipt_corrupt",
                    severity="CRITICAL",
                    target=host,
                    host=host,
                    why=f"host {host!r} receipt has unknown status {status_raw!r}",
                    details={"status": status_raw},
                )
            )
            continue

        status = status_raw.strip().upper()
        escalate_raw = raw.get("escalate", False)
        if not isinstance(escalate_raw, bool):
            faults.append(
                _make_fault(
                    fault_id=f"host:{host}:host_receipt_corrupt",
                    detector="host_autonomic",
                    kind="host_receipt_corrupt",
                    severity="CRITICAL",
                    target=host,
                    host=host,
                    why=f"host {host!r} receipt has non-boolean escalate field: {escalate_raw!r}",
                )
            )
            continue

        reasons = raw.get("reasons") or raw.get("findings") or raw.get("issues") or []
        summary_note = _first_str(raw, "summary", "reason", "why")
        detail_payload: dict[str, Any] = {
            "status": status,
            "escalate": escalate_raw,
            "age_sec": round(age_sec, 1),
        }
        if reasons:
            detail_payload["reasons"] = reasons
        if summary_note:
            detail_payload["summary"] = summary_note

        suffix = f": {summary_note}" if summary_note else ""
        if status == "CRITICAL":
            faults.append(
                _make_fault(
                    fault_id=f"host:{host}:health",
                    detector="host_autonomic",
                    kind="host_critical",
                    severity="CRITICAL",
                    target=host,
                    host=host,
                    why=f"host {host!r} autonomic status is CRITICAL{' (escalate=true)' if escalate_raw else ''}{suffix}",
                    details=detail_payload,
                )
            )
        elif status == "DEGRADED":
            faults.append(
                _make_fault(
                    fault_id=f"host:{host}:health",
                    detector="host_autonomic",
                    kind="host_degraded",
                    severity="CRITICAL" if escalate_raw else "DEGRADED",
                    target=host,
                    host=host,
                    why=f"host {host!r} autonomic status is DEGRADED{' with escalate=true' if escalate_raw else ''}{suffix}",
                    details=detail_payload,
                )
            )
        elif escalate_raw:
            faults.append(
                _make_fault(
                    fault_id=f"host:{host}:health",
                    detector="host_autonomic",
                    kind="host_escalated",
                    severity="CRITICAL",
                    target=host,
                    host=host,
                    why=f"host {host!r} requested escalation (escalate=true) despite status={status}{suffix}",
                    details=detail_payload,
                )
            )

    return faults, len(all_hosts)


# ---------------------------------------------------------------------------
# 2. Live Agent Stall, Loop & Token-Thrash Detector (composes fleet/thread_health.py)
# ---------------------------------------------------------------------------


def _thread_meta(raw: dict[str, Any] | None) -> dict[str, str | None]:
    if not isinstance(raw, dict):
        return {"repo": None, "path": None, "host": None, "domain": None}
    repo = _first_str(raw, "repo", "repository")
    path = _first_str(raw, "path", "file")
    if not path and isinstance(raw.get("paths"), list) and raw["paths"]:
        first_p = raw["paths"][0]
        if isinstance(first_p, str) and first_p.strip():
            path = first_p.strip().rstrip("/*") or None
    host = _first_str(raw, "host", "machine")
    domain = _first_str(raw, "domain")
    if not domain and isinstance(raw.get("standingOwnerOf"), list) and raw["standingOwnerOf"]:
        first_d = raw["standingOwnerOf"][0]
        if isinstance(first_d, str) and first_d.strip():
            domain = first_d.strip().lower()
    return {"repo": repo, "path": path, "host": host, "domain": domain}


def _delegated_parent_id(raw: dict[str, Any]) -> str | None:
    parent = raw.get("delegatedFrom")
    if isinstance(parent, str) and parent.strip():
        return parent.strip()
    if isinstance(parent, dict):
        return _first_str(parent, "threadId", "thread_id", "id")
    return None


def _is_awaiting_child_or_bg(raw: dict[str, Any], parents_with_active_children: set[str]) -> bool:
    tid = raw.get("threadId")
    if isinstance(tid, str) and tid in parents_with_active_children:
        return True
    for bool_key in ("awaitingChild", "awaiting_child", "awaitingBackgroundTask", "awaiting_background_task"):
        if raw.get(bool_key) is True:
            return True
    for count_key in (
        "awaitedChildren",
        "awaited_children",
        "activeChildren",
        "active_children",
        "awaitedSubagents",
        "backgroundTasks",
        "background_tasks",
        "awaitedTasks",
        "awaited_tasks",
    ):
        cnt = _collection_or_count(raw.get(count_key))
        if cnt is not None and cnt > 0:
            return True
    return False


def _detect_premature_relay_thrash(
    threads: list[dict[str, Any]],
    relay_events: list[dict[str, Any]],
    *,
    now: datetime,
    min_hops: int = DEFAULT_RELAY_THRASH_HOPS,
    window_min: float = DEFAULT_RELAY_THRASH_WINDOW_MIN,
) -> list[dict[str, Any]]:
    """Flag >= min_hops relay hops on a single task within window_min minutes."""
    window_sec = window_min * 60.0
    # task_id -> list of normalized hop records
    hops_by_task: dict[str, list[dict[str, Any]]] = {}
    seen_keys: set[tuple[str, str, str]] = set()
    meta_by_task: dict[str, dict[str, str | None]] = {}

    def add_hop(task_id: str, thread_id: str, at_dt: datetime, meta: dict[str, str | None], tokens: int | None = None) -> None:
        age = (now - at_dt).total_seconds()
        if age < -DEFAULT_FUTURE_SKEW_SEC or age > window_sec:
            return
        dedup_key = (task_id, thread_id, _iso_utc(at_dt))
        if dedup_key in seen_keys:
            return
        seen_keys.add(dedup_key)
        hops_by_task.setdefault(task_id, []).append(
            {"thread_id": thread_id, "at": _iso_utc(at_dt), "used_tokens": tokens}
        )
        if task_id not in meta_by_task:
            meta_by_task[task_id] = dict(meta)
        else:
            for k, v in meta.items():
                if not meta_by_task[task_id].get(k) and v:
                    meta_by_task[task_id][k] = v

    for ev in relay_events:
        if not isinstance(ev, dict):
            continue
        task_id = _first_str(ev, "taskId", "task_id", "workId", "work_id")
        if not task_id:
            continue
        at_dt = _try_parse_time(_first_str(ev, "relayedAt", "at", "timestamp", "createdAt", "startedAt"))
        if at_dt is None:
            continue
        thread_id = _first_str(ev, "threadId", "thread_id", "toThreadId", "fromThreadId") or "unknown"
        tokens = _nonneg_int(ev.get("usedTokens"))
        if tokens is None:
            tokens = _nonneg_int(ev.get("tokens"))
        add_hop(task_id, thread_id, at_dt, _thread_meta(ev), tokens)

    # Also inspect per-thread relay markers, embedded relay lists, and summary counters.
    summary_fault_tasks: set[str] = set()
    faults: list[dict[str, Any]] = []

    for row in threads:
        tid = row["threadId"]
        meta = _thread_meta(row)
        task_id = _first_str(row, "taskId", "task_id", "workId", "work_id")
        used_tokens = _nonneg_int(row.get("usedTokens"))
        if used_tokens is None and isinstance(row.get("tokenUsage"), dict):
            used_tokens = _nonneg_int(row["tokenUsage"].get("usedTokens"))

        embedded = row.get("relayEvents") or row.get("relays")
        if isinstance(embedded, list):
            for idx, ev in enumerate(embedded):
                if isinstance(ev, dict):
                    ev_task = _first_str(ev, "taskId", "task_id", "workId", "work_id") or task_id or tid
                    at_dt = _try_parse_time(_first_str(ev, "relayedAt", "at", "timestamp", "createdAt", "startedAt"))
                    if at_dt is not None:
                        ev_tid = _first_str(ev, "threadId", "thread_id", "toThreadId") or f"{tid}#hop-{idx}"
                        add_hop(ev_task, ev_tid, at_dt, {**meta, **_thread_meta(ev)}, _nonneg_int(ev.get("usedTokens")))
                elif isinstance(ev, str):
                    at_dt = _try_parse_time(ev)
                    if at_dt is not None:
                        add_hop(task_id or tid, f"{tid}#hop-{idx}", at_dt, meta, used_tokens)

        relay_hop_num = _nonneg_int(row.get("relayHop"))
        if relay_hop_num is None:
            relay_hop_num = _nonneg_int(row.get("relay_hop"))
        is_relay_thread = bool(
            row.get("relayedFrom")
            or row.get("relayFrom")
            or row.get("handoffFrom")
            or row.get("relayedAt")
            or row.get("relayAt")
            or row.get("isRelay") is True
            or (relay_hop_num is not None and relay_hop_num >= 1)
        )
        if task_id and is_relay_thread:
            at_dt = _try_parse_time(_first_str(row, "relayedAt", "relayAt", "startedAt", "createdAt", "updatedAt"))
            if at_dt is not None:
                add_hop(task_id, tid, at_dt, meta, used_tokens)

        relay_count = _nonneg_int(row.get("relayCount"))
        if relay_count is None:
            relay_count = _nonneg_int(row.get("relay_hops"))
        if relay_count is not None and relay_count >= min_hops:
            win = row.get("relayWindowMinutes", row.get("relay_window_min"))
            within = (isinstance(win, (int, float)) and not isinstance(win, bool) and win <= window_min)
            if win is None:
                updated = _try_parse_time(_first_str(row, "updatedAt", "relayedAt", "startedAt"))
                within = updated is not None and 0 <= (now - updated).total_seconds() <= window_sec
            if within:
                key_task = task_id or tid
                summary_fault_tasks.add(key_task)
                if len(hops_by_task.get(key_task, ())) < relay_count:
                    faults.append(
                        _make_fault(
                            fault_id=f"task:premature_relay_thrash:{key_task}",
                            detector="thread_health",
                            kind="premature_relay_thrash",
                            severity="CRITICAL",
                            target=key_task,
                            repo=meta["repo"],
                            path=meta["path"],
                            host=meta["host"],
                            domain=meta["domain"],
                            why=f"task {key_task!r} hit {relay_count} relay hops within {window_min:.0f} minutes (thread {tid})",
                            details={
                                "task_id": key_task,
                                "hop_count": relay_count,
                                "window_min": window_min,
                                "threads": [tid],
                                "used_tokens": used_tokens,
                            },
                        )
                    )

    for task_id in sorted(hops_by_task.keys()):
        if task_id in summary_fault_tasks and any(f["id"] == f"task:premature_relay_thrash:{task_id}" for f in faults):
            continue
        hops = sorted(hops_by_task[task_id], key=lambda h: (h["at"], h["thread_id"]))
        if len(hops) >= min_hops:
            meta = meta_by_task.get(task_id, {"repo": None, "path": None, "host": None, "domain": None})
            thread_ids = sorted({h["thread_id"] for h in hops})
            token_vals = [h["used_tokens"] for h in hops if h["used_tokens"] is not None]
            faults.append(
                _make_fault(
                    fault_id=f"task:premature_relay_thrash:{task_id}",
                    detector="thread_health",
                    kind="premature_relay_thrash",
                    severity="CRITICAL",
                    target=task_id,
                    repo=meta["repo"],
                    path=meta["path"],
                    host=meta["host"],
                    domain=meta["domain"],
                    why=f"task {task_id!r} hit {len(hops)} relay hops in the last {window_min:.0f}m (threads: {', '.join(thread_ids[:5])})",
                    details={
                        "task_id": task_id,
                        "hop_count": len(hops),
                        "window_min": window_min,
                        "threads": thread_ids,
                        "max_tokens": max(token_vals) if token_vals else None,
                    },
                )
            )
    return faults


def _detect_zero_progress_spin(
    threads: list[dict[str, Any]],
    *,
    now: datetime,
    items_threshold: int = DEFAULT_SPIN_ITEMS_THRESHOLD,
    runtime_min_threshold: float = DEFAULT_SPIN_RUNTIME_MIN,
) -> list[dict[str, Any]]:
    """Flag active threads spinning with >=40 new items or >=20m runtime, 0 outputs, and no awaited child/bg task."""
    parents_with_active_children: set[str] = set()
    for row in threads:
        if row.get("status") in thread_health.ACTIVE and not row.get("settledAt"):
            parent_id = _delegated_parent_id(row)
            if parent_id:
                parents_with_active_children.add(parent_id)

    output_keys = (
        "commits",
        "commitCount",
        "commitsProduced",
        "prs",
        "prCount",
        "prsProduced",
        "artifacts",
        "artifactCount",
        "artifactsProduced",
        "outputs",
    )

    faults: list[dict[str, Any]] = []
    for row in threads:
        if row.get("status") not in thread_health.ACTIVE or row.get("settledAt"):
            continue
        if _is_awaiting_child_or_bg(row, parents_with_active_children):
            continue

        tid = row["threadId"]
        has_output_fields = any(k in row for k in output_keys)

        new_items = _nonneg_int(row.get("newItemCount"))
        if new_items is None:
            new_items = _nonneg_int(row.get("new_items"))
        if new_items is None and has_output_fields:
            new_items = _nonneg_int(row.get("itemCount"))

        runtime_min: float | None = None
        raw_rt = row.get("runtimeMinutes", row.get("runtime_min"))
        if isinstance(raw_rt, (int, float)) and not isinstance(raw_rt, bool) and raw_rt >= 0:
            runtime_min = float(raw_rt)
        else:
            start_dt = _try_parse_time(_first_str(row, "startedAt", "createdAt"))
            if start_dt is not None:
                runtime_min = max(0.0, (now - start_dt).total_seconds() / 60.0)

        items_hit = new_items is not None and new_items >= items_threshold
        runtime_hit = runtime_min is not None and runtime_min >= runtime_min_threshold
        if not (items_hit or runtime_hit):
            continue

        commits = 0
        for k in ("commitsProduced", "commitCount", "commits"):
            val = _collection_or_count(row.get(k))
            if val is not None:
                commits = val
                break
        prs = 0
        for k in ("prsProduced", "prCount", "prs"):
            val = _collection_or_count(row.get(k))
            if val is not None:
                prs = val
                break
        artifacts = 0
        for k in ("artifactsProduced", "artifactCount", "artifacts"):
            val = _collection_or_count(row.get(k))
            if val is not None:
                artifacts = val
                break
        extra_outputs = 0
        if isinstance(row.get("outputs"), dict):
            extra_outputs = sum(_collection_or_count(v) or 0 for v in row["outputs"].values())
        else:
            extra_outputs = _collection_or_count(row.get("outputs")) or 0

        if commits + prs + artifacts + extra_outputs > 0:
            continue

        reasons: list[str] = []
        if items_hit:
            reasons.append(f"{new_items} new items (>= {items_threshold})")
        if runtime_hit and runtime_min is not None:
            reasons.append(f"{runtime_min:.0f}m runtime (>= {runtime_min_threshold:.0f}m)")
        severity = (
            "CRITICAL"
            if (runtime_min is not None and runtime_min >= DEFAULT_SPIN_CRITICAL_RUNTIME_MIN)
            or (new_items is not None and new_items >= DEFAULT_SPIN_CRITICAL_ITEMS)
            else "DEGRADED"
        )
        meta = _thread_meta(row)
        faults.append(
            _make_fault(
                fault_id=f"thread:zero_progress_spin:{tid}",
                detector="thread_health",
                kind="zero_progress_spin",
                severity=severity,
                target=tid,
                repo=meta["repo"],
                path=meta["path"],
                host=meta["host"],
                domain=meta["domain"],
                why=f"active thread {tid!r} spinning with {' and '.join(reasons)}, 0 commits/PRs/artifacts, and no awaited child/background task",
                details={
                    "thread_id": tid,
                    "new_items": new_items,
                    "runtime_min": round(runtime_min, 1) if runtime_min is not None else None,
                    "commits": commits,
                    "prs": prs,
                    "artifacts": artifacts,
                },
            )
        )
    return faults


def check_threads(
    snapshot: dict[str, Any],
    *,
    now: datetime,
    relay_thrash_hops: int = DEFAULT_RELAY_THRASH_HOPS,
    relay_thrash_window_min: float = DEFAULT_RELAY_THRASH_WINDOW_MIN,
    spin_items_threshold: int = DEFAULT_SPIN_ITEMS_THRESHOLD,
    spin_runtime_min: float = DEFAULT_SPIN_RUNTIME_MIN,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int]]:
    """Run fleet/thread_health.analyze plus premature_relay_thrash and zero_progress_spin detectors."""
    threads = snapshot.get("threads", [])
    leases = snapshot.get("leases", [])
    th_input = {"now": _iso_utc(now), "threads": threads, "leases": leases}
    try:
        th_result = thread_health.analyze(th_input, now=now)
    except thread_health.BadSnapshot as exc:
        raise WatchdogInputError(f"invalid thread snapshot: {exc}") from None

    thread_by_id = {row["threadId"]: row for row in threads}
    lease_by_id = {row["id"]: row for row in leases}

    faults: list[dict[str, Any]] = []
    severity_by_kind = {
        "uncompacted": "DEGRADED",
        "frozen_child": "DEGRADED",
        "lease_overlap": "CRITICAL",
        "duplicate_owner": "CRITICAL",
    }

    for finding in th_result["findings"]:
        kind = finding["kind"]
        severity = severity_by_kind.get(kind, "DEGRADED")
        repo: str | None = None
        path: str | None = None
        host: str | None = None
        domain: str | None = None

        if kind == "lease_overlap":
            lease_ids = sorted(finding.get("leases", []))
            target = ",".join(lease_ids)
            fault_id = f"lease:{kind}:{target}"
            first_lease = lease_by_id.get(lease_ids[0]) if lease_ids else None
            if first_lease:
                repo = _first_str(first_lease, "repo")
                if first_lease.get("paths"):
                    raw_p = first_lease["paths"][0]
                    if isinstance(raw_p, str):
                        cleaned = raw_p.strip().rstrip("/*")
                        path = cleaned or None
        elif kind == "duplicate_owner":
            t_ids = sorted(finding.get("threads", []))
            # Extract shared domain from threads' standingOwnerOf
            domain_sets = [
                {d.strip().lower() for d in (thread_by_id.get(tid, {}).get("standingOwnerOf") or []) if isinstance(d, str)}
                for tid in t_ids
            ]
            shared = set.intersection(*domain_sets) if domain_sets else set()
            domain = sorted(shared)[0] if shared else None
            target = domain or ",".join(t_ids)
            fault_id = f"thread:{kind}:{target}"
            if t_ids:
                meta = _thread_meta(thread_by_id.get(t_ids[0]))
                repo, path, host = meta["repo"], meta["path"], meta["host"]
        else:
            t_ids = sorted(finding.get("threads", []))
            target = ",".join(t_ids)
            fault_id = f"thread:{kind}:{target}"
            if t_ids:
                meta = _thread_meta(thread_by_id.get(t_ids[0]))
                repo, path, host, domain = meta["repo"], meta["path"], meta["host"], meta["domain"]

        faults.append(
            _make_fault(
                fault_id=fault_id,
                detector="thread_health",
                kind=kind,
                severity=severity,
                target=target,
                repo=repo,
                path=path,
                host=host,
                domain=domain,
                why=finding["why"],
                details={k: v for k, v in finding.items() if k not in ("kind", "why")},
            )
        )

    relay_events = snapshot.get("relay_events") or snapshot.get("relays") or []
    if not isinstance(relay_events, list):
        raise WatchdogInputError("relay_events must be a list")

    faults.extend(
        _detect_premature_relay_thrash(
            threads,
            relay_events,
            now=now,
            min_hops=relay_thrash_hops,
            window_min=relay_thrash_window_min,
        )
    )
    faults.extend(
        _detect_zero_progress_spin(
            threads,
            now=now,
            items_threshold=spin_items_threshold,
            runtime_min_threshold=spin_runtime_min,
        )
    )

    return faults, list(th_result["unmeasured"]), th_result["checked"]


# ---------------------------------------------------------------------------
# 3. CI Queue & Runner Bottleneck Detector + Safe Auto-Healer
# ---------------------------------------------------------------------------


def _run_id(run: dict[str, Any]) -> int | None:
    for key in ("id", "databaseId", "run_id"):
        val = run.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            return val
    return None


def _run_workflow(run: dict[str, Any]) -> tuple[str, str]:
    """Return (stable_key, display_name) for a workflow run."""
    name = _first_str(run, "workflow", "workflowName", "name")
    wf_id = run.get("workflow_id")
    if wf_id is not None and str(wf_id).strip():
        key = str(wf_id).strip().lower()
    elif name:
        key = name.lower()
    else:
        key = "unknown"
    return key, (name or key)


def _runner_applies_to_repo(runner: dict[str, Any], repo: str) -> bool:
    r_repo = _first_str(runner, "repo", "repository")
    if r_repo:
        return r_repo.lower() == repo.lower()
    r_org = _first_str(runner, "org", "organization")
    if r_org:
        return repo.split("/")[0].lower() == r_org.lower()
    return True


def _is_github_hosted_only(labels: list[str]) -> bool:
    if not labels:
        return True
    if "self-hosted" in labels:
        return False
    return all(any(lbl.startswith(pref) for pref in GITHUB_HOSTED_PREFIXES) for lbl in labels)


def check_ci(
    ci_data: dict[str, Any] | None,
    *,
    now: datetime,
    queue_jam_count: int = DEFAULT_CI_QUEUE_JAM_COUNT,
    queue_jam_wait_min: float = DEFAULT_CI_QUEUE_JAM_WAIT_MIN,
    job_max_runtime_min: float = DEFAULT_CI_JOB_MAX_RUNTIME_MIN,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int]]:
    """Detect offline self-hosted runners, CI queue/job jams, and superseded main runs."""
    if not ci_data:
        return [], [], {"repos": 0, "runs": 0, "runners": 0}
    if not isinstance(ci_data, dict):
        raise WatchdogInputError("ci section must be an object")

    runs = ci_data.get("runs", [])
    runners = ci_data.get("runners", [])
    if not isinstance(runs, list) or not isinstance(runners, list):
        raise WatchdogInputError("ci.runs and ci.runners must be lists")

    faults: list[dict[str, Any]] = []
    auto_heal_plan: list[dict[str, Any]] = []
    repos_seen: set[str] = set()

    # 3a. runner_offline: required self-hosted runner offline while runs are queued for its label
    # Group queued label requirements by (repo, tuple(labels))
    queued_reqs: dict[tuple[str, tuple[str, ...]], list[int]] = {}
    # A runner made on demand registers because a run waits, so between two runs it is offline and nothing is wrong. It is a fault
    # once a run waited past the jam limit. A run of unknown age counts as old.
    fresh: set[int] = set()
    for run in runs:
        if not isinstance(run, dict):
            continue
        repo = _first_str(run, "repo", "repository")
        rid = _run_id(run)
        if not repo or rid is None:
            continue
        repos_seen.add(repo)
        status = (_first_str(run, "status") or "").lower()
        since = _try_parse_time(_first_str(run, "created_at", "createdAt"))
        if since and (now - since).total_seconds() <= queue_jam_wait_min * 60:
            fresh.add(rid)

        # Check run-level labels when queued
        if status in QUEUED_RUN_STATUSES:
            labels = _normalize_labels(run.get("labels"))
            if labels:
                queued_reqs.setdefault((repo, tuple(labels)), []).append(rid)

        # Check queued jobs inside runs
        jobs = run.get("jobs") or []
        if isinstance(jobs, list):
            for job in jobs:
                if not isinstance(job, dict):
                    continue
                j_status = (_first_str(job, "status") or "").lower()
                if j_status in QUEUED_RUN_STATUSES:
                    j_labels = _normalize_labels(job.get("labels"))
                    if j_labels:
                        queued_reqs.setdefault((repo, tuple(j_labels)), []).append(rid)

    for (repo, label_tuple), waiting_run_ids in sorted(queued_reqs.items()):
        req_labels = set(label_tuple)
        scoped_runners = [r for r in runners if isinstance(r, dict) and _runner_applies_to_repo(r, repo)]
        matching = [r for r in scoped_runners if req_labels <= set(_normalize_labels(r.get("labels")))]

        if not matching and _is_github_hosted_only(list(label_tuple)):
            continue

        online = [r for r in matching if (_first_str(r, "status") or "").lower() == "online"]
        offline_required = [
            r
            for r in matching
            if r.get("required") is True and (_first_str(r, "status") or "").lower() != "online"
        ]
        offline_all = [r for r in matching if (_first_str(r, "status") or "").lower() != "online"]

        if not online or offline_required:
            unique_runs = sorted(set(waiting_run_ids))
            if matching and not offline_required and fresh.issuperset(unique_runs):
                continue
            offline_names = sorted({_first_str(r, "name") or str(r.get("id", "unknown")) for r in (offline_required or offline_all)})
            label_str = ",".join(label_tuple)
            if not matching:
                why = f"{len(unique_runs)} queued run(s) on {repo} need self-hosted runner labels [{label_str}], but no matching runner is registered"
            else:
                why = (
                    f"self-hosted runner(s) {', '.join(offline_names)} offline for labels [{label_str}] "
                    f"while {len(unique_runs)} run(s) are queued on {repo} (runs: {', '.join(map(str, unique_runs[:5]))})"
                )
            faults.append(
                _make_fault(
                    fault_id=f"ci_runner:{repo.lower()}:{label_str}",
                    detector="ci_runner",
                    kind="runner_offline",
                    severity="CRITICAL",
                    target=f"{repo}:[{label_str}]",
                    repo=repo,
                    why=why,
                    details={
                        "labels": list(label_tuple),
                        "offline_runners": offline_names,
                        "online_runner_count": len(online),
                        "queued_run_ids": unique_runs,
                    },
                )
            )

    # 3b. ci_queue_jam: >= 3 runs queued > 15 min OR any single job running > 45 min
    queued_old_by_repo: dict[str, list[tuple[int, float]]] = {}
    for run in runs:
        if not isinstance(run, dict):
            continue
        repo = _first_str(run, "repo", "repository")
        rid = _run_id(run)
        if not repo or rid is None:
            continue
        repos_seen.add(repo)
        status = (_first_str(run, "status") or "").lower()

        if status in QUEUED_RUN_STATUSES:
            created = _try_parse_time(_first_str(run, "created_at", "createdAt"))
            if created is not None:
                wait_min = (now - created).total_seconds() / 60.0
                if wait_min > queue_jam_wait_min:
                    queued_old_by_repo.setdefault(repo, []).append((rid, wait_min))

        jobs = run.get("jobs")
        if isinstance(jobs, list) and jobs:
            for job in jobs:
                if not isinstance(job, dict):
                    continue
                if (_first_str(job, "status") or "").lower() != "in_progress":
                    continue
                started = _try_parse_time(_first_str(job, "started_at", "startedAt", "created_at", "createdAt"))
                if started is None:
                    continue
                elapsed_min = (now - started).total_seconds() / 60.0
                if elapsed_min > job_max_runtime_min:
                    j_name = _first_str(job, "name") or str(job.get("id", "job"))
                    sev = "CRITICAL" if elapsed_min > (job_max_runtime_min * 2) else "DEGRADED"
                    faults.append(
                        _make_fault(
                            fault_id=f"ci_job:{repo.lower()}:{rid}:{j_name}",
                            detector="ci_queue",
                            kind="ci_queue_jam",
                            severity=sev,
                            target=f"{repo}#{rid}/{j_name}",
                            repo=repo,
                            why=f"CI job {j_name!r} in {repo} run {rid} has been running for {elapsed_min:.0f}m (> {job_max_runtime_min:.0f}m limit)",
                            details={
                                "reason": "long_running_job",
                                "run_id": rid,
                                "job_name": j_name,
                                "elapsed_min": round(elapsed_min, 1),
                                "limit_min": job_max_runtime_min,
                            },
                        )
                    )
        elif status == "in_progress":
            started = _try_parse_time(_first_str(run, "run_started_at", "started_at", "startedAt", "created_at", "createdAt"))
            if started is not None:
                elapsed_min = (now - started).total_seconds() / 60.0
                if elapsed_min > job_max_runtime_min:
                    _, wf_name = _run_workflow(run)
                    sev = "CRITICAL" if elapsed_min > (job_max_runtime_min * 2) else "DEGRADED"
                    faults.append(
                        _make_fault(
                            fault_id=f"ci_job:{repo.lower()}:{rid}:{wf_name}",
                            detector="ci_queue",
                            kind="ci_queue_jam",
                            severity=sev,
                            target=f"{repo}#{rid}/{wf_name}",
                            repo=repo,
                            why=f"CI run {rid} ({wf_name!r}) in {repo} has been running for {elapsed_min:.0f}m (> {job_max_runtime_min:.0f}m limit)",
                            details={
                                "reason": "long_running_job",
                                "run_id": rid,
                                "job_name": wf_name,
                                "elapsed_min": round(elapsed_min, 1),
                                "limit_min": job_max_runtime_min,
                            },
                        )
                    )

    for repo, entries in sorted(queued_old_by_repo.items()):
        if len(entries) >= queue_jam_count:
            entries.sort(key=lambda item: item[0])
            run_ids = [r for r, _ in entries]
            max_wait = max(w for _, w in entries)
            sev = "CRITICAL" if (len(entries) >= queue_jam_count * 2 or max_wait > 60.0) else "DEGRADED"
            faults.append(
                _make_fault(
                    fault_id=f"ci_queue:{repo.lower()}:backlog",
                    detector="ci_queue",
                    kind="ci_queue_jam",
                    severity=sev,
                    target=repo,
                    repo=repo,
                    why=f"{len(entries)} runs queued > {queue_jam_wait_min:.0f}m on {repo} (oldest wait {max_wait:.0f}m; runs: {', '.join(map(str, run_ids[:5]))})",
                    details={
                        "reason": "queued_backlog",
                        "queued_count": len(entries),
                        "threshold_count": queue_jam_count,
                        "wait_threshold_min": queue_jam_wait_min,
                        "max_wait_min": round(max_wait, 1),
                        "run_ids": run_ids,
                    },
                )
            )

    # 3c. superseded_main_runs: multiple queued/in-progress runs for the same workflow on `main`
    main_groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for run in runs:
        if not isinstance(run, dict):
            continue
        repo = _first_str(run, "repo", "repository")
        rid = _run_id(run)
        if not repo or rid is None:
            continue
        status = (_first_str(run, "status") or "").lower()
        branch = _first_str(run, "head_branch", "headBranch")
        event = (_first_str(run, "event") or "").lower()
        if status not in ACTIVE_RUN_STATUSES:
            continue
        if branch != "main":
            continue
        if event in ("pull_request", "pull_request_target"):
            continue
        wf_key, wf_name = _run_workflow(run)
        created = _try_parse_time(_first_str(run, "created_at", "createdAt")) or datetime.fromtimestamp(0, tz=timezone.utc)
        main_groups.setdefault((repo.lower(), wf_key), []).append(
            {
                "repo": repo,
                "run_id": rid,
                "workflow_key": wf_key,
                "workflow_name": wf_name,
                "status": status,
                "created": created,
            }
        )

    for (_repo_lc, wf_key), group in sorted(main_groups.items()):
        if len(group) < 2:
            continue
        ordered = sorted(group, key=lambda item: (item["created"], item["run_id"]))
        latest = ordered[-1]
        superseded = sorted(ordered[:-1], key=lambda item: item["run_id"])
        for item in superseded:
            action = {
                "kind": "cancel_run",
                "repo": item["repo"],
                "run_id": item["run_id"],
                "workflow": item["workflow_name"],
                "branch": "main",
                "superseded_by": latest["run_id"],
            }
            auto_heal_plan.append(action)
            faults.append(
                _make_fault(
                    fault_id=f"ci_superseded:{item['repo'].lower()}:{wf_key}:{item['run_id']}",
                    detector="ci_queue",
                    kind="superseded_main_runs",
                    severity="DEGRADED",
                    target=f"{item['repo']}#{item['run_id']}",
                    repo=item["repo"],
                    why=(
                        f"workflow {item['workflow_name']!r} on main has superseded {item['status']} run "
                        f"{item['run_id']} (latest is {latest['run_id']})"
                    ),
                    details={
                        "workflow": item["workflow_name"],
                        "run_id": item["run_id"],
                        "superseded_by": latest["run_id"],
                        "status": item["status"],
                        "branch": "main",
                    },
                    auto_heal_action=action,
                )
            )

    for runner in runners:
        if isinstance(runner, dict):
            r_repo = _first_str(runner, "repo", "repository")
            if r_repo:
                repos_seen.add(r_repo)

    return faults, auto_heal_plan, {"repos": len(repos_seen), "runs": len(runs), "runners": len(runners)}


def _validate_cancel_action(action: dict[str, Any]) -> str | None:
    if action.get("kind") != "cancel_run":
        return f"unsupported auto-heal action kind: {action.get('kind')!r}"
    if action.get("branch") != "main":
        return f"refusing to cancel non-main run (branch={action.get('branch')!r})"
    repo = action.get("repo")
    if not isinstance(repo, str) or not SAFE_REPO_RE.fullmatch(repo):
        return f"invalid repo name: {repo!r}"
    run_id = action.get("run_id")
    superseded_by = action.get("superseded_by")
    if not isinstance(run_id, int) or isinstance(run_id, bool) or run_id <= 0:
        return f"invalid run_id: {run_id!r}"
    if not isinstance(superseded_by, int) or isinstance(superseded_by, bool) or superseded_by <= 0:
        return f"missing valid superseded_by run id: {superseded_by!r}"
    if run_id == superseded_by:
        return f"refusing to cancel latest run {run_id}"
    return None


def _default_gh_cancel(repo: str, run_id: int) -> tuple[bool, int, str, str]:
    try:
        proc = subprocess.run(
            ["gh", "run", "cancel", str(run_id), "-R", repo],
            capture_output=True,
            text=True,
            timeout=30,
        )
        return proc.returncode == 0, proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return False, 127, "", str(exc)


def execute_auto_heals(
    faults: list[dict[str, Any]],
    *,
    heal_runner: Callable[[str, int], tuple[bool, int, str, str]] | None = None,
) -> list[dict[str, Any]]:
    """Execute planned safe auto-heal actions (ONLY superseded `main` CI run cancellations)."""
    runner = heal_runner or _default_gh_cancel
    results: list[dict[str, Any]] = []
    for fault in faults:
        action = fault.get("auto_heal_action")
        if not action:
            continue
        err = _validate_cancel_action(action)
        if err is not None:
            results.append({"action": action, "ok": False, "returncode": 2, "stdout": "", "stderr": err})
            fault["details"]["heal_error"] = err
            continue
        ok, rc, out, stderr = runner(action["repo"], action["run_id"])
        results.append({"action": action, "ok": bool(ok), "returncode": rc, "stdout": out, "stderr": stderr})
        if ok:
            fault["healed"] = True
        else:
            fault["details"]["heal_error"] = stderr or f"gh run cancel exited {rc}"
    return results


# ---------------------------------------------------------------------------
# Live GitHub Actions Collector (--live)
# ---------------------------------------------------------------------------


def collect_live_ci(repos: Iterable[str]) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """Read-only collection of GitHub Actions runs + self-hosted runners via `gh api`."""
    runs_out: list[dict[str, Any]] = []
    runners_out: list[dict[str, Any]] = []
    unmeasured: list[dict[str, Any]] = []
    poll_faults: list[dict[str, Any]] = []

    for repo in sorted({r.strip() for r in repos if r and r.strip()}):
        if not SAFE_REPO_RE.fullmatch(repo):
            raise WatchdogInputError(f"invalid --repos entry {repo!r} (expected owner/repo)")

        # Fetch recent workflow runs
        try:
            proc = subprocess.run(
                ["gh", "api", f"repos/{repo}/actions/runs?per_page=50"],
                capture_output=True,
                text=True,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            poll_faults.append(
                _make_fault(
                    fault_id=f"ci_poll:{repo.lower()}:runs",
                    detector="ci_queue",
                    kind="ci_poll_failed",
                    severity="CRITICAL",
                    target=repo,
                    repo=repo,
                    why=f"failed to poll GitHub Actions runs for {repo}: {exc}",
                )
            )
            continue

        if proc.returncode != 0:
            poll_faults.append(
                _make_fault(
                    fault_id=f"ci_poll:{repo.lower()}:runs",
                    detector="ci_queue",
                    kind="ci_poll_failed",
                    severity="CRITICAL",
                    target=repo,
                    repo=repo,
                    why=f"gh api repos/{repo}/actions/runs failed (exit {proc.returncode}): {proc.stderr.strip()[:200]}",
                )
            )
            continue

        try:
            payload = json.loads(proc.stdout)
            raw_runs = payload.get("workflow_runs", []) if isinstance(payload, dict) else []
        except json.JSONDecodeError as exc:
            poll_faults.append(
                _make_fault(
                    fault_id=f"ci_poll:{repo.lower()}:runs",
                    detector="ci_queue",
                    kind="ci_poll_failed",
                    severity="CRITICAL",
                    target=repo,
                    repo=repo,
                    why=f"invalid JSON from gh api runs for {repo}: {exc.msg}",
                )
            )
            continue

        for raw_run in raw_runs:
            if not isinstance(raw_run, dict):
                continue
            item = dict(raw_run)
            item["repo"] = repo
            status = (item.get("status") or "").lower()
            if status in ACTIVE_RUN_STATUSES and item.get("id"):
                # Fetch jobs for active runs to inspect exact job durations and runner labels
                try:
                    jproc = subprocess.run(
                        ["gh", "api", f"repos/{repo}/actions/runs/{item['id']}/jobs?per_page=50"],
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    if jproc.returncode == 0:
                        jdata = json.loads(jproc.stdout)
                        if isinstance(jdata, dict) and isinstance(jdata.get("jobs"), list):
                            item["jobs"] = jdata["jobs"]
                except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
                    unmeasured.append({"repo": repo, "run_id": item["id"], "missing": ["jobs"]})
            runs_out.append(item)

        # Fetch repo self-hosted runners (403 is common without admin scope; record in unmeasured)
        try:
            rproc = subprocess.run(
                ["gh", "api", f"repos/{repo}/actions/runners"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if rproc.returncode == 0:
                rdata = json.loads(rproc.stdout)
                for runner in rdata.get("runners", []) if isinstance(rdata, dict) else []:
                    if isinstance(runner, dict):
                        r_item = dict(runner)
                        r_item["repo"] = repo
                        runners_out.append(r_item)
            else:
                unmeasured.append({"repo": repo, "missing": ["runners"], "why": rproc.stderr.strip()[:160]})
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
            unmeasured.append({"repo": repo, "missing": ["runners"], "why": str(exc)})

    return {"runs": runs_out, "runners": runners_out}, unmeasured, poll_faults


# ---------------------------------------------------------------------------
# 4. Owner Routing (via fleet/org.py) & Alert Cooldown Deduplication
# ---------------------------------------------------------------------------


def route_faults(faults: list[dict[str, Any]], org_data: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Resolve each fault's responsible owner via fleet/org.py, falling back to 'platform'."""
    extra_faults: list[dict[str, Any]] = []
    valid_org: dict[str, Any] | None = None

    if org_data is not None:
        org_problems = fleet_org.problems(org_data)
        if org_problems:
            extra_faults.append(
                _make_fault(
                    fault_id="org:registry:invalid",
                    detector="org_registry",
                    kind="org_registry_invalid",
                    severity="CRITICAL",
                    target="org_registry",
                    why=f"org registry failed fleet/org.py check ({len(org_problems)} problem(s)): {org_problems[0]}",
                    details={"problems": org_problems[:10]},
                )
            )
        else:
            valid_org = org_data

    owner_by_domain: dict[str, dict[str, Any]] = {}
    owners_by_host: dict[str, list[dict[str, Any]]] = {}
    if valid_org is not None:
        for owner_row in valid_org["owners"]:
            for dom in owner_row["domains"]:
                owner_by_domain[dom.lower()] = owner_row
            owners_by_host.setdefault(owner_row["host"].lower(), []).append(owner_row)

    for fault in faults:
        owner_id = FALLBACK_OWNER
        owner_host: str | None = None

        if valid_org is not None:
            repo = fault.get("repo")
            path = fault.get("path")
            resolved = None

            if isinstance(repo, str) and repo.strip():
                if isinstance(path, str) and path.strip():
                    try:
                        resolved = fleet_org.who(valid_org, f"{repo.strip()}/{path.strip().lstrip('/')}")
                    except ValueError:
                        resolved = None
                if resolved is None:
                    try:
                        resolved = fleet_org.who(valid_org, repo.strip())
                    except ValueError:
                        resolved = None

            if resolved is not None:
                owner_id = resolved["owner"]
                owner_host = resolved["host"]
            else:
                domain = fault.get("domain")
                if isinstance(domain, str) and domain.strip().lower() in owner_by_domain:
                    row = owner_by_domain[domain.strip().lower()]
                    owner_id = row["id"]
                    owner_host = row["host"]
                else:
                    host = fault.get("host")
                    if isinstance(host, str) and host.strip().lower() in owners_by_host:
                        candidates = owners_by_host[host.strip().lower()]
                        if len(candidates) == 1:
                            owner_id = candidates[0]["id"]
                            owner_host = candidates[0]["host"]

        fault["owner"] = owner_id
        fault["owner_host"] = owner_host

    return extra_faults


def load_cooldown_state(state_path: Path | None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    empty = {"schema": STATE_SCHEMA, "updated_at": None, "active_alerts": {}}
    if state_path is None or not state_path.exists():
        return empty, []
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or not isinstance(raw.get("active_alerts"), dict):
            return empty, [{"state": str(state_path), "missing": ["valid_state"], "why": "reset malformed state file"}]
        return raw, []
    except (OSError, json.JSONDecodeError) as exc:
        return empty, [{"state": str(state_path), "missing": ["valid_state"], "why": f"reset unreadable state file: {exc}"}]


def save_cooldown_state(state_path: Path, state: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".watchdog-state-", suffix=".tmp", dir=str(state_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp_name, state_path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def apply_cooldown(
    faults: list[dict[str, Any]],
    prev_state: dict[str, Any],
    *,
    now: datetime,
    cooldown_sec: int = DEFAULT_COOLDOWN_SEC,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Deduplicate unhealed alerts with cooldown; re-escalate on severity upgrade or cooldown expiry."""
    prev_active = prev_state.get("active_alerts") if isinstance(prev_state, dict) else {}
    if not isinstance(prev_active, dict):
        prev_active = {}

    emitted: list[dict[str, Any]] = []
    suppressed: list[dict[str, Any]] = []
    next_active: dict[str, Any] = {}
    now_iso = _iso_utc(now)

    for fault in faults:
        if fault.get("healed"):
            continue
        fid = fault["id"]
        sev = fault["severity"]
        prev = prev_active.get(fid)

        should_emit = False
        reason = "new"
        prev_sev: str | None = None
        remaining_sec = 0.0

        if not isinstance(prev, dict):
            should_emit = True
            reason = "new"
        else:
            prev_sev = str(prev.get("severity", "DEGRADED"))
            last_emitted = _try_parse_time(prev.get("last_emitted_at"))
            if SEVERITY_RANK.get(sev, 0) > SEVERITY_RANK.get(prev_sev, 0):
                should_emit = True
                reason = "severity_upgrade"
            elif last_emitted is None:
                should_emit = True
                reason = "cooldown_expired"
            else:
                elapsed = (now - last_emitted).total_seconds()
                if elapsed >= cooldown_sec:
                    should_emit = True
                    reason = "cooldown_expired"
                else:
                    should_emit = False
                    reason = "cooldown_active"
                    remaining_sec = max(0.0, cooldown_sec - elapsed)

        alert_record: dict[str, Any] = {
            "fault_id": fid,
            "detector": fault["detector"],
            "kind": fault["kind"],
            "severity": sev,
            "owner": fault["owner"],
            "owner_host": fault["owner_host"],
            "target": fault["target"],
            "why": fault["why"],
            "reason": reason,
        }
        if prev_sev and reason == "severity_upgrade":
            alert_record["previous_severity"] = prev_sev

        if should_emit:
            emitted.append(alert_record)
            next_active[fid] = {
                "severity": sev,
                "owner": fault["owner"],
                "kind": fault["kind"],
                "target": fault["target"],
                "first_seen_at": prev.get("first_seen_at", now_iso) if isinstance(prev, dict) else now_iso,
                "last_emitted_at": now_iso,
                "last_seen_at": now_iso,
                "emit_count": (int(prev.get("emit_count", 0)) + 1) if isinstance(prev, dict) else 1,
            }
        else:
            alert_record["cooldown_remaining_sec"] = round(remaining_sec, 1)
            suppressed.append(alert_record)
            next_active[fid] = {
                "severity": sev,
                "owner": fault["owner"],
                "kind": fault["kind"],
                "target": fault["target"],
                "first_seen_at": prev.get("first_seen_at", now_iso),
                "last_emitted_at": prev.get("last_emitted_at", now_iso),
                "last_seen_at": now_iso,
                "emit_count": int(prev.get("emit_count", 1)),
            }

    new_state = {
        "schema": STATE_SCHEMA,
        "updated_at": now_iso,
        "active_alerts": next_active,
    }
    return emitted, suppressed, new_state


# ---------------------------------------------------------------------------
# End-to-End Watchdog Evaluation
# ---------------------------------------------------------------------------


def evaluate(
    snapshot: dict[str, Any] | None = None,
    *,
    now: datetime | None = None,
    hosts_dir: Path | None = None,
    host_receipts: dict[str, Any] | list[Any] | None = None,
    required_hosts: Iterable[str] | None = None,
    org_data: dict[str, Any] | None = None,
    state_path: Path | None = None,
    prev_state: dict[str, Any] | None = None,
    heal: bool = False,
    heal_runner: Callable[[str, int], tuple[bool, int, str, str]] | None = None,
    max_heartbeat_age_sec: int = DEFAULT_MAX_HEARTBEAT_AGE_SEC,
    cooldown_sec: int = DEFAULT_COOLDOWN_SEC,
    live_repos: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Run all 4 watchdog detectors, optional safe auto-heal, org routing, and alert deduplication."""
    snap = dict(snapshot) if snapshot is not None else {}
    if not isinstance(snap, dict):
        raise WatchdogInputError("snapshot must be a JSON object")

    clock = now
    if clock is None:
        raw_now = _first_str(snap, "now", "checked_at")
        clock = parse_time(raw_now, "now") if raw_now else datetime.now(timezone.utc)

    # 1. Merge host receipts from directory + snapshot + explicit argument
    merged_hosts: dict[str, Any] = {}
    if hosts_dir is not None:
        merged_hosts.update(load_host_receipts_from_dir(hosts_dir))
    snap_hosts = snap.get("host_receipts", snap.get("hosts"))
    if isinstance(snap_hosts, dict):
        merged_hosts.update(snap_hosts)
    elif isinstance(snap_hosts, list):
        for idx, item in enumerate(snap_hosts):
            h_name = (_first_str(item, "host", "machine", "hostname") if isinstance(item, dict) else None) or f"unknown-host-{idx}"
            merged_hosts[h_name] = item
    elif snap_hosts is not None:
        merged_hosts = snap_hosts  # let check_hosts fail closed
    if isinstance(host_receipts, dict):
        if isinstance(merged_hosts, dict):
            merged_hosts.update(host_receipts)
    elif host_receipts is not None:
        merged_hosts = host_receipts

    req_hosts = list(required_hosts or ())
    if isinstance(snap.get("required_hosts"), list):
        req_hosts.extend(str(h) for h in snap["required_hosts"])

    host_faults, hosts_checked = check_hosts(
        merged_hosts if (merged_hosts or req_hosts) else None,
        now=clock,
        required_hosts=req_hosts,
        max_heartbeat_age_sec=max_heartbeat_age_sec,
    )

    # 2. Thread health + relay thrash + zero-progress spin
    thread_faults, unmeasured, thread_checked = check_threads(snap, now=clock)

    # 3. CI queue + runner bottlenecks + superseded main runs
    ci_data = snap.get("ci")
    poll_faults: list[dict[str, Any]] = []
    if live_repos:
        live_ci, live_unmeasured, poll_faults = collect_live_ci(live_repos)
        unmeasured.extend(live_unmeasured)
        if isinstance(ci_data, dict):
            ci_data = {
                "runs": [*ci_data.get("runs", []), *live_ci["runs"]],
                "runners": [*ci_data.get("runners", []), *live_ci["runners"]],
            }
        else:
            ci_data = live_ci

    ci_faults, auto_heal_plan, ci_checked = check_ci(ci_data, now=clock)

    all_faults = [*host_faults, *thread_faults, *ci_faults, *poll_faults]

    # Execute safe auto-heals ONLY when explicitly requested
    auto_heal_results: list[dict[str, Any]] = []
    if heal and auto_heal_plan:
        auto_heal_results = execute_auto_heals(all_faults, heal_runner=heal_runner)

    # 4. Route faults to owners via fleet/org.py (fallback "platform")
    org_faults = route_faults(all_faults, org_data)
    all_faults.extend(org_faults)

    # Deduplicate unhealed alerts with local cooldown state
    loaded_state = prev_state
    if loaded_state is None:
        loaded_state, state_unmeasured = load_cooldown_state(state_path)
        unmeasured.extend(state_unmeasured)

    emitted, suppressed, next_state = apply_cooldown(
        all_faults,
        loaded_state,
        now=clock,
        cooldown_sec=cooldown_sec,
    )
    if state_path is not None:
        save_cooldown_state(state_path, next_state)

    # Build per-owner routing summary for unhealed faults
    routes: dict[str, dict[str, Any]] = {}
    emitted_ids = {a["fault_id"] for a in emitted}
    suppressed_ids = {a["fault_id"] for a in suppressed}
    for fault in all_faults:
        if fault.get("healed"):
            continue
        owner = fault["owner"]
        entry = routes.setdefault(
            owner,
            {
                "owner": owner,
                "host": fault["owner_host"],
                "fault_count": 0,
                "max_severity": "OK",
                "emitted_count": 0,
                "suppressed_count": 0,
                "fault_ids": [],
            },
        )
        entry["fault_count"] += 1
        entry["max_severity"] = _max_severity(entry["max_severity"], fault["severity"])
        if fault["id"] in emitted_ids:
            entry["emitted_count"] += 1
        elif fault["id"] in suppressed_ids:
            entry["suppressed_count"] += 1
        entry["fault_ids"].append(fault["id"])

    unhealed = [f for f in all_faults if not f.get("healed")]
    critical_count = sum(1 for f in unhealed if f["severity"] == "CRITICAL")
    degraded_count = sum(1 for f in unhealed if f["severity"] == "DEGRADED")
    heals_executed = sum(1 for r in auto_heal_results if r["ok"])
    heals_failed = sum(1 for r in auto_heal_results if not r["ok"])

    if critical_count > 0:
        overall_status, exit_code = "CRITICAL", 2
    elif degraded_count > 0 or heals_failed > 0 or (len(auto_heal_plan) > heals_executed):
        overall_status, exit_code = "DEGRADED", 1
    else:
        overall_status, exit_code = "OK", 0

    return {
        "schema": SCHEMA,
        "checked_at": _iso_utc(clock),
        "status": overall_status,
        "exit_code": exit_code,
        "summary": {
            "hosts_checked": hosts_checked,
            "threads_checked": thread_checked["threads"],
            "leases_checked": thread_checked["leases"],
            "ci_repos_checked": ci_checked["repos"],
            "ci_runs_checked": ci_checked["runs"],
            "ci_runners_checked": ci_checked["runners"],
            "faults_total": len(all_faults),
            "faults_unhealed": len(unhealed),
            "faults_critical": critical_count,
            "faults_degraded": degraded_count,
            "auto_heals_planned": len(auto_heal_plan),
            "auto_heals_executed": heals_executed,
            "alerts_emitted": len(emitted),
            "alerts_suppressed": len(suppressed),
        },
        "faults": all_faults,
        "auto_heal_plan": auto_heal_plan,
        "auto_heal_results": auto_heal_results,
        "alerts": {
            "emitted": emitted,
            "suppressed": suppressed,
        },
        "routes": dict(sorted(routes.items())),
        "unmeasured": unmeasured,
    }


def format_report(result: dict[str, Any]) -> str:
    s = result["summary"]
    lines = [
        (
            f"fleet-watchdog: {result['status']} at {result['checked_at']} "
            f"({s['faults_unhealed']} active faults: {s['faults_critical']} critical, {s['faults_degraded']} degraded; "
            f"alerts: {s['alerts_emitted']} emitted, {s['alerts_suppressed']} suppressed; "
            f"auto-heal: {s['auto_heals_executed']}/{s['auto_heals_planned']} executed)"
        )
    ]
    if result["alerts"]["emitted"]:
        lines.append("EMITTED ALERTS:")
        for alert in result["alerts"]["emitted"]:
            lines.append(
                f"  [{alert['severity']}] owner={alert['owner']} kind={alert['kind']} "
                f"reason={alert['reason']} target={alert['target']} — {alert['why']}"
            )
    if result["alerts"]["suppressed"]:
        lines.append(f"SUPPRESSED (cooldown active): {len(result['alerts']['suppressed'])} alert(s)")
    if result["auto_heal_plan"]:
        executed_ids = {r["action"]["run_id"] for r in result["auto_heal_results"] if r["ok"]}
        lines.append("AUTO-HEAL PLAN:")
        for act in result["auto_heal_plan"]:
            state_label = "EXECUTED" if act["run_id"] in executed_ids else "PLANNED (pass --heal to execute)"
            lines.append(
                f"  [{state_label}] {act['kind']} {act['repo']}#{act['run_id']} "
                f"(workflow={act['workflow']}, branch={act['branch']}, superseded_by={act['superseded_by']})"
            )
    if result["unmeasured"]:
        lines.append(f"UNMEASURED: {len(result['unmeasured'])} item(s)")
    return "\n".join(lines)


def _split_csv_args(values: list[str] | None) -> list[str]:
    out: list[str] = []
    for item in values or ():
        for part in item.split(","):
            cleaned = part.strip()
            if cleaned:
                out.append(cleaned)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="siso-fleet-watchdog",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--input", help="Offline snapshot JSON file ('-' reads stdin)")
    parser.add_argument("--hosts-dir", type=Path, help="Directory of per-host autonomic-health.json receipts")
    parser.add_argument("--required-hosts", action="append", help="Comma-separated required host names (repeatable)")
    parser.add_argument("--org", type=Path, help="fleet/org.py registry JSON (else $SISO_FLEET_ORG)")
    parser.add_argument("--state", type=Path, help="Local alert cooldown state file")
    parser.add_argument("--repos", action="append", help="Comma-separated GitHub owner/repo list for --live (repeatable)")
    parser.add_argument("--live", action="store_true", help="Query GitHub Actions runs/runners read-only via gh CLI")
    parser.add_argument("--heal", action="store_true", help="Execute safe auto-heal actions (ONLY cancels superseded main runs)")
    parser.add_argument("--now", help="Override current UTC ISO-8601 timestamp for deterministic runs")
    parser.add_argument("--max-heartbeat-age", type=int, default=DEFAULT_MAX_HEARTBEAT_AGE_SEC, help="Max host heartbeat age in seconds (default 600)")
    parser.add_argument("--cooldown", type=int, default=DEFAULT_COOLDOWN_SEC, help="Alert dedup cooldown in seconds (default 1800)")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit siso.fleet-watchdog/1 JSON")
    parser.add_argument("--check", action="store_true", help="Exit 0 clean, 1 degraded/healed-needed, 2 critical")
    args = parser.parse_args(argv)

    try:
        snapshot: dict[str, Any] = {}
        if args.input:
            raw_text = sys.stdin.read() if args.input == "-" else Path(args.input).read_text(encoding="utf-8")
            parsed = json.loads(raw_text)
            if not isinstance(parsed, dict):
                raise WatchdogInputError("--input JSON must be an object")
            snapshot = parsed

        org_data: dict[str, Any] | None = None
        org_path = args.org or (Path(os.environ["SISO_FLEET_ORG"]) if os.environ.get("SISO_FLEET_ORG") else None)
        if org_path is not None:
            org_data = json.loads(org_path.read_text(encoding="utf-8"))

        now_dt = parse_time(args.now, "--now") if args.now else None
        repos = _split_csv_args(args.repos)
        if args.live and not repos:
            raise WatchdogInputError("--live requires at least one repo via --repos owner/repo")

        result = evaluate(
            snapshot,
            now=now_dt,
            hosts_dir=args.hosts_dir,
            required_hosts=_split_csv_args(args.required_hosts),
            org_data=org_data,
            state_path=args.state,
            heal=args.heal,
            max_heartbeat_age_sec=args.max_heartbeat_age,
            cooldown_sec=args.cooldown,
            live_repos=repos if args.live else None,
        )
    except (OSError, ValueError, WatchdogInputError) as exc:
        print(f"siso-fleet-watchdog: {exc}", file=sys.stderr)
        return 2

    if args.as_json:
        print(json.dumps(result, indent=2))
    else:
        print(format_report(result))

    return result["exit_code"] if args.check else 0


if __name__ == "__main__":
    sys.exit(main())
