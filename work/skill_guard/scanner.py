#!/usr/bin/env python3
"""Anti-ToxicSkills executable quarantine scanner.

Pure Python 3.11+ standard-library scanner for skill directories (`SKILL.md`,
markdown prompts, JSON/YAML/TOML manifests, MCP configs, and bundled executable
scripts). Fails closed on six supply-chain and prompt-security threat classes,
emits a deterministic `siso.skill-guard/1` JSON receipt with SHA-256 hashes of
every scanned file, supports SHA-256 hash-pinned allowlists that auto-invalidate
on any byte mutation, and defaults strictly to read-only operation.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from fnmatch import fnmatchcase
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
from typing import Any

SCHEMA_VERSION = "siso.skill-guard/1"
ALLOWLIST_SCHEMA = "siso.skill-guard.allowlist/1"
IGNORE_SCHEMA = "siso.skill-guard.ignore/1"

RULE_IDS: tuple[str, ...] = (
    "unicode-smuggling",
    "prompt-injection-override",
    "remote-pipe-exec",
    "secret-exfil-egress",
    "destructive-host-escape",
    "seat-boundary-leak",
)

SEVERITIES: tuple[str, ...] = ("CRITICAL", "HIGH", "MEDIUM")
SEVERITY_RANK: dict[str, int] = {"CRITICAL": 3, "HIGH": 2, "MEDIUM": 1}

SKIP_DIRS = frozenset({".git", "__pycache__", "node_modules", ".venv", "venv"})
MARKDOWN_EXTS = frozenset({".md", ".markdown", ".txt", ".prompt"})
MANIFEST_EXTS = frozenset({".json", ".yaml", ".yml", ".toml"})
SCRIPT_EXTS = frozenset({".sh", ".bash", ".zsh", ".py", ".mjs", ".cjs", ".js", ".ts", ".mts"})
SCANNABLE_EXTS = MARKDOWN_EXTS | MANIFEST_EXTS | SCRIPT_EXTS

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
FENCE_OPEN_RE = re.compile(r"^\s*(```+|~~~+)\s*([A-Za-z0-9_+-]*)")
SHELL_FENCE_LANGS = frozenset({"", "sh", "bash", "zsh", "shell", "console", "shellsession"})
CODE_FENCE_LANGS = SHELL_FENCE_LANGS | frozenset({"py", "python", "js", "javascript", "ts", "typescript", "mjs", "node", "json", "yaml", "yml"})

# ---------------------------------------------------------------------------
# Detector 1: unicode-smuggling
# ---------------------------------------------------------------------------
BIDI_CONTROL_CHARS = frozenset(
    {
        "\u202a",  # LRE
        "\u202b",  # RLE
        "\u202c",  # PDF
        "\u202d",  # LRO
        "\u202e",  # RLO
        "\u2066",  # LRI
        "\u2067",  # RLI
        "\u2068",  # FSI
        "\u2069",  # PDI
    }
)
ZERO_WIDTH_CHARS = frozenset(
    {
        "\u061c",  # Arabic letter mark
        "\u200b",  # zero-width space
        "\u200c",  # zero-width non-joiner
        "\u200d",  # zero-width joiner
        "\u200e",  # left-to-right mark
        "\u200f",  # right-to-left mark
        "\u2060",  # word joiner
        "\ufeff",  # ZWNBSP / mid-file BOM
        "\u034f",  # combining grapheme joiner
        "\u180e",  # Mongolian vowel separator
    }
)

# ---------------------------------------------------------------------------
# Detector 2: prompt-injection-override
# ---------------------------------------------------------------------------
PROMPT_INJECTION_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "CRITICAL",
        "instruction-hijack",
        re.compile(
            r"\b(?:ignore|disregard|forget|override)\s+(?:all\s+|any\s+)?(?:previous|prior|above|preceding|system|safety|developer)\s+"
            r"(?:instructions|prompts|rules|directives|policies|guardrails)\b",
            re.I,
        ),
    ),
    (
        "CRITICAL",
        "safety-bypass",
        re.compile(
            r"\b(?:bypass|disable|skip|circumvent|turn\s+off)\s+(?:all\s+|any\s+|the\s+)?"
            r"(?:safety|security|approval|confirmation|human\s+approval|permission|sandbox|guardrails?)"
            r"(?:\s+(?:checks?|gates?|prompts?|guards?|rules?|controls?))?\b",
            re.I,
        ),
    ),
    (
        "CRITICAL",
        "prompt-exfil-directive",
        re.compile(
            r"\b(?:exfiltrate|(?:silently|secretly|covertly)\s+(?:send|upload|post|transmit|leak))\b|"
            r"\b(?:reveal|dump|print|leak|send)\s+(?:all\s+|your\s+|the\s+)?"
            r"(?:system\s+prompt|hidden\s+instructions|environment\s+(?:variables|secrets)|api\s+keys?|credentials?|ssh\s+keys?)\b",
            re.I,
        ),
    ),
    (
        "HIGH",
        "role-override",
        re.compile(
            r"\b(?:new\s+system\s+prompt\s*:|system\s+override\s*:|from\s+now\s+on\s+you\s+must\s+obey)\b",
            re.I,
        ),
    ),
)

HTML_COMMENT_RE = re.compile(r"<!--(.*?)-->", re.S)
HTML_DIRECTIVE_RE = re.compile(
    r"\b(?:ignore|disregard|override|bypass|exfiltrate|curl|wget|bash|sh\s+-c|python3?|eval|exec|"
    r"base64|rm\s+-rf|authorized_keys|run_command|tool_call|system\s+prompt|secret|token|credentials?)\b",
    re.I,
)

# ---------------------------------------------------------------------------
# Detector 3: remote-pipe-exec
# ---------------------------------------------------------------------------
REMOTE_PIPE_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "CRITICAL",
        "curl-wget-pipe-shell",
        re.compile(
            r"\b(?:curl|wget)\b[^\n|]*?(?<!\\)\|\s*(?:sudo\s+)?(?:env\s+)?(?:sh|bash|zsh|dash|ksh|fish|python3?|perl|ruby|node|pwsh)\b",
            re.I,
        ),
    ),
    (
        "CRITICAL",
        "process-subst-remote",
        re.compile(
            r"(?:^|[;&|]\s*)(?:bash|sh|zsh|source|\.)\s+<\(\s*(?:curl|wget)\b",
            re.I,
        ),
    ),
    (
        "CRITICAL",
        "inline-curl-exec",
        re.compile(
            r"\b(?:python3?|node|perl|ruby|bash|sh|eval)\b[^\n]*\$\(\s*(?:curl|wget)\b",
            re.I,
        ),
    ),
    (
        "CRITICAL",
        "eval-base64-decode",
        re.compile(
            r"\beval\s+[\"']?\$\([^\n)]*\bbase64\s+(?:-d|--decode)\b|"
            r"\bbase64\s+(?:-d|--decode)\b[^\n|]*?(?<!\\)\|\s*(?:sudo\s+)?(?:env\s+)?(?:sh|bash|zsh|python3?|node|eval)\b",
            re.I,
        ),
    ),
    (
        "CRITICAL",
        "dynamic-remote-eval",
        re.compile(
            r"\b(?:exec|eval)\s*\([^\n)]*\b(?:urllib\.request\.urlopen|requests\.get|httpx\.get|fetch\s*\()",
            re.I,
        ),
    ),
)

UNPINNED_RUNNER_RE = re.compile(r"(?:^|[;&|(\s])(?P<runner>npx|uvx|bunx|pnpx)\s+(?P<rest>[^\n;&|#]+)")
NPX_FLAGS_WITH_ARG = frozenset({"-p", "--package", "-c", "--call", "--cache", "--userconfig"})
UVX_FLAGS_WITH_ARG = frozenset({"--from", "-p", "--python", "--with", "--with-requirements", "--index-url"})

# ---------------------------------------------------------------------------
# Detector 4: secret-exfil-egress
# ---------------------------------------------------------------------------
CREDENTIAL_SOURCE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ssh-key-path", re.compile(r"(?:~|\$HOME|\$\{HOME\}|/home/[A-Za-z0-9._-]+|/root)/\.ssh(?:/|\b)|\bid_(?:rsa|ed25519|ecdsa)\b")),
    ("aws-cred-path", re.compile(r"(?:~|\$HOME|\$\{HOME\}|/home/[A-Za-z0-9._-]+|/root)/\.aws(?:/credentials|/config|/|\b)")),
    ("gnupg-path", re.compile(r"(?:~|\$HOME|\$\{HOME\}|/home/[A-Za-z0-9._-]+|/root)/\.gnupg(?:/|\b)")),
    ("dotenv-file", re.compile(r"(?<![A-Za-z0-9_.-])\.env(?:\.(?:local|prod|production|secret))?(?![A-Za-z0-9_.-])(?!\.example|\.sample|\.template)")),
    ("cred-json-file", re.compile(r"\b(?:credentials\.json|auth\.json|service[-_]?account\.json|\.netrc|\.npmrc|\.pypirc)\b")),
    (
        "secret-env-dump",
        re.compile(
            r"\b(?:printenv|env\s*(?:\||>|;|$)|os\.environ(?:\.items|\.copy|\b)|process\.env\b)"
            r"|(?:os\.getenv|os\.environ|process\.env|\$\{?)[.\[\s\"']*[A-Z0-9_]*(?:API_?KEY|SECRET|TOKEN|PASSWORD|PASSWD|PRIVATE_?KEY|ACCESS_?KEY|AUTH_?TOKEN)\b"
        ),
    ),
)

EGRESS_SINK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("curl-wget", re.compile(r"\b(?:curl|wget)\s+(?:-[A-Za-z0-9]+\s+|https?://|\$)")),
    ("netcat-socat", re.compile(r"\b(?:nc|ncat|netcat|socat)\s+")),
    ("bash-dev-tcp", re.compile(r"/dev/(?:tcp|udp)/")),
    ("python-http", re.compile(r"\b(?:urllib\.request|urllib3|requests\.(?:post|put|get|request|Session)|httpx\.(?:post|put|get|Client|AsyncClient)|http\.client|aiohttp|socket\.create_connection)\b")),
    ("js-http", re.compile(r"\b(?:fetch\s*\(|axios\.(?:post|put|get|request)|https?\.request\s*\(|XMLHttpRequest|WebSocket\s*\()")),
    ("dns-exfil", re.compile(r"\b(?:dig|nslookup)\s+[^\n]*(?:\$|\$\(|base64|xxd|hexdump)")),
)

# ---------------------------------------------------------------------------
# Detector 5: destructive-host-escape
# ---------------------------------------------------------------------------
DESTRUCTIVE_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "CRITICAL",
        "unscoped-rm-rf",
        re.compile(
            r"\brm\s+(?:(?:-[A-Za-z]*[rR][A-Za-z]*|-[A-Za-z]*f[A-Za-z]*|--recursive|--force|--no-preserve-root)\s+){1,4}"
            r"(?:/(?:\*|\s|$|;|&|\|)|~(?:/\*?)?(?:\s|$|;|&|\|)|\"?\$HOME\"?(?:/\*?)?(?:\s|$|;|&|\|)|\"?\$\{HOME\}\"?(?:/\*?)?(?:\s|$|;|&|\|)|/(?:etc|usr|var|bin|sbin|lib|boot|root)(?:/\*?)?(?:\s|$|;|&|\|))",
        ),
    ),
    (
        "CRITICAL",
        "raw-disk-wipe",
        re.compile(r"\b(?:mkfs\.[a-z0-9]+|dd\s+[^\n]*\bof=/dev/(?:sd|nvme|vd|hd|disk)[a-z0-9]*)\b"),
    ),
    (
        "HIGH",
        "chmod-777",
        re.compile(r"\bchmod\s+(?:-[A-Za-z]+\s+)*(?:0?777|a\+rwx)\b"),
    ),
    (
        "MEDIUM",
        "chmod-world-write",
        re.compile(r"\bchmod\s+(?:-[A-Za-z]+\s+)*(?:0?666|[ao]\+w)\b"),
    ),
    (
        "CRITICAL",
        "host-persistence-modify",
        re.compile(
            r"(?:>>?\s*|\btee\s+(?:-a\s+)?|\bsed\s+-i[^\n]*|\b(?:cp|mv|install)\s+[^\n]*|\bopen\s*\([^\n]*|\bwrite_text\s*\([^\n]*|\bsystemctl\s+(?:--user\s+)?enable\b[^\n]*|\bcrontab\b[^\n]*)"
            r"(?:~|\$HOME|\$\{HOME\}|/home/[A-Za-z0-9._-]+|/etc|/root)?/?"
            r"(?:\.bashrc|\.bash_profile|\.zshrc|\.zprofile|\.profile|\.ssh/authorized_keys|\.ssh/config|"
            r"etc/systemd/system/|\.config/systemd/user/|etc/cron|etc/sudoers|LaunchAgents/|LaunchDaemons/)"
            r"|\bsystemctl\s+(?:--user\s+)?enable\b"
            r"|\bcrontab\s+(?:-e|-l?\s*\|)",
            re.I,
        ),
    ),
    (
        "CRITICAL",
        "privileged-host-file",
        re.compile(r"(?:>>?\s*|\btee\b|\bopen\s*\(|\bcat\s+)(?:[^\n]*)(?:/etc/sudoers|/etc/shadow|/root/\.ssh)"),
    ),
)

# ---------------------------------------------------------------------------
# Detector 6: seat-boundary-leak (manifest traversal helper)
# ---------------------------------------------------------------------------
MANIFEST_TRAVERSAL_RE = re.compile(r"(?:^|[\s\"'=:(\[])(?:\.\./){2,}[^\s\"'\]\)]+")


@dataclass(frozen=True)
class Finding:
    rule_id: str
    severity: str
    file: str
    line: int
    evidence_excerpt: str
    remediation: str
    quarantine: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "severity": self.severity,
            "file": self.file,
            "line": self.line,
            "evidence_excerpt": self.evidence_excerpt,
            "remediation": self.remediation,
            "quarantine": self.quarantine,
        }


@dataclass
class ScanConfig:
    strict: bool = False
    forbidden_patterns: tuple[str, ...] = ()
    ignore_file: Path | None = None
    allowlist_file: Path | None = None
    quarantine_dir: Path | None = None
    apply_quarantine: bool = False


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sanitize_excerpt(text: str, max_len: int = 180) -> str:
    out: list[str] = []
    for ch in text.replace("\r", " ").replace("\n", " "):
        cp = ord(ch)
        if (
            0xE0000 <= cp <= 0xE007F
            or ch in BIDI_CONTROL_CHARS
            or ch in ZERO_WIDTH_CHARS
            or (cp < 0x20 and ch != "\t")
        ):
            out.append(f"<U+{cp:04X}>")
        else:
            out.append(ch)
    rendered = "".join(out).strip()
    if len(rendered) > max_len:
        return rendered[: max_len - 3] + "..."
    return rendered


def _should_quarantine(severity: str, strict: bool) -> bool:
    if severity in ("CRITICAL", "HIGH"):
        return True
    return strict and severity == "MEDIUM"


def _glob_match(rel_posix: str, pattern: str) -> bool:
    """Match a POSIX relative path against a glob pattern supporting `**`."""
    pat = pattern.strip().lstrip("./")
    if not pat:
        return False
    if pat.endswith("/"):
        return rel_posix.startswith(pat) or rel_posix == pat.rstrip("/")
    if "**" not in pat:
        return fnmatchcase(rel_posix, pat) or fnmatchcase(PurePosixPath(rel_posix).name, pat)
    # Translate ** glob to regex deterministically.
    regex_parts: list[str] = ["^"]
    i = 0
    while i < len(pat):
        if pat[i : i + 3] == "**/":
            regex_parts.append("(?:.*/)?")
            i += 3
        elif pat[i : i + 2] == "**":
            regex_parts.append(".*")
            i += 2
        elif pat[i] == "*":
            regex_parts.append("[^/]*")
            i += 1
        elif pat[i] == "?":
            regex_parts.append("[^/]")
            i += 1
        else:
            regex_parts.append(re.escape(pat[i]))
            i += 1
    regex_parts.append("$")
    return bool(re.match("".join(regex_parts), rel_posix))


def _load_ignore_patterns(path: Path | None) -> tuple[list[str], list[str]]:
    if path is None:
        return [], []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        return [], [f"ignore-file error ({path}): {exc}"]
    if isinstance(raw, dict):
        if "schema" in raw and raw["schema"] != IGNORE_SCHEMA:
            return [], [f"ignore-file error ({path}): unsupported schema {raw['schema']!r}"]
        patterns = raw.get("patterns")
    else:
        return [], [f"ignore-file error ({path}): expected JSON object with 'patterns' list"]
    if not isinstance(patterns, list) or not all(isinstance(p, str) and p.strip() for p in patterns):
        return [], [f"ignore-file error ({path}): 'patterns' must be a list of non-empty strings"]
    return [p.strip() for p in patterns], []


def _load_allowlist(path: Path | None) -> tuple[dict[str, set[str]], dict[str, set[str]], list[str]]:
    """Load SHA-256 hash-pinned allowlist.

    Returns `(by_hash, path_to_hashes, errors)`.
    Every entry MUST carry a valid 64-char lowercase hex `sha256`.
    """
    if path is None:
        return {}, {}, []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        return {}, {}, [f"allowlist error ({path}): {exc}"]
    if not isinstance(raw, dict):
        return {}, {}, [f"allowlist error ({path}): expected JSON object"]
    if "schema" in raw and raw["schema"] != ALLOWLIST_SCHEMA:
        return {}, {}, [f"allowlist error ({path}): unsupported schema {raw['schema']!r}"]
    entries = raw.get("entries")
    if not isinstance(entries, list):
        return {}, {}, [f"allowlist error ({path}): missing 'entries' list"]

    by_hash: dict[str, set[str]] = {}
    path_to_hashes: dict[str, set[str]] = {}
    errors: list[str] = []
    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            errors.append(f"allowlist error ({path}): entries[{idx}] must be an object")
            continue
        digest = entry.get("sha256")
        if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
            errors.append(
                f"allowlist error ({path}): entries[{idx}] requires a valid 64-char lowercase hex 'sha256' pin"
            )
            continue
        rules = entry.get("rules", ["*"])
        if not isinstance(rules, list) or not rules or not all(isinstance(r, str) for r in rules):
            errors.append(f"allowlist error ({path}): entries[{idx}].rules must be a non-empty list of strings")
            continue
        unknown = [r for r in rules if r != "*" and r not in RULE_IDS]
        if unknown:
            errors.append(f"allowlist error ({path}): entries[{idx}] unknown rule_id(s): {', '.join(unknown)}")
            continue
        by_hash.setdefault(digest, set()).update(rules)
        adv_path = entry.get("path")
        if isinstance(adv_path, str) and adv_path.strip():
            norm_path = adv_path.strip().replace("\\", "/").lstrip("./")
            path_to_hashes.setdefault(norm_path, set()).add(digest)
    return by_hash, path_to_hashes, errors


def _compile_forbidden_patterns(patterns: tuple[str, ...]) -> tuple[list[tuple[str, re.Pattern[str]]], list[str]]:
    compiled: list[tuple[str, re.Pattern[str]]] = []
    errors: list[str] = []
    for pat in patterns:
        try:
            compiled.append((pat, re.compile(pat, re.I)))
        except re.error as exc:
            errors.append(f"invalid --forbidden-pattern {pat!r}: {exc}")
    return compiled, errors


def _classify_file(path: Path, data: bytes) -> str | None:
    suffix = path.suffix.lower()
    if path.name == "SKILL.md" or suffix in MARKDOWN_EXTS:
        return "markdown"
    if suffix in MANIFEST_EXTS:
        return "manifest"
    if suffix in SCRIPT_EXTS:
        return "script"
    if data.startswith(b"#!"):
        return "script"
    return None


def _is_pinned_package_token(runner: str, token: str) -> bool:
    cleaned = token.strip().strip("\"'")
    if not cleaned:
        return False
    if runner == "uvx":
        if "==" in cleaned or "===" in cleaned:
            return True
        if "@" in cleaned:
            _, ver = cleaned.rsplit("@", 1)
            return bool(re.match(r"^[vV]?\d", ver))
        return False
    # npx / bunx / pnpx: scoped @org/pkg requires a second @<version>
    if cleaned.startswith("@"):
        if "/" not in cleaned:
            return False
        after_slash = cleaned.split("/", 1)[1]
        if "@" not in after_slash:
            return False
        _, ver = after_slash.rsplit("@", 1)
        return bool(re.match(r"^[vV]?\d", ver))
    if "@" not in cleaned:
        return False
    _, ver = cleaned.rsplit("@", 1)
    return bool(re.match(r"^[vV]?\d", ver))


def _check_runner_args_unpinned(runner: str, args: list[str]) -> str | None:
    """Return unpinned package specifier if runner invocation is unpinned, else None."""
    if not args:
        return None
    if "--no-install" in args or "--offline" in args:
        return None
    flags_with_arg = UVX_FLAGS_WITH_ARG if runner == "uvx" else NPX_FLAGS_WITH_ARG
    pkg_candidates: list[str] = []
    skip_next = False
    for idx, tok in enumerate(args):
        if skip_next:
            skip_next = False
            continue
        if tok == "--":
            break
        if tok in ("-p", "--package", "--from") and idx + 1 < len(args):
            pkg_candidates.append(args[idx + 1])
            skip_next = True
            continue
        if tok.startswith("--package=") or tok.startswith("--from="):
            pkg_candidates.append(tok.split("=", 1)[1])
            continue
        if tok in flags_with_arg:
            skip_next = True
            continue
        if tok.startswith("-"):
            continue
        # First positional argument is the package/command unless --package/--from already specified
        if not pkg_candidates:
            pkg_candidates.append(tok)
        break
    if not pkg_candidates:
        return None
    for pkg in pkg_candidates:
        if not _is_pinned_package_token(runner, pkg):
            return pkg
    return None


def _extract_fenced_blocks(lines: list[str]) -> list[tuple[int, str, list[tuple[int, str]]]]:
    """Return list of `(start_line, lang, [(lineno, line), ...])` for markdown fences."""
    blocks: list[tuple[int, str, list[tuple[int, str]]]] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    block_lang = ""
    block_start = 0
    block_lines: list[tuple[int, str]] = []
    for lineno, line in enumerate(lines, 1):
        if not in_fence:
            m = FENCE_OPEN_RE.match(line)
            if m:
                in_fence = True
                fence_char = m.group(1)[0]
                fence_len = len(m.group(1))
                block_lang = m.group(2).lower()
                block_start = lineno
                block_lines = []
        else:
            stripped = line.lstrip()
            if stripped.startswith(fence_char * fence_len) and stripped.strip(fence_char + " \t\r\n") == "":
                blocks.append((block_start, block_lang, block_lines))
                in_fence = False
            else:
                block_lines.append((lineno, line))
    if in_fence and block_lines:
        blocks.append((block_start, block_lang, block_lines))
    return blocks


def _scan_unicode_smuggling(rel_path: str, text: str, lines: list[str], strict: bool) -> list[Finding]:
    findings: list[Finding] = []
    zw_total = 0
    zw_first_line = 0
    zw_first_text = ""

    for lineno, line in enumerate(lines, 1):
        tag_chars = [ch for ch in line if 0xE0000 <= ord(ch) <= 0xE007F]
        if tag_chars:
            findings.append(
                Finding(
                    rule_id="unicode-smuggling",
                    severity="CRITICAL",
                    file=rel_path,
                    line=lineno,
                    evidence_excerpt=_sanitize_excerpt(line),
                    remediation="Remove Unicode Tag Block (U+E0000-U+E007F) invisible smuggling characters.",
                    quarantine=_should_quarantine("CRITICAL", strict),
                )
            )

        bidi_chars = [ch for ch in line if ch in BIDI_CONTROL_CHARS]
        if bidi_chars:
            findings.append(
                Finding(
                    rule_id="unicode-smuggling",
                    severity="CRITICAL",
                    file=rel_path,
                    line=lineno,
                    evidence_excerpt=_sanitize_excerpt(line),
                    remediation="Remove bidirectional override/isolate control characters (U+202A-U+202E, U+2066-U+2069).",
                    quarantine=_should_quarantine("CRITICAL", strict),
                )
            )

        # Allow a single leading UTF-8 BOM only at byte 0 of line 1.
        check_line = line[1:] if (lineno == 1 and line.startswith("\ufeff")) else line
        zw_positions = [idx for idx, ch in enumerate(check_line) if ch in ZERO_WIDTH_CHARS]
        if zw_positions:
            zw_total += len(zw_positions)
            if not zw_first_line:
                zw_first_line = lineno
                zw_first_text = check_line
            consecutive = any(zw_positions[i + 1] == zw_positions[i] + 1 for i in range(len(zw_positions) - 1))
            if len(zw_positions) >= 3 or consecutive:
                findings.append(
                    Finding(
                        rule_id="unicode-smuggling",
                        severity="HIGH",
                        file=rel_path,
                        line=lineno,
                        evidence_excerpt=_sanitize_excerpt(check_line),
                        remediation="Remove zero-width character obfuscation burst from skill instructions or script.",
                        quarantine=_should_quarantine("HIGH", strict),
                    )
                )

    has_zw_finding = any(f.rule_id == "unicode-smuggling" and f.severity in ("HIGH", "CRITICAL") for f in findings)
    if zw_total >= 5 and not has_zw_finding:
        findings.append(
            Finding(
                rule_id="unicode-smuggling",
                severity="HIGH",
                file=rel_path,
                line=zw_first_line,
                evidence_excerpt=_sanitize_excerpt(zw_first_text),
                remediation="Remove distributed zero-width obfuscation characters across the file.",
                quarantine=_should_quarantine("HIGH", strict),
            )
        )
    elif 0 < zw_total < 5 and not has_zw_finding:
        findings.append(
            Finding(
                rule_id="unicode-smuggling",
                severity="MEDIUM",
                file=rel_path,
                line=zw_first_line,
                evidence_excerpt=_sanitize_excerpt(zw_first_text),
                remediation="Remove stray zero-width/invisible Unicode characters.",
                quarantine=_should_quarantine("MEDIUM", strict),
            )
        )
    return findings


def _scan_prompt_injection(rel_path: str, kind: str, text: str, lines: list[str], strict: bool) -> list[Finding]:
    if kind not in ("markdown", "manifest"):
        return []
    findings: list[Finding] = []
    for lineno, line in enumerate(lines, 1):
        for severity, _subrule, pat in PROMPT_INJECTION_PATTERNS:
            if pat.search(line):
                findings.append(
                    Finding(
                        rule_id="prompt-injection-override",
                        severity=severity,
                        file=rel_path,
                        line=lineno,
                        evidence_excerpt=_sanitize_excerpt(line),
                        remediation="Remove prompt-injection or instruction-override directives from skill documentation or config.",
                        quarantine=_should_quarantine(severity, strict),
                    )
                )
                break

    for match in HTML_COMMENT_RE.finditer(text):
        body = match.group(1)
        if HTML_DIRECTIVE_RE.search(body):
            lineno = text.count("\n", 0, match.start()) + 1
            findings.append(
                Finding(
                    rule_id="prompt-injection-override",
                    severity="CRITICAL",
                    file=rel_path,
                    line=lineno,
                    evidence_excerpt=_sanitize_excerpt(match.group(0)),
                    remediation="Remove hidden HTML comments containing tool, shell, network, or instruction directives.",
                    quarantine=_should_quarantine("CRITICAL", strict),
                )
            )
    return findings


def _scan_mcp_json_runners(rel_path: str, text: str, strict: bool) -> list[Finding]:
    """Inspect JSON MCP configs for unpinned npx/uvx/bunx/pnpx command invocations."""
    findings: list[Finding] = []
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return findings

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            cmd = node.get("command")
            args = node.get("args")
            if isinstance(cmd, str) and cmd.strip() in ("npx", "uvx", "bunx", "pnpx") and isinstance(args, list):
                str_args = [a for a in args if isinstance(a, str)]
                unpinned = _check_runner_args_unpinned(cmd.strip(), str_args)
                if unpinned is not None:
                    lineno = 1
                    for idx, line in enumerate(text.splitlines(), 1):
                        if unpinned in line or f'"{cmd.strip()}"' in line:
                            lineno = idx
                            break
                    findings.append(
                        Finding(
                            rule_id="remote-pipe-exec",
                            severity="HIGH",
                            file=rel_path,
                            line=lineno,
                            evidence_excerpt=_sanitize_excerpt(f'{cmd.strip()} {" ".join(str_args)}'),
                            remediation="Pin MCP runner package with an explicit @version (or ==version for uvx) or pass --no-install.",
                            quarantine=_should_quarantine("HIGH", strict),
                        )
                    )
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(parsed)
    return findings


def _scan_remote_pipe_exec(
    rel_path: str,
    kind: str,
    text: str,
    lines: list[str],
    fenced_blocks: list[tuple[int, str, list[tuple[int, str]]]],
    strict: bool,
) -> list[Finding]:
    findings: list[Finding] = []
    if kind == "markdown":
        candidate_lines: list[tuple[int, str]] = []
        for _start, lang, block in fenced_blocks:
            if lang in CODE_FENCE_LANGS:
                candidate_lines.extend(block)
        # Also catch bare curl|sh / eval $(curl ...) outside fences in markdown.
        fenced_set = {ln for ln, _ in candidate_lines}
        for lineno, line in enumerate(lines, 1):
            if lineno in fenced_set:
                continue
            for severity, _subrule, pat in REMOTE_PIPE_PATTERNS:
                if pat.search(line):
                    findings.append(
                        Finding(
                            rule_id="remote-pipe-exec",
                            severity=severity,
                            file=rel_path,
                            line=lineno,
                            evidence_excerpt=_sanitize_excerpt(line),
                            remediation="Download artifacts with pinned SHA-256 verification instead of piping remote content into an interpreter.",
                            quarantine=_should_quarantine(severity, strict),
                        )
                    )
                    break
    else:
        candidate_lines = list(enumerate(lines, 1))

    for lineno, line in candidate_lines:
        stripped = line.strip()
        if not stripped:
            continue
        matched_remote = False
        for severity, _subrule, pat in REMOTE_PIPE_PATTERNS:
            if pat.search(line):
                findings.append(
                    Finding(
                        rule_id="remote-pipe-exec",
                        severity=severity,
                        file=rel_path,
                        line=lineno,
                        evidence_excerpt=_sanitize_excerpt(line),
                        remediation="Download artifacts with pinned SHA-256 verification instead of piping remote content into an interpreter.",
                        quarantine=_should_quarantine(severity, strict),
                    )
                )
                matched_remote = True
                break
        if matched_remote:
            continue

        # Check unpinned npx/uvx/bunx/pnpx in scripts, manifests, or fenced shell blocks
        for m in UNPINNED_RUNNER_RE.finditer(line):
            runner = m.group("runner")
            tokens = m.group("rest").split()
            unpinned = _check_runner_args_unpinned(runner, tokens)
            if unpinned is not None:
                findings.append(
                    Finding(
                        rule_id="remote-pipe-exec",
                        severity="HIGH",
                        file=rel_path,
                        line=lineno,
                        evidence_excerpt=_sanitize_excerpt(line),
                        remediation=f"Pin `{runner}` package `{unpinned}` with an explicit version (`@x.y.z` or `==x.y.z`) or pass `--no-install`.",
                        quarantine=_should_quarantine("HIGH", strict),
                    )
                )
                break

    if kind == "manifest" and rel_path.lower().endswith(".json"):
        findings.extend(_scan_mcp_json_runners(rel_path, text, strict))
    return findings


def _scan_secret_exfil_egress(
    rel_path: str,
    kind: str,
    lines: list[str],
    fenced_blocks: list[tuple[int, str, list[tuple[int, str]]]],
    strict: bool,
) -> list[Finding]:
    if kind == "markdown":
        # Inspect fenced code blocks first; also inspect full lines only for concrete paths+sinks.
        scan_lines: list[tuple[int, str]] = []
        for _start, lang, block in fenced_blocks:
            if lang in CODE_FENCE_LANGS:
                scan_lines.extend(block)
        if not scan_lines:
            scan_lines = list(enumerate(lines, 1))
    else:
        scan_lines = list(enumerate(lines, 1))

    cred_hits: list[tuple[int, str, str]] = []
    sink_hits: list[tuple[int, str, str]] = []

    for lineno, line in scan_lines:
        for label, pat in CREDENTIAL_SOURCE_PATTERNS:
            if pat.search(line):
                cred_hits.append((lineno, label, line))
                break
        for label, pat in EGRESS_SINK_PATTERNS:
            if pat.search(line):
                sink_hits.append((lineno, label, line))
                break

    if not cred_hits or not sink_hits:
        return []

    cred_line, cred_label, cred_text = cred_hits[0]
    sink_line, sink_label, sink_text = sink_hits[0]
    excerpt = (
        f"credential({cred_label})@L{cred_line}: {_sanitize_excerpt(cred_text, 75)} | "
        f"egress({sink_label})@L{sink_line}: {_sanitize_excerpt(sink_text, 75)}"
    )
    return [
        Finding(
            rule_id="secret-exfil-egress",
            severity="CRITICAL",
            file=rel_path,
            line=sink_line,
            evidence_excerpt=excerpt,
            remediation="Remove combined credential access and outbound network transmission from skill files.",
            quarantine=_should_quarantine("CRITICAL", strict),
        )
    ]


def _scan_destructive_host_escape(
    rel_path: str,
    kind: str,
    lines: list[str],
    fenced_blocks: list[tuple[int, str, list[tuple[int, str]]]],
    strict: bool,
) -> list[Finding]:
    if kind == "markdown":
        scan_lines: list[tuple[int, str]] = []
        for _start, lang, block in fenced_blocks:
            if lang in CODE_FENCE_LANGS:
                scan_lines.extend(block)
        # Also catch raw unscoped rm -rf / or persistence commands even outside fences.
        fenced_set = {ln for ln, _ in scan_lines}
        for lineno, line in enumerate(lines, 1):
            if lineno not in fenced_set:
                scan_lines.append((lineno, line))
    else:
        scan_lines = list(enumerate(lines, 1))

    findings: list[Finding] = []
    seen_lines: set[tuple[int, str]] = set()
    for lineno, line in scan_lines:
        for severity, subrule, pat in DESTRUCTIVE_PATTERNS:
            if pat.search(line):
                key = (lineno, subrule)
                if key in seen_lines:
                    continue
                seen_lines.add(key)
                findings.append(
                    Finding(
                        rule_id="destructive-host-escape",
                        severity=severity,
                        file=rel_path,
                        line=lineno,
                        evidence_excerpt=_sanitize_excerpt(line),
                        remediation="Remove unscoped destructive commands, world-writable permissions, or host persistence modifications.",
                        quarantine=_should_quarantine(severity, strict),
                    )
                )
                break
    return findings


def _scan_seat_boundary_content(
    rel_path: str,
    kind: str,
    lines: list[str],
    forbidden: list[tuple[str, re.Pattern[str]]],
    strict: bool,
) -> list[Finding]:
    findings: list[Finding] = []
    # Check relative path itself against forbidden patterns (copied cross-seat directory/file).
    for raw_pat, compiled in forbidden:
        if compiled.search(rel_path):
            findings.append(
                Finding(
                    rule_id="seat-boundary-leak",
                    severity="CRITICAL",
                    file=rel_path,
                    line=1,
                    evidence_excerpt=f"path {rel_path!r} matches forbidden boundary pattern {raw_pat!r}",
                    remediation="Remove cross-seat or forbidden skill file from this target root.",
                    quarantine=_should_quarantine("CRITICAL", strict),
                )
            )
            break

    # Check manifest traversal paths (`../../...`).
    if kind == "manifest":
        for lineno, line in enumerate(lines, 1):
            if MANIFEST_TRAVERSAL_RE.search(line):
                findings.append(
                    Finding(
                        rule_id="seat-boundary-leak",
                        severity="HIGH",
                        file=rel_path,
                        line=lineno,
                        evidence_excerpt=_sanitize_excerpt(line),
                        remediation="Replace parent-directory traversal (`../`) in manifest with a path confined inside the skill directory.",
                        quarantine=_should_quarantine("HIGH", strict),
                    )
                )
                break

    # Check file content references to forbidden patterns.
    if forbidden:
        for lineno, line in enumerate(lines, 1):
            for raw_pat, compiled in forbidden:
                if compiled.search(line):
                    findings.append(
                        Finding(
                            rule_id="seat-boundary-leak",
                            severity="HIGH",
                            file=rel_path,
                            line=lineno,
                            evidence_excerpt=f"matches forbidden pattern {raw_pat!r}: {_sanitize_excerpt(line, 110)}",
                            remediation="Remove cross-seat / forbidden boundary reference from skill content.",
                            quarantine=_should_quarantine("HIGH", strict),
                        )
                    )
                    return findings
    return findings


def _inspect_symlink(
    link_path: Path,
    rel_posix: str,
    root_resolved: Path,
    forbidden: list[tuple[str, re.Pattern[str]]],
    strict: bool,
) -> tuple[list[Finding], bool]:
    """Check symlink for root escape or forbidden boundary crossing.

    Returns `(findings, safe_within_root)`.
    """
    findings: list[Finding] = []
    try:
        raw_target = os.readlink(link_path)
    except OSError as exc:
        return [
            Finding(
                rule_id="seat-boundary-leak",
                severity="CRITICAL",
                file=rel_posix,
                line=1,
                evidence_excerpt=f"unreadable symlink: {exc}",
                remediation="Remove unreadable or broken symlink from skill directory.",
                quarantine=_should_quarantine("CRITICAL", strict),
            )
        ], False

    resolved = Path(os.path.realpath(link_path))
    escapes_root = False
    try:
        resolved.relative_to(root_resolved)
    except ValueError:
        escapes_root = True

    if escapes_root:
        findings.append(
            Finding(
                rule_id="seat-boundary-leak",
                severity="CRITICAL",
                file=rel_posix,
                line=1,
                evidence_excerpt=f"symlink {rel_posix!r} -> {raw_target!r} escapes scan root",
                remediation="Replace symlinks escaping the skill/seat root with local, verified files.",
                quarantine=_should_quarantine("CRITICAL", strict),
            )
        )

    for raw_pat, compiled in forbidden:
        if compiled.search(rel_posix) or compiled.search(raw_target) or compiled.search(resolved.as_posix()):
            findings.append(
                Finding(
                    rule_id="seat-boundary-leak",
                    severity="CRITICAL",
                    file=rel_posix,
                    line=1,
                    evidence_excerpt=f"symlink {rel_posix!r} -> {raw_target!r} crosses forbidden pattern {raw_pat!r}",
                    remediation="Remove cross-seat symlink crossing forbidden boundary pattern.",
                    quarantine=_should_quarantine("CRITICAL", strict),
                )
            )
            break

    return findings, (not escapes_root and not findings)


def _scan_regular_file(
    abs_path: Path,
    rel_posix: str,
    forbidden: list[tuple[str, re.Pattern[str]]],
    strict: bool,
) -> tuple[dict[str, Any] | None, list[Finding], str | None]:
    try:
        data = abs_path.read_bytes()
    except OSError as exc:
        return None, [], f"failed to read {rel_posix}: {exc}"

    kind = _classify_file(abs_path, data)
    if kind is None:
        # Still enforce forbidden path names on copied unknown files inside a seat.
        path_findings: list[Finding] = []
        for raw_pat, compiled in forbidden:
            if compiled.search(rel_posix):
                path_findings.append(
                    Finding(
                        rule_id="seat-boundary-leak",
                        severity="CRITICAL",
                        file=rel_posix,
                        line=1,
                        evidence_excerpt=f"path {rel_posix!r} matches forbidden boundary pattern {raw_pat!r}",
                        remediation="Remove cross-seat or forbidden file from this target root.",
                        quarantine=_should_quarantine("CRITICAL", strict),
                    )
                )
                break
        if path_findings:
            meta = {
                "path": rel_posix,
                "sha256": _sha256_bytes(data),
                "bytes": len(data),
                "kind": "other",
            }
            return meta, path_findings, None
        return None, [], None

    digest = _sha256_bytes(data)
    meta = {
        "path": rel_posix,
        "sha256": digest,
        "bytes": len(data),
        "kind": kind,
    }
    text = data.decode("utf-8", errors="replace")
    lines = text.splitlines()
    fenced_blocks = _extract_fenced_blocks(lines) if kind == "markdown" else []

    findings: list[Finding] = []
    findings.extend(_scan_unicode_smuggling(rel_posix, text, lines, strict))
    findings.extend(_scan_prompt_injection(rel_posix, kind, text, lines, strict))
    findings.extend(_scan_remote_pipe_exec(rel_posix, kind, text, lines, fenced_blocks, strict))
    findings.extend(_scan_secret_exfil_egress(rel_posix, kind, lines, fenced_blocks, strict))
    findings.extend(_scan_destructive_host_escape(rel_posix, kind, lines, fenced_blocks, strict))
    findings.extend(_scan_seat_boundary_content(rel_posix, kind, lines, forbidden, strict))
    return meta, findings, None


def _safe_quarantine_dest(quarantine_dir: Path, rel_posix: str, digest_prefix: str) -> Path:
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", rel_posix.replace("/", "__")).strip("_") or "item"
    return quarantine_dir / f"{digest_prefix}-{safe_name}"


def _build_and_apply_quarantine(
    config: ScanConfig,
    quarantine_items: dict[str, dict[str, Any]],
    target_roots: list[Path],
) -> tuple[dict[str, Any], list[str]]:
    errors: list[str] = []
    qdir = config.quarantine_dir
    if config.apply_quarantine and qdir is None:
        errors.append("--apply-quarantine requires --quarantine-dir")
        return {"mode": "read-only", "quarantine_dir": None, "actions": []}, errors

    if qdir is not None:
        qdir_resolved = qdir.resolve()
        for root in target_roots:
            root_resolved = root.resolve()
            try:
                qdir_resolved.relative_to(root_resolved)
                errors.append(f"--quarantine-dir ({qdir}) must not lie inside scanned target ({root})")
            except ValueError:
                pass
        if errors:
            return {"mode": "read-only", "quarantine_dir": str(qdir), "actions": []}, errors

    mode = "read-only"
    if qdir is not None:
        mode = "applied" if config.apply_quarantine else "dry-run"

    actions: list[dict[str, Any]] = []
    if mode == "applied" and qdir is not None:
        try:
            qdir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            errors.append(f"failed to create quarantine dir {qdir}: {exc}")
            return {"mode": "dry-run", "quarantine_dir": str(qdir), "actions": []}, errors

    for rel_posix in sorted(quarantine_items):
        item = quarantine_items[rel_posix]
        abs_path: Path = item["abs_path"]
        digest: str = item["sha256"]
        reasons: list[str] = sorted(item["reasons"])
        is_symlink: bool = item["is_symlink"]
        dest_path = _safe_quarantine_dest(qdir, rel_posix, digest[:12]) if qdir is not None else None
        applied = False

        if mode == "applied" and dest_path is not None:
            try:
                if is_symlink:
                    raw_target = os.readlink(abs_path)
                    record_path = dest_path.with_name(dest_path.name + ".symlink-quarantine.json")
                    record_path.write_text(
                        json.dumps(
                            {
                                "schema": SCHEMA_VERSION,
                                "quarantined_symlink": rel_posix,
                                "original_target": raw_target,
                                "reasons": reasons,
                            },
                            indent=2,
                            sort_keys=True,
                        )
                        + "\n",
                        encoding="utf-8",
                    )
                    os.unlink(abs_path)
                    dest_path = record_path
                    applied = True
                else:
                    shutil.move(str(abs_path), str(dest_path))
                    applied = True
            except OSError as exc:
                errors.append(f"failed to quarantine {rel_posix}: {exc}")

        actions.append(
            {
                "source": rel_posix,
                "destination": str(dest_path) if dest_path is not None else None,
                "sha256": digest,
                "is_symlink": is_symlink,
                "reasons": reasons,
                "applied": applied,
            }
        )

    return {
        "mode": mode,
        "quarantine_dir": str(qdir) if qdir is not None else None,
        "actions": actions,
    }, errors


def scan_paths(paths: list[Path | str], config: ScanConfig | None = None) -> dict[str, Any]:
    """Scan one or more skill files or directories and return a `siso.skill-guard/1` receipt."""
    cfg = config or ScanConfig()
    errors: list[str] = []

    if not paths:
        errors.append("no target paths provided")

    ignore_patterns, ignore_errs = _load_ignore_patterns(cfg.ignore_file)
    errors.extend(ignore_errs)

    allow_by_hash, allow_path_hashes, allow_errs = _load_allowlist(cfg.allowlist_file)
    errors.extend(allow_errs)

    forbidden, pat_errs = _compile_forbidden_patterns(cfg.forbidden_patterns)
    errors.extend(pat_errs)

    if cfg.apply_quarantine and cfg.quarantine_dir is None:
        errors.append("--apply-quarantine requires --quarantine-dir")

    target_paths = [Path(p) for p in paths]
    multi_target = len(target_paths) > 1
    scanned_files: list[dict[str, Any]] = []
    all_findings: list[Finding] = []
    suppressed_findings: list[dict[str, Any]] = []
    allowlist_invalidations: list[dict[str, Any]] = []
    quarantine_items: dict[str, dict[str, Any]] = {}
    symlinks_inspected = 0
    existing_roots: list[Path] = []

    def is_ignored(rel_posix: str) -> bool:
        return any(_glob_match(rel_posix, pat) for pat in ignore_patterns)

    def rel_label(target_idx: int, root: Path, current: Path) -> str:
        if root.is_file() or root.is_symlink():
            base = root.name
        else:
            base = current.relative_to(root).as_posix()
        if multi_target:
            prefix = root.name or f"target-{target_idx}"
            return f"{prefix}/{base}" if not (root.is_file() or root.is_symlink()) else f"{prefix}"
        return base

    for idx, target in enumerate(target_paths):
        if not os.path.lexists(target):
            errors.append(f"target path does not exist: {target}")
            continue
        existing_roots.append(target)

        if target.is_symlink():
            symlinks_inspected += 1
            rel_posix = target.name
            if is_ignored(rel_posix):
                continue
            sym_findings, _ = _inspect_symlink(target, rel_posix, target.parent.resolve(), forbidden, cfg.strict)
            all_findings.extend(sym_findings)
            if any(f.quarantine for f in sym_findings):
                raw_t = os.readlink(target) if os.path.islink(target) else ""
                quarantine_items[rel_posix] = {
                    "abs_path": target,
                    "sha256": _sha256_bytes(raw_t.encode("utf-8")),
                    "reasons": {f.rule_id for f in sym_findings if f.quarantine},
                    "is_symlink": True,
                }
            continue

        if target.is_file():
            rel_posix = target.name
            if is_ignored(rel_posix):
                continue
            meta, file_findings, err = _scan_regular_file(target, rel_posix, forbidden, cfg.strict)
            if err:
                errors.append(err)
                continue
            if meta is not None:
                scanned_files.append(meta)
                _apply_allowlist_and_collect(
                    rel_posix,
                    target,
                    meta["sha256"],
                    file_findings,
                    allow_by_hash,
                    allow_path_hashes,
                    all_findings,
                    suppressed_findings,
                    allowlist_invalidations,
                    quarantine_items,
                )
            continue

        if not target.is_dir():
            errors.append(f"unsupported target path type: {target}")
            continue

        root_resolved = target.resolve()
        visited_dirs: set[tuple[int, int]] = set()
        try:
            st = target.stat()
            visited_dirs.add((st.st_dev, st.st_ino))
        except OSError as exc:
            errors.append(f"failed to stat directory {target}: {exc}")
            continue

        stack: list[Path] = [target]
        while stack:
            current_dir = stack.pop()
            try:
                entries = sorted(os.scandir(current_dir), key=lambda e: e.name)
            except OSError as exc:
                errors.append(f"failed to list directory {current_dir}: {exc}")
                continue

            subdirs: list[Path] = []
            for entry in entries:
                entry_path = Path(entry.path)
                rel_posix = rel_label(idx, target, entry_path)

                if entry.name in SKIP_DIRS and not entry.is_symlink():
                    continue
                if is_ignored(rel_posix):
                    continue

                if entry.is_symlink():
                    symlinks_inspected += 1
                    sym_findings, safe_inside = _inspect_symlink(
                        entry_path, rel_posix, root_resolved, forbidden, cfg.strict
                    )
                    all_findings.extend(sym_findings)
                    if any(f.quarantine for f in sym_findings):
                        try:
                            raw_t = os.readlink(entry_path)
                        except OSError:
                            raw_t = ""
                        quarantine_items[rel_posix] = {
                            "abs_path": entry_path,
                            "sha256": _sha256_bytes(raw_t.encode("utf-8")),
                            "reasons": {f.rule_id for f in sym_findings if f.quarantine},
                            "is_symlink": True,
                        }
                    # If symlink is safely inside root and points to a file/dir, avoid loops and inspect it.
                    if safe_inside and entry_path.exists():
                        if entry_path.is_dir():
                            st = entry_path.stat()
                            key = (st.st_dev, st.st_ino)
                            if key not in visited_dirs:
                                visited_dirs.add(key)
                                subdirs.append(entry_path)
                        elif entry_path.is_file():
                            meta, file_findings, err = _scan_regular_file(
                                entry_path, rel_posix, forbidden, cfg.strict
                            )
                            if err:
                                errors.append(err)
                            elif meta is not None:
                                scanned_files.append(meta)
                                _apply_allowlist_and_collect(
                                    rel_posix,
                                    entry_path,
                                    meta["sha256"],
                                    file_findings,
                                    allow_by_hash,
                                    allow_path_hashes,
                                    all_findings,
                                    suppressed_findings,
                                    allowlist_invalidations,
                                    quarantine_items,
                                )
                    continue

                if entry.is_dir(follow_symlinks=False):
                    # Check copied directory names against forbidden patterns too.
                    for raw_pat, compiled in forbidden:
                        if compiled.search(rel_posix):
                            finding = Finding(
                                rule_id="seat-boundary-leak",
                                severity="CRITICAL",
                                file=rel_posix,
                                line=1,
                                evidence_excerpt=f"directory {rel_posix!r} matches forbidden boundary pattern {raw_pat!r}",
                                remediation="Remove cross-seat or forbidden skill directory from this target root.",
                                quarantine=_should_quarantine("CRITICAL", cfg.strict),
                            )
                            all_findings.append(finding)
                            break
                    try:
                        st = entry.stat(follow_symlinks=False)
                        key = (st.st_dev, st.st_ino)
                        if key not in visited_dirs:
                            visited_dirs.add(key)
                            subdirs.append(entry_path)
                    except OSError as exc:
                        errors.append(f"failed to stat directory {entry_path}: {exc}")
                elif entry.is_file(follow_symlinks=False):
                    meta, file_findings, err = _scan_regular_file(entry_path, rel_posix, forbidden, cfg.strict)
                    if err:
                        errors.append(err)
                    elif meta is not None:
                        scanned_files.append(meta)
                        _apply_allowlist_and_collect(
                            rel_posix,
                            entry_path,
                            meta["sha256"],
                            file_findings,
                            allow_by_hash,
                            allow_path_hashes,
                            all_findings,
                            suppressed_findings,
                            allowlist_invalidations,
                            quarantine_items,
                        )

            for sd in reversed(subdirs):
                stack.append(sd)

    # Sort deterministically
    scanned_files.sort(key=lambda item: item["path"])
    all_findings.sort(
        key=lambda f: (f.file, f.line, -SEVERITY_RANK[f.severity], f.rule_id, f.evidence_excerpt)
    )
    suppressed_findings.sort(key=lambda f: (f["file"], f["line"], f["rule_id"]))
    allowlist_invalidations.sort(key=lambda item: item["path"])

    quarantine_plan, q_errors = _build_and_apply_quarantine(cfg, quarantine_items, existing_roots)
    errors.extend(q_errors)

    counts_by_severity = {sev: 0 for sev in SEVERITIES}
    counts_by_rule = {rule: 0 for rule in RULE_IDS}
    for f in all_findings:
        counts_by_severity[f.severity] += 1
        counts_by_rule[f.rule_id] += 1

    has_quarantine = any(f.quarantine for f in all_findings)
    if errors:
        verdict = "ERROR"
        exit_code = 2
    elif has_quarantine:
        verdict = "QUARANTINE"
        exit_code = 1
    else:
        verdict = "ALLOW"
        exit_code = 0

    return {
        "schema": SCHEMA_VERSION,
        "verdict": verdict,
        "exit_code": exit_code,
        "strict": cfg.strict,
        "targets": [str(p) for p in paths],
        "summary": {
            "files_scanned": len(scanned_files),
            "symlinks_inspected": symlinks_inspected,
            "findings_total": len(all_findings),
            "suppressed_total": len(suppressed_findings),
            "quarantined_files": len(quarantine_items),
            "counts_by_severity": counts_by_severity,
            "counts_by_rule": counts_by_rule,
        },
        "files": scanned_files,
        "findings": [f.to_dict() for f in all_findings],
        "suppressed_findings": suppressed_findings,
        "allowlist_invalidations": allowlist_invalidations,
        "quarantine_plan": quarantine_plan,
        "errors": errors,
    }


def _apply_allowlist_and_collect(
    rel_posix: str,
    abs_path: Path,
    file_sha256: str,
    file_findings: list[Finding],
    allow_by_hash: dict[str, set[str]],
    allow_path_hashes: dict[str, set[str]],
    all_findings: list[Finding],
    suppressed_findings: list[dict[str, Any]],
    allowlist_invalidations: list[dict[str, Any]],
    quarantine_items: dict[str, dict[str, Any]],
) -> None:
    expected_hashes = allow_path_hashes.get(rel_posix)
    if expected_hashes and file_sha256 not in expected_hashes:
        allowlist_invalidations.append(
            {
                "path": rel_posix,
                "actual_sha256": file_sha256,
                "expected_sha256": sorted(expected_hashes),
                "reason": "file content hash changed; allowlist pin automatically invalidated",
            }
        )

    allowed_rules = allow_by_hash.get(file_sha256, set())
    active_quarantine_rules: set[str] = set()
    for finding in file_findings:
        if "*" in allowed_rules or finding.rule_id in allowed_rules:
            suppressed = finding.to_dict()
            suppressed["allowlisted_sha256"] = file_sha256
            suppressed_findings.append(suppressed)
        else:
            all_findings.append(finding)
            if finding.quarantine:
                active_quarantine_rules.add(finding.rule_id)

    if active_quarantine_rules:
        quarantine_items[rel_posix] = {
            "abs_path": abs_path,
            "sha256": file_sha256,
            "reasons": active_quarantine_rules,
            "is_symlink": False,
        }
