"""Scoped Per-Task Ephemeral Agent Grants (`siso.task-grant/1`).

Issues and verifies HMAC-SHA256 signed, short-TTL, least-privilege capability
tokens binding:
  (task_id, agent_role, allowed_repos, allowed_path_globs, allowed_actions,
   forbidden_houses, spend_cap_cents, expires_at)

Fail-closed verifier `verify_action(grant, action, signing_key, now_iso)` rejects:
- expired or not-yet-valid grants, or grants exceeding max TTL
- tampered HMAC-SHA256 signatures (constant-time `hmac.compare_digest`)
- path traversal (`../`, backslashes, URL-encoded `%2e%2e`, absolute paths)
- out-of-scope repos, paths, or actions
- forbidden cross-house / cross-tenant access (boundary-aware token & alias matching)
- spend exceeding `spend_cap_cents`
- wildcard (`*` / `**` / `admin` / `all` / `root`) grants
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import fnmatch
import hashlib
import hmac
import json
import re
import secrets
from typing import Any

GRANT_SCHEMA = "siso.task-grant/1"
VERIFY_RECEIPT_SCHEMA = "siso.task-grant-verify/1"

DEFAULT_TTL_SECONDS = 900
MAX_TTL_SECONDS = 86400
MIN_SIGNING_KEY_BYTES = 16

FORBIDDEN_WILDCARD_ACTIONS: frozenset[str] = frozenset(
    {"*", "**", "all", "admin", "root", "superuser", "any", "full", "sudo"}
)

FORBIDDEN_WILDCARD_GLOBS: frozenset[str] = frozenset(
    {"*", "**", "**/*", "/**", "./**", "./*", "/", "."}
)

PATH_REQUIRED_ACTIONS: frozenset[str] = frozenset(
    {
        "read_file",
        "write_file",
        "edit_file",
        "patch_file",
        "delete_file",
        "append_file",
        "copy_file",
        "move_file",
        "write_memory",
    }
)

REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
ACTION_RE = re.compile(r"^[a-z][a-z0-9_.:-]*$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")
ENCODED_TRAVERSAL_RE = re.compile(r"%(?:2e|2f|5c|00)", re.IGNORECASE)
TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")

_GRANT_DOMAIN = b"siso.task-grant/1\n"


class GrantError(ValueError):
    """Base error for task grant issuance or verification failures."""


class GrantPolicyError(GrantError):
    """Raised when a grant request violates least-privilege policy (exit code 1)."""


class GrantSchemaError(GrantError):
    """Raised when input JSON, keys, or timestamps are malformed (exit code 2)."""


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _canonical_json(payload: dict[str, Any]) -> bytes:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def _key_bytes(signing_key: str | bytes | None) -> bytes:
    if isinstance(signing_key, bytes):
        return signing_key
    if isinstance(signing_key, str):
        return signing_key.encode("utf-8")
    return b""


def _parse_iso_utc(raw: Any, *, field_name: str) -> datetime:
    if not isinstance(raw, str) or not raw.strip():
        raise GrantSchemaError(f"{field_name} must be a non-empty ISO-8601 timestamp")
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise GrantSchemaError(f"invalid ISO-8601 timestamp for {field_name}: {raw!r}") from exc
    if dt.tzinfo is None:
        raise GrantSchemaError(f"{field_name} must include a timezone offset or 'Z'")
    return dt.astimezone(timezone.utc)


def _format_iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def normalize_house(house: str) -> str:
    """Canonicalize a house/tenant identifier (e.g. `North-Star` / `north_star` -> `northstar`)."""
    cleaned = (house or "").strip().lower()
    if not cleaned:
        return ""
    return TOKEN_SPLIT_RE.sub("", cleaned)


def _extract_house_candidates(text: str) -> set[str]:
    """Extract boundary-aware single tokens and adjacent pairs so `north-star` matches `northstar`
    while unrelated substrings (e.g. `shallow` vs `allo`) never produce false positives.
    """
    if not text:
        return set()
    tokens = [t for t in TOKEN_SPLIT_RE.split(text.lower()) if t]
    found: set[str] = set(tokens)
    for idx in range(len(tokens) - 1):
        found.add(tokens[idx] + tokens[idx + 1])
    return found


def _validate_relative_path(raw_path: Any) -> tuple[str | None, str | None]:
    """Validate a repo-relative POSIX path without traversal. Returns (clean_path, error_code)."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None, "invalid_path"
    if raw_path != raw_path.strip():
        return None, "invalid_path_whitespace"
    if "\x00" in raw_path or "\n" in raw_path or "\r" in raw_path:
        return None, "path_control_char"
    if "\\" in raw_path:
        return None, "path_backslash_forbidden"
    if ENCODED_TRAVERSAL_RE.search(raw_path):
        return None, "path_encoded_traversal"
    if raw_path.startswith(("/", "~")) or WIN_DRIVE_RE.match(raw_path):
        return None, "path_absolute_forbidden"

    segments = raw_path.split("/")
    for seg in segments:
        if seg == "..":
            return None, "path_traversal_forbidden"
        if seg in ("", "."):
            return None, "path_noncanonical_segment"
    return "/".join(segments), None


def _validate_path_glob(raw_glob: Any) -> str | None:
    """Return error reason if a path glob is overly broad or unsafe, else None."""
    if not isinstance(raw_glob, str) or not raw_glob.strip():
        return "invalid_path_glob"
    glob = raw_glob.strip()
    if glob in FORBIDDEN_WILDCARD_GLOBS:
        return "wildcard_admin_grant_forbidden"
    if "\x00" in glob or "\\" in glob or ENCODED_TRAVERSAL_RE.search(glob):
        return "unsafe_path_glob"
    if glob.startswith(("/", "~")) or WIN_DRIVE_RE.match(glob):
        return "absolute_path_glob_forbidden"

    segments = glob.split("/")
    if not segments:
        return "invalid_path_glob"
    for seg in segments:
        if seg in ("..", "", "."):
            return "unsafe_path_glob"
    first = segments[0]
    if first in ("*", "**") or first.startswith(("*", "?")):
        return "wildcard_admin_grant_forbidden"
    return None


def match_path_glob(path: str, pattern: str) -> bool:
    """Segment-aware POSIX glob matcher (`*` stays within a segment; `**` crosses segments)."""
    clean_path, err = _validate_relative_path(path)
    if err or clean_path is None:
        return False
    if _validate_path_glob(pattern) is not None:
        return False

    p_segs = pattern.split("/")
    s_segs = clean_path.split("/")
    memo: dict[tuple[int, int], bool] = {}

    def _dp(pi: int, si: int) -> bool:
        key = (pi, si)
        if key in memo:
            return memo[key]
        if pi == len(p_segs) and si == len(s_segs):
            res = True
        elif pi == len(p_segs):
            res = False
        elif p_segs[pi] == "**":
            if pi == len(p_segs) - 1:
                res = si < len(s_segs)
            else:
                res = _dp(pi + 1, si) or (si < len(s_segs) and _dp(pi, si + 1))
        elif si == len(s_segs):
            res = False
        else:
            res = fnmatch.fnmatchcase(s_segs[si], p_segs[pi]) and _dp(pi + 1, si + 1)
        memo[key] = res
        return res

    return _dp(0, 0)


def _check_grant_policy_invariants(payload: dict[str, Any]) -> list[str]:
    """Check least-privilege policy invariants on grant claims. Returns list of reason codes."""
    reasons: list[str] = []

    task_id = payload.get("task_id")
    if not isinstance(task_id, str) or not task_id.strip():
        reasons.append("invalid_task_id")

    agent_role = payload.get("agent_role")
    if not isinstance(agent_role, str) or not agent_role.strip():
        reasons.append("invalid_agent_role")
    elif agent_role.strip().lower() in FORBIDDEN_WILDCARD_ACTIONS:
        reasons.append("wildcard_admin_grant_forbidden")

    allowed_repos = payload.get("allowed_repos")
    if not isinstance(allowed_repos, list) or not allowed_repos:
        reasons.append("invalid_allowed_repos")
    else:
        for repo in allowed_repos:
            if not isinstance(repo, str):
                reasons.append("invalid_allowed_repos")
                break
            r = repo.strip()
            if "*" in r or "?" in r or r.lower() in FORBIDDEN_WILDCARD_ACTIONS:
                reasons.append("wildcard_admin_grant_forbidden")
                break
            if not REPO_RE.fullmatch(r) or ".." in r:
                reasons.append("invalid_allowed_repos")
                break

    allowed_globs = payload.get("allowed_path_globs")
    if not isinstance(allowed_globs, list) or not allowed_globs:
        reasons.append("invalid_allowed_path_globs")
    else:
        for glob in allowed_globs:
            err = _validate_path_glob(glob)
            if err is not None:
                reasons.append(err)
                break

    allowed_actions = payload.get("allowed_actions")
    if not isinstance(allowed_actions, list) or not allowed_actions:
        reasons.append("invalid_allowed_actions")
    else:
        for act in allowed_actions:
            if not isinstance(act, str):
                reasons.append("invalid_allowed_actions")
                break
            a = act.strip().lower()
            if a in FORBIDDEN_WILDCARD_ACTIONS or "*" in a or "?" in a:
                reasons.append("wildcard_admin_grant_forbidden")
                break
            if not ACTION_RE.fullmatch(a):
                reasons.append("invalid_allowed_actions")
                break

    forbidden_houses = payload.get("forbidden_houses")
    if not isinstance(forbidden_houses, list) or not all(
        isinstance(h, str) and normalize_house(h) for h in forbidden_houses
    ):
        reasons.append("invalid_forbidden_houses")
    else:
        norm_forbidden = {normalize_house(h) for h in forbidden_houses}
        if isinstance(allowed_repos, list):
            for repo in allowed_repos:
                if isinstance(repo, str) and (_extract_house_candidates(repo) & norm_forbidden):
                    reasons.append("forbidden_house_in_allowed_repos")
                    break
        house = payload.get("house")
        if isinstance(house, str) and house.strip():
            if normalize_house(house) in norm_forbidden:
                reasons.append("forbidden_house_matches_grant_house")

    spend_cap = payload.get("spend_cap_cents")
    if not _is_strict_int(spend_cap) or spend_cap < 0:
        reasons.append("invalid_spend_cap_cents")

    return reasons


def _compute_mac(payload: dict[str, Any], signing_key: bytes) -> str:
    return hmac.new(signing_key, _GRANT_DOMAIN + _canonical_json(payload), hashlib.sha256).hexdigest()


def issue_grant(
    *,
    task_id: str,
    agent_role: str,
    allowed_repos: list[str] | tuple[str, ...],
    allowed_path_globs: list[str] | tuple[str, ...],
    allowed_actions: list[str] | tuple[str, ...],
    forbidden_houses: list[str] | tuple[str, ...] = (),
    spend_cap_cents: int = 0,
    signing_key: str | bytes,
    ttl_seconds: int | None = None,
    issued_at: str | None = None,
    expires_at: str | None = None,
    house: str | None = None,
    key_id: str = "default",
    grant_id: str | None = None,
    max_ttl_seconds: int = MAX_TTL_SECONDS,
) -> dict[str, Any]:
    """Mint an HMAC-SHA256 signed, least-privilege `siso.task-grant/1` token."""
    key = _key_bytes(signing_key)
    if len(key) < MIN_SIGNING_KEY_BYTES:
        raise GrantSchemaError(f"signing_key must be at least {MIN_SIGNING_KEY_BYTES} bytes")

    if not isinstance(key_id, str) or not key_id.strip():
        raise GrantSchemaError("key_id must be a non-empty string")

    if not _is_strict_int(max_ttl_seconds) or max_ttl_seconds <= 0:
        raise GrantSchemaError("max_ttl_seconds must be a positive integer")

    issued_dt = (
        _parse_iso_utc(issued_at, field_name="issued_at")
        if issued_at is not None
        else datetime.now(timezone.utc).replace(microsecond=0)
    )

    if expires_at is not None and ttl_seconds is not None:
        raise GrantSchemaError("specify either ttl_seconds or expires_at, not both")

    if expires_at is not None:
        expires_dt = _parse_iso_utc(expires_at, field_name="expires_at")
    else:
        effective_ttl = DEFAULT_TTL_SECONDS if ttl_seconds is None else ttl_seconds
        if not _is_strict_int(effective_ttl) or effective_ttl <= 0:
            raise GrantPolicyError("ttl_seconds must be a positive integer")
        expires_dt = issued_dt + timedelta(seconds=effective_ttl)

    delta_s = (expires_dt - issued_dt).total_seconds()
    if delta_s <= 0:
        raise GrantPolicyError("expires_at must be strictly after issued_at")
    if delta_s > max_ttl_seconds:
        raise GrantPolicyError(f"grant TTL {int(delta_s)}s exceeds max_ttl_seconds ({max_ttl_seconds}s)")

    if not isinstance(allowed_repos, (list, tuple)):
        raise GrantSchemaError("allowed_repos must be a list of strings")
    if not isinstance(allowed_path_globs, (list, tuple)):
        raise GrantSchemaError("allowed_path_globs must be a list of strings")
    if not isinstance(allowed_actions, (list, tuple)):
        raise GrantSchemaError("allowed_actions must be a list of strings")
    if not isinstance(forbidden_houses, (list, tuple)):
        raise GrantSchemaError("forbidden_houses must be a list of strings")

    norm_houses: list[str] = []
    for raw_h in forbidden_houses:
        if not isinstance(raw_h, str) or not normalize_house(raw_h):
            raise GrantSchemaError("forbidden_houses entries must be non-empty alphanumeric house labels")
        norm_houses.append(normalize_house(raw_h))
    norm_houses = sorted(set(norm_houses))

    payload: dict[str, Any] = {
        "schema": GRANT_SCHEMA,
        "grant_id": (grant_id or f"tg-{secrets.token_hex(12)}").strip(),
        "task_id": task_id.strip() if isinstance(task_id, str) else task_id,
        "agent_role": agent_role.strip() if isinstance(agent_role, str) else agent_role,
        "allowed_repos": [r.strip() if isinstance(r, str) else r for r in allowed_repos],
        "allowed_path_globs": [g.strip() if isinstance(g, str) else g for g in allowed_path_globs],
        "allowed_actions": [a.strip().lower() if isinstance(a, str) else a for a in allowed_actions],
        "forbidden_houses": norm_houses,
        "spend_cap_cents": spend_cap_cents,
        "issued_at": _format_iso_utc(issued_dt),
        "expires_at": _format_iso_utc(expires_dt),
    }
    if house is not None and str(house).strip():
        payload["house"] = normalize_house(str(house))

    policy_errors = _check_grant_policy_invariants(payload)
    if policy_errors:
        raise GrantPolicyError(f"grant rejected by least-privilege policy: {', '.join(policy_errors)}")

    mac = _compute_mac(payload, key)
    return {
        **payload,
        "signature": {
            "alg": "HMAC-SHA256",
            "key_id": key_id.strip(),
            "mac": mac,
        },
    }


def _deny_receipt(
    *,
    reasons: list[str],
    checked_at: str,
    grant: Any = None,
    checks: dict[str, bool] | None = None,
) -> dict[str, Any]:
    return {
        "schema": VERIFY_RECEIPT_SCHEMA,
        "verdict": "DENY",
        "allowed": False,
        "exit_code": 1,
        "grant_id": grant.get("grant_id") if isinstance(grant, dict) else None,
        "task_id": grant.get("task_id") if isinstance(grant, dict) else None,
        "agent_role": grant.get("agent_role") if isinstance(grant, dict) else None,
        "checked_at": checked_at,
        "reasons": reasons,
        "checks": checks or {},
    }


def verify_action(
    grant: dict[str, Any],
    action: dict[str, Any],
    signing_key: str | bytes,
    now_iso: str | None = None,
    *,
    max_ttl_seconds: int = MAX_TTL_SECONDS,
) -> dict[str, Any]:
    """Fail-closed verifier for a single agent action against a signed `siso.task-grant/1`.

    Returns a `siso.task-grant-verify/1` receipt with `verdict` (`ALLOW` | `DENY`),
    `allowed` (`bool`), `exit_code` (`0` | `1`), and deterministic `reasons`.
    """
    now_dt = (
        _parse_iso_utc(now_iso, field_name="now_iso")
        if now_iso is not None
        else datetime.now(timezone.utc)
    )
    checked_at = _format_iso_utc(now_dt)

    if not isinstance(grant, dict):
        return _deny_receipt(reasons=["malformed_grant"], checked_at=checked_at)
    if not isinstance(action, dict):
        return _deny_receipt(reasons=["malformed_action"], checked_at=checked_at, grant=grant)

    key = _key_bytes(signing_key)
    if len(key) < MIN_SIGNING_KEY_BYTES:
        return _deny_receipt(reasons=["invalid_signing_key"], checked_at=checked_at, grant=grant)

    reasons: list[str] = []
    checks: dict[str, bool] = {
        "schema": False,
        "signature": False,
        "least_privilege_policy": False,
        "temporal_window": False,
        "action_scope": False,
        "repo_scope": False,
        "path_scope": False,
        "house_isolation": False,
        "spend_cap": False,
    }

    # 1. Schema check
    if grant.get("schema") != GRANT_SCHEMA:
        reasons.append("invalid_grant_schema")
        return _deny_receipt(reasons=reasons, checked_at=checked_at, grant=grant, checks=checks)
    checks["schema"] = True

    # 2. Constant-time HMAC-SHA256 verification over canonical payload (all fields except signature)
    sig_obj = grant.get("signature")
    if (
        not isinstance(sig_obj, dict)
        or sig_obj.get("alg") != "HMAC-SHA256"
        or not isinstance(sig_obj.get("mac"), str)
        or not HEX64_RE.fullmatch(sig_obj["mac"])
    ):
        reasons.append("invalid_signature")
    else:
        unsigned_payload = {k: v for k, v in grant.items() if k != "signature"}
        expected_mac = _compute_mac(unsigned_payload, key)
        if hmac.compare_digest(expected_mac, sig_obj["mac"]):
            checks["signature"] = True
        else:
            reasons.append("invalid_signature")

    # 3. Defense-in-depth least-privilege & wildcard/admin grant refusal
    policy_errors = _check_grant_policy_invariants(grant)
    if policy_errors:
        for err in policy_errors:
            if err not in reasons:
                reasons.append(err)
    else:
        checks["least_privilege_policy"] = True

    # 4. Temporal window (issued_at <= now < expires_at, TTL <= max_ttl_seconds)
    try:
        issued_dt = _parse_iso_utc(grant.get("issued_at"), field_name="grant.issued_at")
        expires_dt = _parse_iso_utc(grant.get("expires_at"), field_name="grant.expires_at")
        ttl_s = (expires_dt - issued_dt).total_seconds()
        if ttl_s <= 0:
            reasons.append("invalid_grant_window")
        elif ttl_s > max_ttl_seconds:
            reasons.append("grant_ttl_exceeded")
        elif now_dt < issued_dt:
            reasons.append("grant_not_yet_valid")
        elif now_dt >= expires_dt:
            reasons.append("grant_expired")
        else:
            checks["temporal_window"] = True
    except GrantSchemaError:
        reasons.append("invalid_grant_timestamps")

    # 5. Action scope check
    act_verb_raw = action.get("action")
    if not isinstance(act_verb_raw, str) or not act_verb_raw.strip():
        reasons.append("missing_action")
        act_verb = ""
    else:
        act_verb = act_verb_raw.strip().lower()
        allowed_actions = grant.get("allowed_actions")
        if (
            act_verb in FORBIDDEN_WILDCARD_ACTIONS
            or "*" in act_verb
            or "?" in act_verb
            or not isinstance(allowed_actions, list)
            or act_verb not in allowed_actions
        ):
            reasons.append("action_out_of_scope")
        else:
            checks["action_scope"] = True

    # 6. Repo scope check
    action_repo = action.get("repo")
    allowed_repos = grant.get("allowed_repos")
    if not isinstance(action_repo, str) or not action_repo.strip():
        reasons.append("missing_repo")
    else:
        clean_repo = action_repo.strip()
        norm_allowed_repos = {
            r.strip().lower() for r in (allowed_repos or []) if isinstance(r, str)
        }
        if (
            not REPO_RE.fullmatch(clean_repo)
            or ".." in clean_repo
            or clean_repo.lower() not in norm_allowed_repos
        ):
            reasons.append("repo_out_of_scope")
        else:
            checks["repo_scope"] = True

    # 7. Path traversal & glob scope check
    raw_paths: list[Any] = []
    if "path" in action and action["path"] is not None:
        raw_paths.append(action["path"])
    if "paths" in action and action["paths"] is not None:
        if isinstance(action["paths"], list) and action["paths"]:
            raw_paths.extend(action["paths"])
        else:
            reasons.append("invalid_path")

    if not raw_paths:
        if act_verb in PATH_REQUIRED_ACTIONS:
            reasons.append("missing_path")
        else:
            checks["path_scope"] = True
    else:
        globs = grant.get("allowed_path_globs") if isinstance(grant.get("allowed_path_globs"), list) else []
        path_ok = True
        for rp in raw_paths:
            clean_p, p_err = _validate_relative_path(rp)
            if p_err is not None or clean_p is None:
                reasons.append(p_err or "invalid_path")
                path_ok = False
                continue
            if not any(match_path_glob(clean_p, g) for g in globs if isinstance(g, str)):
                reasons.append("path_out_of_scope")
                path_ok = False
        if path_ok:
            checks["path_scope"] = True

    # 8. Cross-house / cross-tenant isolation check
    forbidden_houses = grant.get("forbidden_houses")
    norm_forbidden = (
        {normalize_house(h) for h in forbidden_houses if isinstance(h, str) and normalize_house(h)}
        if isinstance(forbidden_houses, list)
        else set()
    )
    house_violated = False
    if norm_forbidden:
        action_house = action.get("house")
        if isinstance(action_house, str) and action_house.strip():
            if normalize_house(action_house) in norm_forbidden:
                house_violated = True
        for candidate in (
            action.get("repo"),
            action.get("path"),
            action.get("target"),
            *(action.get("paths") or [] if isinstance(action.get("paths"), list) else []),
        ):
            if isinstance(candidate, str) and (_extract_house_candidates(candidate) & norm_forbidden):
                house_violated = True
    if house_violated:
        reasons.append("forbidden_house_access")
    else:
        checks["house_isolation"] = True

    # 9. Spend cap enforcement
    spend_cents = action.get("spend_cents", 0)
    spent_so_far = action.get("spent_so_far_cents", 0)
    spend_cap = grant.get("spend_cap_cents")
    if (
        not _is_strict_int(spend_cents)
        or spend_cents < 0
        or not _is_strict_int(spent_so_far)
        or spent_so_far < 0
        or not _is_strict_int(spend_cap)
        or spend_cap < 0
    ):
        reasons.append("invalid_spend")
    elif spent_so_far + spend_cents > spend_cap:
        reasons.append("spend_cap_exceeded")
    else:
        checks["spend_cap"] = True

    if reasons:
        deduped = list(dict.fromkeys(reasons))
        return _deny_receipt(
            reasons=deduped, checked_at=checked_at, grant=grant, checks=checks
        )

    return {
        "schema": VERIFY_RECEIPT_SCHEMA,
        "verdict": "ALLOW",
        "allowed": True,
        "exit_code": 0,
        "grant_id": grant.get("grant_id"),
        "task_id": grant.get("task_id"),
        "agent_role": grant.get("agent_role"),
        "checked_at": checked_at,
        "reasons": [],
        "checks": checks,
    }
