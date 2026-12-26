#!/usr/bin/env python3
"""Fail closed on private warehouse material, tailnet/CGNAT hosts, home paths, and credentials."""

from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
SELF = Path(__file__).resolve()
EXCLUDED = {".git", "__pycache__"}
FORBIDDEN_TEXT = (
    "SISO_Workspace/" + ".SystemDB",
    "OPENROUTER_" + "API_KEY=",
)
MADE_UP = "user|you|me|x|a|u|someone|runner|agent|alice|dev|fixture-person|linuxbrew"
HOME = re.compile(rf"[/]Users[/]|/home/(?!(?:{MADE_UP})\b)[a-z][\w.-]*/", re.I)
TAILNET = re.compile(r"(?i)\btail[0-9a-f]{6}\b|\b(?!(?:example|host|tail1234|tail5678)\.)[\w-]+\.ts\.net\b")
CGNAT = re.compile(r"(?<![0-9.])100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.(?:25[0-5]|2[0-4]\d|1?\d?\d)\.(?:25[0-5]|2[0-4]\d|1?\d?\d)(?![0-9.])(?<!100\.64\.0\.0)(?<!100\.64\.0\.42)")
CREDENTIAL = re.compile(r"\b(?:sk|gh[opsu])[-_][A-Za-z0-9_-]{16,}\b")

checked = 0
for path in ROOT.rglob("*"):
    if not path.is_file() or any(part in EXCLUDED for part in path.parts) or path.resolve() == SELF:
        continue
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        continue
    checked += 1
    for forbidden in FORBIDDEN_TEXT:
        if forbidden in text:
            raise SystemExit(f"publication check failed: {path.relative_to(ROOT)} contains forbidden private material")
    if HOME.search(text):
        raise SystemExit(f"publication check failed: {path.relative_to(ROOT)} contains a home path")
    if TAILNET.search(text):
        raise SystemExit(f"publication check failed: {path.relative_to(ROOT)} contains a tailnet host or token")
    if CGNAT.search(text):
        raise SystemExit(f"publication check failed: {path.relative_to(ROOT)} contains a CGNAT 100.64.0.0/10 address")
    if CREDENTIAL.search(text):
        raise SystemExit(f"publication check failed: {path.relative_to(ROOT)} contains a credential-shaped value")

print(f"SESSION_INTELLIGENCE_PUBLICATION_OK ({checked} text files)")
