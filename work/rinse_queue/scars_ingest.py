#!/usr/bin/env python3
"""Ingest any client or house SCARS.json (siso.scars/1) into rinse_queue shards and Bedrock vaccine/rule candidates.

Read-only on the source file. Fails closed on malformed schema or PII/secret leaks (never echoes matched values).
Offline, Python stdlib only.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
from typing import Any

from work.rinse_queue.failure_to_gate import (
    _classify_failure,
    _resolve_target_repo,
    scan_for_pii_or_secrets,
)
from work.rinse_queue.queue import RinseQueue

SCARS_SCHEMA = "siso.scars/1"
INGEST_SCHEMA = "siso.scars-ingest/1"
CANDIDATE_SCHEMA = "siso.scar-candidate/1"
SHARD_SCHEMA = "siso.shard/1"

_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9]+")
_DEFAULT_LICENSE = "MIT"


def _slugify(value: str, fallback: str = "scar") -> str:
    cleaned = _SLUG_CLEAN_RE.sub("-", value.lower()).strip("-")
    if not cleaned:
        return fallback
    return cleaned[:60].strip("-") or fallback


def _scar_priority(scar: dict[str, Any], failure_class: str, has_exact_plant: bool) -> tuple[int, int]:
    """Return deterministic (tier, priority_score) for a scar candidate."""
    is_tooling = scar.get("guards") == "tooling"
    if failure_class in ("authz_tenant_isolation", "secret_or_pii_leak", "state_machine_or_ledger_invariant"):
        tier = 0
        base = 82
    elif failure_class in ("layer_or_boundary_violation", "license_or_supply_chain", "flaky_or_mock_oracle"):
        tier = 1
        base = 68
    elif is_tooling:
        tier = 2
        base = 52
    else:
        tier = 1
        base = 60
    bonus = 10 if has_exact_plant else 0
    return tier, min(100, base + bonus)


def _candidate_kind(scar: dict[str, Any], failure_class: str, has_exact_plant: bool) -> str:
    if has_exact_plant:
        return "bedrock_vaccine_candidate"
    if failure_class in ("layer_or_boundary_violation", "secret_or_pii_leak", "license_or_supply_chain"):
        return "bedrock_rule_candidate"
    if scar.get("guards") == "tooling":
        return "bedrock_rule_candidate"
    return "bedrock_vaccine_candidate"


def _normalize_plant(raw_plant: Any) -> dict[str, str] | None:
    if not isinstance(raw_plant, dict):
        return None
    file_path = raw_plant.get("file")
    search = raw_plant.get("search")
    replace = raw_plant.get("replace")
    if not (isinstance(file_path, str) and file_path.strip() and isinstance(search, str) and search and isinstance(replace, str)):
        return None
    return {"file": file_path.strip(), "search": search, "replace": replace}


def _digest(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def ingest_scars_payload(
    payload: Any,
    *,
    source_label: str = "client-repo",
    target_repo_override: str | None = None,
    only_ids: set[str] | None = None,
    guards_filter: str | None = None,
    limit: int | None = None,
    license_spdx: str = _DEFAULT_LICENSE,
) -> dict[str, Any]:
    """Convert a siso.scars/1 object into deterministic Bedrock candidates and rinse_queue shards."""
    if not isinstance(payload, dict) or payload.get("schema") != SCARS_SCHEMA:
        got = payload.get("schema") if isinstance(payload, dict) else type(payload).__name__
        raise ValueError(f"unsupported SCARS.json schema {got!r}; expected {SCARS_SCHEMA!r}")

    raw_scars = payload.get("scars")
    if not isinstance(raw_scars, list):
        raise ValueError("SCARS.json 'scars' must be a list")

    raw_owed = payload.get("owed", [])
    owed_count = len(raw_owed) if isinstance(raw_owed, list) else 0

    candidates: list[dict[str, Any]] = []
    shards: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for idx, scar in enumerate(raw_scars):
        if limit is not None and len(candidates) >= limit:
            break
        if not isinstance(scar, dict):
            rejected.append({"index": idx, "id": None, "reasons": ["scar entry must be a JSON object"]})
            continue

        scar_id = str(scar.get("id") or "").strip()
        if not scar_id:
            rejected.append({"index": idx, "id": None, "reasons": ["missing non-empty scar id"]})
            continue
        if only_ids is not None and scar_id not in only_ids:
            continue
        if guards_filter is not None and scar.get("guards") != guards_filter:
            continue
        if scar_id in seen_ids:
            rejected.append({"index": idx, "id": scar_id, "reasons": ["duplicate scar id"]})
            continue
        seen_ids.add(scar_id)

        title = str(scar.get("title") or "").strip()
        guard = str(scar.get("machineGuard") or "").strip()
        delete_when = str(scar.get("safeToDeleteWhen") or "").strip()
        reasons: list[str] = []
        if not title:
            reasons.append("missing non-empty title")
        if not guard:
            reasons.append("missing non-empty machineGuard")

        pii_hits = scan_for_pii_or_secrets(scar)
        if pii_hits:
            reasons.extend(pii_hits)

        if reasons:
            rejected.append({"index": idx, "id": scar_id, "reasons": reasons})
            continue

        plant = _normalize_plant(scar.get("plant"))
        has_exact_plant = plant is not None
        affected_paths = sorted({p for p in [guard, plant["file"] if plant else ""] if p})

        synthetic_event = {
            "summary": title,
            "repro": {"observed_error": title},
            "affected_paths": affected_paths,
            "repo": target_repo_override or "",
        }
        failure_class, rule_family = _classify_failure(synthetic_event)
        target_repo = target_repo_override or _resolve_target_repo(synthetic_event, failure_class)
        tier, priority_score = _scar_priority(scar, failure_class, has_exact_plant)
        kind = _candidate_kind(scar, failure_class, has_exact_plant)
        source_slug = _slugify(source_label, "client")
        scar_slug = _slugify(scar_id, f"scar-{idx}")
        slug = _slugify(f"{source_slug}-{scar_slug}", f"scar-{idx}")
        digest = _digest({"id": scar_id, "title": title, "guard": guard, "has_plant": has_exact_plant, "failure_class": failure_class})

        candidate = {
            "schema": CANDIDATE_SCHEMA,
            "candidate_id": f"scar-cand-{digest}",
            "scar_id": scar_id,
            "slug": slug,
            "source_label": source_label,
            "candidate_kind": kind,
            "target_repo": target_repo,
            "failure_class": failure_class,
            "suggested_rule_family": rule_family,
            "tier": tier,
            "priority_score": priority_score,
            "title": title,
            "machine_guard": guard,
            "guards": scar.get("guards") or "runtime",
            "safe_to_delete_when": delete_when,
            "affected_paths": affected_paths,
            "has_exact_plant": has_exact_plant,
            "planted_mutant": (
                {"file": plant["file"], "search": plant["search"], "replace": plant["replace"]}
                if plant is not None
                else None
            ),
            "license": license_spdx,
        }
        candidates.append(candidate)

        shard = {
            "schema": SHARD_SCHEMA,
            "id": f"{target_repo}.scar.{slug}",
            "slug": slug,
            "title": f"[{scar_id}] {title[:120]}",
            "kind": "vaccine" if kind == "bedrock_vaccine_candidate" else "rule",
            "pillar": target_repo,
            "adr0031_domain": target_repo,
            "sub_pillar": "packages/scar-promote/vaccines" if kind == "bedrock_vaccine_candidate" else "packages/gates",
            "tier": tier,
            "priority_score": priority_score,
            "licence": license_spdx,
            "reasoning": [
                f"Source scar {scar_id} ({source_label}) guarded by {guard}.",
                f"Classified as {failure_class} -> {rule_family} in {target_repo}.",
            ],
            "sources": [{"type": "file", "ref": p} for p in affected_paths],
            "success_criteria": f"Guard {guard} passes on clean tree and fails when the planted mutant is re-introduced.",
            "falsifier": delete_when or f"Guard {guard} still passes with the {scar_id} mutant planted.",
        }
        shards.append(shard)

    return {
        "schema": INGEST_SCHEMA,
        "source_label": source_label,
        "total_scars": len(raw_scars),
        "owed_count": owed_count,
        "accepted_count": len(candidates),
        "rejected_count": len(rejected),
        "candidates": candidates,
        "shards": shards,
        "rejected": rejected,
    }


def ingest_scars_file(
    scars_path: Path,
    *,
    source_label: str | None = None,
    target_repo_override: str | None = None,
    only_ids: set[str] | None = None,
    guards_filter: str | None = None,
    limit: int | None = None,
    enqueue_to: Path | None = None,
) -> dict[str, Any]:
    payload = json.loads(scars_path.read_text(encoding="utf-8"))
    label = source_label or scars_path.parent.name or "client-repo"
    result = ingest_scars_payload(
        payload,
        source_label=label,
        target_repo_override=target_repo_override,
        only_ids=only_ids,
        guards_filter=guards_filter,
        limit=limit,
    )
    if enqueue_to is not None and result["shards"]:
        queue = RinseQueue.load(enqueue_to)
        enqueued = queue.enqueue({"schema": SHARD_SCHEMA, "shards": result["shards"]})
        queue.save(enqueue_to)
        result["enqueued"] = enqueued
    return result
