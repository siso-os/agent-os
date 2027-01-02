"""GQ-023 Cost-per-Accepted-Change Meter and mature-change receipt evaluator.

Absorbed from Bedrock's ``packages/think/gq023-meter.ts`` and ``token-ledger.ts`` into
``agent-os`` per ADR-0031. Measures real engineering output without Goodharting:
- Only independent change receipts that are merged, unreverted for >=14 calendar days,
  and reached DEV count in the accepted-change denominator.
- Meta-only commits (docs/skills/evals/JSON registries) are tracked separately and
  fail GQ-023 falsifier-2 when meta-only churn exceeds 20% (> 1 in 5 commits).
- Missing observed tokens, missing mature receipts, <5 commits, or 0 git remotes fail
  closed as ``UNMEASURABLE`` (exit 2) rather than fabricating a zero cost.
"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
import re
import subprocess
from typing import Any, Mapping, Sequence

_META_PATH_RE = re.compile(
    r"(^|/)(docs|skills|corpus|GOD-QUESTIONS|GOALS|plans|audits|evals|\.github|\.agents)/"
    r"|(^|/)(README|AGENTS|CLAUDE|FIRST-PRINCIPLES-OS|REPO-MAP|OBJECTIVES).*\.md$"
    r"|(^|/)[A-Z0-9_-]+\.json$|\.(md|jsonl)$"
)
_DAY_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_RECEIPT_KEYS = frozenset({"id", "mergedDay", "merged", "reverted14d", "reachedDev"})
_EVIDENCE_KEYS = frozenset({"repo", "from", "to", "asOf", "tokensObserved", "receipts"})


def is_meta_only_path(file_path: str) -> bool:
    return bool(_META_PATH_RE.search(file_path))


def parse_calendar_day(day_str: str) -> date | None:
    if not isinstance(day_str, str):
        return None
    m = _DAY_RE.fullmatch(day_str)
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def is_calendar_day(day_str: str) -> bool:
    return parse_calendar_day(day_str) is not None


def divide_half_up(numerator: int, denominator: int) -> int:
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    return (numerator * 2 + denominator) // (denominator * 2)


def _change_state(receipt: Mapping[str, Any], as_of: date) -> str:
    if receipt["merged"] is not True:
        return "notMerged"
    if receipt["reverted14d"] is not False:
        return "reverted"
    if receipt["reachedDev"] is not True:
        return "notOnDev"
    merged_day = parse_calendar_day(receipt["mergedDay"])
    if merged_day is None:
        return "notMerged"
    return "accepted" if (as_of - merged_day).days >= 14 else "pending"


def is_accepted(receipt: Mapping[str, Any], as_of_str: str) -> bool:
    as_of = parse_calendar_day(as_of_str)
    rid = receipt.get("id")
    if as_of is None or not isinstance(rid, str) or not rid or rid != rid.strip():
        return False
    if parse_calendar_day(receipt.get("mergedDay", "")) is None:
        return False
    return _change_state(receipt, as_of) == "accepted"


def validate_receipts(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise ValueError("BAD_RECEIPT: receipts must be a list")
    seen_ids: set[str] = set()
    validated: list[dict[str, Any]] = []
    for idx, item in enumerate(value):
        if not isinstance(item, dict) or set(item.keys()) - _RECEIPT_KEYS:
            raise ValueError(f"BAD_RECEIPT: receipt {idx}: invalid shape")
        rid = item.get("id")
        merged_day = item.get("mergedDay")
        merged = item.get("merged")
        reverted = item.get("reverted14d")
        reached = item.get("reachedDev")
        if (
            not isinstance(rid, str)
            or not rid
            or rid != rid.strip()
            or not isinstance(merged_day, str)
            or not is_calendar_day(merged_day)
            or not isinstance(merged, bool)
            or not isinstance(reverted, bool)
            or not isinstance(reached, bool)
        ):
            raise ValueError(f"BAD_RECEIPT: receipt {idx}: expected unique id, YYYY-MM-DD mergedDay, and 3 bools")
        if rid in seen_ids:
            raise ValueError(f"DUPLICATE_RECEIPT: receipt {idx}: duplicate change id {rid}")
        seen_ids.add(rid)
        validated.append(
            {
                "id": rid,
                "mergedDay": merged_day,
                "merged": merged,
                "reverted14d": reverted,
                "reachedDev": reached,
            }
        )
    return validated


def tally_changes(receipts_raw: Any, window: Mapping[str, str], as_of_str: str) -> dict[str, Any]:
    """Tally mature accepted, pending, and rejected change receipts within an inclusive UTC window."""
    as_of = parse_calendar_day(as_of_str)
    win_from = parse_calendar_day(window.get("from", ""))
    win_to = parse_calendar_day(window.get("to", ""))
    if as_of is None or win_from is None or win_to is None or win_from > win_to:
        raise ValueError("BAD_DAY: invalid window or asOf date")

    receipts = validate_receipts(receipts_raw)
    rejected = {"notMerged": 0, "reverted": 0, "notOnDev": 0, "outsideWindow": 0}
    accepted = 0
    pending = 0
    for r in receipts:
        mday = parse_calendar_day(r["mergedDay"])
        assert mday is not None
        if not (win_from <= mday <= win_to):
            rejected["outsideWindow"] += 1
            continue
        state = _change_state(r, as_of)
        if state == "accepted":
            accepted += 1
        elif state == "pending":
            pending += 1
        else:
            rejected[state] += 1
    return {
        "receipts": len(receipts),
        "acceptedChanges": accepted,
        "pendingChanges": pending,
        "rejected": rejected,
    }


def cost_per_accepted_change(
    *,
    tokens_observed: int,
    shadow_cost_minor: int,
    receipts: Sequence[Mapping[str, Any]],
    window: Mapping[str, str],
    today: str,
) -> dict[str, Any]:
    """Compute integer-exact shadow cost and tokens per mature accepted change (fail-closed UNMEASURABLE)."""
    today_d = parse_calendar_day(today)
    win_to = parse_calendar_day(window.get("to", ""))
    if today_d is None or win_to is None or win_to > today_d:
        raise ValueError("BAD_DAY: window ends after observation day")
    if isinstance(tokens_observed, bool) or not isinstance(tokens_observed, int) or tokens_observed < 0:
        raise ValueError("BAD_FIELD: tokens_observed must be a non-negative int")
    if isinstance(shadow_cost_minor, bool) or not isinstance(shadow_cost_minor, int) or shadow_cost_minor < 0:
        raise ValueError("FLOAT_MONEY: shadow_cost_minor must be a non-negative integer minor unit")

    tallied = tally_changes(list(receipts), window, today)
    accepted = tallied["acceptedChanges"]
    reasons: list[str] = []
    if accepted == 0:
        reasons.append("zero mature changes (merged 14+ days ago, unreverted, on DEV) in the window: cost per change is undefined")
    if tokens_observed == 0:
        reasons.append("zero tokens in the window: usage telemetry is missing, not free")
    measured = len(reasons) == 0
    return {
        "schema": "siso.gq023-cost-bridge/1",
        "window": {"from": window["from"], "to": window["to"]},
        **tallied,
        "tokens": tokens_observed,
        "shadowCostMinor": shadow_cost_minor,
        "costPerAcceptedChangeMinor": divide_half_up(shadow_cost_minor, accepted) if measured else None,
        "tokensPerAcceptedChange": divide_half_up(tokens_observed, accepted) if measured else None,
        "exit": 0 if measured else 2,
        "verdict": "MEASURED" if measured else "UNMEASURABLE",
        "reasons": reasons,
    }


def _read_evidence(evidence: Any, repo: str, window_days: int, today: date) -> dict[str, Any] | None:
    if not isinstance(evidence, dict) or evidence.get("repo") != repo or (set(evidence.keys()) - _EVIDENCE_KEYS):
        return None
    f_str, t_str, a_str = evidence.get("from"), evidence.get("to"), evidence.get("asOf")
    f_d, t_d, a_d = parse_calendar_day(f_str), parse_calendar_day(t_str), parse_calendar_day(a_str)
    if f_d is None or t_d is None or a_d is None:
        return None
    if t_d > a_d or a_d > today or (t_d - f_d).days != (window_days - 1):
        return None
    return {
        "window": {"from": f_str, "to": t_str},
        "asOf": a_str,
        "tokensObserved": evidence.get("tokensObserved"),
        "receipts": evidence.get("receipts"),
    }


def measure_gq023(
    repo_path: str | Path,
    *,
    window_days: int = 14,
    evidence: Any = None,
    today_override: str | None = None,
) -> dict[str, Any]:
    """Measure GQ-023 cost per accepted change and meta-churn ratio for a git repository."""
    if isinstance(window_days, bool) or not isinstance(window_days, int) or window_days < 1:
        raise ValueError("Expected a positive whole number of days")

    def git(args: Sequence[str]) -> str:
        proc = subprocess.run(
            ["git", "-C", str(repo_path), *args],
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    repo = git(["rev-parse", "--show-toplevel"])
    head_sha = git(["rev-parse", "--revs-only", "HEAD"])
    has_remote = bool(git(["remote"]))
    today_d = parse_calendar_day(today_override) if today_override else date.today()
    if today_d is None:
        raise ValueError("Invalid today_override date")
    today_str = today_d.isoformat()

    reasons: list[str] = []
    parsed_ev = _read_evidence(evidence, repo, window_days, today_d)
    if parsed_ev is None and evidence is not None and not isinstance(evidence, int):
        reasons.append("Invalid evidence or repository/window mismatch.")

    window = parsed_ev["window"] if parsed_ev else {
        "from": (today_d - timedelta(days=window_days - 1)).isoformat(),
        "to": today_str,
    }
    as_of = parsed_ev["asOf"] if parsed_ev else today_str
    raw_tokens = parsed_ev["tokensObserved"] if parsed_ev else evidence
    tokens_observed = (
        raw_tokens
        if isinstance(raw_tokens, int) and not isinstance(raw_tokens, bool) and raw_tokens >= 0
        else None
    )

    try:
        changes = tally_changes(parsed_ev["receipts"] if parsed_ev else [], window, as_of)
    except ValueError:
        reasons.append("Invalid or duplicate change receipts.")
        changes = tally_changes([], window, as_of)

    accepted_changes = changes["acceptedChanges"]
    raw_log = (
        git(
            [
                "log",
                f"--since={window['from']}T00:00:00Z",
                f"--until={window['to']}T23:59:59Z",
                "--no-merges",
                "--pretty=format:===COMMIT===%H|%s",
                "--numstat",
                head_sha,
            ]
        )
        if head_sha
        else ""
    )

    total_commits = product_commits = meta_only_commits = reverted_commits = 0
    lines_added = lines_deleted = 0
    for block in (b for b in raw_log.split("===COMMIT===") if b):
        lines = [ln for ln in block.split("\n") if ln.strip()]
        header = lines[0] if lines else ""
        subject = header.split("|", 1)[1] if "|" in header else ""
        total_commits += 1
        if re.match(r"^revert\b", subject, re.I) or re.search(r"this reverts commit", block, re.I):
            reverted_commits += 1
        touches_product = False
        for stat_line in lines[1:]:
            parts = stat_line.split("\t")
            if len(parts) < 3:
                continue
            try:
                lines_added += int(parts[0])
            except ValueError:
                pass
            try:
                lines_deleted += int(parts[1])
            except ValueError:
                pass
            file_path = "\t".join(parts[2:])
            if not is_meta_only_path(file_path):
                touches_product = True
        if touches_product:
            product_commits += 1
        else:
            meta_only_commits += 1

    meta_only_ratio = round(meta_only_commits / total_commits, 4) if total_commits > 0 else 0.0
    deletion_ratio = round(lines_deleted / lines_added, 4) if lines_added > 0 else 0.0
    if not tokens_observed:
        reasons.append("Missing, invalid or zero observed usage.")
    if not accepted_changes:
        reasons.append("No mature accepted change receipts in the window.")
    if not has_remote:
        reasons.append("Repo has 0 git remotes.")
    if total_commits < 5:
        reasons.append(f"Only {total_commits} commits in {window_days}d window (minimum 5).")

    meta_churn_exceeded = (meta_only_commits * 5) > total_commits
    exit_code = 2 if reasons else (1 if meta_churn_exceeded else 0)
    if meta_churn_exceeded:
        reasons.append(f"metaOnlyRatio {meta_only_ratio} exceeds GQ-023 falsifier-2 cap of 0.20.")
    verdict = "PASS" if exit_code == 0 else ("FAIL" if exit_code == 1 else "UNMEASURABLE")
    return {
        "schema": "siso.gq023-meter/1",
        "repo": repo,
        "headSha": head_sha,
        "windowDays": window_days,
        "window": window,
        "asOf": as_of,
        "tokensObserved": tokens_observed,
        **changes,
        "hasRemote": has_remote,
        "totalCommits": total_commits,
        "productCommits": product_commits,
        "metaOnlyCommits": meta_only_commits,
        "revertedCommits": reverted_commits,
        "metaOnlyRatio": meta_only_ratio,
        "metaChurnExceeded": meta_churn_exceeded,
        "linesAdded": lines_added,
        "linesDeleted": lines_deleted,
        "deletionRatio": deletion_ratio,
        "acceptedProductCommits": accepted_changes,
        "costPerAcceptedChangeTokens": None if (exit_code == 2 or tokens_observed is None) else divide_half_up(tokens_observed, accepted_changes),
        "exit": exit_code,
        "verdict": verdict,
        "reasons": reasons,
    }
