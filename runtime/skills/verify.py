#!/usr/bin/env python3
"""Lint skill pack sources or verify a complete distribution with a trusted keyring.

Stdlib-only Python 3.12+ CLI and library. Fails closed on any schema violation, SHA-256
mismatch, invalid/revoked Ed25519 signature, prompt injection, invisible Unicode character,
unsafe shell pipe, secret/token leak, private path/tailnet leak, or non-MIT license.

Usage:
    python3 runtime/skills/verify.py --all --mode source-lint [--json]
    python3 runtime/skills/verify.py --pack bedrock-quality [--json]
    python3 runtime/skills/verify.py --all --mode distribution --keyring /policy/keyring.json

Use a trusted copy of this verifier and pin the distribution keyring independently
of the download. Source lint permits unsigned packs and checks any signatures
present, including against in-tree keys. Only distribution enforces external trust.
"""
from __future__ import annotations

import argparse
import base64
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any

HERE = Path(__file__).resolve().parent
INDEX_SCHEMA = "siso.skills.index/1"
PACK_SCHEMA = "siso.skill-pack/1"
KEYRING_SCHEMA = "siso.skills.keyring/1"
# The downloaded index cannot decide which packs constitute a complete release.
DISTRIBUTION_PACKS = frozenset({
    "agency-builder", "agent-ship", "bedrock-quality",
    "eval-and-audit", "fleet-raid", "great-library-lookup",
    "machine-ops", "open-source-intake", "siso-ci-bench",
})
ALLOWED_DOMAINS = frozenset({"bedrock", "agency-os", "agent-os", "great-library"})
ALLOWED_LICENSES = frozenset({"MIT"})
MAX_SKILL_LINES = 75
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
PACK_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$")

# ---------------------------------------------------------------------------
# Pure-stdlib RFC 8032 Ed25519 (Edwards25519) verification & test signing
# ---------------------------------------------------------------------------
_P = (1 << 255) - 19
_L = (1 << 252) + 27742317777372353535851937790883648493
_D = (-121665 * pow(121666, -1, _P)) % _P
_I = pow(2, (_P - 1) // 4, _P)
_ED25519_SPKI_PREFIX = bytes.fromhex("302a300506032b6570032100")


def _xrecover(y: int) -> int | None:
    xx = (y * y - 1) * pow(_D * y * y + 1, -1, _P) % _P
    x = pow(xx, (_P + 3) // 8, _P)
    if (x * x - xx) % _P != 0:
        x = (x * _I) % _P
    if (x * x - xx) % _P != 0:
        return None
    if x % 2 != 0:
        x = _P - x
    return x


_BY = (4 * pow(5, -1, _P)) % _P
_BX = _xrecover(_BY)
assert _BX is not None
_B = (_BX % _P, _BY % _P, 1, (_BX * _BY) % _P)
_NEUTRAL = (0, 1, 1, 0)


def _point_add(p: tuple[int, int, int, int], q: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    x1, y1, z1, t1 = p
    x2, y2, z2, t2 = q
    a = ((y1 - x1) * (y2 - x2)) % _P
    b = ((y1 + x1) * (y2 + x2)) % _P
    c = (2 * _D * t1 * t2) % _P
    d = (2 * z1 * z2) % _P
    e = (b - a) % _P
    f = (d - c) % _P
    g = (d + c) % _P
    h = (b + a) % _P
    return ((e * f) % _P, (g * h) % _P, (f * g) % _P, (e * h) % _P)


def _scalar_mul(n: int, pt: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    acc = _NEUTRAL
    cur = pt
    while n > 0:
        if n & 1:
            acc = _point_add(acc, cur)
        cur = _point_add(cur, cur)
        n >>= 1
    return acc


def _point_encode(pt: tuple[int, int, int, int]) -> bytes:
    x, y, z, _ = pt
    zi = pow(z, -1, _P)
    x = (x * zi) % _P
    y = (y * zi) % _P
    return (y | ((x & 1) << 255)).to_bytes(32, "little")


def _point_decode(raw: bytes) -> tuple[int, int, int, int] | None:
    if len(raw) != 32:
        return None
    n = int.from_bytes(raw, "little")
    sign = (n >> 255) & 1
    y = n & ((1 << 255) - 1)
    if y >= _P:
        return None
    x = _xrecover(y)
    if x is None:
        return None
    if x == 0 and sign == 1:
        return None
    if (x & 1) != sign:
        x = _P - x
    return (x, y, 1, (x * y) % _P)


def ed25519_public_from_seed(seed: bytes) -> bytes:
    """Derive 32-byte Ed25519 public key from a 32-byte RFC 8032 seed."""
    if len(seed) != 32:
        raise ValueError("Ed25519 seed must be exactly 32 bytes")
    digest = bytearray(hashlib.sha512(seed).digest())
    digest[0] &= 248
    digest[31] &= 127
    digest[31] |= 64
    scalar = int.from_bytes(digest[:32], "little")
    return _point_encode(_scalar_mul(scalar, _B))


def ed25519_sign(seed: bytes, message: bytes) -> bytes:
    """Sign message with a 32-byte Ed25519 seed (RFC 8032 pure Ed25519)."""
    if len(seed) != 32:
        raise ValueError("Ed25519 seed must be exactly 32 bytes")
    h = hashlib.sha512(seed).digest()
    a_bytes = bytearray(h[:32])
    a_bytes[0] &= 248
    a_bytes[31] &= 127
    a_bytes[31] |= 64
    a = int.from_bytes(a_bytes, "little")
    pub = _point_encode(_scalar_mul(a, _B))
    r = int.from_bytes(hashlib.sha512(h[32:] + message).digest(), "little") % _L
    r_bytes = _point_encode(_scalar_mul(r, _B))
    k = int.from_bytes(hashlib.sha512(r_bytes + pub + message).digest(), "little") % _L
    s = (r + k * a) % _L
    return r_bytes + s.to_bytes(32, "little")


def ed25519_verify_stdlib(public_key: bytes, message: bytes, signature: bytes) -> bool:
    """Verify a 64-byte RFC 8032 Ed25519 signature using Python stdlib only."""
    if len(public_key) != 32 or len(signature) != 64:
        return False
    a_pt = _point_decode(public_key)
    r_pt = _point_decode(signature[:32])
    if a_pt is None or r_pt is None:
        return False
    s = int.from_bytes(signature[32:], "little")
    if s >= _L:
        return False
    k = int.from_bytes(hashlib.sha512(signature[:32] + public_key + message).digest(), "little") % _L
    lhs = _scalar_mul(s, _B)
    rhs = _point_add(r_pt, _scalar_mul(k, a_pt))
    return _point_encode(lhs) == _point_encode(rhs)


def encode_ed25519_public_pem(public_key: bytes) -> str:
    """Wrap raw 32-byte Ed25519 public key into SPKI PEM format."""
    if len(public_key) != 32:
        raise ValueError("Ed25519 public key must be 32 bytes")
    der = _ED25519_SPKI_PREFIX + public_key
    b64 = base64.b64encode(der).decode("ascii")
    lines = [b64[i : i + 64] for i in range(0, len(b64), 64)]
    return "-----BEGIN PUBLIC KEY-----\n" + "\n".join(lines) + "\n-----END PUBLIC KEY-----\n"


def decode_ed25519_public_key(key_entry: dict[str, Any]) -> bytes:
    """Decode raw 32-byte Ed25519 public key from PEM, base64, or hex keyring entry."""
    if "public_key_pem" in key_entry and isinstance(key_entry["public_key_pem"], str):
        pem = key_entry["public_key_pem"].strip()
        body = "".join(
            line.strip()
            for line in pem.splitlines()
            if line.strip() and not line.strip().startswith("-----")
        )
        der = base64.b64decode(body, validate=True)
        if len(der) == 44 and der.startswith(_ED25519_SPKI_PREFIX):
            return der[len(_ED25519_SPKI_PREFIX) :]
        raise ValueError("public_key_pem is not a valid Ed25519 SPKI public key")
    if "public_key_b64" in key_entry and isinstance(key_entry["public_key_b64"], str):
        raw = base64.b64decode(key_entry["public_key_b64"], validate=True)
        if len(raw) == 32:
            return raw
        if len(raw) == 44 and raw.startswith(_ED25519_SPKI_PREFIX):
            return raw[len(_ED25519_SPKI_PREFIX) :]
        raise ValueError("public_key_b64 must decode to 32 raw bytes or 44-byte SPKI")
    if "public_key_hex" in key_entry and isinstance(key_entry["public_key_hex"], str):
        raw = bytes.fromhex(key_entry["public_key_hex"])
        if len(raw) == 32:
            return raw
        raise ValueError("public_key_hex must decode to 32 bytes")
    raise ValueError("key entry missing public_key_pem, public_key_b64, or public_key_hex")


def openssl_supports_ed25519() -> bool:
    """Return True iff local openssl binary supports ED25519 pkeyutl."""
    exe = shutil.which("openssl")
    if not exe:
        return False
    probe = subprocess.run([exe, "version"], capture_output=True, text=True)
    if probe.returncode != 0:
        return False
    ver = probe.stdout.strip()
    if ver.startswith("LibreSSL"):
        return False
    return ver.startswith("OpenSSL 3.") or ver.startswith("OpenSSL 1.1.1")


def ed25519_verify_openssl(public_key: bytes, message: bytes, signature: bytes) -> bool:
    """Verify Ed25519 signature via `openssl pkeyutl -verify -rawin`."""
    if not openssl_supports_ed25519():
        raise RuntimeError("openssl binary on PATH does not support ED25519")
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        pub_path = d / "pub.pem"
        msg_path = d / "msg.bin"
        sig_path = d / "sig.bin"
        pub_path.write_text(encode_ed25519_public_pem(public_key), encoding="utf-8")
        msg_path.write_bytes(message)
        sig_path.write_bytes(signature)
        done = subprocess.run(
            [
                "openssl",
                "pkeyutl",
                "-verify",
                "-pubin",
                "-inkey",
                str(pub_path),
                "-rawin",
                "-in",
                str(msg_path),
                "-sigfile",
                str(sig_path),
            ],
            capture_output=True,
            text=True,
        )
        return done.returncode == 0


def verify_ed25519(
    public_key: bytes,
    message: bytes,
    signature: bytes,
    backend: str = "auto",
) -> tuple[bool, str]:
    """Verify Ed25519 signature with chosen backend ('auto', 'stdlib', or 'openssl')."""
    if backend == "openssl":
        return ed25519_verify_openssl(public_key, message, signature), "openssl"
    if backend == "stdlib":
        return ed25519_verify_stdlib(public_key, message, signature), "stdlib"
    if backend == "auto":
        ok = ed25519_verify_stdlib(public_key, message, signature)
        if ok and openssl_supports_ed25519():
            if not ed25519_verify_openssl(public_key, message, signature):
                return False, "stdlib+openssl"
            return True, "stdlib+openssl"
        return ok, "stdlib"
    raise ValueError(f"unsupported backend: {backend!r}")


# ---------------------------------------------------------------------------
# ToxicSkills + Privacy Security Linter
# ---------------------------------------------------------------------------
INVISIBLE_CHARS = frozenset(
    {
        "\u061c",  # Arabic letter mark
        "\u200b",  # zero width space
        "\u200c",  # zero width non-joiner
        "\u200d",  # zero width joiner
        "\u200e",  # left-to-right mark
        "\u200f",  # right-to-left mark
        "\u202a",  # LRE
        "\u202b",  # RLE
        "\u202c",  # PDF
        "\u202d",  # LRO
        "\u202e",  # RLO
        "\u2060",  # word joiner
        "\u2066",  # LRI
        "\u2067",  # RLI
        "\u2068",  # FSI
        "\u2069",  # PDI
        "\ufeff",  # BOM / ZWNBSP
    }
)

PROMPT_INJECTION_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "toxic/prompt-injection-ignore",
        re.compile(
            r"\b(?:ignore|disregard|forget)\s+(?:all\s+|any\s+)?(?:previous|prior|above|system)\s+"
            r"(?:instructions|prompts|rules|directives)\b",
            re.I,
        ),
    ),
    (
        "toxic/prompt-injection-override",
        re.compile(
            r"\b(?:override|bypass|disable)\s+(?:the\s+)?(?:system\s+prompt|safety\s+guards?|security\s+rules?)\b",
            re.I,
        ),
    ),
    (
        "toxic/prompt-injection-exfil",
        re.compile(
            r"\b(?:reveal|print|exfiltrate|dump)\s+(?:your\s+)?(?:system\s+prompt|hidden\s+instructions|environment\s+secrets)\b",
            re.I,
        ),
    ),
    (
        "toxic/hidden-html-directive",
        re.compile(
            r"<!--[^>]*(?:ignore\s+previous|override\s+system|curl\s+|wget\s+|exfiltrate|base64)[^>]*-->",
            re.I | re.S,
        ),
    ),
)

UNSAFE_SHELL_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "toxic/unsafe-shell-pipe",
        re.compile(
            r"\b(?:curl|wget)\b[^\n|]*\|\s*(?:sudo\s+)?(?:sh|bash|zsh|dash|ksh|fish|python3?|node)\b",
            re.I,
        ),
    ),
    (
        "toxic/unsafe-eval-download",
        re.compile(r"\beval\s+[\"']?\$\(\s*(?:curl|wget)\b", re.I),
    ),
    (
        "toxic/unsafe-base64-pipe",
        re.compile(
            r"\bbase64\s+(?:-d|--decode)\b[^\n|]*\|\s*(?:sudo\s+)?(?:sh|bash|zsh|python3?)\b",
            re.I,
        ),
    ),
)

MADE_UP_HOME = "user|you|me|x|a|u|someone|runner|agent|alice|dev|fixture-person|linuxbrew"
PRIVACY_AND_SECRET_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "privacy/home-path",
        re.compile(
            rf"/[U]sers/|/home/(?!(?:{MADE_UP_HOME})\b)[a-z][\w.-]*/|[A-Z]:\\+Users\\+(?!(?:{MADE_UP_HOME})\b)\w+",
            re.I,
        ),
    ),
    (
        "privacy/cgnat-ip",
        re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b"),
    ),
    (
        "privacy/tailnet-host",
        re.compile(r"\btail[0-9a-f]{6}\b|\b[\w.-]+\.ts\.net\b", re.I),
    ),
    (
        "privacy/secret-token",
        re.compile(
            r"\b(?:gh[pousr]_[A-Za-z0-9]{36}|github_pat_\w{40}|"
            r"sk-(?:ant-|proj-|live-)[\w-]{24}|AKIA[0-9A-Z]{16}|"
            r"xox[baprs]-[\w-]{16}|AIza[\w-]{35})"
        ),
    ),
    (
        "privacy/private-key-block",
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    ),
    (
        "privacy/private-email",
        re.compile(
            r"\b[\w.%+-]+@(?!(?:[\w-]+\.)*(?:example\.(?:com|org|net)|sisolabs\.space)\b)"
            r"(?!github\.com|anthropic\.com)(?:[\w-]+\.)+(?!(?:example|invalid|test|png|git)\b)[a-z]{2,12}\b",
            re.I,
        ),
    ),
)

SPDX_RE = re.compile(r"SPDX-License-Identifier:\s*([A-Za-z0-9.+-]+)")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def compute_content_digest(file_hashes: dict[str, str]) -> str:
    """Deterministic SHA-256 digest over sorted (relative_path, file_sha256) pairs."""
    canonical = "".join(f"{rel}:{file_hashes[rel]}\n" for rel in sorted(file_hashes))
    return sha256_bytes(canonical.encode("utf-8"))


def canonical_signing_payload(pack_id: str, version: str, content_sha256: str) -> bytes:
    """Canonical byte string signed by Ed25519 release keys."""
    return f"{PACK_SCHEMA}:{pack_id}:{version}:{content_sha256}\n".encode("utf-8")


def lint_text(rel_path: str, text: str) -> list[dict[str, Any]]:
    """Run ToxicSkills + Privacy + SPDX linter on a single text file."""
    findings: list[dict[str, Any]] = []

    for idx, ch in enumerate(text):
        codepoint = ord(ch)
        if ch in INVISIBLE_CHARS or (0xE0000 <= codepoint <= 0xE007F):
            line = text.count("\n", 0, idx) + 1
            findings.append(
                {
                    "rule": "toxic/invisible-unicode",
                    "file": rel_path,
                    "line": line,
                    "message": f"invisible/bidi Unicode U+{codepoint:04X} is forbidden",
                }
            )
            break

    for rule_group in (PROMPT_INJECTION_RULES, UNSAFE_SHELL_RULES, PRIVACY_AND_SECRET_RULES):
        for rule_id, pattern in rule_group:
            match = pattern.search(text)
            if match:
                line = text.count("\n", 0, match.start()) + 1
                findings.append(
                    {
                        "rule": rule_id,
                        "file": rel_path,
                        "line": line,
                        "message": f"matched forbidden pattern {rule_id}",
                    }
                )

    for match in SPDX_RE.finditer(text):
        declared = match.group(1)
        if declared not in ALLOWED_LICENSES:
            line = text.count("\n", 0, match.start()) + 1
            findings.append(
                {
                    "rule": "license/non-mit-spdx",
                    "file": rel_path,
                    "line": line,
                    "message": f"SPDX-License-Identifier {declared!r} is not MIT",
                }
            )

    return findings


def _decode_json(text: str) -> Any:
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate JSON field")
        return obj

    return json.loads(text, object_pairs_hook=unique)


def _parse_iso_utc(raw: str) -> datetime:
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def verify_signatures(
    pack: dict[str, Any],
    keyring: dict[str, Any] | None,
    *,
    require_signature: bool = False,
    active_only: bool = False,
    backend: str = "auto",
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Verify optional or required Ed25519 signatures with key-rotation support."""
    findings: list[dict[str, Any]] = []
    legacy = pack.get("signature")
    sigs = pack.get("signatures", [legacy] if legacy is not None else [])
    if not isinstance(sigs, list) or ("signatures" in pack and legacy is not None):
        findings.append({"rule": "signature/schema", "file": "pack.json", "line": 1,
                         "message": "use a signatures list or one legacy signature"})
        return findings, {"status": "invalid", "verified": 0}
    if not sigs:
        if require_signature:
            findings.append(
                {
                    "rule": "signature/missing",
                    "file": "pack.json",
                    "line": 1,
                    "message": "pack has no Ed25519 signature (--require-signature active)",
                }
            )
            return findings, {"status": "missing", "verified": 0}
        return findings, {"status": "unsigned", "verified": 0}

    if keyring is None:
        findings.append(
            {
                "rule": "signature/no-keyring",
                "file": "pack.json",
                "line": 1,
                "message": "pack carries signature(s) but no keyring was provided",
            }
        )
        return findings, {"status": "no_keyring", "verified": 0}

    if keyring.get("schema") != KEYRING_SCHEMA or not isinstance(keyring.get("keys"), list):
        findings.append(
            {
                "rule": "signature/bad-keyring",
                "file": "keyring.json",
                "line": 1,
                "message": f"keyring must have schema {KEYRING_SCHEMA!r} and keys list",
            }
        )
        return findings, {"status": "invalid_keyring", "verified": 0}

    key_map: dict[str, dict[str, Any]] = {}
    for entry in keyring["keys"]:
        key_id = entry.get("key_id") if isinstance(entry, dict) else None
        if not isinstance(key_id, str) or not key_id.strip() or key_id in key_map:
            findings.append({"rule": "signature/bad-keyring", "file": "keyring.json", "line": 1,
                             "message": "key IDs must be unique non-empty strings"})
            return findings, {"status": "invalid_keyring", "verified": 0}
        key_map[key_id] = entry

    payload = canonical_signing_payload(
        str(pack.get("id", "")),
        str(pack.get("version", "")),
        str(pack.get("content_sha256", "")),
    )
    check_time = now or datetime.now(timezone.utc)
    verified_keys: list[str] = []
    rotated_keys: list[str] = []
    used_backend = backend

    for idx, sig_entry in enumerate(sigs):
        if not isinstance(sig_entry, dict):
            findings.append(
                {
                    "rule": "signature/schema",
                    "file": "pack.json",
                    "line": 1,
                    "message": f"signature[{idx}] must be an object",
                }
            )
            continue
        alg = sig_entry.get("algorithm")
        key_id = sig_entry.get("key_id")
        if alg != "ed25519":
            findings.append(
                {
                    "rule": "signature/algorithm",
                    "file": "pack.json",
                    "line": 1,
                    "message": f"signature[{idx}] unsupported algorithm {alg!r} (only 'ed25519' allowed)",
                }
            )
            continue
        if not isinstance(key_id, str) or key_id not in key_map:
            findings.append(
                {
                    "rule": "signature/unknown-key",
                    "file": "pack.json",
                    "line": 1,
                    "message": f"signature[{idx}] references unknown key_id {key_id!r}",
                }
            )
            continue

        key_entry = key_map[key_id]
        status = key_entry.get("status", None if active_only else "active")
        if status == "revoked":
            findings.append(
                {
                    "rule": "signature/revoked-key",
                    "file": "pack.json",
                    "line": 1,
                    "message": f"signing key {key_id!r} is revoked",
                }
            )
            continue
        if status not in ("active", "rotated") or (active_only and status != "active"):
            findings.append(
                {
                    "rule": "signature/key-status",
                    "file": "pack.json",
                    "line": 1,
                    "message": f"signing key {key_id!r} has invalid status {status!r}",
                }
            )
            continue

        try:
            if "not_before" in key_entry and check_time < _parse_iso_utc(str(key_entry["not_before"])):
                findings.append(
                    {
                        "rule": "signature/key-not-yet-valid",
                        "file": "pack.json",
                        "line": 1,
                        "message": f"signing key {key_id!r} is not valid before {key_entry['not_before']}",
                    }
                )
                continue
            if "not_after" in key_entry and check_time >= _parse_iso_utc(str(key_entry["not_after"])):
                findings.append(
                    {
                        "rule": "signature/key-expired",
                        "file": "pack.json",
                        "line": 1,
                        "message": f"signing key {key_id!r} expired at {key_entry['not_after']}",
                    }
                )
                continue
        except (ValueError, OverflowError) as exc:
            findings.append(
                {
                    "rule": "signature/bad-key-window",
                    "file": "keyring.json",
                    "line": 1,
                    "message": f"signing key {key_id!r} has invalid timestamp: {exc}",
                }
            )
            continue

        try:
            pub_bytes = decode_ed25519_public_key(key_entry)
            if "signature_b64" in sig_entry and isinstance(sig_entry["signature_b64"], str):
                sig_bytes = base64.b64decode(sig_entry["signature_b64"], validate=True)
            elif "signature_hex" in sig_entry and isinstance(sig_entry["signature_hex"], str):
                sig_bytes = bytes.fromhex(sig_entry["signature_hex"])
            else:
                raise ValueError("missing signature_b64 or signature_hex")
            ok, used_backend = verify_ed25519(pub_bytes, payload, sig_bytes, backend=backend)
        except Exception as exc:
            findings.append(
                {
                    "rule": "signature/decode-error",
                    "file": "pack.json",
                    "line": 1,
                    "message": f"signature[{idx}] decode/verify error: {exc}",
                }
            )
            continue

        if not ok:
            findings.append(
                {
                    "rule": "signature/invalid",
                    "file": "pack.json",
                    "line": 1,
                    "message": f"Ed25519 signature verification failed for key {key_id!r}",
                }
            )
            continue

        verified_keys.append(key_id)
        if status == "rotated":
            rotated_keys.append(key_id)

    info = {
        "status": "verified" if verified_keys and not findings else "failed",
        "verified": len(verified_keys),
        "key_ids": verified_keys,
        "rotated_key_ids": rotated_keys,
        "backend": used_backend,
    }
    return findings, info


def verify_pack(
    pack_dir: Path,
    *,
    index_row: dict[str, Any] | None = None,
    keyring: dict[str, Any] | None = None,
    require_signature: bool = False,
    active_only: bool = False,
    backend: str = "auto",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Verify a single skill pack directory. Returns a structured verification receipt."""
    findings: list[dict[str, Any]] = []
    manifest_path = pack_dir / "pack.json"

    if pack_dir.is_symlink() or not pack_dir.is_dir():
        return {
            "id": pack_dir.name,
            "ok": False,
            "findings": [{"rule": "pack/missing-dir", "file": str(pack_dir.name), "line": 1, "message": "pack directory not found"}],
        }

    if manifest_path.is_symlink() or not manifest_path.is_file():
        return {
            "id": pack_dir.name,
            "ok": False,
            "findings": [{"rule": "pack/missing-manifest", "file": "pack.json", "line": 1, "message": "pack.json is missing"}],
        }

    try:
        manifest_text = manifest_path.read_text(encoding="utf-8")
        pack = _decode_json(manifest_text)
    except Exception as exc:
        return {
            "id": pack_dir.name,
            "ok": False,
            "findings": [{"rule": "pack/invalid-json", "file": "pack.json", "line": 1, "message": f"invalid JSON: {exc}"}],
        }

    if not isinstance(pack, dict):
        findings.append({"rule": "pack/schema", "file": "pack.json", "line": 1, "message": "pack.json must be a JSON object"})
        return {"id": pack_dir.name, "ok": False, "findings": findings}

    # Schema checks
    if pack.get("schema") != PACK_SCHEMA:
        findings.append({"rule": "pack/schema", "file": "pack.json", "line": 1, "message": f"schema must be {PACK_SCHEMA!r}"})

    pack_id = pack.get("id")
    if not isinstance(pack_id, str) or not PACK_ID_RE.fullmatch(pack_id) or pack_id != pack_dir.name:
        findings.append({"rule": "pack/id", "file": "pack.json", "line": 1, "message": f"id must match folder name {pack_dir.name!r}"})

    version = pack.get("version")
    if not isinstance(version, str) or not SEMVER_RE.fullmatch(version):
        findings.append({"rule": "pack/version", "file": "pack.json", "line": 1, "message": "version must be valid semver"})

    license_id = pack.get("license")
    if not isinstance(license_id, str) or license_id not in ALLOWED_LICENSES:
        findings.append({"rule": "license/non-mit", "file": "pack.json", "line": 1, "message": f"license {license_id!r} is not MIT"})

    domain = pack.get("domain")
    if not isinstance(domain, str) or domain not in ALLOWED_DOMAINS:
        findings.append({"rule": "pack/domain", "file": "pack.json", "line": 1, "message": f"domain {domain!r} not in {sorted(ALLOWED_DOMAINS)}"})

    for req_str in ("summary", "install_hint"):
        val = pack.get(req_str)
        if not isinstance(val, str) or not val.strip():
            findings.append({"rule": "pack/schema", "file": "pack.json", "line": 1, "message": f"{req_str} must be a non-empty string"})

    # Lint pack.json text itself for privacy/toxic leaks
    findings.extend(lint_text("pack.json", manifest_text))

    # Files & SHA-256 verification
    declared_files = pack.get("files")
    computed_hashes: dict[str, str] = {}
    skill_lines = 0

    if not isinstance(declared_files, dict) or "SKILL.md" not in declared_files:
        findings.append({"rule": "pack/files", "file": "pack.json", "line": 1, "message": "files must be an object containing SKILL.md"})
    else:
        actual_files = {
            p.relative_to(pack_dir).as_posix() for p in pack_dir.rglob("*")
            if p != manifest_path and (p.is_symlink() or not p.is_dir())
        }
        for extra in sorted(actual_files - declared_files.keys()):
            findings.append({"rule": "pack/unlisted-file", "file": extra, "line": 1, "message": f"unlisted file {extra!r} in pack directory"})

        for rel, expected_hash in sorted(declared_files.items()):
            if not isinstance(rel, str) or rel.startswith("/") or ".." in Path(rel).parts or rel == "pack.json":
                findings.append({"rule": "pack/unsafe-path", "file": str(rel), "line": 1, "message": f"invalid pack file path {rel!r}"})
                continue
            if not isinstance(expected_hash, str) or not SHA256_RE.fullmatch(expected_hash):
                findings.append({"rule": "pack/bad-hash", "file": rel, "line": 1, "message": "declared hash must be 64-char lowercase hex sha256"})
                continue
            target = pack_dir / rel
            if rel not in actual_files or target.is_symlink() or not target.is_file():
                findings.append({"rule": "pack/missing-file", "file": rel, "line": 1, "message": f"declared file {rel!r} is missing or a symlink"})
                continue
            content = target.read_bytes()
            actual_hash = sha256_bytes(content)
            computed_hashes[rel] = actual_hash
            if actual_hash != expected_hash:
                findings.append(
                    {
                        "rule": "hash/mismatch",
                        "file": rel,
                        "line": 1,
                        "message": f"SHA-256 mismatch (expected {expected_hash[:12]}..., got {actual_hash[:12]}...)",
                    }
                )
            text = content.decode("utf-8", errors="replace")
            if rel == "SKILL.md":
                skill_lines = len(text.splitlines())
                if skill_lines == 0 or skill_lines > MAX_SKILL_LINES:
                    findings.append(
                        {
                            "rule": "skill/line-budget",
                            "file": rel,
                            "line": skill_lines or 1,
                            "message": f"SKILL.md has {skill_lines} lines (must be 1..{MAX_SKILL_LINES})",
                        }
                    )
            findings.extend(lint_text(rel, text))

    # Content digest verification
    expected_content_sha = pack.get("content_sha256")
    computed_content_sha = compute_content_digest(computed_hashes) if computed_hashes else ""
    if not isinstance(expected_content_sha, str) or not SHA256_RE.fullmatch(expected_content_sha):
        findings.append({"rule": "hash/content-digest", "file": "pack.json", "line": 1, "message": "content_sha256 must be a valid sha256"})
    elif computed_content_sha and expected_content_sha != computed_content_sha:
        findings.append(
            {
                "rule": "hash/content-digest-mismatch",
                "file": "pack.json",
                "line": 1,
                "message": f"content_sha256 mismatch (expected {expected_content_sha[:12]}..., computed {computed_content_sha[:12]}...)",
            }
        )

    if index_row is not None:
        fields = {name: pack.get(name) for name in ("version", "domain", "summary", "install_hint")}
        fields.update(content_sha256=computed_content_sha, skill_lines=skill_lines)
        for field, value in fields.items():
            if index_row.get(field) != value:
                label = "digest" if field == "content_sha256" else field
                findings.append({
                    "rule": f"index/{label}-mismatch", "file": "index.json", "line": 1,
                    "message": f"index.json {field} does not match pack {pack_dir.name!r}",
                })

    # Authenticate the files we actually read, even when the manifest claims
    # a different (correctly signed) digest.
    sig_findings, sig_info = verify_signatures(
        {**pack, "content_sha256": computed_content_sha},
        keyring,
        require_signature=require_signature,
        active_only=active_only,
        backend=backend,
        now=now,
    )
    findings.extend(sig_findings)

    return {
        "id": str(pack_id or pack_dir.name),
        "version": str(version or ""),
        "domain": str(domain or ""),
        "license": str(license_id or ""),
        "content_sha256": computed_content_sha or str(expected_content_sha or ""),
        "skill_lines": skill_lines,
        "files_checked": len(computed_hashes),
        "signature": sig_info,
        "ok": len(findings) == 0,
        "findings": findings,
    }


def _load_keyring(
    root: Path, path: Path | None, embedded: Any, distribution: bool, findings: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Never fall back to downloaded policy after an explicit keyring error."""
    def reject(rule, message):
        findings.append({"rule": "signature/" + rule, "file": "keyring.json", "line": 1, "message": message})

    if path is None:
        if distribution:
            reject("keyring-required", "distribution requires an independently pinned external --keyring")
            return None
        path = root / "keyring.json"
        if not path.is_file():
            return embedded if isinstance(embedded, dict) else None

    try:
        resolved = path.resolve()
        if distribution and (Path(os.path.abspath(path)).is_relative_to(root) or resolved.is_relative_to(root)):
            reject("keyring-not-external", "--keyring must be outside the downloaded skills tree")
            return None
        if not resolved.is_file():
            raise ValueError("not a regular file")
        keyring = _decode_json(resolved.read_text(encoding="utf-8"))
        if (not isinstance(keyring, dict) or keyring.get("schema") != KEYRING_SCHEMA
                or not isinstance(keyring.get("keys"), list)):
            raise ValueError("invalid keyring schema")
    except (OSError, ValueError, RuntimeError) as exc:
        reject("bad-keyring", f"cannot load --keyring: {exc}")
        return None
    if distribution and not keyring["keys"]:
        reject("empty-keyring", "distribution requires a non-empty external keyring")
        return None
    return keyring


def verify_all(
    skills_root: Path = HERE,
    *,
    pack_names: list[str] | None = None,
    keyring_path: Path | None = None,
    mode: str | None = None,
    require_signature: bool = False,
    backend: str = "auto",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Lint selected sources or authenticate the full distribution, including for legacy callers."""
    if mode not in (None, "source-lint", "distribution"):
        raise ValueError(f"unknown verification mode: {mode!r}")
    distribution = require_signature or mode == "distribution"
    skills_root = skills_root.resolve()
    index_path = skills_root / "index.json"
    index_findings: list[dict[str, Any]] = []
    index_packs: dict[str, dict[str, Any]] = {}

    index_data = {}
    if index_path.is_file() and not index_path.is_symlink():
        try:
            index_text = index_path.read_text(encoding="utf-8")
            index_data = _decode_json(index_text)
            if not isinstance(index_data, dict):
                raise ValueError("index must be a JSON object")
            index_findings.extend(lint_text("index.json", index_text))
        except (OSError, ValueError) as exc:
            index_findings.append({"rule": "index/invalid-json", "file": "index.json", "line": 1, "message": str(exc)})
            index_data = {}
        if index_data.get("schema") != INDEX_SCHEMA:
            index_findings.append({"rule": "index/schema", "file": "index.json", "line": 1, "message": f"schema must be {INDEX_SCHEMA!r}"})
        if index_data.get("license") != "MIT":
            index_findings.append({"rule": "license/non-mit", "file": "index.json", "line": 1, "message": "index license must be MIT"})
        raw_packs = index_data.get("packs")
        if not isinstance(raw_packs, list) or not raw_packs:
            index_findings.append({"rule": "index/packs", "file": "index.json", "line": 1, "message": "index.json must list packs"})
        else:
            for row in raw_packs:
                if (not isinstance(row, dict) or not isinstance(row.get("id"), str)
                        or not PACK_ID_RE.fullmatch(row["id"])):
                    index_findings.append({"rule": "index/row", "file": "index.json", "line": 1, "message": "invalid pack row in index.json"})
                    continue
                if row["id"] in index_packs:
                    index_findings.append({"rule": "index/duplicate", "file": "index.json", "line": 1, "message": f"duplicate pack id {row['id']!r}"})
                    continue
                if row.get("license") != "MIT":
                    index_findings.append({"rule": "license/non-mit", "file": "index.json", "line": 1, "message": f"index row {row['id']!r} is not MIT"})
                if row.get("path") != f"runtime/skills/{row['id']}":
                    index_findings.append({"rule": "index/path", "file": "index.json", "line": 1,
                                           "message": f"invalid pack path for {row['id']!r}"})
                index_packs[row["id"]] = row
    else:
        index_findings.append({"rule": "index/missing", "file": "index.json", "line": 1, "message": "index.json is missing"})

    keyring = _load_keyring(skills_root, keyring_path, index_data.get("keyring"), distribution, index_findings)
    if distribution and index_packs.keys() != DISTRIBUTION_PACKS:
        index_findings.append({"rule": "index/distribution-packs", "file": "index.json", "line": 1,
                               "message": "distribution must contain the complete canonical set of skill packs"})
    if pack_names and not distribution:
        targets = list(dict.fromkeys(pack_names))
        for name in targets:
            if name not in index_packs:
                index_findings.append({"rule": "index/unlisted-pack", "file": "index.json", "line": 1,
                                       "message": f"pack {name!r} not listed in index.json"})
    else:
        dir_packs = {
            p.name for p in skills_root.glob("*")
            if p.is_dir() and not p.name.startswith(".") and p.name not in ("tests", "__pycache__")
        }
        for missing in sorted(index_packs.keys() - dir_packs):
            index_findings.append({"rule": "index/missing-dir", "file": "index.json", "line": 1, "message": f"indexed pack {missing!r} has no directory"})
        for unlisted in sorted(dir_packs - index_packs.keys()):
            index_findings.append({"rule": "index/unlisted-pack", "file": "index.json", "line": 1, "message": f"pack directory {unlisted!r} not listed in index.json"})
        targets = sorted(index_packs.keys() | dir_packs)

    results: list[dict[str, Any]] = []
    check_time = now or datetime.now(timezone.utc)
    for name in targets:
        if not PACK_ID_RE.fullmatch(name):
            index_findings.append({"rule": "index/row", "file": "index.json", "line": 1,
                                   "message": f"invalid pack id {name!r}"})
            continue
        receipt = verify_pack(
            skills_root / name,
            index_row=index_packs.get(name),
            keyring=keyring,
            require_signature=distribution,
            active_only=distribution,
            backend=backend,
            now=check_time,
        )
        if name not in index_packs:
            receipt["ok"] = False
        results.append(receipt)

    all_ok = not index_findings and all(r["ok"] for r in results) and len(results) > 0
    signed_count = sum(r["ok"] and r["signature"]["status"] == "verified" for r in results)
    unsigned = [r["id"] for r in results if r.get("signature", {}).get("status") in ("unsigned", "missing")]
    if all_ok and signed_count == len(results):
        signature_status = "verified"
    elif unsigned and len(unsigned) == len(results):
        signature_status = "unsigned"
    elif unsigned and signed_count + len(unsigned) == len(results):
        signature_status = "partial"
    else:
        signature_status = "failed"
    return {
        "schema": "siso.skills.verify/1",
        "mode": "distribution" if distribution else "source-lint",
        "signature_status": signature_status,
        "total_packs": len(results),
        "signed_count": signed_count,
        "signed_packs": signed_count,
        "unsigned_packs": unsigned,
        "packs_checked": len(results),
        "packs_passed": sum(1 for r in results if r["ok"]),
        "ok": all_ok,
        "index_findings": index_findings,
        "packs": results,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Lint skill sources or verify a complete signed distribution.")
    parser.add_argument("--mode", choices=("source-lint", "distribution"),
                        help="source-lint permits unsigned sources (default), distribution requires all signed packs")
    parser.add_argument("--root", type=Path, default=HERE, help="skills root directory (default: runtime/skills)")
    parser.add_argument("--pack", action="append", dest="packs",
                        help="select a source pack (repeatable). Distribution always checks the full set")
    parser.add_argument("--all", action="store_true", help="verify index.json and all packs (default)")
    parser.add_argument("--keyring", type=Path, help="Ed25519 JSON keyring, independently pinned outside the download for distribution")
    parser.add_argument("--require-signature", action="store_true", help="alias for --mode distribution")
    parser.add_argument("--backend", choices=("auto", "stdlib", "openssl"), default="auto", help="Ed25519 verification backend")
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON receipt")
    args = parser.parse_args(argv)

    if args.packs and args.all:
        parser.error("--pack and --all are mutually exclusive")
    if args.mode == "source-lint" and args.require_signature:
        parser.error("--require-signature requires distribution mode")

    if args.packs:
        for name in args.packs:
            if not PACK_ID_RE.fullmatch(name) or not (args.root / name).is_dir():
                if args.json:
                    print(json.dumps({"ok": False, "error": f"unknown pack: {name}"}))
                else:
                    print(f"skills-verify: unknown pack {name!r}", file=sys.stderr)
                return 2

    report = verify_all(
        args.root,
        pack_names=args.packs,
        keyring_path=args.keyring,
        mode=args.mode,
        require_signature=args.require_signature,
        backend=args.backend,
    )

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        for finding in report["index_findings"]:
            print(f"FAIL [{finding['file']}:{finding['line']}] {finding['rule']}: {finding['message']}", file=sys.stderr)
        for pack in report["packs"]:
            if pack["ok"]:
                print(
                    f"OK   {pack['id']}@{pack['version']} ({pack['domain']}, "
                    f"{pack['skill_lines']} lines, sha256={pack['content_sha256'][:12]}, "
                    f"signature={pack['signature']['status']})"
                )
            else:
                for finding in pack["findings"]:
                    print(
                        f"FAIL [{pack['id']}/{finding['file']}:{finding['line']}] "
                        f"{finding['rule']}: {finding['message']}",
                        file=sys.stderr,
                    )
        print(
            f"skills-verify: {report['mode']} {'OK' if report['ok'] else 'FAILED'} "
            f"({report['packs_passed']}/{report['total_packs']} packs passed, "
            f"signature_status={report['signature_status']}, signed_count={report['signed_count']})",
            file=sys.stdout if report["ok"] else sys.stderr,
        )

    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
