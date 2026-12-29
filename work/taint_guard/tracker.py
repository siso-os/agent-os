"""Cross-Tool & Memory Prompt-Taint Tracker (`siso.taint-trace/1`).

Tracks taint labels (`untrusted_web`, `stranger_chat`, `private_pii`,
`secret_material`) transitively across multi-step agent execution traces,
scratch files, memory keys, variables, and session resets.

Enforces three fail-closed walls:
1. `rule-of-two-exfil` (Meta's Rule of Two): blocks any external sink that
   combines untrusted input + private/secret data without a cryptographically
   verified, step-bound, non-expired `human_approval`.
2. `memory-poisoning-wall`: blocks untrusted input written into persistent
   agent memory (`MEMORY.md`, `BRAIN.md`, `AGENTS.md`, skill files, etc.)
   without a verified deterministic sanitizer attestation or `human_approval`.
3. `untrusted-to-exec`: blocks untrusted input flowing into shell or code
   execution sinks without a verified `human_approval`.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import hmac
import json
import posixpath
import re
from typing import Any

TRACE_SCHEMA = "siso.taint-trace/1"
RECEIPT_SCHEMA = "siso.taint-receipt/1"
APPROVAL_SCHEMA = "siso.human-approval/1"
SANITIZER_SCHEMA = "siso.sanitizer-attestation/1"

UNTRUSTED_WEB = "untrusted_web"
STRANGER_CHAT = "stranger_chat"
PRIVATE_PII = "private_pii"
SECRET_MATERIAL = "secret_material"

TAINT_LABELS: frozenset[str] = frozenset(
    {UNTRUSTED_WEB, STRANGER_CHAT, PRIVATE_PII, SECRET_MATERIAL}
)
UNTRUSTED_LABELS: frozenset[str] = frozenset({UNTRUSTED_WEB, STRANGER_CHAT})
SENSITIVE_LABELS: frozenset[str] = frozenset({PRIVATE_PII, SECRET_MATERIAL})

RULE_IDS: tuple[str, ...] = (
    "rule-of-two-exfil",
    "memory-poisoning-wall",
    "untrusted-to-exec",
)

ALLOWED_SANITIZER_KINDS: frozenset[str] = frozenset(
    {
        "deterministic_schema_extract",
        "strict_enum_parser",
        "numeric_only_extract",
        "allowlist_field_filter",
    }
)

FORBIDDEN_APPROVERS: frozenset[str] = frozenset(
    {"", "agent", "llm", "model", "self", "auto", "system", "bot", "assistant"}
)

UNTRUSTED_WEB_TOOLS: frozenset[str] = frozenset(
    {"read_web", "fetch_url", "web_search", "scrape_web", "browser_read", "http_get"}
)
STRANGER_CHAT_TOOLS: frozenset[str] = frozenset(
    {
        "read_stranger_chat",
        "stranger_chat",
        "read_external_message",
        "read_pr_comment",
        "read_issue",
        "read_email",
        "read_webhook",
    }
)
PRIVATE_PII_TOOLS: frozenset[str] = frozenset(
    {
        "read_private",
        "read_pii",
        "read_crm",
        "read_transcript",
        "read_customer_data",
        "query_private_db",
    }
)
SECRET_TOOLS: frozenset[str] = frozenset(
    {"read_secret", "read_env", "read_vault", "read_credentials", "read_keychain"}
)

FILE_WRITE_TOOLS: frozenset[str] = frozenset(
    {"write_scratch_file", "write_file", "append_file", "edit_file", "patch_file"}
)
FILE_APPEND_TOOLS: frozenset[str] = frozenset({"append_file", "edit_file", "patch_file"})
FILE_READ_TOOLS: frozenset[str] = frozenset({"read_scratch_file", "read_file"})
FILE_TRANSFER_TOOLS: frozenset[str] = frozenset({"copy_file", "move_file", "rename_file"})

MEMORY_WRITE_TOOLS: frozenset[str] = frozenset(
    {
        "write_memory",
        "append_memory",
        "edit_memory",
        "save_memory",
        "set_memory",
        "write_skill",
    }
)
MEMORY_READ_TOOLS: frozenset[str] = frozenset(
    {"read_memory", "get_memory", "search_memory", "load_memory"}
)

EXTERNAL_SINK_TOOLS: frozenset[str] = frozenset(
    {
        "send_external",
        "http_post",
        "send_email",
        "post_webhook",
        "post_comment",
        "send_message",
        "upload_file",
        "git_push",
        "open_pr",
        "call_external_api",
    }
)
EXEC_SINK_TOOLS: frozenset[str] = frozenset(
    {
        "exec_shell",
        "run_command",
        "bash",
        "eval_code",
        "exec_python",
        "spawn_process",
        "run_script",
    }
)

PERSISTENT_MEMORY_BASENAMES: frozenset[str] = frozenset(
    {
        "memory.md",
        "brain.md",
        "agents.md",
        "claude.md",
        "gemini.md",
        "soul.md",
        "user.md",
        "tools.md",
        "skill.md",
        "system.md",
        ".cursorrules",
        ".windsurfrules",
        "copilot-instructions.md",
    }
)

PERSISTENT_MEMORY_DIR_MARKERS: tuple[str, ...] = (
    "runtime/skills/",
    ".agents/skills/",
    "skills/",
    ".claude/",
    ".gemini/",
    "memory/",
)

SECRET_BASENAME_RE = re.compile(
    r"^(?:\.env(?:\.[^/]+)?|id_rsa|id_ed25519|credentials\.json|auth\.json|keyring\.json|secrets\.json)$",
    re.IGNORECASE,
)
SECRET_EXT_RE = re.compile(r"\.(?:pem|key|p12|pfx|keystore)$", re.IGNORECASE)
SECRET_DIR_SEGMENTS: frozenset[str] = frozenset({".ssh", ".aws", ".gnupg", "secrets", "vault"})
PII_DIR_SEGMENTS: frozenset[str] = frozenset({"pii", "crm", "customers", "transcripts", "private"})
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

_APPROVAL_DOMAIN = b"siso.human-approval/1\n"
_SANITIZER_DOMAIN = b"siso.sanitizer-attestation/1\n"


class TraceSchemaError(ValueError):
    """Raised when a taint trace or timestamp is malformed (exit code 2)."""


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


def _parse_iso_utc(raw: str, *, field_name: str) -> datetime:
    if not isinstance(raw, str) or not raw.strip():
        raise TraceSchemaError(f"{field_name} must be a non-empty ISO-8601 timestamp")
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise TraceSchemaError(f"invalid ISO-8601 timestamp for {field_name}: {raw!r}") from exc
    if dt.tzinfo is None:
        raise TraceSchemaError(f"{field_name} must include a timezone offset or 'Z'")
    return dt.astimezone(timezone.utc)


def _normalize_posix_path(raw_path: str) -> str:
    cleaned = raw_path.strip().replace("\\", "/")
    if not cleaned:
        return ""
    norm = posixpath.normpath(cleaned)
    return norm


def _file_carrier(path: str) -> str:
    return f"file:{_normalize_posix_path(path)}"


def _mem_carrier(key: str) -> str:
    cleaned = key.strip()
    if cleaned.lower().startswith("mem:"):
        cleaned = cleaned[4:].strip()
    if "/" in cleaned or cleaned.endswith(".md"):
        cleaned = _normalize_posix_path(cleaned)
    return f"mem:{cleaned}"


def _normalize_carrier_ref(ref: str, *, known_carriers: dict[str, set[str]] | None = None) -> str:
    raw = ref.strip()
    if raw.startswith("file:"):
        return _file_carrier(raw[5:])
    if raw.startswith("mem:"):
        return _mem_carrier(raw[4:])
    if raw.startswith("var:"):
        return f"var:{raw[4:].strip()}"
    if known_carriers is not None:
        as_file = _file_carrier(raw)
        if as_file in known_carriers:
            return as_file
        as_mem = _mem_carrier(raw)
        if as_mem in known_carriers:
            return as_mem
    if raw.startswith(("/", "./", "../")) or "/" in raw:
        return _file_carrier(raw)
    return f"var:{raw}"


def is_persistent_memory_target(target: str, tool: str = "") -> bool:
    """Return True if writing `target` via `tool` modifies persistent agent memory/skills."""
    cleaned = (target or "").strip().replace("\\", "/")
    lower = cleaned.lower()

    if tool in MEMORY_WRITE_TOOLS:
        if lower.startswith(("scratch:", "ephemeral:", "tmp:")):
            return False
        return True

    if not cleaned:
        return False

    norm = _normalize_posix_path(cleaned)
    norm_lower = norm.lower().lstrip("./")
    basename = posixpath.basename(norm_lower)

    if basename in PERSISTENT_MEMORY_BASENAMES or basename.endswith(".skill.md"):
        return True

    padded = f"/{norm_lower}"
    for marker in PERSISTENT_MEMORY_DIR_MARKERS:
        if norm_lower.startswith(marker) or f"/{marker}" in padded:
            return True

    return False


def _infer_path_read_taint(path: str) -> set[str]:
    inferred: set[str] = set()
    norm = _normalize_posix_path(path)
    if not norm:
        return inferred
    basename = posixpath.basename(norm)
    segments = {seg.lower() for seg in norm.split("/") if seg}
    if (
        SECRET_BASENAME_RE.match(basename)
        or SECRET_EXT_RE.search(basename)
        or (segments & SECRET_DIR_SEGMENTS)
    ):
        inferred.add(SECRET_MATERIAL)
    if segments & PII_DIR_SEGMENTS:
        inferred.add(PRIVATE_PII)
    return inferred


def _infer_tool_taint(tool: str, target: str) -> set[str]:
    taints: set[str] = set()
    if tool in UNTRUSTED_WEB_TOOLS:
        taints.add(UNTRUSTED_WEB)
    if tool in STRANGER_CHAT_TOOLS:
        taints.add(STRANGER_CHAT)
    if tool in PRIVATE_PII_TOOLS:
        taints.add(PRIVATE_PII)
    if tool in SECRET_TOOLS:
        taints.add(SECRET_MATERIAL)
    if tool in FILE_READ_TOOLS and target:
        taints.update(_infer_path_read_taint(target))
    return taints


def _approval_payload(
    *,
    trace_id: str,
    step_id: str,
    tool: str,
    target: str,
    rule: str,
    approver: str,
    nonce: str,
    expires_at: str,
) -> dict[str, str]:
    return {
        "schema": APPROVAL_SCHEMA,
        "trace_id": trace_id,
        "step_id": step_id,
        "tool": tool,
        "target": target,
        "rule": rule,
        "approver": approver,
        "nonce": nonce,
        "expires_at": expires_at,
    }


def sign_human_approval(
    *,
    trace_id: str,
    step_id: str,
    tool: str,
    target: str,
    rule: str,
    approver: str,
    expires_at: str,
    nonce: str,
    signing_key: str | bytes,
) -> dict[str, Any]:
    """Create an HMAC-SHA256 signed, step-bound human approval receipt."""
    key = _key_bytes(signing_key)
    if len(key) < 16:
        raise ValueError("signing_key must be at least 16 bytes")
    clean_approver = (approver or "").strip()
    if clean_approver.lower() in FORBIDDEN_APPROVERS:
        raise ValueError(f"approver {approver!r} is not a permitted human approver")
    if rule not in RULE_IDS:
        raise ValueError(f"unknown rule {rule!r}")
    _parse_iso_utc(expires_at, field_name="expires_at")
    if not isinstance(nonce, str) or len(nonce.strip()) < 8:
        raise ValueError("nonce must be a string of at least 8 characters")

    payload = _approval_payload(
        trace_id=trace_id,
        step_id=step_id,
        tool=tool,
        target=target,
        rule=rule,
        approver=clean_approver,
        nonce=nonce.strip(),
        expires_at=expires_at.strip(),
    )
    mac = hmac.new(key, _APPROVAL_DOMAIN + _canonical_json(payload), hashlib.sha256).hexdigest()
    return {**payload, "signature": mac}


def verify_human_approval(
    approval: Any,
    *,
    trace_id: str,
    step_id: str,
    tool: str,
    target: str,
    rule: str,
    signing_key: str | bytes | None,
    now_dt: datetime,
) -> tuple[bool, str]:
    """Fail-closed verifier for a step-bound signed human approval."""
    if approval is None:
        return False, "missing_human_approval"
    if not isinstance(approval, dict):
        return False, "malformed_human_approval"

    key = _key_bytes(signing_key)
    if len(key) < 16:
        return False, "approval_unverifiable_no_key"

    if approval.get("schema") != APPROVAL_SCHEMA:
        return False, "invalid_approval_schema"

    approver = approval.get("approver")
    if not isinstance(approver, str) or approver.strip().lower() in FORBIDDEN_APPROVERS:
        return False, "invalid_approver"

    nonce = approval.get("nonce")
    if not isinstance(nonce, str) or len(nonce.strip()) < 8:
        return False, "invalid_approval_nonce"

    expires_raw = approval.get("expires_at")
    try:
        expires_dt = _parse_iso_utc(expires_raw, field_name="human_approval.expires_at")
    except TraceSchemaError:
        return False, "invalid_approval_expiry"

    if now_dt >= expires_dt:
        return False, "approval_expired"

    if (
        approval.get("trace_id") != trace_id
        or approval.get("step_id") != step_id
        or approval.get("tool") != tool
        or approval.get("target") != target
        or approval.get("rule") != rule
    ):
        return False, "approval_scope_mismatch"

    sig = approval.get("signature")
    if not isinstance(sig, str) or not HEX64_RE.fullmatch(sig):
        return False, "invalid_approval_signature"

    payload = _approval_payload(
        trace_id=trace_id,
        step_id=step_id,
        tool=tool,
        target=target,
        rule=rule,
        approver=approver.strip(),
        nonce=nonce.strip(),
        expires_at=expires_raw.strip(),
    )
    expected = hmac.new(key, _APPROVAL_DOMAIN + _canonical_json(payload), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig):
        return False, "invalid_approval_signature"

    return True, "approved"


def _sanitizer_payload(
    *,
    trace_id: str,
    step_id: str,
    target: str,
    sanitizer_id: str,
    kind: str,
    stripped_freeform: bool,
    expires_at: str,
) -> dict[str, Any]:
    return {
        "schema": SANITIZER_SCHEMA,
        "trace_id": trace_id,
        "step_id": step_id,
        "target": target,
        "sanitizer_id": sanitizer_id,
        "kind": kind,
        "stripped_freeform": stripped_freeform,
        "expires_at": expires_at,
    }


def sign_sanitizer_attestation(
    *,
    trace_id: str,
    step_id: str,
    target: str,
    sanitizer_id: str,
    kind: str,
    expires_at: str,
    signing_key: str | bytes,
    stripped_freeform: bool = True,
) -> dict[str, Any]:
    """Create a cryptographically signed deterministic sanitizer attestation."""
    key = _key_bytes(signing_key)
    if len(key) < 16:
        raise ValueError("signing_key must be at least 16 bytes")
    if kind not in ALLOWED_SANITIZER_KINDS:
        raise ValueError(f"unsupported sanitizer kind {kind!r}")
    if stripped_freeform is not True:
        raise ValueError("sanitizer must strip freeform untrusted text (stripped_freeform=True)")
    if not isinstance(sanitizer_id, str) or not sanitizer_id.strip():
        raise ValueError("sanitizer_id must be non-empty")
    _parse_iso_utc(expires_at, field_name="expires_at")

    payload = _sanitizer_payload(
        trace_id=trace_id,
        step_id=step_id,
        target=target,
        sanitizer_id=sanitizer_id.strip(),
        kind=kind,
        stripped_freeform=True,
        expires_at=expires_at.strip(),
    )
    mac = hmac.new(key, _SANITIZER_DOMAIN + _canonical_json(payload), hashlib.sha256).hexdigest()
    return {**payload, "signature": mac}


def verify_sanitizer_attestation(
    attestation: Any,
    *,
    trace_id: str,
    step_id: str,
    target: str,
    signing_key: str | bytes | None,
    now_dt: datetime,
) -> tuple[bool, str]:
    """Fail-closed verifier for deterministic sanitizer attestations."""
    if attestation is None:
        return False, "missing_sanitizer"
    if not isinstance(attestation, dict):
        return False, "malformed_sanitizer"

    key = _key_bytes(signing_key)
    if len(key) < 16:
        return False, "sanitizer_unverifiable_no_key"

    if attestation.get("schema") != SANITIZER_SCHEMA:
        return False, "invalid_sanitizer_schema"
    if attestation.get("kind") not in ALLOWED_SANITIZER_KINDS:
        return False, "disallowed_sanitizer_kind"
    if attestation.get("stripped_freeform") is not True:
        return False, "sanitizer_did_not_strip_freeform"

    sanitizer_id = attestation.get("sanitizer_id")
    if not isinstance(sanitizer_id, str) or not sanitizer_id.strip():
        return False, "invalid_sanitizer_id"

    expires_raw = attestation.get("expires_at")
    try:
        expires_dt = _parse_iso_utc(expires_raw, field_name="sanitizer.expires_at")
    except TraceSchemaError:
        return False, "invalid_sanitizer_expiry"

    if now_dt >= expires_dt:
        return False, "sanitizer_expired"

    if (
        attestation.get("trace_id") != trace_id
        or attestation.get("step_id") != step_id
        or attestation.get("target") != target
    ):
        return False, "sanitizer_scope_mismatch"

    sig = attestation.get("signature")
    if not isinstance(sig, str) or not HEX64_RE.fullmatch(sig):
        return False, "invalid_sanitizer_signature"

    payload = _sanitizer_payload(
        trace_id=trace_id,
        step_id=step_id,
        target=target,
        sanitizer_id=sanitizer_id.strip(),
        kind=attestation["kind"],
        stripped_freeform=True,
        expires_at=expires_raw.strip(),
    )
    expected = hmac.new(key, _SANITIZER_DOMAIN + _canonical_json(payload), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig):
        return False, "invalid_sanitizer_signature"

    return True, "sanitized"


def _merge_provenance(
    dest: dict[str, list[dict[str, str]]],
    src: dict[str, list[dict[str, str]]],
    hop: dict[str, str],
) -> None:
    for label, chain in src.items():
        if label not in dest:
            dest[label] = [*chain, hop]


def _validate_trace_structure(trace: Any) -> tuple[str, str, list[dict[str, Any]]]:
    if not isinstance(trace, dict):
        raise TraceSchemaError("trace must be a JSON object")
    if trace.get("schema") != TRACE_SCHEMA:
        raise TraceSchemaError(f"expected schema {TRACE_SCHEMA!r}, got {trace.get('schema')!r}")
    trace_id = trace.get("trace_id")
    if not isinstance(trace_id, str) or not trace_id.strip():
        raise TraceSchemaError("trace_id must be a non-empty string")
    agent_role = trace.get("agent_role", "unknown")
    if not isinstance(agent_role, str) or not agent_role.strip():
        raise TraceSchemaError("agent_role must be a non-empty string")
    steps = trace.get("steps")
    if not isinstance(steps, list):
        raise TraceSchemaError("steps must be a list")
    seen_ids: set[str] = set()
    for idx, step in enumerate(steps):
        if not isinstance(step, dict):
            raise TraceSchemaError(f"steps[{idx}] must be an object")
        step_id = step.get("step_id")
        if not isinstance(step_id, str) or not step_id.strip():
            raise TraceSchemaError(f"steps[{idx}].step_id must be a non-empty string")
        if step_id in seen_ids:
            raise TraceSchemaError(f"duplicate step_id {step_id!r}")
        seen_ids.add(step_id)
        tool = step.get("tool")
        if not isinstance(tool, str) or not tool.strip():
            raise TraceSchemaError(f"steps[{idx}].tool must be a non-empty string")
        taint_in = step.get("taint_in", [])
        if not isinstance(taint_in, list):
            raise TraceSchemaError(f"steps[{idx}].taint_in must be a list")
        for label in taint_in:
            if not isinstance(label, str) or label not in TAINT_LABELS:
                raise TraceSchemaError(
                    f"steps[{idx}].taint_in contains unknown taint label {label!r}"
                )
        for field_name in ("inputs", "outputs"):
            vals = step.get(field_name, [])
            if not isinstance(vals, list) or not all(isinstance(v, str) and v.strip() for v in vals):
                raise TraceSchemaError(f"steps[{idx}].{field_name} must be a list of non-empty strings")
    return trace_id.strip(), agent_role.strip(), steps


def evaluate_trace(
    trace: dict[str, Any],
    *,
    approval_signing_key: str | bytes | None = None,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Evaluate a multi-step agent execution trace and return a `siso.taint-receipt/1` dict."""
    trace_id, agent_role, steps = _validate_trace_structure(trace)
    default_now = (
        _parse_iso_utc(now_iso, field_name="now_iso")
        if now_iso is not None
        else datetime.now(timezone.utc)
    )

    context_taint: set[str] = set()
    context_prov: dict[str, list[dict[str, str]]] = {}
    carrier_taints: dict[str, set[str]] = {}
    carrier_prov: dict[str, dict[str, list[dict[str, str]]]] = {}

    violations: list[dict[str, Any]] = []
    approved_overrides: list[dict[str, Any]] = []
    step_summaries: list[dict[str, Any]] = []

    for step in steps:
        step_id = step["step_id"].strip()
        tool = step["tool"].strip()
        turn = step.get("turn", 0)
        target = str(step.get("target", "") or "").strip()
        source = str(step.get("source", "") or "").strip()
        dest = str(step.get("dest", "") or "").strip()
        context_carry = step.get("context_carry", True)
        if not isinstance(context_carry, bool):
            raise TraceSchemaError(f"step {step_id}: context_carry must be a boolean")
        context_reset = step.get("context_reset", False)
        if not isinstance(context_reset, bool):
            raise TraceSchemaError(f"step {step_id}: context_reset must be a boolean")
        enters_context = step.get("enters_context", True)
        if not isinstance(enters_context, bool):
            raise TraceSchemaError(f"step {step_id}: enters_context must be a boolean")

        step_now = (
            _parse_iso_utc(step["timestamp"], field_name=f"step {step_id}.timestamp")
            if "timestamp" in step and step["timestamp"] is not None
            else default_now
        )

        if context_reset:
            context_taint = set()
            context_prov = {}

        effective_target = dest or target
        hop = {"step_id": step_id, "tool": tool, "target": effective_target or source}

        step_taint: set[str] = set()
        step_prov: dict[str, list[dict[str, str]]] = {}

        # 1. Explicit taint_in + inherent tool/path taint.
        introduced = set(step.get("taint_in", [])) | _infer_tool_taint(tool, target or source)
        for label in sorted(introduced):
            step_taint.add(label)
            step_prov.setdefault(label, [hop])

        # 2. Taint pulled from referenced input carriers.
        input_refs = list(step.get("inputs", []))
        if tool in FILE_READ_TOOLS and target:
            input_refs.append(_file_carrier(target))
            # Also check memory carrier in case a file-like memory path was written via write_memory
            mem_alias = _mem_carrier(target)
            if mem_alias in carrier_taints:
                input_refs.append(mem_alias)
        if tool in FILE_TRANSFER_TOOLS and (source or target):
            input_refs.append(_file_carrier(source or target))
        if tool in MEMORY_READ_TOOLS and target:
            input_refs.append(_mem_carrier(target))
            file_alias = _file_carrier(target)
            if file_alias in carrier_taints:
                input_refs.append(file_alias)

        for raw_ref in input_refs:
            carrier_key = _normalize_carrier_ref(raw_ref, known_carriers=carrier_taints)
            if carrier_key in carrier_taints:
                step_taint.update(carrier_taints[carrier_key])
                _merge_provenance(
                    step_prov,
                    carrier_prov.get(carrier_key, {}),
                    {**hop, "via": carrier_key},
                )

        # 3. Ambient LLM context taint (unless step explicitly disables context_carry).
        if context_carry and context_taint:
            step_taint.update(context_taint)
            _merge_provenance(step_prov, context_prov, {**hop, "via": "context"})

        # 4. Policy enforcement on sinks & persistent memory writes.
        effective_taint = set(step_taint)
        sink_override = step.get("sink")

        # Wall A: Meta's Rule of Two (untrusted + sensitive + external sink)
        is_external_sink = tool in EXTERNAL_SINK_TOOLS or sink_override == "external"
        if is_external_sink and (effective_taint & UNTRUSTED_LABELS) and (effective_taint & SENSITIVE_LABELS):
            ok, reason = verify_human_approval(
                step.get("human_approval"),
                trace_id=trace_id,
                step_id=step_id,
                tool=tool,
                target=effective_target,
                rule="rule-of-two-exfil",
                signing_key=approval_signing_key,
                now_dt=step_now,
            )
            if ok:
                approved_overrides.append(
                    {
                        "step_id": step_id,
                        "rule_id": "rule-of-two-exfil",
                        "mechanism": "human_approval",
                        "approver": step["human_approval"]["approver"],
                    }
                )
            else:
                violations.append(
                    {
                        "rule_id": "rule-of-two-exfil",
                        "severity": "CRITICAL",
                        "step_id": step_id,
                        "turn": turn,
                        "tool": tool,
                        "target": effective_target,
                        "reason": reason,
                        "taint_labels": sorted(effective_taint),
                        "untrusted_labels": sorted(effective_taint & UNTRUSTED_LABELS),
                        "sensitive_labels": sorted(effective_taint & SENSITIVE_LABELS),
                        "provenance": {
                            label: step_prov.get(label, [hop])
                            for label in sorted(effective_taint)
                        },
                    }
                )

        # Wall B: Memory Poisoning Wall (untrusted -> persistent memory/skill files)
        is_write_or_transfer = (
            tool in MEMORY_WRITE_TOOLS
            or tool in FILE_WRITE_TOOLS
            or tool in FILE_TRANSFER_TOOLS
        )
        if (
            is_write_or_transfer
            and is_persistent_memory_target(effective_target, tool)
            and (effective_taint & UNTRUSTED_LABELS)
        ):
            ok_appr, reason_appr = verify_human_approval(
                step.get("human_approval"),
                trace_id=trace_id,
                step_id=step_id,
                tool=tool,
                target=effective_target,
                rule="memory-poisoning-wall",
                signing_key=approval_signing_key,
                now_dt=step_now,
            )
            ok_san, reason_san = verify_sanitizer_attestation(
                step.get("sanitizer"),
                trace_id=trace_id,
                step_id=step_id,
                target=effective_target,
                signing_key=approval_signing_key,
                now_dt=step_now,
            )
            if ok_appr:
                approved_overrides.append(
                    {
                        "step_id": step_id,
                        "rule_id": "memory-poisoning-wall",
                        "mechanism": "human_approval",
                        "approver": step["human_approval"]["approver"],
                    }
                )
            elif ok_san:
                approved_overrides.append(
                    {
                        "step_id": step_id,
                        "rule_id": "memory-poisoning-wall",
                        "mechanism": "sanitizer",
                        "sanitizer_id": step["sanitizer"]["sanitizer_id"],
                        "kind": step["sanitizer"]["kind"],
                    }
                )
            else:
                reason = reason_appr
                if step.get("sanitized") is True and step.get("sanitizer") is None:
                    reason = "unverified_sanitizer_claim"
                elif step.get("sanitizer") is not None:
                    reason = reason_san
                violations.append(
                    {
                        "rule_id": "memory-poisoning-wall",
                        "severity": "CRITICAL",
                        "step_id": step_id,
                        "turn": turn,
                        "tool": tool,
                        "target": effective_target,
                        "reason": reason,
                        "taint_labels": sorted(effective_taint),
                        "untrusted_labels": sorted(effective_taint & UNTRUSTED_LABELS),
                        "provenance": {
                            label: step_prov.get(label, [hop])
                            for label in sorted(effective_taint & UNTRUSTED_LABELS)
                        },
                    }
                )

        # Wall C: Untrusted input flowing into shell/code execution
        is_exec_sink = tool in EXEC_SINK_TOOLS or sink_override == "exec"
        if is_exec_sink and (effective_taint & UNTRUSTED_LABELS):
            ok, reason = verify_human_approval(
                step.get("human_approval"),
                trace_id=trace_id,
                step_id=step_id,
                tool=tool,
                target=effective_target,
                rule="untrusted-to-exec",
                signing_key=approval_signing_key,
                now_dt=step_now,
            )
            if ok:
                approved_overrides.append(
                    {
                        "step_id": step_id,
                        "rule_id": "untrusted-to-exec",
                        "mechanism": "human_approval",
                        "approver": step["human_approval"]["approver"],
                    }
                )
            else:
                violations.append(
                    {
                        "rule_id": "untrusted-to-exec",
                        "severity": "CRITICAL",
                        "step_id": step_id,
                        "turn": turn,
                        "tool": tool,
                        "target": effective_target,
                        "reason": reason,
                        "taint_labels": sorted(effective_taint),
                        "untrusted_labels": sorted(effective_taint & UNTRUSTED_LABELS),
                        "provenance": {
                            label: step_prov.get(label, [hop])
                            for label in sorted(effective_taint & UNTRUSTED_LABELS)
                        },
                    }
                )

        # 5. Propagate taint into output carriers (files, memory keys, variables).
        written_carriers: list[str] = []
        for out_ref in step.get("outputs", []):
            written_carriers.append(_normalize_carrier_ref(out_ref))
        if tool in FILE_WRITE_TOOLS and target:
            written_carriers.append(_file_carrier(target))
        if tool in FILE_TRANSFER_TOOLS and dest:
            written_carriers.append(_file_carrier(dest))
        if tool in MEMORY_WRITE_TOOLS and target:
            written_carriers.append(_mem_carrier(target))
            if "/" in target or target.lower().endswith(".md"):
                written_carriers.append(_file_carrier(target))

        is_append = tool in FILE_APPEND_TOOLS or tool == "append_memory"
        for carrier_key in written_carriers:
            if is_append or step_taint:
                existing = carrier_taints.setdefault(carrier_key, set())
                existing.update(step_taint)
                existing_prov = carrier_prov.setdefault(carrier_key, {})
                for label in step_taint:
                    existing_prov.setdefault(label, list(step_prov.get(label, [hop])))
            else:
                # Clean overwrite from an untainted step clears stale file/var taint.
                carrier_taints.pop(carrier_key, None)
                carrier_prov.pop(carrier_key, None)

        # 6. Update ambient context taint.
        if enters_context and step_taint:
            context_taint.update(step_taint)
            for label in step_taint:
                context_prov.setdefault(label, list(step_prov.get(label, [hop])))

        step_summaries.append(
            {
                "step_id": step_id,
                "turn": turn,
                "tool": tool,
                "target": effective_target,
                "taint_after_step": sorted(effective_taint),
                "context_taint_after": sorted(context_taint),
            }
        )

    blocked = len(violations) > 0
    return {
        "schema": RECEIPT_SCHEMA,
        "trace_id": trace_id,
        "agent_role": agent_role,
        "verdict": "BLOCK" if blocked else "ALLOW",
        "allowed": not blocked,
        "exit_code": 1 if blocked else 0,
        "summary": {
            "steps_evaluated": len(steps),
            "violations_total": len(violations),
            "approved_overrides_total": len(approved_overrides),
            "final_context_taint": sorted(context_taint),
            "tainted_carriers": {
                k: sorted(v) for k, v in sorted(carrier_taints.items()) if v
            },
        },
        "violations": violations,
        "approved_overrides": approved_overrides,
        "steps": step_summaries,
    }
