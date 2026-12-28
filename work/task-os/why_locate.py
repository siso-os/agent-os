#!/usr/bin/env python3
"""Causal hop explainer and live-line `locate()` anchor resolver.

Given a bundle of multi-hop failure signals and a causal rule table:
  - Separates primary root cause from downstream cascades (`followedFrom`)
  - Produces an order-invariant verdict (shuffling input signals never changes output)
  - Explicitly returns `verdict: "unknown"` with `silentHops` when evidence is
    insufficient — never fabricates a root cause
  - Dynamically resolves suspect `file:line` pointers against live repo files,
    raising `DriftError` if a cited anchor line was deleted or moved away
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import datetime as dt
import json
from pathlib import Path
import sys
from typing import Any, Callable

SCHEMA = "agent-os.why-locate/1"
DEFAULT_HOPS: tuple[str, ...] = ("host", "database", "worker", "gateway", "client")
FOLLOWS_WITHIN_MS = 120_000


class DriftError(RuntimeError):
    """Raised when a suspect anchor line can no longer be found in the live repo."""


@dataclass(frozen=True)
class Suspect:
    file: str
    anchor: str
    why: str
    expected_line: int | None = None


@dataclass(frozen=True)
class Fix:
    run: str
    next_step: str


@dataclass(frozen=True)
class Signal:
    at_ms: int
    hop: str
    kind: str
    metrics: dict[str, Any]


@dataclass(frozen=True)
class Observation:
    at_ms: int
    hop: str
    what: str


@dataclass(frozen=True)
class MatchFound:
    from_ms: int
    until_ms: int
    says: str
    seen: tuple[Observation, ...]


@dataclass(frozen=True)
class FailureRule:
    id: str
    hop: str
    caused_by: tuple[str, ...]
    suspects: tuple[Suspect, ...]
    fix: Fix
    find: Callable[[list[Signal]], MatchFound | None]


def _iso(ms: int) -> str:
    return dt.datetime.fromtimestamp(ms / 1000.0, tz=dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_at_ms(raw: Any) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = int(raw)
        return val if val >= 0 else None
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = dt.datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt.timezone.utc)
            return int(parsed.timestamp() * 1000)
        except ValueError:
            return None
    return None


def _num(sig: Signal, key: str) -> float | None:
    val = sig.metrics.get(key)
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    return float(val)


def read_bundle(bundle: Any) -> tuple[list[Signal], int]:
    """Parse a raw JSON bundle into typed `Signal` objects plus `notUnderstood` count."""
    if not isinstance(bundle, dict):
        raise ValueError("bundle must be a JSON object")
    raw_signals = bundle.get("signals")
    if raw_signals is None:
        raw_signals = []
        for hop_name, entries in bundle.items():
            if isinstance(entries, list):
                for entry in entries:
                    if isinstance(entry, dict):
                        raw_signals.append({"hop": hop_name, **entry})
                    else:
                        raw_signals.append(entry)
    if not isinstance(raw_signals, list):
        raise ValueError("bundle signals must be a list")

    signals: list[Signal] = []
    not_understood = 0
    for item in raw_signals:
        if not isinstance(item, dict):
            not_understood += 1
            continue
        at_ms = _parse_at_ms(item.get("at") if "at" in item else item.get("atMs"))
        hop = item.get("hop")
        kind = item.get("kind")
        if at_ms is None or not isinstance(hop, str) or not hop.strip() or not isinstance(kind, str) or not kind.strip():
            not_understood += 1
            continue
        metrics = item.get("metrics")
        if not isinstance(metrics, dict):
            metrics = {k: v for k, v in item.items() if k not in ("at", "atMs", "hop", "kind")}
        signals.append(Signal(at_ms=at_ms, hop=hop.strip(), kind=kind.strip(), metrics=dict(metrics)))
    return signals, not_understood


def _make_found(observations: list[Observation], says: str) -> MatchFound | None:
    if not observations:
        return None
    ordered = tuple(sorted(observations, key=lambda o: (o.at_ms, o.hop, o.what)))
    return MatchFound(
        from_ms=ordered[0].at_ms,
        until_ms=ordered[-1].at_ms,
        says=says,
        seen=ordered,
    )


def _match_host_memory(signals: list[Signal]) -> MatchFound | None:
    obs: list[Observation] = []
    peak = 0.0
    for s in signals:
        if s.hop != "host" or s.kind != "memory":
            continue
        pct = _num(s, "stallPct")
        oom = s.metrics.get("oomKill") is True
        if pct is not None and pct >= 20.0:
            peak = max(peak, pct)
            obs.append(Observation(s.at_ms, "host", f"host memory pressure stalled tasks for {round(pct)}% of interval"))
        elif oom:
            obs.append(Observation(s.at_ms, "host", "host kernel triggered OOM kill"))
    if not obs:
        return None
    detail = f"peak {round(peak)}% stall" if peak > 0 else "OOM kill"
    return _make_found(obs, f"Host memory limit saturated ({detail}), stalling downstream workers.")


def _match_db_locks(signals: list[Signal]) -> MatchFound | None:
    obs: list[Observation] = []
    max_wait = 0.0
    for s in signals:
        if s.hop != "database" or s.kind != "lock":
            continue
        wait_ms = _num(s, "lockWaitMs")
        busy = _num(s, "busyErrors")
        if wait_ms is not None and wait_ms >= 500.0:
            max_wait = max(max_wait, wait_ms)
            obs.append(Observation(s.at_ms, "database", f"database lock wait reached {int(wait_ms)} ms"))
        elif busy is not None and busy >= 3.0:
            obs.append(Observation(s.at_ms, "database", f"database returned {int(busy)} busy errors"))
    if not obs:
        return None
    return _make_found(obs, f"Database lock contention delayed writes (peak {int(max_wait)} ms wait).")


def _match_worker_stall(signals: list[Signal]) -> MatchFound | None:
    obs: list[Observation] = []
    max_stall = 0.0
    for s in signals:
        if s.hop != "worker" or s.kind != "heartbeat":
            continue
        stall = _num(s, "stallMs")
        if stall is not None and stall >= 5000.0:
            max_stall = max(max_stall, stall)
            obs.append(Observation(s.at_ms, "worker", f"worker queue stalled for {int(stall)} ms"))
    if not obs:
        return None
    return _make_found(obs, f"Worker queue stalled for up to {int(max_stall)} ms.")


def _match_gateway_timeout(signals: list[Signal]) -> MatchFound | None:
    obs: list[Observation] = []
    for s in signals:
        if s.hop != "gateway" or s.kind != "http":
            continue
        status = _num(s, "status")
        timeout = s.metrics.get("upstreamTimeout") is True
        if status in (502.0, 504.0) or timeout:
            code_label = int(status) if status is not None else 504
            obs.append(Observation(s.at_ms, "gateway", f"gateway returned HTTP {code_label} upstream timeout"))
    if not obs:
        return None
    return _make_found(obs, "Gateway timed out waiting for upstream workers.")


def _match_client_failure(signals: list[Signal]) -> MatchFound | None:
    obs: list[Observation] = []
    for s in signals:
        if s.hop != "client" or s.kind != "request":
            continue
        failed = _num(s, "failed")
        if failed is not None and failed >= 1.0:
            obs.append(Observation(s.at_ms, "client", f"client recorded {int(failed)} failed request(s)"))
    if not obs:
        return None
    return _make_found(obs, "Client requests failed after upstream timeouts.")


DEFAULT_RULES: tuple[FailureRule, ...] = (
    FailureRule(
        id="host_memory_pressure",
        hop="host",
        caused_by=(),
        suspects=(
            Suspect(
                file="work/task-os/why_locate.py",
                anchor="def _match_host_memory(",
                why="host memory pressure detector threshold",
            ),
        ),
        fix=Fix(
            run="free -m && ps -eo pid,comm,rss --sort=-rss | head -n 10",
            next_step="Reduce concurrent workers or raise the host memory limit before retrying.",
        ),
        find=_match_host_memory,
    ),
    FailureRule(
        id="db_lock_contention",
        hop="database",
        caused_by=("host_memory_pressure",),
        suspects=(
            Suspect(
                file="work/task-os/why_locate.py",
                anchor="def _match_db_locks(",
                why="database lock wait detector threshold",
            ),
        ),
        fix=Fix(
            run="sqlite3 state.db 'PRAGMA busy_timeout; PRAGMA journal_mode;'",
            next_step="Enable WAL mode and serialize bursty write transactions.",
        ),
        find=_match_db_locks,
    ),
    FailureRule(
        id="worker_queue_stall",
        hop="worker",
        caused_by=("host_memory_pressure", "db_lock_contention"),
        suspects=(
            Suspect(
                file="work/task-os/why_locate.py",
                anchor="def _match_worker_stall(",
                why="worker stall heartbeat threshold",
            ),
        ),
        fix=Fix(
            run="ps -ef | grep worker",
            next_step="Inspect worker queue depth and recycle wedged workers.",
        ),
        find=_match_worker_stall,
    ),
    FailureRule(
        id="gateway_upstream_timeout",
        hop="gateway",
        caused_by=("worker_queue_stall", "db_lock_contention", "host_memory_pressure"),
        suspects=(
            Suspect(
                file="work/task-os/why_locate.py",
                anchor="def _match_gateway_timeout(",
                why="gateway upstream timeout detector",
            ),
        ),
        fix=Fix(
            run="curl -fsS http://127.0.0.1:8080/health",
            next_step="Verify upstream worker liveness before adjusting gateway timeout budgets.",
        ),
        find=_match_gateway_timeout,
    ),
    FailureRule(
        id="client_request_failed",
        hop="client",
        caused_by=("gateway_upstream_timeout", "worker_queue_stall"),
        suspects=(
            Suspect(
                file="work/task-os/why_locate.py",
                anchor="def _match_client_failure(",
                why="client failure counter detector",
            ),
        ),
        fix=Fix(
            run="curl -i http://127.0.0.1:8080/status",
            next_step="Check upstream gateway and worker logs before retrying client requests.",
        ),
        find=_match_client_failure,
    ),
)


def _canonical_sort_signals(signals: list[Signal], hops: tuple[str, ...]) -> list[Signal]:
    hop_rank = {h: idx for idx, h in enumerate(hops)}
    return sorted(
        signals,
        key=lambda s: (
            s.at_ms,
            hop_rank.get(s.hop, len(hops)),
            s.hop,
            s.kind,
            json.dumps(s.metrics, sort_keys=True, separators=(",", ":")),
        ),
    )


def _cause_of(
    match: tuple[FailureRule, MatchFound],
    all_matches: list[tuple[FailureRule, MatchFound]],
    follows_within_ms: int,
) -> tuple[FailureRule, MatchFound] | None:
    rule, found = match
    for cand_rule, cand_found in all_matches:
        if cand_rule.id == rule.id:
            continue
        if (
            cand_rule.id in rule.caused_by
            and cand_found.from_ms <= found.from_ms <= cand_found.until_ms + follows_within_ms
        ):
            return (cand_rule, cand_found)
    return None


def explain(
    signals: list[Signal],
    *,
    rules: tuple[FailureRule, ...] = DEFAULT_RULES,
    hops: tuple[str, ...] | None = None,
    follows_within_ms: int = FOLLOWS_WITHIN_MS,
) -> dict[str, Any]:
    """Pure causal explainer: returns `verdict: 'explained'` or `verdict: 'unknown'`."""
    known_hops = hops or tuple(dict.fromkeys([*DEFAULT_HOPS, *(r.hop for r in rules)]))
    ordered = _canonical_sort_signals(signals, known_hops)
    spoke = {s.hop for s in ordered}
    silent_hops = [h for h in known_hops if h not in spoke]

    rule_order = {r.id: idx for idx, r in enumerate(rules)}
    matches: list[tuple[FailureRule, MatchFound]] = []
    for rule in rules:
        found = rule.find(ordered)
        if found is not None:
            matches.append((rule, found))
    matches.sort(key=lambda pair: (pair[1].from_ms, rule_order[pair[0].id]))

    root = next((m for m in matches if _cause_of(m, matches, follows_within_ms) is None), None)
    if root is None:
        base = "The bundle holds no signal at all." if not ordered else "No known failure class explains the observed signals."
        cause = base if not silent_hops else f"{base} Nothing was heard from: {', '.join(silent_hops)}."
        return {
            "schema": SCHEMA,
            "verdict": "unknown",
            "cause": cause,
            "silentHops": silent_hops,
        }

    root_rule, root_found = root

    def traces_to_root(item: tuple[FailureRule, MatchFound]) -> bool:
        cur: tuple[FailureRule, MatchFound] | None = item
        visited: set[str] = set()
        while cur is not None and cur[0].id not in visited:
            if cur[0].id == root_rule.id:
                return True
            visited.add(cur[0].id)
            cur = _cause_of(cur, matches, follows_within_ms)
        return False

    hops_that_said = len({
        obs.hop
        for pair in matches
        if traces_to_root(pair)
        for obs in pair[1].seen
    })

    timeline_raw = [
        (obs.at_ms, obs.hop, obs.what, pair[0].id)
        for pair in matches
        for obs in pair[1].seen
    ]
    timeline_raw.sort(key=lambda t: (t[0], t[1], t[3], t[2]))
    timeline = [
        {"at": _iso(at_ms), "hop": hop, "what": what, "of": of_id}
        for at_ms, hop, what, of_id in timeline_raw
    ]

    also = []
    for pair in matches:
        if pair[0].id == root_rule.id:
            continue
        parent = _cause_of(pair, matches, follows_within_ms)
        also.append({
            "failure": pair[0].id,
            "says": pair[1].says,
            "followedFrom": parent[0].id if parent is not None else None,
        })

    return {
        "schema": SCHEMA,
        "verdict": "explained",
        "cause": root_found.says,
        "failure": root_rule.id,
        "hop": root_rule.hop,
        "from": _iso(root_found.from_ms),
        "until": _iso(root_found.until_ms),
        "hopsThatSaid": hops_that_said,
        "timeline": timeline,
        "suspects": [
            {"file": s.file, "anchor": s.anchor, "why": s.why}
            for s in root_rule.suspects
        ],
        "fix": {"run": root_rule.fix.run, "next": root_rule.fix.next_step},
        "also": also,
        "silentHops": silent_hops,
    }


def locate(suspect: Suspect, repo_root: Path, *, strict_line: bool = False) -> dict[str, Any]:
    """Resolve `suspect.anchor` against live `repo_root / suspect.file`.

    Raises `DriftError` if the file is missing, the anchor line disappeared, or
    (when `strict_line=True` and `expected_line` is set) the line number drifted.
    """
    target = Path(repo_root).resolve() / suspect.file
    if not target.is_file():
        raise DriftError(f"suspect file missing: {suspect.file}")
    lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    for idx, line in enumerate(lines, start=1):
        if suspect.anchor in line:
            if strict_line and suspect.expected_line is not None and idx != suspect.expected_line:
                raise DriftError(
                    f"{suspect.file} anchor {suspect.anchor!r} moved from line {suspect.expected_line} to {idx}"
                )
            return {
                "at": f"{suspect.file}:{idx}",
                "file": suspect.file,
                "line": idx,
                "why": suspect.why,
            }
    raise DriftError(f"{suspect.file} no longer holds anchor {suspect.anchor!r}")


def answer(
    bundle: Any,
    repo_root: Path,
    *,
    rules: tuple[FailureRule, ...] = DEFAULT_RULES,
    hops: tuple[str, ...] | None = None,
    strict_line: bool = False,
) -> dict[str, Any]:
    """Parse bundle, compute causal verdict, and live-locate every suspect anchor."""
    signals, not_understood = read_bundle(bundle)
    result = explain(signals, rules=rules, hops=hops)
    located: list[dict[str, Any]] = []
    if result["verdict"] == "explained":
        rule_by_id = {r.id: r for r in rules}
        root_rule = rule_by_id[result["failure"]]
        located = [locate(s, repo_root, strict_line=strict_line) for s in root_rule.suspects]
    result["where"] = located
    result["read"] = {"signals": len(signals), "notUnderstood": not_understood}
    return result


def render_text(result: dict[str, Any]) -> str:
    if result["verdict"] == "unknown":
        lines = [f"verdict: unknown", f"cause: {result['cause']}"]
        if result.get("silentHops"):
            lines.append(f"silent hops: {', '.join(result['silentHops'])}")
        return "\n".join(lines) + "\n"
    lines = [
        f"verdict: explained ({result['failure']} @ {result['hop']})",
        f"cause: {result['cause']}",
        f"window: {result['from']} -> {result['until']} ({result['hopsThatSaid']} hop(s) agreed)",
    ]
    for loc in result.get("where", []):
        lines.append(f"suspect: {loc['at']} — {loc['why']}")
    for cascade in result.get("also", []):
        origin = cascade["followedFrom"] or "independent"
        lines.append(f"cascade: {cascade['failure']} (followedFrom={origin}) — {cascade['says']}")
    lines.append(f"check: {result['fix']['run']}")
    lines.append(f"next: {result['fix']['next']}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Causal hop explainer and live-line anchor locator.")
    parser.add_argument("--bundle", type=Path, required=True, help="Path to JSON bundle file.")
    parser.add_argument("--repo", type=Path, default=Path("."))
    parser.add_argument("--strict-line", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    try:
        raw = json.loads(args.bundle.read_text(encoding="utf-8"))
        res = answer(raw, args.repo, strict_line=args.strict_line)
    except (OSError, json.JSONDecodeError, ValueError, DriftError) as exc:
        print(f"why_locate error: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print(render_text(res), end="")
    return 0 if res["verdict"] == "explained" else 3


if __name__ == "__main__":
    sys.exit(main())
