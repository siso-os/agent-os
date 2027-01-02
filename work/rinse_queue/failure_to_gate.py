#!/usr/bin/env python3
"""Failure-to-Gate Compiler (siso.failure-event/1 -> siso.gate-spec/1).

Compiles production failures, git revert events, CI red receipts, and failed
OutcomeReceipts into concrete, deduplicated, $0 deterministic gate specs:
  - canonical root failure class
  - target ADR-0031 repo (bedrock | agent-os | agency-os | great-library)
  - cheapest permanent rule family (static-ast | property-contract | planted-bug-eval)
  - required planted-mutant unittest skeleton (FAIL on parent/mutant -> PASS on clean)
  - optional prose-deletion candidates

Fail-closed on missing repro evidence, non-deterministic environmental noise,
or client PII / secret leaks. Offline, stdlib only.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

FAILURE_EVENT_SCHEMA = "siso.failure-event/1"
GATE_SPEC_SCHEMA = "siso.gate-spec/1"

EVENT_KINDS = frozenset({
    "production_failure",
    "git_revert",
    "ci_red",
    "outcome_receipt_fail",
})

ADR0031_REPOS = ("bedrock", "agent-os", "agency-os", "great-library")

REPO_ALIASES: dict[str, str] = {
    "bedrock": "bedrock",
    "siso-ecosystem": "bedrock",
    "siso-os/siso-ecosystem": "bedrock",
    "siso-os/bedrock": "bedrock",
    "agent-os": "agent-os",
    "siso-os/agent-os": "agent-os",
    "agency-os": "agency-os",
    "siso": "agency-os",
    "sisodias/siso": "agency-os",
    "siso-os/agency-os": "agency-os",
    "great-library": "great-library",
    "siso-os/great-library": "great-library",
}

FAILURE_CLASSES = (
    "authz_tenant_isolation",
    "secret_or_pii_leak",
    "license_or_supply_chain",
    "layer_or_boundary_violation",
    "schema_or_contract_drift",
    "state_machine_or_ledger_invariant",
    "flaky_or_mock_oracle",
    "runtime_hook_or_agent_safety",
    "regression_general",
)

RULE_FAMILIES = (
    "static-ast",
    "property-contract",
    "planted-bug-eval",
)

# Secret and PII detection patterns written to avoid tripping repo-wide static scanners.
_MADE_UP_HOME = "user|you|me|x|a|u|someone|runner|agent|alice|dev|fixture-person|linuxbrew"
SECRET_AND_PII_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key_block", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    (
        "api_or_vcs_token",
        re.compile(
            r"\b(?:gh[pousr]_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{30,}|"
            r"sk-(?:ant-|proj-|live-)[A-Za-z0-9_-]{20,}|sk_live_[A-Za-z0-9]{20,}|"
            r"AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{16,}|AIza[A-Za-z0-9_-]{35})\b"
        ),
    ),
    ("jwt_token", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
    (
        "inline_credential",
        re.compile(
            r"\b(?:password|passwd|api_secret|client_secret|bearer_token)\s*[:=]\s*['\"]?[A-Za-z0-9._/+=-]{10,}",
            re.I,
        ),
    ),
    (
        "real_email_pii",
        re.compile(
            r"\b[\w.%+-]+@(?!(?:[\w-]+\.)*(?:example\.(?:com|org|net)|sisolabs\.space)\b)"
            r"(?!github\.com|anthropic\.com)"
            r"(?:[\w-]+\.)+(?!(?:example|invalid|test|png|git)\b)[a-z]{2,12}\b",
            re.I,
        ),
    ),
    ("ssn_pii", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("phone_pii", re.compile(r"(?<!\d)(?:\+\d{1,3}[\s.-]?)?\(?\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}(?!\d)")),
    (
        "private_home_path",
        re.compile(
            rf"(?:[\\/]Users[\\/][A-Za-z0-9._-]+|[\\/]home[\\/](?!(?:{_MADE_UP_HOME})\b)[a-z][\w.-]*[\\/]|"
            rf"[A-Z]:\\+Users\\+(?!(?:{_MADE_UP_HOME})\b)\w+)",
            re.I,
        ),
    ),
    ("private_tailnet_host", re.compile(r"\btail[0-9a-f]{6}\b|\b(?!(?:example|host|tail1234|tail5678)\.)[\w-]+\.ts\.net\b")),
    (
        "private_cgnat_ip",
        re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b(?<!100\.64\.0\.0)(?<!100\.64\.0\.42)"),
    ),
)

_CLASS_RULES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "authz_tenant_isolation",
        "property-contract",
        ("authz", "rls", "tenant", "idor", "cross-tenant", "rbac", "permission", "unauthorized", "role bypass"),
    ),
    (
        "secret_or_pii_leak",
        "static-ast",
        ("secret", "credential", "gitleaks", "pii", "exfiltrat", "token leak", "private key", "redaction"),
    ),
    (
        "license_or_supply_chain",
        "static-ast",
        ("spdx", "gpl", "agpl", "lgpl", "copyleft", "license", "licence", "signature", "ed25519", "supply-chain"),
    ),
    (
        "layer_or_boundary_violation",
        "static-ast",
        ("layer", "import edge", "boundary", "adr-0031", "circular import", "wiring-gate", "forbidden import"),
    ),
    (
        "state_machine_or_ledger_invariant",
        "property-contract",
        ("ledger", "double-entry", "balance", "idempoten", "state transition", "duplicate", "race condition", "tombstone"),
    ),
    (
        "schema_or_contract_drift",
        "property-contract",
        ("schema", "contract", "missing field", "typeerror", "keyerror", "jsondecodeerror", "serialization", "drift"),
    ),
    (
        "flaky_or_mock_oracle",
        "planted-bug-eval",
        ("flaky", "mock", "tautology", "skipped test", "false positive", "oracle", "goodhart", "test theater"),
    ),
    (
        "runtime_hook_or_agent_safety",
        "planted-bug-eval",
        ("hook", "skill", "prompt injection", "quarantine", "sandbox", "eval", "rinse", "routing", "agent"),
    ),
)

_NORMALIZE_NUMS_RE = re.compile(r"\b(?:[0-9a-f]{7,64}|\d+)\b", re.I)
_NORMALIZE_WS_RE = re.compile(r"\s+")
_SAFE_IDENT_RE = re.compile(r"[^a-z0-9_]+")
_REF_RE = re.compile(r"^[0-9a-f]{7,40}$")


def _canonical_json(data: Any) -> str:
    return json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _sha256_hex(data: Any) -> str:
    return hashlib.sha256(_canonical_json(data).encode("utf-8")).hexdigest()


def _iter_strings(obj: Any, path: str = "$") -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    if isinstance(obj, str):
        found.append((path, obj))
    elif isinstance(obj, dict):
        for k, v in sorted(obj.items()):
            found.extend(_iter_strings(v, f"{path}.{k}"))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            found.extend(_iter_strings(item, f"{path}[{idx}]"))
    return found


def scan_for_pii_or_secrets(payload: Any) -> list[str]:
    """Return every secret/PII finding without ever printing the raw secret value."""
    findings: list[str] = []
    for path, text in _iter_strings(payload):
        for label, pattern in SECRET_AND_PII_PATTERNS:
            if pattern.search(text):
                findings.append(f"blocked {label} detected at {path}")
    return findings


def _classify_failure(event: dict[str, Any]) -> tuple[str, str]:
    """Return (failure_class, suggested_rule_family) deterministically."""
    repro = event.get("repro", {})
    parts = [
        str(event.get("summary", "")),
        str(repro.get("observed_error", "")),
        str(event.get("diff_snippet", "")),
        " ".join(str(p) for p in event.get("affected_paths", [])),
    ]
    haystack = " ".join(parts).lower()
    for failure_class, rule_family, keywords in _CLASS_RULES:
        if any(kw in haystack for kw in keywords):
            return failure_class, rule_family
    return "regression_general", "planted-bug-eval"


def _resolve_target_repo(event: dict[str, Any], failure_class: str) -> str:
    """Resolve canonical ADR-0031 target repo (bedrock | agent-os | agency-os | great-library)."""
    raw_repo = str(event.get("repo", "")).strip().lower()
    if raw_repo in REPO_ALIASES:
        return REPO_ALIASES[raw_repo]

    paths = " ".join(str(p).lower() for p in event.get("affected_paths", []))
    if any(tok in paths for tok in ("catalogs/", "shards/", "shard_compiler")):
        return "great-library"
    if any(tok in paths for tok in ("runtime/hooks", "runtime/skills", "work/evals", "work/rinse_queue", "fleet/")):
        return "agent-os"
    if any(tok in paths for tok in ("packages/formal", "packages/wiring-gate", "packages/scar-promote", "packages/compound", "packages/flywheel")):
        return "bedrock"
    if any(tok in paths for tok in ("bos/", "screens/", "apps/", "invoic", "billing")):
        return "agency-os"

    if failure_class in ("license_or_supply_chain", "layer_or_boundary_violation", "secret_or_pii_leak"):
        return "bedrock"
    if failure_class in ("runtime_hook_or_agent_safety", "flaky_or_mock_oracle"):
        return "agent-os"
    if failure_class in ("authz_tenant_isolation", "state_machine_or_ledger_invariant"):
        return "agency-os"
    return "bedrock"


def _dedup_signature(event: dict[str, Any], target_repo: str, failure_class: str, rule_family: str) -> str:
    repro = event["repro"]
    err_norm = _NORMALIZE_WS_RE.sub(" ", _NORMALIZE_NUMS_RE.sub("<N>", str(repro["observed_error"]).lower())).strip()
    summary_norm = _NORMALIZE_WS_RE.sub(" ", _NORMALIZE_NUMS_RE.sub("<N>", str(event["summary"]).lower())).strip()
    # Keep first 120 chars of normalized error (or summary if error is tiny) so repeated instances merge cleanly.
    anchor = err_norm[:120] if len(err_norm) >= 12 else summary_norm[:120]
    return _sha256_hex({
        "target_repo": target_repo,
        "failure_class": failure_class,
        "rule_family": rule_family,
        "anchor": anchor,
    })[:16]


def _render_planted_mutant_skeleton(
    *,
    gate_id: str,
    failure_class: str,
    target_repo: str,
    rule_family: str,
    repro_command: str,
    failing_ref: str,
) -> str:
    class_suffix = _SAFE_IDENT_RE.sub("_", gate_id).strip("_").title().replace("_", "")
    safe_cmd = json.dumps(repro_command)
    safe_ref = json.dumps(failing_ref)
    return (
        "import unittest\n"
        "\n"
        f"class TestGate{class_suffix}(unittest.TestCase):\n"
        f'    """Compiled $0 gate for {failure_class} ({rule_family}) in {target_repo}."""\n'
        "\n"
        f"    GATE_ID = {json.dumps(gate_id)}\n"
        f"    REPRO_COMMAND = {safe_cmd}\n"
        f"    FAILING_REF = {safe_ref}\n"
        "\n"
        "    def test_planted_mutant_fails(self) -> None:\n"
        "        # Gate 1 (Anti-Goodhart): prove this check FAILS on the pre-fix / planted mutant.\n"
        "        raise NotImplementedError('Wire planted mutant fixture and assert non-zero failure')\n"
        "\n"
        "    def test_clean_code_passes_zero_fp(self) -> None:\n"
        "        # Gate 2 (Anti-Goodhart): prove this check PASSES clean main with 0 false positives.\n"
        "        raise NotImplementedError('Wire clean baseline fixture and assert 0 false positives')\n"
    )


def validate_failure_event(event: Any) -> list[str]:
    """Fail-closed validation of a siso.failure-event/1 input."""
    errors: list[str] = []
    if not isinstance(event, dict):
        return ["failure event must be a JSON object"]
    if event.get("schema") != FAILURE_EVENT_SCHEMA:
        errors.append(f"schema must be {FAILURE_EVENT_SCHEMA!r} (got {event.get('schema')!r})")
    if not isinstance(event.get("event_id"), str) or not event["event_id"].strip():
        errors.append("event_id must be a non-empty string")
    if event.get("kind") not in EVENT_KINDS:
        errors.append(f"kind must be one of {sorted(EVENT_KINDS)} (got {event.get('kind')!r})")
    if not isinstance(event.get("summary"), str) or not event["summary"].strip():
        errors.append("summary must be a non-empty string")
    if not isinstance(event.get("repo"), str) or not event["repo"].strip():
        errors.append("repo must be a non-empty string")

    signal_class = event.get("signal_class", "quality")
    if signal_class in ("environmental", "correlated"):
        errors.append(f"signal_class {signal_class!r} is non-code noise and cannot compile into a permanent code gate")

    repro = event.get("repro")
    if not isinstance(repro, dict):
        errors.append("missing repro evidence object (fail-closed)")
    else:
        if not isinstance(repro.get("command"), str) or not repro["command"].strip():
            errors.append("repro.command must be a non-empty runnable command")
        failing_ref = repro.get("failing_ref") or repro.get("parent_sha")
        if not isinstance(failing_ref, str) or not _REF_RE.fullmatch(failing_ref.strip()):
            errors.append("repro.failing_ref (or parent_sha) must be a 7..40 char lowercase hex commit id")
        if not isinstance(repro.get("observed_error"), str) or not repro["observed_error"].strip():
            errors.append("repro.observed_error must be a non-empty failure trace or assertion message")

    affected = event.get("affected_paths")
    if affected is not None and (
        not isinstance(affected, list) or not all(isinstance(p, str) and p.strip() for p in affected)
    ):
        errors.append("affected_paths must be a list of non-empty strings")

    prose = event.get("prose_rules_replaced")
    if prose is not None and (
        not isinstance(prose, list) or not all(isinstance(p, str) and p.strip() for p in prose)
    ):
        errors.append("prose_rules_replaced must be a list of non-empty strings")

    # Fail-closed PII & secret scan across all event fields.
    errors.extend(scan_for_pii_or_secrets(event))
    return errors


def compile_failure_event(event: dict[str, Any]) -> dict[str, Any]:
    """Compile a single validated siso.failure-event/1 into a siso.gate-spec/1."""
    errors = validate_failure_event(event)
    if errors:
        raise ValueError("; ".join(errors))

    failure_class, rule_family = _classify_failure(event)
    target_repo = _resolve_target_repo(event, failure_class)
    dedup_key = _dedup_signature(event, target_repo, failure_class, rule_family)
    gate_id = f"gate.{target_repo}.{failure_class}.{dedup_key[:8]}"
    repro = event["repro"]
    failing_ref = str(repro.get("failing_ref") or repro.get("parent_sha")).strip()

    skeleton = _render_planted_mutant_skeleton(
        gate_id=gate_id,
        failure_class=failure_class,
        target_repo=target_repo,
        rule_family=rule_family,
        repro_command=repro["command"].strip(),
        failing_ref=failing_ref,
    )

    body = {
        "schema": GATE_SPEC_SCHEMA,
        "gate_id": gate_id,
        "dedup_key": dedup_key,
        "failure_class": failure_class,
        "target_repo": target_repo,
        "rule_family": rule_family,
        "source_event_ids": [event["event_id"].strip()],
        "event_kinds": [event["kind"]],
        "occurrence_count": 1,
        "repro_command": repro["command"].strip(),
        "failing_ref": failing_ref,
        "fix_ref": str(repro["fix_ref"]).strip() if isinstance(repro.get("fix_ref"), str) and repro["fix_ref"].strip() else None,
        "affected_paths": sorted({p.strip() for p in event.get("affected_paths", [])}),
        "prose_deletion_candidates": sorted({p.strip() for p in event.get("prose_rules_replaced", [])}),
        "planted_mutant_test_skeleton": skeleton,
    }
    return {
        **body,
        "spec_sha256": _sha256_hex(body),
    }


def compile_failure_batch(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Compile and deduplicate a list of siso.failure-event/1 records (fail-closed per event)."""
    if not isinstance(events, list) or not events:
        raise ValueError("events must be a non-empty list")

    by_dedup: dict[str, dict[str, Any]] = {}
    rejected: list[dict[str, Any]] = []

    for idx, event in enumerate(events):
        event_id = event.get("event_id") if isinstance(event, dict) else None
        errors = validate_failure_event(event)
        if errors:
            rejected.append({
                "index": idx,
                "event_id": event_id,
                "reasons": errors,
            })
            continue

        spec = compile_failure_event(event)
        key = spec["dedup_key"]
        if key not in by_dedup:
            by_dedup[key] = spec
        else:
            existing = by_dedup[key]
            merged_ids = sorted(set(existing["source_event_ids"]) | set(spec["source_event_ids"]))
            merged_kinds = sorted(set(existing["event_kinds"]) | set(spec["event_kinds"]))
            merged_paths = sorted(set(existing["affected_paths"]) | set(spec["affected_paths"]))
            merged_prose = sorted(set(existing["prose_deletion_candidates"]) | set(spec["prose_deletion_candidates"]))
            body = {k: v for k, v in existing.items() if k != "spec_sha256"}
            body["source_event_ids"] = merged_ids
            body["event_kinds"] = merged_kinds
            body["occurrence_count"] = len(merged_ids)
            body["affected_paths"] = merged_paths
            body["prose_deletion_candidates"] = merged_prose
            by_dedup[key] = {**body, "spec_sha256": _sha256_hex(body)}

    specs = sorted(by_dedup.values(), key=lambda s: (s["target_repo"], s["failure_class"], s["gate_id"]))
    return {
        "schema": GATE_SPEC_SCHEMA,
        "compiled_count": len(specs),
        "input_events": len(events),
        "deduplicated_count": sum(s["occurrence_count"] for s in specs) - len(specs),
        "rejected_count": len(rejected),
        "specs": specs,
        "rejected": rejected,
    }
