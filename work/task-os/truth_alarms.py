#!/usr/bin/env python3
"""7-Alarm Deterministic Truth Ledger & Falsified Dead-End Checker.

Detects seven structural drift classes without network calls or LLM guessing:
  1. DEAD_PATH_CITATION            — cited repo path does not exist on disk/tree
  2. STALE_OR_UNREFERENCED_DOC     — doc older than TTL or never referenced anywhere
  3. CLAIMED_DONE_NO_RECEIPT       — done/shipped item lacking commit/PR/proof receipt
  4. FLAG_OFF_HIDDEN_DONE          — done/shipped item whose backing feature flag is off
  5. CONFLICTING_STATUS            — same task/item ID holds conflicting statuses across files
  6. ORPHANED_ACTIVE_WORK          — active/in-progress item without owner, stale, or expired lease
  7. FALSIFIED_DEAD_END_REATTEMPT  — active work re-attempting a registered falsified dead end
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import datetime as dt
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

SCHEMA = "agent-os.truth-alarms/1"

ALARM_CODES: tuple[str, ...] = (
    "DEAD_PATH_CITATION",
    "STALE_OR_UNREFERENCED_DOC",
    "CLAIMED_DONE_NO_RECEIPT",
    "FLAG_OFF_HIDDEN_DONE",
    "CONFLICTING_STATUS",
    "ORPHANED_ACTIVE_WORK",
    "FALSIFIED_DEAD_END_REATTEMPT",
)

DONE_STATES = frozenset({"done", "shipped", "complete", "completed", "verified", "merged", "closed"})
ACTIVE_STATES = frozenset({"in_progress", "in-progress", "active", "wip", "claimed", "doing", "running"})
OPEN_STATES = frozenset({"open", "todo", "pending", "queued", "planned"})
BLOCKED_STATES = frozenset({"blocked", "stalled", "waiting"})
DROPPED_STATES = frozenset({"dropped", "cancelled", "canceled", "wontfix"})

ROOT_DOC_EXEMPT = frozenset({"README.md", "AGENTS.md", "CHANGELOG.md", "INDEX.md", "LICENSE", "CONTRIBUTING.md"})
SKIP_DIRS = frozenset({".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build"})

MD_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
BACKTICK_PATH_RE = re.compile(r"`([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+(?:\.[A-Za-z0-9_]+))`")
RECEIPT_RE = re.compile(r"(?:\b[0-9a-f]{7,40}\b|#\d+\b|\bPR\s*#?\d+\b|pull/\d+|https?://\S+)", re.I)
COMMIT_SHA_RE = re.compile(r"\b([0-9a-f]{7,40})\b")
UPDATED_META_RE = re.compile(r"^(?:updated|last_verified|verified_at|date)\s*:\s*([0-9]{4}-[0-9]{2}-[0-9]{2}(?:T[0-9:.+-Z]+)?)", re.M | re.I)
TASK_LINE_RE = re.compile(
    r"^\s*-\s*\[([ xX])\]\s*(?:([A-Z]{2,10}-\d+)\s*:?\s*)?(.+)$",
    re.M,
)
TABLE_STATUS_RE = re.compile(
    r"^\|\s*([A-Z]{2,10}-\d+)\s*\|\s*([^|]+?)\s*\|\s*([^|]*?)\s*\|\s*([^|]*?)\s*\|",
    re.M,
)
FLAG_REF_RE = re.compile(r"\bflag\s*[:=]\s*`?([A-Za-z0-9_.-]+)`?", re.I)

SEVERITY_ORDER = {"critical": 0, "error": 1, "warning": 2}


def parse_utc(value: Any) -> dt.datetime | None:
    if value is None or value == "":
        return None
    try:
        if isinstance(value, (int, float)):
            return dt.datetime.fromtimestamp(float(value), tz=dt.timezone.utc)
        raw = str(value).strip()
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
            raw += "T00:00:00+00:00"
        parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def canonical_status(raw: str | None) -> str:
    norm = (raw or "").strip().lower().replace(" ", "_")
    if norm in DONE_STATES:
        return "done"
    if norm in ACTIVE_STATES:
        return "in_progress"
    if norm in BLOCKED_STATES:
        return "blocked"
    if norm in DROPPED_STATES:
        return "dropped"
    if norm in OPEN_STATES:
        return "open"
    return norm or "unknown"


def _is_flag_off(value: Any) -> bool:
    if isinstance(value, bool):
        return value is False
    if isinstance(value, (int, float)):
        return value == 0
    if isinstance(value, str):
        return value.strip().lower() in ("false", "off", "disabled", "0", "no")
    if isinstance(value, dict):
        if "enabled" in value:
            return _is_flag_off(value["enabled"])
        if "state" in value:
            return _is_flag_off(value["state"])
    return False


def _flag_value_label(value: Any) -> Any:
    if isinstance(value, dict):
        if "enabled" in value:
            return value["enabled"]
        if "state" in value:
            return value["state"]
    return value


def _git_files(repo: Path) -> set[str] | None:
    if not (repo / ".git").exists():
        return None
    proc = subprocess.run(
        ["git", "-C", str(repo), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        capture_output=True,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "TZ": "UTC"},
    )
    if proc.returncode != 0:
        return None
    return {p for p in proc.stdout.decode("utf-8", errors="replace").split("\0") if p and (repo / p).exists()}


def _walk_files(repo: Path) -> set[str]:
    out: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(repo):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fname in filenames:
            rel = (Path(dirpath) / fname).relative_to(repo).as_posix()
            out.add(rel)
    return out


def _git_commit_exists(repo: Path, sha: str) -> bool:
    if not (repo / ".git").exists():
        return True
    proc = subprocess.run(
        ["git", "-C", str(repo), "cat-file", "-t", sha],
        capture_output=True,
        text=True,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "TZ": "UTC"},
    )
    return proc.returncode == 0 and proc.stdout.strip() == "commit"


def _git_last_commit_time(repo: Path, rel: str) -> dt.datetime | None:
    if not (repo / ".git").exists():
        return None
    proc = subprocess.run(
        ["git", "-C", str(repo), "log", "-1", "--format=%cI", "--", rel],
        capture_output=True,
        text=True,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "TZ": "UTC"},
    )
    if proc.returncode == 0 and proc.stdout.strip():
        return parse_utc(proc.stdout.strip())
    return None


def _normalize_cited_path(source_rel: str, raw_target: str) -> str | None:
    target = raw_target.strip().strip("<>").split("#", 1)[0].split("?", 1)[0]
    if not target or target.startswith(("http://", "https://", "mailto:", "file://", "/", "#")):
        return None
    if any(ch in target for ch in ("*", "{", "}", "<", ">", "$")):
        return None
    if target.startswith("./") or target.startswith("../"):
        joined = os.path.normpath(os.path.join(os.path.dirname(source_rel), target))
        return None if joined.startswith("..") else joined.replace("\\", "/")
    return os.path.normpath(target).replace("\\", "/")


def _extract_markdown_items(rel: str, text: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    citations: list[dict[str, Any]] = []
    items: list[dict[str, Any]] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for match in MD_LINK_RE.finditer(line):
            norm = _normalize_cited_path(rel, match.group(1))
            if norm:
                citations.append({"source": rel, "line": lineno, "path": norm})
        for match in BACKTICK_PATH_RE.finditer(line):
            norm = _normalize_cited_path(rel, match.group(1))
            if norm:
                citations.append({"source": rel, "line": lineno, "path": norm})

    for idx, match in enumerate(TASK_LINE_RE.finditer(text), start=1):
        box, task_id, body = match.group(1), match.group(2), match.group(3).strip()
        status = "done" if box.lower() == "x" else "open"
        receipt_match = RECEIPT_RE.search(body)
        flag_match = FLAG_REF_RE.search(body)
        items.append({
            "id": (task_id or f"{rel}#L{idx}").upper(),
            "title": body,
            "status": status,
            "source": rel,
            "receipt": receipt_match.group(0) if receipt_match else None,
            "flag": flag_match.group(1) if flag_match else None,
            "explicitId": bool(task_id),
        })

    for match in TABLE_STATUS_RE.finditer(text):
        task_id, status_col, owner_col, receipt_col = (g.strip() for g in match.groups())
        if task_id.lower() in ("id", "task", "item"):
            continue
        flag_match = FLAG_REF_RE.search(receipt_col)
        items.append({
            "id": task_id.upper(),
            "title": f"{task_id} ({status_col})",
            "status": status_col,
            "owner": owner_col if owner_col and owner_col not in ("-", "—") else None,
            "source": rel,
            "receipt": receipt_col if RECEIPT_RE.search(receipt_col) else None,
            "flag": flag_match.group(1) if flag_match else None,
            "explicitId": True,
        })
    return citations, items


def _read_json_file(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def collect_repo_snapshot(
    repo: Path,
    *,
    now: dt.datetime | None = None,
    stale_days: int = 30,
    orphan_hours: float = 48.0,
    verify_git_commits: bool = True,
) -> dict[str, Any]:
    """Scan a repository into a pure truth snapshot ready for `evaluate_ledger`."""
    repo_res = Path(repo).resolve()
    now_utc = now or dt.datetime.now(dt.timezone.utc)
    files = _git_files(repo_res)
    if files is None:
        files = _walk_files(repo_res)

    citations: list[dict[str, Any]] = []
    documents: list[dict[str, Any]] = []
    items: list[dict[str, Any]] = []
    feature_flags: dict[str, Any] = {}
    falsified_dead_ends: list[dict[str, Any]] = []
    all_texts: dict[str, str] = {}

    for rel in sorted(files):
        full = repo_res / rel
        if not full.is_file():
            continue
        suf = full.suffix.lower()
        if suf in (".md", ".json", ".txt", ".yml", ".yaml", ".py", ".ts", ".js", ".mjs"):
            try:
                if full.stat().st_size <= 512_000:
                    all_texts[rel] = full.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue

    for rel, text in all_texts.items():
        suf = Path(rel).suffix.lower()
        name = Path(rel).name
        if suf == ".md":
            md_cites, md_items = _extract_markdown_items(rel, text)
            citations.extend(md_cites)
            items.extend(md_items)
            if rel.startswith("docs/") or name not in ROOT_DOC_EXEMPT:
                if rel.startswith("docs/"):
                    meta_match = UPDATED_META_RE.search(text)
                    updated_dt = parse_utc(meta_match.group(1)) if meta_match else _git_last_commit_time(repo_res, rel)
                    if updated_dt is None:
                        updated_dt = dt.datetime.fromtimestamp((repo_res / rel).stat().st_mtime, tz=dt.timezone.utc)
                    referenced_by = [
                        other for other, body in all_texts.items()
                        if other != rel and (rel in body or Path(rel).name in body)
                    ]
                    documents.append({
                        "path": rel,
                        "updatedAt": updated_dt.isoformat(),
                        "referencedBy": sorted(referenced_by),
                    })
        elif suf == ".json":
            data = _read_json_file(repo_res / rel)
            if not isinstance(data, dict):
                continue
            if name in ("flags.json", "feature-flags.json") or "featureFlags" in data or "flags" in data:
                raw_flags = data.get("featureFlags") if isinstance(data.get("featureFlags"), dict) else data.get("flags")
                if isinstance(raw_flags, dict):
                    feature_flags.update(raw_flags)
                elif name in ("flags.json", "feature-flags.json"):
                    feature_flags.update({k: v for k, v in data.items() if k != "schema"})
            if isinstance(data.get("citedPaths"), list):
                for cited in data["citedPaths"]:
                    if isinstance(cited, str):
                        norm = _normalize_cited_path(rel, cited)
                        if norm:
                            citations.append({"source": rel, "line": 1, "path": norm})
            if isinstance(data.get("tasks"), list) or isinstance(data.get("items"), list):
                rows = data.get("tasks") if isinstance(data.get("tasks"), list) else data.get("items")
                for idx, row in enumerate(rows, start=1):
                    if not isinstance(row, dict):
                        continue
                    item = dict(row)
                    item.setdefault("id", f"{rel}#{idx}")
                    item["id"] = str(item["id"]).upper()
                    item.setdefault("source", rel)
                    item["explicitId"] = "id" in row
                    items.append(item)
            if isinstance(data.get("falsifiedDeadEnds"), list):
                for entry in data["falsifiedDeadEnds"]:
                    if isinstance(entry, dict):
                        rec = dict(entry)
                        rec.setdefault("source", rel)
                        falsified_dead_ends.append(rec)

    known_commits: dict[str, bool] = {}
    if verify_git_commits:
        for item in items:
            candidates: list[str] = []
            commit_val = item.get("commit")
            if isinstance(commit_val, str) and COMMIT_SHA_RE.fullmatch(commit_val.strip()):
                candidates.append(commit_val.strip())
            receipt_val = item.get("receipt") or item.get("proof")
            if isinstance(receipt_val, str):
                stripped = receipt_val.strip()
                if COMMIT_SHA_RE.fullmatch(stripped) and any(ch.isdigit() for ch in stripped):
                    candidates.append(stripped)
            for sha in candidates:
                if sha not in known_commits:
                    known_commits[sha] = _git_commit_exists(repo_res, sha)

    return {
        "repo": str(repo_res),
        "now": now_utc.isoformat(),
        "staleDays": stale_days,
        "orphanHours": orphan_hours,
        "existingPaths": sorted(files),
        "citations": citations,
        "documents": documents,
        "items": items,
        "featureFlags": feature_flags,
        "falsifiedDeadEnds": falsified_dead_ends,
        "knownCommits": known_commits,
    }


def _has_receipt(item: dict[str, Any], known_commits: dict[str, bool]) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    commit = item.get("commit")
    pr = item.get("pr")
    receipt = item.get("receipt") or item.get("proof")

    if isinstance(commit, str) and commit.strip():
        sha = commit.strip()
        if sha in known_commits and not known_commits[sha]:
            return False, ["unverified-commit"]
        return True, []
    if pr is not None and str(pr).strip():
        return True, []
    if isinstance(receipt, str) and receipt.strip():
        m = COMMIT_SHA_RE.fullmatch(receipt.strip())
        if m and m.group(1) in known_commits and not known_commits[m.group(1)]:
            return False, ["unverified-commit"]
        return True, []
    reasons.append("missing-receipt")
    return False, reasons


def _matches_dead_end(item: dict[str, Any], dead_end: dict[str, Any]) -> bool:
    haystack = " ".join(
        str(item.get(k) or "") for k in ("id", "title", "description", "notes", "approach", "deadEndId")
    )
    if not haystack.strip():
        return False
    de_id = str(dead_end.get("id") or "").strip()
    if de_id and str(item.get("deadEndId") or "").strip().lower() == de_id.lower():
        return True
    if de_id and re.search(rf"\b{re.escape(de_id)}\b", haystack, re.I):
        return True
    for pat in dead_end.get("patterns") or ():
        if isinstance(pat, str) and pat and re.search(pat, haystack, re.I):
            return True
    keywords = [str(kw).strip().lower() for kw in (dead_end.get("keywords") or ()) if str(kw).strip()]
    if keywords and all(kw in haystack.lower() for kw in keywords):
        return True
    return False


def evaluate_ledger(snapshot: dict[str, Any], *, now: dt.datetime | None = None) -> dict[str, Any]:
    """Pure deterministic 7-alarm evaluator. No disk/network I/O."""
    now_utc = now or parse_utc(snapshot.get("now")) or dt.datetime.now(dt.timezone.utc)
    stale_days = int(snapshot.get("staleDays", 30))
    orphan_hours = float(snapshot.get("orphanHours", 48.0))
    existing_paths = set(snapshot.get("existingPaths") or ())
    feature_flags = snapshot.get("featureFlags") or {}
    known_commits = snapshot.get("knownCommits") or {}
    known_owners = {str(o).strip().lower() for o in (snapshot.get("knownOwners") or ()) if str(o).strip()}

    alerts: list[dict[str, Any]] = []

    def add(code: str, ref: str, reasons: list[str], severity: str, detail: dict[str, Any] | None = None) -> None:
        entry: dict[str, Any] = {
            "code": code,
            "ref": ref,
            "severity": severity,
            "reasons": sorted(set(reasons)),
        }
        if detail:
            entry["detail"] = detail
        alerts.append(entry)

    # Alarm 1: DEAD_PATH_CITATION
    seen_dead: set[tuple[str, str]] = set()
    for cite in snapshot.get("citations") or ():
        path = str(cite.get("path") or "").strip()
        source = str(cite.get("source") or "unknown")
        if not path or path in existing_paths:
            continue
        key = (source, path)
        if key in seen_dead:
            continue
        seen_dead.add(key)
        add(
            "DEAD_PATH_CITATION",
            f"{source}->{path}",
            ["missing-path"],
            "error",
            {"source": source, "line": cite.get("line"), "citedPath": path},
        )

    # Alarm 2: STALE_OR_UNREFERENCED_DOC
    for doc in snapshot.get("documents") or ():
        doc_path = str(doc.get("path") or "")
        if not doc_path or Path(doc_path).name in ROOT_DOC_EXEMPT:
            continue
        reasons: list[str] = []
        updated = parse_utc(doc.get("updatedAt"))
        if updated is not None and (now_utc - updated) > dt.timedelta(days=stale_days):
            reasons.append("stale")
        refs = doc.get("referencedBy")
        if isinstance(refs, list) and len(refs) == 0:
            reasons.append("unreferenced")
        if reasons:
            add(
                "STALE_OR_UNREFERENCED_DOC",
                doc_path,
                reasons,
                "warning",
                {"updatedAt": doc.get("updatedAt"), "staleDays": stale_days},
            )

    # Alarms 3, 4, 5, 6 over items
    by_id: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    active_items: list[dict[str, Any]] = []
    for item in snapshot.get("items") or ():
        item_id = str(item.get("id") or "ITEM").upper()
        source = str(item.get("source") or "ledger")
        status = canonical_status(item.get("status"))
        if item.get("explicitId", True):
            by_id[item_id][source].add(status)

        # Alarm 3: CLAIMED_DONE_NO_RECEIPT
        if status == "done":
            ok_receipt, r_reasons = _has_receipt(item, known_commits)
            if not ok_receipt:
                add(
                    "CLAIMED_DONE_NO_RECEIPT",
                    item_id,
                    r_reasons,
                    "error",
                    {"source": source, "title": item.get("title")},
                )

            # Alarm 4: FLAG_OFF_HIDDEN_DONE
            flag_name = item.get("flag") or item.get("featureFlag") or item.get("feature_flag")
            if isinstance(flag_name, str) and flag_name.strip():
                flag_key = flag_name.strip()
                if flag_key in feature_flags and _is_flag_off(feature_flags[flag_key]):
                    if not item.get("darkLaunch") and item.get("rollout") != "staged":
                        add(
                            "FLAG_OFF_HIDDEN_DONE",
                            f"{item_id}:{flag_key}",
                            ["flag-off"],
                            "error",
                            {
                                "source": source,
                                "flag": flag_key,
                                "flagValue": _flag_value_label(feature_flags[flag_key]),
                            },
                        )

        # Alarm 6: ORPHANED_ACTIVE_WORK
        if status == "in_progress":
            active_items.append(item)
            o_reasons: list[str] = []
            owner = str(item.get("owner") or "").strip()
            if not owner or owner.lower() in ("none", "unassigned", "tbd", "unknown"):
                o_reasons.append("no-owner")
            elif known_owners and owner.lower() not in known_owners:
                o_reasons.append("unknown-owner")

            last_act = parse_utc(item.get("lastActivityAt") or item.get("updatedAt"))
            if last_act is not None and (now_utc - last_act) > dt.timedelta(hours=orphan_hours):
                o_reasons.append("stale-activity")

            if item.get("leaseExpired") is True:
                o_reasons.append("expired-lease")
            lease_exp = parse_utc(item.get("leaseExpiresAt"))
            if lease_exp is not None and lease_exp < now_utc:
                o_reasons.append("expired-lease")

            if o_reasons:
                add(
                    "ORPHANED_ACTIVE_WORK",
                    item_id,
                    o_reasons,
                    "warning",
                    {"source": source, "owner": owner or None},
                )
        elif status == "open":
            active_items.append(item)

    # Alarm 5: CONFLICTING_STATUS
    for item_id, file_statuses in sorted(by_id.items()):
        distinct_states = {st for states in file_statuses.values() for st in states if st != "unknown"}
        if len(distinct_states) > 1 and len(file_statuses) >= 2:
            add(
                "CONFLICTING_STATUS",
                item_id,
                ["status-conflict"],
                "error",
                {"statuses": {src: sorted(sts) for src, sts in sorted(file_statuses.items())}},
            )

    # Alarm 7: FALSIFIED_DEAD_END_REATTEMPT
    dead_ends = snapshot.get("falsifiedDeadEnds") or ()
    for de in dead_ends:
        de_id = str(de.get("id") or "DEAD-END")
        reopened = bool(de.get("reopened")) and bool(str(de.get("newEvidence") or "").strip())
        if str(de.get("status") or "").lower() == "reattempting" and not reopened:
            add(
                "FALSIFIED_DEAD_END_REATTEMPT",
                de_id,
                ["unjustified-reattempt"],
                "critical",
                {"tried": de.get("tried"), "why": de.get("why"), "instead": de.get("instead")},
            )
        if reopened:
            continue
        for item in active_items:
            if item.get("overrideReason") and item.get("newEvidence"):
                continue
            if _matches_dead_end(item, de):
                item_id = str(item.get("id") or "ITEM").upper()
                add(
                    "FALSIFIED_DEAD_END_REATTEMPT",
                    f"{item_id}->{de_id}",
                    ["reattempts-falsified-dead-end"],
                    "critical",
                    {
                        "itemId": item_id,
                        "deadEndId": de_id,
                        "why": de.get("why"),
                        "instead": de.get("instead"),
                    },
                )

    alerts.sort(key=lambda a: (SEVERITY_ORDER.get(a["severity"], 9), a["code"], a["ref"]))
    counts = dict(sorted(Counter(a["code"] for a in alerts).items()))
    return {
        "schema": SCHEMA,
        "utc": now_utc.isoformat(),
        "checkedAlarms": len(ALARM_CODES),
        "clean": len(alerts) == 0,
        "totalAlerts": len(alerts),
        "counts": counts,
        "alerts": alerts,
    }


def scan_repo(
    repo: Path,
    *,
    now: dt.datetime | None = None,
    stale_days: int = 30,
    orphan_hours: float = 48.0,
    verify_git_commits: bool = True,
) -> dict[str, Any]:
    snapshot = collect_repo_snapshot(
        repo,
        now=now,
        stale_days=stale_days,
        orphan_hours=orphan_hours,
        verify_git_commits=verify_git_commits,
    )
    return evaluate_ledger(snapshot, now=now)


def render_markdown(report: dict[str, Any]) -> str:
    lines = [
        f"# Truth Alarms Ledger · {report['utc']} · {report['totalAlerts']} alerts",
        "",
        f"- Status: **{'CLEAN' if report['clean'] else 'DRIFT DETECTED'}** ({report['checkedAlarms']} alarm rules checked)",
    ]
    if report["counts"]:
        lines.append("")
        lines.append("## Alarm Counts")
        for code, count in report["counts"].items():
            lines.append(f"- `{code}`: {count}")
        lines.append("")
        lines.append("## Alerts")
        for alert in report["alerts"]:
            lines.append(
                f"- **[{alert['severity'].upper()}]** `{alert['code']}` `{alert['ref']}` ({', '.join(alert['reasons'])})"
            )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="7-Alarm deterministic truth ledger checker.")
    parser.add_argument("--repo", type=Path, default=Path("."))
    parser.add_argument("--snapshot", type=Path, default=None, help="Evaluate a pre-built snapshot JSON file instead of scanning --repo.")
    parser.add_argument("--now", default=None, help="Fixed UTC ISO-8601 timestamp for deterministic evaluation.")
    parser.add_argument("--stale-days", type=int, default=30)
    parser.add_argument("--orphan-hours", type=float, default=48.0)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--check", action="store_true", help="Exit 1 if any alarm fired.")
    args = parser.parse_args(argv)

    now_utc = parse_utc(args.now) if args.now else None
    if args.snapshot:
        snap = json.loads(args.snapshot.read_text(encoding="utf-8"))
        report = evaluate_ledger(snap, now=now_utc)
    else:
        report = scan_repo(args.repo, now=now_utc, stale_days=args.stale_days, orphan_hours=args.orphan_hours)

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(render_markdown(report), end="")
    return 1 if (args.check and not report["clean"]) else 0


if __name__ == "__main__":
    sys.exit(main())
