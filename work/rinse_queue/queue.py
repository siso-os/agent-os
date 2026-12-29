#!/usr/bin/env python3
"""Self-Verifying Rinse Queue & 5-Gate Anti-Goodhart Admission Engine.

Consumes siso.shard/1 shards or great-library shard_compiler.py batch JSON,
schedules deterministically by (tier, -priority_score, slug), enforces strict
state transitions (queued -> in_progress -> admitted | rejected), evaluates
all 5 fail-closed Anti-Goodhart admission gates, and emits SHA-256
tamper-evident siso.rinse-receipt/1 OutcomeReceipts.

Offline, zero external dependencies (Python 3.11+ stdlib only).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any

from work.review_gate import gate as review_gate

QUEUE_SCHEMA = "siso.rinse-queue/1"
RECEIPT_SCHEMA = "siso.rinse-receipt/1"
SHARD_SCHEMA = "siso.shard/1"
SHARD_COMPILER_SCHEMA = "great-library.shard-compiler/1"

GATE_NAMES = (
    "planted_bug_fails",
    "clean_zero_fp",
    "spdx_permissive",
    "no_slop_prose_bloat",
    "cross_family_receipt",
)

ALLOWED_SPDX_LICENSES = frozenset({
    "MIT",
    "Apache-2.0",
    "BSD-2-Clause",
    "BSD-3-Clause",
    "ISC",
    "Unlicense",
    "CC0-1.0",
    "0BSD",
})

DENIED_SPDX_RE = re.compile(
    r"(?<![a-z0-9])(agpl(?:-\d+(?:\.\d+)*)?|gpl(?:-\d+(?:\.\d+)*)?|lgpl(?:-\d+(?:\.\d+)*)?|"
    r"mpl(?:-\d+(?:\.\d+)*)?|sspl(?:-\d+(?:\.\d+)*)?|busl(?:-\d+(?:\.\d+)*)?|"
    r"fsl(?:-\d+(?:\.\d+)*)?|noassertion|proprietary|copyleft)(?![a-z0-9])",
    re.I,
)

GOODHART_BAN_RE = re.compile(
    r"(?:\braise\s+line\s+coverage\b|"
    r"\baudit\s+repo\s*(?:&|and)\s*write\s+report\b|"
    r"\bclean\s+up\s+messy\s+files\b|"
    r"\boptimize\s+without\s+locked\s+bench\b|"
    r"\bimprove\s+prompts?\s+without\s+locked\s+evals?\b)",
    re.I,
)

TAUTOLOGY_CMD_RE = re.compile(
    r"^(?:\s*(?:true|:|exit\s+0|echo\b.*|python3?\s+-c\s+['\"]pass['\"])\s*)$",
    re.I,
)

SHA1_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
ISO_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z$")

STATES = ("queued", "in_progress", "admitted", "rejected")
ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "queued": frozenset({"in_progress"}),
    "in_progress": frozenset({"admitted", "rejected"}),
    "admitted": frozenset(),
    "rejected": frozenset(),
}

ADR0031_DOMAINS = frozenset({"bedrock", "agency-os", "agent-os", "great-library"})


class StateTransitionError(ValueError):
    """Raised when an illegal rinse-queue state transition is attempted."""


def canonical_json(data: Any) -> str:
    """Deterministic compact JSON encoding for hashing."""
    return json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def sha256_hex(data: Any) -> str:
    """SHA-256 hex digest of canonical JSON representation."""
    return hashlib.sha256(canonical_json(data).encode("utf-8")).hexdigest()


def parse_utc(value: Any) -> datetime:
    """Parse a strict UTC ISO-8601 timestamp ending in Z."""
    if not isinstance(value, str) or not ISO_UTC_RE.fullmatch(value):
        raise ValueError("expected a UTC ISO-8601 timestamp ending in Z")
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def format_utc(dt: datetime | None = None) -> str:
    """Format a UTC datetime as canonical Z-suffixed ISO-8601."""
    current = (dt or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return current.strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_int(value: Any) -> bool:
    return type(value) is int


def _non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _extract_source_spdx(source: dict[str, Any]) -> str | None:
    for key in ("licence", "license", "spdx", "spdx_license", "spdxLicense"):
        val = source.get(key)
        if _non_empty_str(val):
            return str(val).strip()
    return None


def _normalize_shard_record(raw: dict[str, Any], *, now_iso: str) -> dict[str, Any]:
    """Validate and normalize either a siso.shard/1 object or a shard_compiler.py item."""
    if not isinstance(raw, dict):
        raise ValueError("shard entry must be a JSON object")

    shard_id = raw.get("id")
    slug = raw.get("slug") or shard_id
    if not _non_empty_str(slug) or not SLUG_RE.fullmatch(str(slug).strip()):
        raise ValueError(f"invalid or missing shard slug/id: {slug!r}")
    slug = str(slug).strip()
    shard_id = str(shard_id).strip() if _non_empty_str(shard_id) else slug

    title = raw.get("title")
    if not _non_empty_str(title):
        raise ValueError(f"shard {slug!r} is missing a non-empty title")

    tier = raw.get("tier")
    if not _is_int(tier) or tier not in (0, 1, 2, 3):
        raise ValueError(f"shard {slug!r} has invalid tier {tier!r}; expected 0..3")

    raw_score = raw.get("priority_score")
    if raw_score is None:
        # Deterministic fallback score for raw siso.shard/1 inputs lacking shard_compiler priority_score.
        tier_base = {0: 40, 1: 30, 2: 18, 3: 8}[tier]
        reasoning = raw.get("reasoning") if isinstance(raw.get("reasoning"), list) else []
        falsifier_bonus = 15 if _non_empty_str(raw.get("falsifier")) else 0
        priority_score = min(100, tier_base + min(20, len(reasoning) * 4) + falsifier_bonus + 15)
    else:
        if not _is_int(raw_score) or not (0 <= raw_score <= 100):
            raise ValueError(f"shard {slug!r} has invalid priority_score {raw_score!r}; expected 0..100")
        priority_score = raw_score

    domain = raw.get("adr0031_domain") or raw.get("pillar") or "agent-os"
    if not isinstance(domain, str) or domain not in ADR0031_DOMAINS:
        raise ValueError(f"shard {slug!r} has unsupported adr0031_domain/pillar {domain!r}")

    sources_raw = raw.get("sources")
    if sources_raw is None:
        sources_raw = raw.get("permissive_sources", [])
    if not isinstance(sources_raw, list):
        raise ValueError(f"shard {slug!r} sources must be a list")

    licence = None
    for key in ("licence", "license", "spdx"):
        if _non_empty_str(raw.get(key)):
            licence = str(raw[key]).strip()
            break

    return {
        "slug": slug,
        "shard_id": shard_id,
        "title": str(title).strip(),
        "tier": tier,
        "priority_score": priority_score,
        "adr0031_domain": domain,
        "artifact_type": str(raw.get("artifact_type") or raw.get("kind") or "pattern"),
        "licence": licence,
        "sources": [dict(s) for s in sources_raw if isinstance(s, dict)],
        "falsifier": str(raw.get("falsifier") or "").strip(),
        "success_criteria": str(raw.get("success_criteria") or "").strip(),
        "state": "queued",
        "enqueued_at": now_iso,
        "updated_at": now_iso,
        "attempts": 0,
        "tombstone_reason": None,
        "receipt": None,
    }


def extract_shards_from_payload(payload: Any) -> list[dict[str, Any]]:
    """Accept shard_compiler.py batch JSON, siso.shard/1 batch wrapper, single siso.shard/1, or list."""
    if isinstance(payload, list):
        if not payload:
            raise ValueError("shard batch list must not be empty")
        return payload
    if not isinstance(payload, dict):
        raise ValueError("payload must be a JSON object or list of shards")

    schema = payload.get("schema")
    if schema == SHARD_COMPILER_SCHEMA:
        items = payload.get("items")
        if not isinstance(items, list) or not items:
            raise ValueError(f"{SHARD_COMPILER_SCHEMA} payload must contain a non-empty items list")
        return items

    if schema == SHARD_SCHEMA:
        if "items" in payload or "shards" in payload:
            items = payload.get("items") if "items" in payload else payload.get("shards")
            if not isinstance(items, list) or not items:
                raise ValueError(f"{SHARD_SCHEMA} batch must contain a non-empty items/shards list")
            return items
        return [payload]

    raise ValueError(
        f"unsupported shard batch schema {schema!r}; expected {SHARD_SCHEMA!r} or {SHARD_COMPILER_SCHEMA!r}"
    )


def _gate_planted_bug_fails(evidence: dict[str, Any]) -> dict[str, Any]:
    """Gate 1: Candidate MUST prove the test/gate FAILS on a planted mutant before PASSING on clean code."""
    reasons: list[str] = []
    pb = evidence.get("planted_bug")
    if not isinstance(pb, dict):
        return {"gate": "planted_bug_fails", "passed": False, "reasons": ["missing planted_bug verification receipt"]}

    if not _non_empty_str(pb.get("mutant_description")):
        reasons.append("planted_bug.mutant_description must be a non-empty string")

    cmd = pb.get("test_command")
    if not _non_empty_str(cmd):
        reasons.append("planted_bug.test_command must be a non-empty runnable command")
    elif TAUTOLOGY_CMD_RE.match(str(cmd)):
        reasons.append("planted_bug.test_command is a tautology no-op command")

    if pb.get("uses_mocks_only") is True:
        reasons.append("planted_bug rejects mock-only / tautology tests (uses_mocks_only=true)")

    if pb.get("oracle_immutable") is False:
        reasons.append("planted_bug oracle was mutated by candidate (oracle_immutable=false)")

    if pb.get("physical_floor_violated") is True:
        reasons.append("planted_bug violates physical floor (lying-benchmark trap)")

    mutant_rc = pb.get("mutant_exit_code")
    clean_rc = pb.get("clean_exit_code")
    if not _is_int(mutant_rc) or mutant_rc == 0:
        reasons.append(f"planted_bug.mutant_exit_code must be a non-zero int (got {mutant_rc!r})")
    if not _is_int(clean_rc) or clean_rc != 0:
        reasons.append(f"planted_bug.clean_exit_code must be 0 (got {clean_rc!r})")

    failed_cnt = pb.get("mutant_failed_assertions")
    passed_cnt = pb.get("clean_passed_assertions")
    skipped_cnt = pb.get("clean_skipped_assertions", 0)
    if not _is_int(failed_cnt) or failed_cnt < 1:
        reasons.append(f"planted_bug.mutant_failed_assertions must be >= 1 (got {failed_cnt!r})")
    if not _is_int(passed_cnt) or passed_cnt < 1:
        reasons.append(f"planted_bug.clean_passed_assertions must be >= 1 (got {passed_cnt!r})")
    if not _is_int(skipped_cnt) or skipped_cnt != 0:
        reasons.append(f"planted_bug.clean_skipped_assertions must be 0 (got {skipped_cnt!r})")

    try:
        mutant_at = parse_utc(pb.get("mutant_run_at"))
    except ValueError as exc:
        mutant_at = None
        reasons.append(f"planted_bug.mutant_run_at invalid: {exc}")

    try:
        clean_at = parse_utc(pb.get("clean_run_at"))
    except ValueError as exc:
        clean_at = None
        reasons.append(f"planted_bug.clean_run_at invalid: {exc}")

    if mutant_at is not None and clean_at is not None and mutant_at > clean_at:
        reasons.append("planted_bug mutant failure must occur before (or at) clean verification pass")

    m_sha = pb.get("mutant_sha256")
    c_sha = pb.get("clean_sha256")
    if m_sha is not None or c_sha is not None:
        if not isinstance(m_sha, str) or not SHA256_RE.fullmatch(m_sha):
            reasons.append("planted_bug.mutant_sha256 must be a 64-char lowercase hex sha256")
        if not isinstance(c_sha, str) or not SHA256_RE.fullmatch(c_sha):
            reasons.append("planted_bug.clean_sha256 must be a 64-char lowercase hex sha256")
        if isinstance(m_sha, str) and isinstance(c_sha, str) and m_sha == c_sha:
            reasons.append("planted_bug mutant_sha256 and clean_sha256 are identical (forged/flaky proof)")

    return {"gate": "planted_bug_fails", "passed": not reasons, "reasons": reasons}


def _gate_clean_zero_fp(evidence: dict[str, Any]) -> dict[str, Any]:
    """Gate 2: Candidate MUST pass clean corpus/baseline scan with 0 false positives."""
    reasons: list[str] = []
    cb = evidence.get("clean_baseline")
    if not isinstance(cb, dict):
        return {"gate": "clean_zero_fp", "passed": False, "reasons": ["missing clean_baseline scan receipt"]}

    if not _non_empty_str(cb.get("corpus_id")):
        reasons.append("clean_baseline.corpus_id must be a non-empty string")
    if not _non_empty_str(cb.get("command")):
        reasons.append("clean_baseline.command must be a non-empty string")

    targets = cb.get("targets_scanned")
    if not _is_int(targets) or targets < 1:
        reasons.append(f"clean_baseline.targets_scanned must be >= 1 (got {targets!r})")

    fps = cb.get("false_positives")
    if not _is_int(fps) or fps != 0:
        reasons.append(f"clean_baseline.false_positives must be 0 (got {fps!r})")

    rc = cb.get("exit_code")
    if not _is_int(rc) or rc != 0:
        reasons.append(f"clean_baseline.exit_code must be 0 (got {rc!r})")

    base_sha = cb.get("baseline_sha")
    if base_sha is not None and (not isinstance(base_sha, str) or not SHA1_RE.fullmatch(base_sha)):
        reasons.append("clean_baseline.baseline_sha must be a 40-char lowercase hex commit id")

    return {"gate": "clean_zero_fp", "passed": not reasons, "reasons": reasons}


def _gate_spdx_permissive(item: dict[str, Any], evidence: dict[str, Any]) -> dict[str, Any]:
    """Gate 3: Every cited upstream dependency/source MUST carry an allowlisted permissive SPDX license."""
    reasons: list[str] = []

    top_lic = evidence.get("licence") or evidence.get("license") or evidence.get("spdx") or item.get("licence")
    if top_lic is not None:
        if not isinstance(top_lic, str) or top_lic.strip() not in ALLOWED_SPDX_LICENSES:
            reasons.append(f"candidate license {top_lic!r} is not in permissive SPDX allowlist")

    # Gather every cited upstream dependency/source from evidence (or fall back to shard sources).
    cited: list[dict[str, Any]] = []
    if "sources" in evidence:
        if not isinstance(evidence["sources"], list):
            reasons.append("evidence.sources must be a list")
        else:
            cited.extend(evidence["sources"])
    else:
        cited.extend(item.get("sources", []))

    if "dependencies" in evidence:
        if not isinstance(evidence["dependencies"], list):
            reasons.append("evidence.dependencies must be a list")
        else:
            cited.extend(evidence["dependencies"])

    if not cited:
        if evidence.get("zero_external_deps") is not True:
            reasons.append("no cited sources/dependencies supplied and zero_external_deps is not true")
    else:
        for idx, entry in enumerate(cited):
            if not isinstance(entry, dict):
                reasons.append(f"cited source[{idx}] must be an object")
                continue
            label = str(entry.get("ref") or entry.get("name") or f"source[{idx}]")
            spdx = _extract_source_spdx(entry)
            if spdx is None:
                reasons.append(f"{label}: missing SPDX license (fail-closed)")
                continue
            if spdx not in ALLOWED_SPDX_LICENSES:
                reasons.append(f"{label}: license {spdx!r} is not in permissive SPDX allowlist")
                continue
            note = str(entry.get("note") or "")
            if note and DENIED_SPDX_RE.search(note):
                reasons.append(f"{label}: note mentions disallowed/copyleft license token")

    return {"gate": "spdx_permissive", "passed": not reasons, "reasons": reasons}


def _gate_no_slop_prose_bloat(item: dict[str, Any], evidence: dict[str, Any]) -> dict[str, Any]:
    """Gate 4: Reject unverified prose/wrapper bloat without a concrete runnable test or deletion receipt."""
    reasons: list[str] = []

    title_text = f"{item.get('title', '')} {evidence.get('summary', '')}"
    if GOODHART_BAN_RE.search(title_text):
        reasons.append("candidate matches explicit Anti-Goodhart ban list")

    budget = evidence.get("diff_budget")
    if not isinstance(budget, dict):
        return {
            "gate": "no_slop_prose_bloat",
            "passed": False,
            "reasons": reasons + ["missing diff_budget receipt"],
            "net_slop_ok": False,
        }

    if budget.get("net_slop_ok") is False:
        reasons.append("diff_budget explicitly flagged net_slop_ok=false")

    if budget.get("wrapper_only") is True:
        reasons.append("wrapper-only bloat is forbidden without net deletion or verified runtime leverage")

    counts: dict[str, int] = {}
    for field, default in (
        ("prose_lines_added", None),
        ("prose_lines_deleted", 0),
        ("code_lines_added", None),
        ("code_lines_deleted", 0),
        ("test_lines_added", None),
    ):
        val = budget.get(field, default)
        if not _is_int(val) or val < 0:
            reasons.append(f"diff_budget.{field} must be a non-negative integer (got {val!r})")
            counts[field] = 0
        else:
            counts[field] = val

    test_paths = budget.get("runnable_test_paths", [])
    if not isinstance(test_paths, list) or not all(_non_empty_str(p) for p in test_paths):
        reasons.append("diff_budget.runnable_test_paths must be a list of non-empty paths")
        valid_test_paths: list[str] = []
    else:
        valid_test_paths = [str(p).strip() for p in test_paths]

    deletion_receipt = budget.get("deletion_receipt")
    has_deletion_receipt = False
    if deletion_receipt is not None:
        if isinstance(deletion_receipt, dict):
            del_lines = deletion_receipt.get("lines_deleted", 0)
            del_paths = deletion_receipt.get("deleted_paths", [])
            if _is_int(del_lines) and del_lines > 0 and isinstance(del_paths, list) and del_paths:
                has_deletion_receipt = True
            else:
                reasons.append("diff_budget.deletion_receipt must include positive lines_deleted and deleted_paths")
        else:
            reasons.append("diff_budget.deletion_receipt must be an object when supplied")

    has_runnable_test = counts["test_lines_added"] > 0 and len(valid_test_paths) > 0
    net_prose_added = counts["prose_lines_added"] - counts["prose_lines_deleted"]

    if counts["code_lines_added"] > 0 and not has_runnable_test:
        reasons.append("new code added without concrete runnable tests (test_lines_added > 0 and runnable_test_paths)")

    if net_prose_added > 0 and not (has_runnable_test or has_deletion_receipt):
        reasons.append("net prose bloat added without a concrete runnable test or deletion receipt")

    if (
        net_prose_added > 200
        and counts["prose_lines_added"] > 2 * (counts["code_lines_added"] + counts["test_lines_added"])
        and not has_deletion_receipt
    ):
        reasons.append("disproportionate prose bloat exceeds 2x code+test additions without deletion receipt")

    if (
        counts["code_lines_added"] == 0
        and counts["test_lines_added"] == 0
        and counts["prose_lines_added"] == 0
        and counts["code_lines_deleted"] == 0
        and counts["prose_lines_deleted"] == 0
    ):
        reasons.append("empty diff_budget: candidate makes no verifiable code, test, or deletion change")

    passed = not reasons
    return {
        "gate": "no_slop_prose_bloat",
        "passed": passed,
        "reasons": reasons,
        "net_slop_ok": passed,
    }


def _gate_cross_family_receipt(
    item: dict[str, Any],
    evidence: dict[str, Any],
    *,
    now: datetime,
    max_age_hours: float = 24.0,
) -> dict[str, Any]:
    """Gate 5: For T0/critical promotions, enforce non-self-family review via work/review_gate contract."""
    is_critical = item.get("tier") == 0 or evidence.get("critical") is True
    receipt = evidence.get("review_receipt")

    if receipt is None:
        if is_critical:
            return {
                "gate": "cross_family_receipt",
                "passed": False,
                "reasons": ["T0/critical promotion requires a siso.review-receipt/1 cross-family review receipt"],
            }
        return {
            "gate": "cross_family_receipt",
            "passed": True,
            "reasons": [],
        }

    if not math.isfinite(max_age_hours) or not (0 < max_age_hours <= 168):
        return {
            "gate": "cross_family_receipt",
            "passed": False,
            "reasons": ["max_age_hours must be between 0 and 168"],
        }

    # Reuse work/review_gate/gate.py pure verification rules without touching git tree on disk.
    if not isinstance(receipt, dict) or receipt.get("schema") != review_gate.SCHEMA:
        return {
            "gate": "cross_family_receipt",
            "passed": False,
            "reasons": [f"review_receipt is not a {review_gate.SCHEMA} object"],
        }

    expected_head = evidence.get("head_sha") or receipt.get("head_sha")
    coauthors_raw = evidence.get("coauthors", [])
    if not isinstance(coauthors_raw, list) or not all(isinstance(x, str) for x in coauthors_raw):
        return {
            "gate": "cross_family_receipt",
            "passed": False,
            "reasons": ["evidence.coauthors must be a list of strings"],
        }

    synthetic_tree = {
        "head": expected_head if isinstance(expected_head, str) else "",
        "dirty": 0,
        "commits": 1,
        "coauthors": list(coauthors_raw),
    }
    found = review_gate.problems(
        receipt,
        synthetic_tree,
        now,
        max_age=timedelta(hours=max_age_hours),
    )

    return {
        "gate": "cross_family_receipt",
        "passed": not found,
        "reasons": found,
    }


def evaluate_admission_gates(
    item: dict[str, Any],
    evidence: dict[str, Any],
    *,
    now: datetime | None = None,
    max_age_hours: float = 24.0,
) -> tuple[bool, list[dict[str, Any]]]:
    """Evaluate all 5 Anti-Goodhart admission gates deterministically (fail-closed)."""
    if not isinstance(evidence, dict):
        raise ValueError("admission evidence must be a JSON object")
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    gates = [
        _gate_planted_bug_fails(evidence),
        _gate_clean_zero_fp(evidence),
        _gate_spdx_permissive(item, evidence),
        _gate_no_slop_prose_bloat(item, evidence),
        _gate_cross_family_receipt(item, evidence, now=current, max_age_hours=max_age_hours),
    ]
    admitted = all(g["passed"] for g in gates)
    return admitted, gates


def build_outcome_receipt(
    item: dict[str, Any],
    evidence: dict[str, Any],
    *,
    admitted: bool,
    gates: list[dict[str, Any]],
    evaluated_at: str,
) -> dict[str, Any]:
    """Construct a deterministic SHA-256 tamper-evident siso.rinse-receipt/1."""
    verdict = "admitted" if admitted else "rejected"
    evidence_sha = sha256_hex(evidence)
    failed_gates = [g["gate"] for g in gates if not g["passed"]]
    id_seed = sha256_hex({
        "slug": item["slug"],
        "evaluated_at": evaluated_at,
        "verdict": verdict,
        "evidence_sha256": evidence_sha,
    })[:16]

    body = {
        "schema": RECEIPT_SCHEMA,
        "receipt_id": f"rinse:{item['slug']}:{id_seed}",
        "slug": item["slug"],
        "shard_id": item["shard_id"],
        "tier": item["tier"],
        "verdict": verdict,
        "evaluated_at": evaluated_at,
        "gates": gates,
        "failed_gates": failed_gates,
        "evidence_sha256": evidence_sha,
    }
    return {
        **body,
        "payload_sha256": sha256_hex(body),
    }


def verify_receipt(receipt: dict[str, Any]) -> tuple[bool, list[str]]:
    """Verify SHA-256 integrity and structural invariants of a siso.rinse-receipt/1."""
    problems: list[str] = []
    if not isinstance(receipt, dict):
        return False, ["receipt must be a JSON object"]
    if receipt.get("schema") != RECEIPT_SCHEMA:
        problems.append(f"unexpected receipt schema {receipt.get('schema')!r}")
    payload_sha = receipt.get("payload_sha256")
    if not isinstance(payload_sha, str) or not SHA256_RE.fullmatch(payload_sha):
        problems.append("missing or malformed payload_sha256")
    else:
        body = {k: v for k, v in receipt.items() if k != "payload_sha256"}
        expected = sha256_hex(body)
        if payload_sha != expected:
            problems.append(f"payload_sha256 mismatch: expected {expected}, got {payload_sha}")

    gates = receipt.get("gates")
    if not isinstance(gates, list) or [g.get("gate") for g in gates if isinstance(g, dict)] != list(GATE_NAMES):
        problems.append("receipt does not contain all 5 canonical gates in order")
    else:
        computed_failed = [g["gate"] for g in gates if not g.get("passed")]
        if receipt.get("failed_gates") != computed_failed:
            problems.append("failed_gates does not match gate results")
        expected_verdict = "admitted" if not computed_failed else "rejected"
        if receipt.get("verdict") != expected_verdict:
            problems.append(f"verdict {receipt.get('verdict')!r} contradicts gate outcomes ({expected_verdict!r})")

    return not problems, problems


class RinseQueue:
    """Deterministic, fail-closed self-verifying rinse queue (siso.rinse-queue/1)."""

    def __init__(self, items: dict[str, dict[str, Any]] | None = None, *, updated_at: str | None = None) -> None:
        self._items: dict[str, dict[str, Any]] = dict(items or {})
        self.updated_at: str = updated_at or format_utc()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RinseQueue:
        if not isinstance(data, dict) or data.get("schema") != QUEUE_SCHEMA:
            raise ValueError(f"queue file must be a {QUEUE_SCHEMA} JSON object")
        raw_items = data.get("items")
        if not isinstance(raw_items, list):
            raise ValueError("queue.items must be a list")
        items: dict[str, dict[str, Any]] = {}
        for row in raw_items:
            if not isinstance(row, dict) or not _non_empty_str(row.get("slug")):
                raise ValueError("every queue item must have a non-empty slug")
            slug = str(row["slug"])
            if slug in items:
                raise ValueError(f"duplicate slug in queue: {slug!r}")
            if row.get("state") not in STATES:
                raise ValueError(f"invalid state {row.get('state')!r} for {slug!r}")
            items[slug] = dict(row)
        return cls(items, updated_at=str(data.get("updated_at") or format_utc()))

    @classmethod
    def load(cls, path: Path) -> RinseQueue:
        if not path.exists():
            return cls()
        return cls.from_dict(json.loads(path.read_text(encoding="utf-8")))

    def to_dict(self) -> dict[str, Any]:
        ordered = sorted(
            self._items.values(),
            key=lambda row: (row["tier"], -row["priority_score"], row["slug"]),
        )
        return {
            "schema": QUEUE_SCHEMA,
            "updated_at": self.updated_at,
            "counts": self.counts(),
            "items": ordered,
        }

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.to_dict(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(payload, encoding="utf-8")
        tmp.replace(path)

    def counts(self) -> dict[str, int]:
        out = {state: 0 for state in STATES}
        for row in self._items.values():
            out[row["state"]] += 1
        out["total"] = len(self._items)
        return out

    def get(self, slug: str) -> dict[str, Any]:
        if slug not in self._items:
            raise KeyError(f"unknown queue slug: {slug!r}")
        return dict(self._items[slug])

    def enqueue(self, payload: Any, *, now: datetime | None = None) -> dict[str, Any]:
        """Ingest shards from siso.shard/1 or shard_compiler.py batch JSON (idempotent by slug)."""
        now_iso = format_utc(now)
        shards = extract_shards_from_payload(payload)
        added: list[str] = []
        skipped_existing: list[str] = []
        for raw in shards:
            record = _normalize_shard_record(raw, now_iso=now_iso)
            slug = record["slug"]
            if slug in self._items:
                skipped_existing.append(slug)
                continue
            self._items[slug] = record
            added.append(slug)
        self.updated_at = now_iso
        return {
            "added": added,
            "skipped_existing": skipped_existing,
            "total": len(self._items),
        }

    def _transition(self, slug: str, target_state: str, *, now_iso: str) -> dict[str, Any]:
        if slug not in self._items:
            raise KeyError(f"unknown queue slug: {slug!r}")
        item = self._items[slug]
        current = item["state"]
        if target_state not in ALLOWED_TRANSITIONS[current]:
            raise StateTransitionError(
                f"illegal state transition for {slug!r}: {current!r} -> {target_state!r}"
            )
        item["state"] = target_state
        item["updated_at"] = now_iso
        if target_state == "in_progress":
            item["attempts"] = int(item.get("attempts", 0)) + 1
        self.updated_at = now_iso
        return item

    def start(self, slug: str, *, now: datetime | None = None) -> dict[str, Any]:
        """Transition a queued item to in_progress."""
        return dict(self._transition(slug, "in_progress", now_iso=format_utc(now)))

    def next_batch(
        self,
        limit: int = 1,
        *,
        claim: bool = False,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Return up to `limit` queued items sorted deterministically by (tier, -priority_score, slug)."""
        if not _is_int(limit) or limit < 1:
            raise ValueError("limit must be a positive integer")
        queued = [row for row in self._items.values() if row["state"] == "queued"]
        queued.sort(key=lambda row: (row["tier"], -row["priority_score"], row["slug"]))
        selected = queued[:limit]
        if claim and selected:
            now_iso = format_utc(now)
            return [dict(self._transition(row["slug"], "in_progress", now_iso=now_iso)) for row in selected]
        return [dict(row) for row in selected]

    def admit(
        self,
        slug: str,
        evidence: dict[str, Any],
        *,
        auto_start: bool = False,
        now: datetime | None = None,
        max_age_hours: float = 24.0,
    ) -> dict[str, Any]:
        """Evaluate all 5 Anti-Goodhart gates and transition in_progress -> admitted | rejected."""
        if slug not in self._items:
            raise KeyError(f"unknown queue slug: {slug!r}")
        current_dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        now_iso = format_utc(current_dt)
        item = self._items[slug]

        if item["state"] == "queued" and auto_start:
            self._transition(slug, "in_progress", now_iso=now_iso)
        elif item["state"] != "in_progress":
            raise StateTransitionError(
                f"cannot admit {slug!r} from state {item['state']!r}; must be 'in_progress'"
            )

        admitted, gates = evaluate_admission_gates(
            item,
            evidence,
            now=current_dt,
            max_age_hours=max_age_hours,
        )
        target_state = "admitted" if admitted else "rejected"
        receipt = build_outcome_receipt(
            item,
            evidence,
            admitted=admitted,
            gates=gates,
            evaluated_at=now_iso,
        )
        self._transition(slug, target_state, now_iso=now_iso)
        item["receipt"] = receipt
        if not admitted:
            failed = ", ".join(receipt["failed_gates"])
            item["tombstone_reason"] = f"rejected by Anti-Goodhart gates: {failed}"
        else:
            item["tombstone_reason"] = None
        return receipt

    def status(self) -> dict[str, Any]:
        """Return queue counts, next deterministic candidate, and tamper verification of all receipts."""
        receipt_errors: dict[str, list[str]] = {}
        verified_receipts = 0
        for slug, item in sorted(self._items.items()):
            receipt = item.get("receipt")
            if receipt is not None:
                ok, probs = verify_receipt(receipt)
                if ok:
                    verified_receipts += 1
                else:
                    receipt_errors[slug] = probs
        upcoming = self.next_batch(limit=5, claim=False)
        return {
            "schema": QUEUE_SCHEMA,
            "updated_at": self.updated_at,
            "counts": self.counts(),
            "abstention": self.counts()["queued"] == 0,
            "next_candidates": [
                {
                    "slug": row["slug"],
                    "tier": row["tier"],
                    "priority_score": row["priority_score"],
                    "adr0031_domain": row["adr0031_domain"],
                }
                for row in upcoming
            ],
            "verified_receipts": verified_receipts,
            "all_receipts_valid": not receipt_errors,
            "receipt_errors": receipt_errors,
        }
