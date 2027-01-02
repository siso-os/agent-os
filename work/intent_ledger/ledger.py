"""Append-safe, deterministic JSONL Ask / Intent Ledger kernel.

Every user or operator request enters an append-only, hash-chained JSONL log
(`siso.intent-ledger/1`). Nothing can vanish silently:
  - Every appended event increments `seq` and chains `prev_hash -> event_hash`.
  - Removing, truncating, or mutating any JSONL record fails integrity verification.
  - Lifecycle transitions are strictly validated; `dropped_explicit` requires a
    non-empty `drop_reason`, and terminal states (`done`, `dropped_explicit`) reject
    further mutation.
  - `check_drift` catches silently dropped asks (broken chain or missing expected IDs),
    stale open asks with no progress past threshold, and orphaned asks whose owner
    died or is unassigned while `in_progress`.
  - `check_sla` catches expired SLAs (`now >= due_at`) and warns before breach.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any, Iterable, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

EVENT_SCHEMA = "siso.intent-ledger/1"
DRIFT_REPORT_SCHEMA = "siso.intent-ledger.drift/1"
SLA_REPORT_SCHEMA = "siso.intent-ledger.sla/1"
SUMMARY_SCHEMA = "siso.intent-ledger.summary/1"

GENESIS_HASH = "0" * 64
DEFAULT_STALE_AFTER_SECONDS = 3600
DEFAULT_WARN_BEFORE_SECONDS = 1800

VALID_STATES: tuple[str, ...] = ("open", "in_progress", "blocked", "done", "dropped_explicit")
TERMINAL_STATES: frozenset[str] = frozenset(("done", "dropped_explicit"))
ACTIVE_STATES: frozenset[str] = frozenset(("open", "in_progress", "blocked"))
VALID_PRIORITIES: tuple[str, ...] = ("p0", "p1", "p2", "p3")

ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "open": frozenset(("in_progress", "blocked", "done", "dropped_explicit")),
    "in_progress": frozenset(("open", "blocked", "done", "dropped_explicit")),
    "blocked": frozenset(("open", "in_progress", "done", "dropped_explicit")),
    "done": frozenset(),
    "dropped_explicit": frozenset(),
}

_ASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,63}$")


class LedgerError(Exception):
    """Base error for intent-ledger validation and storage failures."""


class InvalidTransitionError(LedgerError):
    """Raised when an ask attempts an illegal state transition or missing drop reason."""


class DuplicateAskError(LedgerError):
    """Raised when adding an ask_id that already exists without idempotent matching."""


class AskNotFoundError(LedgerError):
    """Raised when updating an ask_id that does not exist in the ledger."""


class CorruptLedgerError(LedgerError):
    """Raised when the JSONL log has missing sequences, broken hash chains, or invalid records."""


def format_utc(dt: datetime | None = None) -> str:
    """Format a datetime as canonical UTC ISO-8601 (`YYYY-MM-DDTHH:MM:SSZ`)."""
    value = datetime.now(timezone.utc) if dt is None else dt
    if value.tzinfo is None:
        raise LedgerError("timestamp must be timezone-aware")
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(raw: str) -> datetime:
    """Parse an ISO-8601 UTC timestamp string strictly."""
    if not isinstance(raw, str) or not raw.strip():
        raise LedgerError("timestamp must be a non-empty ISO-8601 string")
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise LedgerError(f"invalid ISO-8601 timestamp: {raw!r}") from exc
    if dt.tzinfo is None:
        raise LedgerError(f"timestamp must include timezone/Z suffix: {raw!r}")
    return dt.astimezone(timezone.utc)


def _norm_token(value: str) -> str:
    return " ".join(value.strip().lower().split())


def make_ask_id(
    channel: str,
    title: str,
    created_at: str = "",
    *,
    requester: str = "",
    source_ref: str = "",
) -> str:
    """Return a stable deterministic ask ID (`ask-<12 hex chars>`).

    When `source_ref` is supplied (e.g. a message ID or issue number), the ID is
    derived from `(channel, source_ref, requester)` so retries at later timestamps
    map to the exact same ask ID. Otherwise `(channel, title, requester, created_at)`
    is hashed deterministically.
    """
    chan = _norm_token(channel)
    titl = _norm_token(title)
    req = _norm_token(requester)
    ref = _norm_token(source_ref)
    if not chan:
        raise LedgerError("channel must be non-empty")
    if not titl:
        raise LedgerError("title must be non-empty")
    if ref:
        material = f"v1|ref|{chan}|{ref}|{req}"
    else:
        ts = format_utc(parse_utc(created_at)) if created_at else ""
        if not ts:
            raise LedgerError("created_at is required when source_ref is not set")
        material = f"v1|ask|{chan}|{titl}|{req}|{ts}"
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:12]
    return f"ask-{digest}"


def _canonical_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _compute_event_hash(event_without_hash: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical_json(event_without_hash).encode("utf-8")).hexdigest()


def _validate_ask_id(ask_id: str) -> str:
    if not isinstance(ask_id, str) or not _ASK_ID_RE.match(ask_id):
        raise LedgerError(f"invalid ask_id {ask_id!r} (expected 3-64 chars matching [A-Za-z0-9._-])")
    return ask_id


def _validate_priority(priority: str) -> str:
    norm = priority.strip().lower()
    if norm not in VALID_PRIORITIES:
        raise LedgerError(f"invalid priority {priority!r} (valid: {', '.join(VALID_PRIORITIES)})")
    return norm


@dataclass
class AskRecord:
    """Current materialized state of a single ask."""

    ask_id: str
    title: str
    state: str
    channel: str
    owner: str = ""
    requester: str = ""
    source_ref: str = ""
    priority: str = "p2"
    created_at: str = ""
    updated_at: str = ""
    due_at: str | None = None
    drop_reason: str | None = None
    resolution: str | None = None
    notes: list[dict[str, str]] = field(default_factory=list)
    events: int = 1

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class IntentLedger:
    """Append-safe JSONL ask ledger backed by an event-sourced, hash-chained file."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    @property
    def lock_path(self) -> Path:
        return self.path.with_name(f"{self.path.name}.lock")

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _read_events_unlocked(self) -> tuple[list[dict[str, Any]], dict[str, AskRecord]]:
        if not self.path.exists():
            return [], {}
        try:
            raw = self.path.read_text(encoding="utf-8")
        except OSError as exc:
            raise CorruptLedgerError(f"cannot read ledger {self.path}: {exc}") from exc

        events: list[dict[str, Any]] = []
        asks: dict[str, AskRecord] = {}
        expected_seq = 1
        expected_prev_hash = GENESIS_HASH

        for lineno, line in enumerate(raw.splitlines(), start=1):
            if not line.strip():
                raise CorruptLedgerError(f"line {lineno}: blank line breaks append-only ledger integrity")
            try:
                event = json.loads(line)
            except json.JSONDecodeError as exc:
                raise CorruptLedgerError(f"line {lineno}: invalid JSON ({exc.msg})") from exc
            if not isinstance(event, dict):
                raise CorruptLedgerError(f"line {lineno}: event must be a JSON object")
            if event.get("schema") != EVENT_SCHEMA:
                raise CorruptLedgerError(f"line {lineno}: unexpected schema {event.get('schema')!r}")
            seq = event.get("seq")
            if not isinstance(seq, int) or isinstance(seq, bool) or seq != expected_seq:
                raise CorruptLedgerError(
                    f"line {lineno}: sequence gap or corruption (expected seq={expected_seq}, got {seq!r})"
                )
            prev_hash = event.get("prev_hash")
            if prev_hash != expected_prev_hash:
                raise CorruptLedgerError(
                    f"line {lineno}: hash chain broken (possible deleted or tampered ask)"
                )
            stored_hash = event.get("event_hash")
            if not isinstance(stored_hash, str) or len(stored_hash) != 64:
                raise CorruptLedgerError(f"line {lineno}: missing or malformed event_hash")
            body = {k: v for k, v in event.items() if k != "event_hash"}
            recomputed = _compute_event_hash(body)
            if stored_hash != recomputed:
                raise CorruptLedgerError(
                    f"line {lineno}: event_hash mismatch (tampered record at seq={seq})"
                )

            _apply_event(asks, event, lineno=lineno)
            events.append(event)
            expected_seq += 1
            expected_prev_hash = stored_hash

        return events, asks

    def _append_event_unlocked(self, payload: dict[str, Any], prev_seq: int, prev_hash: str) -> dict[str, Any]:
        event: dict[str, Any] = {
            "schema": EVENT_SCHEMA,
            "seq": prev_seq + 1,
            "prev_hash": prev_hash,
            **payload,
        }
        event["event_hash"] = _compute_event_hash(event)
        encoded = (_canonical_json(event) + "\n").encode("utf-8")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, encoded)
            os.fsync(fd)
        finally:
            os.close(fd)
        return event

    def load_events(self) -> list[dict[str, Any]]:
        """Verify integrity and return all ledger events in sequence order."""
        events, _ = self._read_events_unlocked()
        return events

    def load_asks(self) -> dict[str, AskRecord]:
        """Verify integrity and return materialized ask records keyed by ask_id."""
        _, asks = self._read_events_unlocked()
        return asks

    def verify_integrity(self) -> dict[str, Any]:
        """Verify the append-only hash chain and replay every state transition."""
        events, asks = self._read_events_unlocked()
        head_hash = events[-1]["event_hash"] if events else GENESIS_HASH
        return {
            "ok": True,
            "events": len(events),
            "asks": len(asks),
            "head_hash": head_hash,
        }

    def add(
        self,
        *,
        title: str,
        channel: str,
        owner: str = "",
        requester: str = "",
        source_ref: str = "",
        priority: str = "p2",
        created_at: str | None = None,
        due_at: str | None = None,
        ask_id: str | None = None,
        state: str = "open",
        note: str | None = None,
        idempotent: bool = False,
    ) -> AskRecord:
        """Append a new ask to the ledger and return its materialized record."""
        if not isinstance(title, str) or not title.strip():
            raise LedgerError("title must be a non-empty string")
        if not isinstance(channel, str) or not channel.strip():
            raise LedgerError("channel must be a non-empty string")
        if state not in ("open", "in_progress"):
            raise InvalidTransitionError(
                f"new ask must start in 'open' or 'in_progress', not {state!r}"
            )
        owner_clean = owner.strip()
        if state == "in_progress" and not owner_clean:
            raise InvalidTransitionError("an ask starting in 'in_progress' must have an owner")
        created_iso = format_utc(parse_utc(created_at)) if created_at else format_utc()
        due_iso = format_utc(parse_utc(due_at)) if due_at else None
        prio = _validate_priority(priority)
        resolved_id = (
            _validate_ask_id(ask_id)
            if ask_id is not None
            else make_ask_id(
                channel,
                title,
                created_iso,
                requester=requester,
                source_ref=source_ref,
            )
        )

        with self._locked():
            events, asks = self._read_events_unlocked()
            if resolved_id in asks:
                existing = asks[resolved_id]
                if (
                    idempotent
                    and _norm_token(existing.title) == _norm_token(title)
                    and _norm_token(existing.channel) == _norm_token(channel)
                ):
                    return existing
                raise DuplicateAskError(f"ask_id {resolved_id!r} already exists in ledger")

            prev_seq = events[-1]["seq"] if events else 0
            prev_hash = events[-1]["event_hash"] if events else GENESIS_HASH
            payload: dict[str, Any] = {
                "event": "add",
                "ask_id": resolved_id,
                "title": title.strip(),
                "state": state,
                "channel": channel.strip(),
                "owner": owner_clean,
                "requester": requester.strip(),
                "source_ref": source_ref.strip(),
                "priority": prio,
                "created_at": created_iso,
                "updated_at": created_iso,
                "due_at": due_iso,
            }
            if note and note.strip():
                payload["note"] = note.strip()
            event = self._append_event_unlocked(payload, prev_seq, prev_hash)
            _apply_event(asks, event, lineno=prev_seq + 1)
            return asks[resolved_id]

    def update(
        self,
        ask_id: str,
        *,
        state: str | None = None,
        owner: str | None = None,
        due_at: str | None = None,
        priority: str | None = None,
        note: str | None = None,
        resolution: str | None = None,
        drop_reason: str | None = None,
        updated_at: str | None = None,
    ) -> AskRecord:
        """Append a validated state/metadata update event for an existing ask."""
        _validate_ask_id(ask_id)
        updated_iso = format_utc(parse_utc(updated_at)) if updated_at else format_utc()
        due_iso = format_utc(parse_utc(due_at)) if due_at else None
        prio = _validate_priority(priority) if priority is not None else None

        with self._locked():
            events, asks = self._read_events_unlocked()
            if ask_id not in asks:
                raise AskNotFoundError(f"ask_id {ask_id!r} not found")
            current = asks[ask_id]
            if current.state in TERMINAL_STATES:
                raise InvalidTransitionError(
                    f"ask {ask_id!r} is in terminal state {current.state!r} and cannot be modified"
                )
            if parse_utc(updated_iso) < parse_utc(current.updated_at):
                raise LedgerError(
                    f"updated_at {updated_iso!r} precedes last update {current.updated_at!r}"
                )

            target_state = state if state is not None else current.state
            if target_state not in VALID_STATES:
                raise InvalidTransitionError(
                    f"invalid state {target_state!r} (valid: {', '.join(VALID_STATES)})"
                )
            if state is not None and state != current.state:
                if state not in ALLOWED_TRANSITIONS[current.state]:
                    raise InvalidTransitionError(
                        f"illegal transition {current.state!r} -> {state!r} for ask {ask_id!r}"
                    )
            if target_state == "dropped_explicit":
                if not isinstance(drop_reason, str) or not drop_reason.strip():
                    raise InvalidTransitionError(
                        f"transition to 'dropped_explicit' for {ask_id!r} requires a non-empty drop_reason"
                    )
            elif drop_reason is not None and drop_reason.strip():
                raise InvalidTransitionError("drop_reason is only allowed when state is 'dropped_explicit'")

            next_owner = owner.strip() if owner is not None else current.owner
            if target_state == "in_progress" and not next_owner:
                raise InvalidTransitionError(
                    f"ask {ask_id!r} in 'in_progress' requires a non-empty owner"
                )

            has_change = any(
                (
                    state is not None and state != current.state,
                    owner is not None and owner.strip() != current.owner,
                    due_iso is not None and due_iso != current.due_at,
                    prio is not None and prio != current.priority,
                    bool(note and note.strip()),
                    bool(resolution and resolution.strip()),
                    bool(drop_reason and drop_reason.strip()),
                )
            )
            if not has_change:
                raise InvalidTransitionError(f"no-op update rejected for ask {ask_id!r}")

            prev_seq = events[-1]["seq"]
            prev_hash = events[-1]["event_hash"]
            payload: dict[str, Any] = {
                "event": "update",
                "ask_id": ask_id,
                "updated_at": updated_iso,
            }
            if state is not None and state != current.state:
                payload["state"] = state
            if owner is not None:
                payload["owner"] = next_owner
            if due_iso is not None:
                payload["due_at"] = due_iso
            if prio is not None:
                payload["priority"] = prio
            if note and note.strip():
                payload["note"] = note.strip()
            if resolution and resolution.strip():
                payload["resolution"] = resolution.strip()
            if drop_reason and drop_reason.strip():
                payload["drop_reason"] = drop_reason.strip()

            event = self._append_event_unlocked(payload, prev_seq, prev_hash)
            _apply_event(asks, event, lineno=prev_seq + 1)
            return asks[ask_id]

    def list(
        self,
        *,
        state: str | None = None,
        owner: str | None = None,
        channel: str | None = None,
        open_only: bool = False,
    ) -> list[AskRecord]:
        """Return filtered asks in deterministic `(created_at, ask_id)` order."""
        if state is not None and state not in VALID_STATES:
            raise LedgerError(f"invalid state filter {state!r}")
        asks = self.load_asks()
        rows = sorted(asks.values(), key=lambda r: (r.created_at, r.ask_id))
        if open_only:
            rows = [r for r in rows if r.state not in TERMINAL_STATES]
        if state is not None:
            rows = [r for r in rows if r.state == state]
        if owner is not None:
            rows = [r for r in rows if r.owner == owner]
        if channel is not None:
            rows = [r for r in rows if r.channel == channel]
        return rows


def _apply_event(asks: dict[str, AskRecord], event: dict[str, Any], *, lineno: int) -> None:
    kind = event.get("event")
    ask_id = event.get("ask_id")
    if not isinstance(ask_id, str) or not _ASK_ID_RE.match(ask_id):
        raise CorruptLedgerError(f"line {lineno}: invalid ask_id {ask_id!r}")

    if kind == "add":
        if ask_id in asks:
            raise CorruptLedgerError(f"line {lineno}: duplicate add for {ask_id!r}")
        state = event.get("state")
        if state not in ("open", "in_progress"):
            raise CorruptLedgerError(f"line {lineno}: invalid initial state {state!r}")
        title = event.get("title")
        channel = event.get("channel")
        if not isinstance(title, str) or not title.strip() or not isinstance(channel, str) or not channel.strip():
            raise CorruptLedgerError(f"line {lineno}: add requires non-empty title and channel")
        created_at = format_utc(parse_utc(str(event.get("created_at", ""))))
        updated_at = format_utc(parse_utc(str(event.get("updated_at", created_at))))
        due_raw = event.get("due_at")
        due_at = format_utc(parse_utc(due_raw)) if due_raw is not None else None
        owner = str(event.get("owner", ""))
        if state == "in_progress" and not owner.strip():
            raise CorruptLedgerError(f"line {lineno}: in_progress ask requires owner")
        notes: list[dict[str, str]] = []
        if isinstance(event.get("note"), str) and event["note"].strip():
            notes.append({"at": created_at, "text": event["note"].strip()})
        asks[ask_id] = AskRecord(
            ask_id=ask_id,
            title=title.strip(),
            state=state,
            channel=channel.strip(),
            owner=owner.strip(),
            requester=str(event.get("requester", "")).strip(),
            source_ref=str(event.get("source_ref", "")).strip(),
            priority=_validate_priority(str(event.get("priority", "p2"))),
            created_at=created_at,
            updated_at=updated_at,
            due_at=due_at,
            notes=notes,
            events=1,
        )
        return

    if kind == "update":
        if ask_id not in asks:
            raise CorruptLedgerError(f"line {lineno}: update references unknown ask_id {ask_id!r}")
        rec = asks[ask_id]
        if rec.state in TERMINAL_STATES:
            raise CorruptLedgerError(f"line {lineno}: cannot mutate terminal ask {ask_id!r} ({rec.state})")
        updated_at = format_utc(parse_utc(str(event.get("updated_at", ""))))
        if parse_utc(updated_at) < parse_utc(rec.updated_at):
            raise CorruptLedgerError(f"line {lineno}: non-monotonic updated_at on {ask_id!r}")
        if "state" in event:
            new_state = event["state"]
            if new_state not in VALID_STATES or new_state not in ALLOWED_TRANSITIONS[rec.state]:
                raise CorruptLedgerError(
                    f"line {lineno}: illegal state transition {rec.state!r} -> {new_state!r}"
                )
            rec.state = new_state
        if "owner" in event:
            rec.owner = str(event["owner"]).strip()
        if rec.state == "in_progress" and not rec.owner:
            raise CorruptLedgerError(f"line {lineno}: in_progress ask {ask_id!r} has no owner")
        if "due_at" in event and event["due_at"] is not None:
            rec.due_at = format_utc(parse_utc(str(event["due_at"])))
        if "priority" in event:
            rec.priority = _validate_priority(str(event["priority"]))
        if "resolution" in event and event["resolution"] is not None:
            rec.resolution = str(event["resolution"]).strip()
        if "drop_reason" in event and event["drop_reason"] is not None:
            rec.drop_reason = str(event["drop_reason"]).strip()
        if rec.state == "dropped_explicit" and not (rec.drop_reason and rec.drop_reason.strip()):
            raise CorruptLedgerError(f"line {lineno}: dropped_explicit ask {ask_id!r} missing drop_reason")
        if isinstance(event.get("note"), str) and event["note"].strip():
            rec.notes.append({"at": updated_at, "text": event["note"].strip()})
        rec.updated_at = updated_at
        rec.events += 1
        return

    raise CorruptLedgerError(f"line {lineno}: unknown event type {kind!r}")


def check_drift(
    ledger: IntentLedger,
    *,
    now: str | datetime | None = None,
    stale_after_seconds: int = DEFAULT_STALE_AFTER_SECONDS,
    active_owners: Iterable[str] | None = None,
    expected_ids: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Detect silently dropped asks, stale open asks, and orphaned owners."""
    if stale_after_seconds < 0:
        raise LedgerError("stale_after_seconds must be >= 0")
    now_dt = datetime.now(timezone.utc) if now is None else (parse_utc(now) if isinstance(now, str) else now.astimezone(timezone.utc))
    now_iso = format_utc(now_dt)
    violations: list[dict[str, Any]] = []

    try:
        asks = ledger.load_asks()
    except CorruptLedgerError as exc:
        violations.append({"kind": "corrupt_ledger", "reason": str(exc)})
        return {
            "schema": DRIFT_REPORT_SCHEMA,
            "ok": False,
            "checked_at": now_iso,
            "stale_after_seconds": stale_after_seconds,
            "counts": {"total": 0, "active": 0, "violations": 1, "corrupt_ledger": 1, "silently_dropped": 0, "stale": 0, "orphaned": 0},
            "violations": violations,
        }

    if expected_ids is not None:
        for ask_id in sorted(set(expected_ids)):
            if ask_id and ask_id not in asks:
                violations.append(
                    {
                        "kind": "silently_dropped",
                        "ask_id": ask_id,
                        "reason": f"expected ask {ask_id!r} is missing from ledger",
                    }
                )

    live_owners = {o.strip() for o in active_owners if o and o.strip()} if active_owners is not None else None
    active_count = 0
    for rec in sorted(asks.values(), key=lambda r: (r.created_at, r.ask_id)):
        if rec.state in TERMINAL_STATES:
            continue
        active_count += 1
        idle_s = int((now_dt - parse_utc(rec.updated_at)).total_seconds())
        if idle_s > stale_after_seconds:
            violations.append(
                {
                    "kind": "stale_ask",
                    "ask_id": rec.ask_id,
                    "state": rec.state,
                    "owner": rec.owner,
                    "channel": rec.channel,
                    "updated_at": rec.updated_at,
                    "idle_seconds": idle_s,
                    "reason": f"no progress for {idle_s}s (threshold {stale_after_seconds}s)",
                }
            )
        if live_owners is not None:
            if not rec.owner:
                if rec.state == "in_progress":
                    violations.append(
                        {
                            "kind": "orphaned_ask",
                            "ask_id": rec.ask_id,
                            "state": rec.state,
                            "owner": rec.owner,
                            "channel": rec.channel,
                            "reason": "in_progress ask has no owner",
                        }
                    )
            elif rec.owner not in live_owners:
                violations.append(
                    {
                        "kind": "orphaned_ask",
                        "ask_id": rec.ask_id,
                        "state": rec.state,
                        "owner": rec.owner,
                        "channel": rec.channel,
                        "reason": f"owner {rec.owner!r} is not in active_owners",
                    }
                )

    counts = {
        "total": len(asks),
        "active": active_count,
        "violations": len(violations),
        "corrupt_ledger": sum(1 for v in violations if v["kind"] == "corrupt_ledger"),
        "silently_dropped": sum(1 for v in violations if v["kind"] == "silently_dropped"),
        "stale": sum(1 for v in violations if v["kind"] == "stale_ask"),
        "orphaned": sum(1 for v in violations if v["kind"] == "orphaned_ask"),
    }
    return {
        "schema": DRIFT_REPORT_SCHEMA,
        "ok": len(violations) == 0,
        "checked_at": now_iso,
        "stale_after_seconds": stale_after_seconds,
        "counts": counts,
        "violations": violations,
    }


def check_sla(
    ledger: IntentLedger,
    *,
    now: str | datetime | None = None,
    warn_before_seconds: int = DEFAULT_WARN_BEFORE_SECONDS,
    strict_warnings: bool = False,
) -> dict[str, Any]:
    """Check active asks against their `due_at` SLAs and return breach/warning details."""
    if warn_before_seconds < 0:
        raise LedgerError("warn_before_seconds must be >= 0")
    now_dt = datetime.now(timezone.utc) if now is None else (parse_utc(now) if isinstance(now, str) else now.astimezone(timezone.utc))
    now_iso = format_utc(now_dt)

    asks = ledger.load_asks()
    breaches: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    done_late = 0
    with_sla = 0

    for rec in sorted(asks.values(), key=lambda r: (r.due_at or "9999", r.ask_id)):
        if not rec.due_at:
            continue
        with_sla += 1
        due_dt = parse_utc(rec.due_at)
        if rec.state in TERMINAL_STATES:
            if rec.state == "done" and parse_utc(rec.updated_at) > due_dt:
                done_late += 1
            continue
        remaining_s = int((due_dt - now_dt).total_seconds())
        if remaining_s <= 0:
            breaches.append(
                {
                    "kind": "sla_breached",
                    "ask_id": rec.ask_id,
                    "title": rec.title,
                    "state": rec.state,
                    "owner": rec.owner,
                    "channel": rec.channel,
                    "priority": rec.priority,
                    "due_at": rec.due_at,
                    "overdue_seconds": -remaining_s,
                }
            )
        elif remaining_s <= warn_before_seconds:
            warnings.append(
                {
                    "kind": "sla_warning",
                    "ask_id": rec.ask_id,
                    "title": rec.title,
                    "state": rec.state,
                    "owner": rec.owner,
                    "channel": rec.channel,
                    "priority": rec.priority,
                    "due_at": rec.due_at,
                    "remaining_seconds": remaining_s,
                }
            )

    ok = len(breaches) == 0 and (not strict_warnings or len(warnings) == 0)
    return {
        "schema": SLA_REPORT_SCHEMA,
        "ok": ok,
        "checked_at": now_iso,
        "warn_before_seconds": warn_before_seconds,
        "counts": {
            "total": len(asks),
            "with_sla": with_sla,
            "breaches": len(breaches),
            "warnings": len(warnings),
            "done_late": done_late,
        },
        "breaches": breaches,
        "warnings": warnings,
    }


def summarize(
    ledger: IntentLedger,
    *,
    now: str | datetime | None = None,
    stale_after_seconds: int = DEFAULT_STALE_AFTER_SECONDS,
    warn_before_seconds: int = DEFAULT_WARN_BEFORE_SECONDS,
    active_owners: Iterable[str] | None = None,
    expected_ids: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Produce a deterministic health, state, owner, drift, and SLA summary."""
    now_dt = datetime.now(timezone.utc) if now is None else (parse_utc(now) if isinstance(now, str) else now.astimezone(timezone.utc))
    now_iso = format_utc(now_dt)

    drift = check_drift(
        ledger,
        now=now_dt,
        stale_after_seconds=stale_after_seconds,
        active_owners=active_owners,
        expected_ids=expected_ids,
    )
    if drift["counts"]["corrupt_ledger"]:
        return {
            "schema": SUMMARY_SCHEMA,
            "ok": False,
            "checked_at": now_iso,
            "integrity": {"ok": False, "error": drift["violations"][0]["reason"]},
            "counts": {state: 0 for state in VALID_STATES} | {"total": 0, "active": 0},
            "by_owner": {},
            "by_channel": {},
            "drift": drift["counts"],
            "sla": {"breaches": 0, "warnings": 0, "done_late": 0},
        }

    integrity = ledger.verify_integrity()
    asks = ledger.load_asks()
    sla = check_sla(ledger, now=now_dt, warn_before_seconds=warn_before_seconds)

    by_state = {state: 0 for state in VALID_STATES}
    by_owner: dict[str, int] = {}
    by_channel: dict[str, int] = {}
    for rec in asks.values():
        by_state[rec.state] += 1
        if rec.state not in TERMINAL_STATES:
            owner_key = rec.owner or "(unassigned)"
            by_owner[owner_key] = by_owner.get(owner_key, 0) + 1
        by_channel[rec.channel] = by_channel.get(rec.channel, 0) + 1

    active = sum(by_state[s] for s in ACTIVE_STATES)
    return {
        "schema": SUMMARY_SCHEMA,
        "ok": bool(integrity["ok"] and drift["ok"] and sla["ok"]),
        "checked_at": now_iso,
        "integrity": integrity,
        "counts": {**by_state, "total": len(asks), "active": active},
        "by_owner": dict(sorted(by_owner.items())),
        "by_channel": dict(sorted(by_channel.items())),
        "drift": drift["counts"],
        "sla": sla["counts"],
    }
