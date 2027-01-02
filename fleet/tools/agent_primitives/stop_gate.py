"""Fail-closed Stop/Return gate and bounded Stop-Hook Loop Guard.

Absorbed from Bedrock's ``packages/compound/stop-gate.ts`` and hardened with a
deterministic loop guard so stop hooks enforce structured return evidence without
trapping an agent in an infinite retry cycle.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Mapping, Sequence

PACKET_SCHEMA = "siso.compound-packet/1"
LEDGER_FILE = "DISTILL-LEDGER.jsonl"
_SKIP_FILES = frozenset({LEDGER_FILE, ".gitkeep", ".DS_Store"})
_FENCE_RE = re.compile(r"```COMPOUND-PACKET\s*\n(.*?)\n```", re.S)
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{1,95}$")
_SHA_RE = re.compile(r"^[a-f0-9]{64}$")
_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,3})?Z$")
_REQUIRED_PACKET_KEYS = frozenset(
    {
        "schema",
        "producedAtUtc",
        "agentRole",
        "taskId",
        "sourceSha256",
        "ideas",
        "corpusAtoms",
        "beads",
        "benchSamples",
        "selfIterations",
    }
)
_IMPORTANCE = frozenset({"T0_LAW", "T1_BEAD", "T2_CORPUS", "T3_TOMBSTONE"})
_PRIORITY = frozenset({"P0", "P1", "P2"})
_LEAK_RE = re.compile(
    r"(?:-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
    r"|\b(?:gh[pousr]_[A-Za-z0-9]{36}|AKIA[0-9A-Z]{16}|sk-(?:ant-|proj-|live-)[A-Za-z0-9_-]{20,})\b)"
)


@dataclass(frozen=True)
class StopVerdict:
    ok: bool
    reasons: tuple[str, ...]
    valid_packets: int
    stranded_files: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "reasons": list(self.reasons),
            "validPackets": self.valid_packets,
            "strandedFiles": list(self.stranded_files),
        }


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def validate_compound_packet(raw: Any) -> tuple[bool, list[str]]:
    """Strictly validate a ``siso.compound-packet/1`` object (fail-closed on unknown keys, empties, or leaks)."""
    errors: list[str] = []
    if not isinstance(raw, dict):
        return False, ["packet must be a JSON object"]
    extra = sorted(set(raw.keys()) - _REQUIRED_PACKET_KEYS)
    for k in extra:
        errors.append(f"packet.{k}: unknown key (remove it)")
    if raw.get("schema") != PACKET_SCHEMA:
        errors.append(f"packet.schema: must equal {PACKET_SCHEMA!r}")
    ts = raw.get("producedAtUtc")
    if not isinstance(ts, str) or not _UTC_RE.fullmatch(ts.strip()):
        errors.append("packet.producedAtUtc: must be ISO-8601 UTC ending in Z")
    role = raw.get("agentRole")
    if not isinstance(role, str) or not role.strip():
        errors.append("packet.agentRole: must be a non-empty string")
    task_id = raw.get("taskId")
    if not isinstance(task_id, str) or not _ID_RE.fullmatch(task_id.strip()):
        errors.append("packet.taskId: must match ^[A-Za-z0-9][A-Za-z0-9._:-]{1,95}$")
    src_sha = raw.get("sourceSha256")
    if not isinstance(src_sha, str) or not _SHA_RE.fullmatch(src_sha.strip()):
        errors.append("packet.sourceSha256: must be a 64-char lowercase hex sha256")

    row_counts = 0
    for field in ("ideas", "corpusAtoms", "beads", "benchSamples", "selfIterations"):
        val = raw.get(field)
        if not isinstance(val, list):
            errors.append(f"packet.{field}: must be a list")
        else:
            row_counts += len(val)
            if len(val) > 500:
                errors.append(f"packet.{field}: exceeds 500 rows; split the packet")

    if isinstance(raw.get("ideas"), list):
        for idx, idea in enumerate(raw["ideas"]):
            if not isinstance(idea, dict):
                errors.append(f"ideas[{idx}]: must be an object")
                continue
            imp = idea.get("importance")
            if imp not in _IMPORTANCE:
                errors.append(f"ideas[{idx}].importance: must be one of {sorted(_IMPORTANCE)}")
            if imp in ("T0_LAW", "T1_BEAD") and not (isinstance(idea.get("proofCmd"), str) and idea["proofCmd"].strip()):
                errors.append(f"ideas[{idx}].proofCmd: required for {imp}")
            for req in ("id", "title", "summary", "target", "sourceRef"):
                if not isinstance(idea.get(req), str) or not idea[req].strip():
                    errors.append(f"ideas[{idx}].{req}: must be a non-empty string")

    if isinstance(raw.get("beads"), list):
        for idx, bead in enumerate(raw["beads"]):
            if not isinstance(bead, dict):
                errors.append(f"beads[{idx}]: must be an object")
                continue
            if bead.get("priority") not in _PRIORITY:
                errors.append(f"beads[{idx}].priority: must be one of {sorted(_PRIORITY)}")
            for req in ("id", "title", "reproCmd", "sourceRef"):
                if not isinstance(bead.get(req), str) or not bead[req].strip():
                    errors.append(f"beads[{idx}].{req}: must be a non-empty string")

    if row_counts == 0 and not errors:
        errors.append("packet: empty packet (must carry at least one idea, corpusAtom, bead, benchSample, or selfIteration)")

    serialized = json.dumps(raw, sort_keys=True, ensure_ascii=False)
    if _LEAK_RE.search(serialized):
        errors.append("packet: secret-shaped material detected; scrub before returning")

    return len(errors) == 0, errors


def extract_compound_packets(text: str) -> dict[str, Any]:
    """Extract and validate every fenced ```COMPOUND-PACKET``` JSON block from return text."""
    blocks = _FENCE_RE.findall(text or "")
    packets: list[dict[str, Any]] = []
    errors: list[str] = []
    for idx, body in enumerate(blocks):
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError as exc:
            errors.append(f"block[{idx}]: invalid JSON ({exc.msg})")
            continue
        ok, errs = validate_compound_packet(parsed)
        if ok:
            packets.append(parsed)
        else:
            errors.extend(f"block[{idx}]: {e}" for e in errs)
    return {"packets": packets, "errors": errors, "found": len(blocks)}


def scan_intake_dir(intake_dir: str | Path, ledger_path: str | Path | None = None) -> list[dict[str, Any]]:
    """Return every raw dossier in ``intake_dir`` and whether its SHA-256 is recorded in ``DISTILL-LEDGER.jsonl``."""
    base = Path(intake_dir)
    if not base.is_dir():
        return []
    ledger = Path(ledger_path) if ledger_path is not None else (base / LEDGER_FILE)
    distilled_shas: set[str] = set()
    if ledger.is_file():
        for line in ledger.read_text("utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict) and isinstance(row.get("rawSha256"), str):
                distilled_shas.add(row["rawSha256"])

    files: list[dict[str, Any]] = []
    for path in sorted(base.rglob("*")):
        if not path.is_file() or path.name in _SKIP_FILES:
            continue
        rel = path.relative_to(base).as_posix()
        digest = _sha256_bytes(path.read_bytes())
        files.append({"path": rel, "sha256": digest, "distilled": digest in distilled_shas})
    return files


def stop_check(
    text: str,
    *,
    intake_dir: str | Path | None = None,
    ledger_path: str | Path | None = None,
    max_listed: int = 10,
) -> StopVerdict:
    """Refuse prose-only returns, invalid packets, or undistilled raw intake dossiers."""
    reasons: list[str] = []
    extracted = extract_compound_packets(text)
    if extracted["found"] == 0:
        reasons.append("NO_PACKET: return is prose-only — append a ```COMPOUND-PACKET fenced siso.compound-packet/1 JSON block")
    reasons.extend(f"INVALID_PACKET: {e}" for e in extracted["errors"])
    if extracted["found"] > 0 and len(extracted["packets"]) == 0 and len(extracted["errors"]) == 0:
        reasons.append("NO_VALID_PACKET: no packet validated")

    stranded: list[str] = []
    if intake_dir is not None:
        scanned = scan_intake_dir(intake_dir, ledger_path=ledger_path)
        stranded = [f["path"] for f in scanned if not f["distilled"]]
        if stranded:
            more = f" (+{len(stranded) - max_listed} more)" if len(stranded) > max_listed else ""
            reasons.append(
                f"UNDISTILLED_RAW: {len(stranded)} raw dossier(s) not in the distill ledger: "
                f"{', '.join(stranded[:max_listed])}{more}"
            )
    return StopVerdict(
        ok=len(reasons) == 0,
        reasons=tuple(reasons),
        valid_packets=len(extracted["packets"]),
        stranded_files=tuple(stranded),
    )


def _text_of_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = [
        item["text"]
        for item in content
        if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str)
    ]
    return "\n".join(parts)


def last_assistant_text(hook_stdin: str) -> str:
    """Resolve the final assistant message from Stop-hook stdin JSON or its transcript JSONL (fail-closed '')."""
    try:
        payload = json.loads(hook_stdin)
    except json.JSONDecodeError:
        return ""
    if not isinstance(payload, dict):
        return ""
    if isinstance(payload.get("last_assistant_message"), str):
        return payload["last_assistant_message"]
    transcript = payload.get("transcript_path")
    if not isinstance(transcript, str) or not Path(transcript).is_file():
        return ""
    last = ""
    for line in Path(transcript).read_text("utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict) or row.get("type") != "assistant" or not isinstance(row.get("message"), dict):
            continue
        txt = _text_of_content(row["message"].get("content"))
        if txt.strip():
            last = txt
    return last


@dataclass(frozen=True)
class LoopDecision:
    action: str  # "ALLOW" | "BLOCK" | "ESCALATE"
    consecutive_blocks: int
    same_signature_count: int
    reason_signature: str
    reasons: tuple[str, ...]
    escalate_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class StopLoopGuard:
    """Bounded stop-gate loop guard preventing infinite stop-hook retry cycles.

    Tracks consecutive blocks and identical reason-set hashes per session/state file:
    - Returns ``ALLOW`` when ``verdict.ok`` is True (and resets streak counters).
    - Returns ``BLOCK`` while below both ``max_consecutive_blocks`` and ``max_identical_blocks``.
    - Returns ``ESCALATE`` (breaking the retry loop cleanly with diagnostics) once an agent
      hits the retry cap or repeats the exact same failure signature without making progress.
    """

    def __init__(
        self,
        *,
        max_consecutive_blocks: int = 3,
        max_identical_blocks: int = 2,
        state_path: str | Path | None = None,
    ) -> None:
        if max_consecutive_blocks < 1:
            raise ValueError("max_consecutive_blocks must be >= 1")
        if max_identical_blocks < 1:
            raise ValueError("max_identical_blocks must be >= 1")
        self.max_consecutive_blocks = max_consecutive_blocks
        self.max_identical_blocks = max_identical_blocks
        self.state_path = Path(state_path) if state_path is not None else None
        self._state: dict[str, dict[str, Any]] = {}
        if self.state_path is not None and self.state_path.is_file():
            try:
                loaded = json.loads(self.state_path.read_text("utf-8"))
                if isinstance(loaded, dict):
                    self._state = loaded
            except (OSError, json.JSONDecodeError):
                self._state = {}

    def _save(self) -> None:
        if self.state_path is None:
            return
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(self.state_path.suffix + ".tmp")
        tmp.write_text(json.dumps(self._state, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.state_path)

    @staticmethod
    def _signature(reasons: Sequence[str]) -> str:
        canonical = json.dumps(sorted(reasons), ensure_ascii=False)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]

    def evaluate(self, session_id: str, verdict: StopVerdict) -> LoopDecision:
        if not isinstance(session_id, str) or not session_id.strip():
            raise ValueError("session_id must be a non-empty string")
        if verdict.ok:
            self._state[session_id] = {"consecutive": 0, "last_sig": "", "same_count": 0}
            self._save()
            return LoopDecision(
                action="ALLOW",
                consecutive_blocks=0,
                same_signature_count=0,
                reason_signature="",
                reasons=(),
            )

        sig = self._signature(verdict.reasons)
        prev = self._state.get(session_id, {"consecutive": 0, "last_sig": "", "same_count": 0})
        consecutive = int(prev.get("consecutive", 0)) + 1
        same_count = (int(prev.get("same_count", 0)) + 1) if prev.get("last_sig") == sig else 1
        self._state[session_id] = {"consecutive": consecutive, "last_sig": sig, "same_count": same_count}
        self._save()

        if same_count > self.max_identical_blocks:
            return LoopDecision(
                action="ESCALATE",
                consecutive_blocks=consecutive,
                same_signature_count=same_count,
                reason_signature=sig,
                reasons=verdict.reasons,
                escalate_reason=(
                    f"LOOP_GUARD_STUCK: identical stop-gate failure signature {sig} repeated "
                    f"{same_count} times (limit {self.max_identical_blocks})"
                ),
            )
        if consecutive > self.max_consecutive_blocks:
            return LoopDecision(
                action="ESCALATE",
                consecutive_blocks=consecutive,
                same_signature_count=same_count,
                reason_signature=sig,
                reasons=verdict.reasons,
                escalate_reason=(
                    f"LOOP_GUARD_CAP: stop-gate blocked {consecutive} consecutive turns "
                    f"(limit {self.max_consecutive_blocks})"
                ),
            )
        return LoopDecision(
            action="BLOCK",
            consecutive_blocks=consecutive,
            same_signature_count=same_count,
            reason_signature=sig,
            reasons=verdict.reasons,
        )
