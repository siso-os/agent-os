"""Living Problem Graph core: zero stored verdicts, acyclic DAG, derived health, Katz cascade & <=2KB slices.

Absorbed from Bedrock's ``packages/think/problem-graph.core.ts`` into ``agent-os`` per ADR-0031.
All health, gating, blocker sets, and downstream Katz cascade scores are derived purely at query time
from objective criterion pass maps — stored scores/verdicts are rejected fail-closed by ``lint_graph``.
"""
from __future__ import annotations

from collections import deque
import re
from typing import Any, Mapping, Sequence

FORBIDDEN_STORED_KEYS = (
    "score",
    "status",
    "maturity",
    "derivedState",
    "criteriaPassed",
    "grade",
    "confidence",
    "priorityScore",
    "roiWeight",
)
LEVEL_WEIGHT: dict[str, int] = {
    "L0_OBJECTIVE": 4,
    "L1_DOMAIN": 2,
    "L2_PROBLEM": 1,
    "L3_ATOMIC": 1,
}
_STOP_WORDS = frozenset(
    {
        "the", "and", "for", "with", "that", "this", "from", "into", "when", "must", "have", "only", "over",
        "add", "fix", "use", "run", "all", "are", "not", "but", "our", "can", "how", "one", "two", "new",
    }
)
_REF_RE = re.compile(r"^[a-z0-9-]+:[^#\s]+(#.+)?$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _round4(value: float) -> float:
    return round(value, 4)


def lint_graph(raw_nodes: Sequence[Any], now_iso: str) -> list[dict[str, str]]:
    """Validate structural invariants, single-parent decomposition, ref format, reviewBy, and zero stored state."""
    findings: list[dict[str, str]] = []
    by_id: dict[str, Mapping[str, Any]] = {}
    parent_count: dict[str, int] = {}
    today = now_iso[:10]

    for item in raw_nodes:
        if not isinstance(item, dict):
            findings.append({"nodeId": "<non-object>", "code": "INVALID_ID", "message": "Node must be an object."})
            continue
        node_id = item.get("id") if isinstance(item.get("id"), str) else "<missing-id>"
        for bad in FORBIDDEN_STORED_KEYS:
            if bad in item:
                findings.append(
                    {
                        "nodeId": node_id,
                        "code": "FORBIDDEN_STORED_STATE",
                        "message": f'Stored key "{bad}" is forbidden; verdicts must be derived at query time.',
                    }
                )
        if not isinstance(item.get("id"), str) or not item["id"]:
            findings.append({"nodeId": node_id, "code": "INVALID_ID", "message": "Missing or non-string id."})
            continue
        if node_id in by_id:
            findings.append({"nodeId": node_id, "code": "DUPLICATE_ID", "message": f'Duplicate node id "{node_id}".'})
            continue
        by_id[node_id] = item

        review_by = item.get("reviewBy") if isinstance(item.get("reviewBy"), str) else ""
        if not _DATE_RE.fullmatch(review_by):
            findings.append({"nodeId": node_id, "code": "INVALID_REVIEW_BY", "message": f'reviewBy "{review_by}" must be YYYY-MM-DD.'})
        elif review_by < today:
            findings.append({"nodeId": node_id, "code": "EXPIRED_REVIEW_BY", "message": f"reviewBy {review_by} is expired as of {today}."})

        level = item.get("level") if isinstance(item.get("level"), str) else ""
        criteria = item.get("criteria")
        if level in ("L2_PROBLEM", "L3_ATOMIC") and (not isinstance(criteria, list) or len(criteria) == 0):
            findings.append({"nodeId": node_id, "code": "MISSING_CRITERIA", "message": f"{level} node must declare >= 1 criterion."})
        if level in ("L0_OBJECTIVE", "L2_PROBLEM", "L3_ATOMIC") and not item.get("firstPrinciples"):
            findings.append({"nodeId": node_id, "code": "MISSING_FIRST_PRINCIPLES", "message": f"{level} node must declare firstPrinciples."})

        bindings = item.get("dataBindings") if isinstance(item.get("dataBindings"), list) else []
        for b in bindings:
            ref = b.get("ref") if isinstance(b, dict) and isinstance(b.get("ref"), str) else ""
            if not _REF_RE.fullmatch(ref):
                findings.append({"nodeId": node_id, "code": "INVALID_REF", "message": f'Binding ref "{ref}" must match <alias>:<rel-path>[#<anchor>].'})

    adj: dict[str, list[str]] = {nid: [] for nid in by_id}
    indeg: dict[str, int] = {nid: 0 for nid in by_id}

    for nid, node in by_id.items():
        edges = node.get("edges") if isinstance(node.get("edges"), dict) else {}
        for child_raw in edges.get("decomposesInto") or []:
            cid = child_raw if isinstance(child_raw, str) else ""
            if cid == nid:
                findings.append({"nodeId": nid, "code": "SELF_EDGE", "message": "Self-edge in decomposesInto."})
            elif cid not in by_id:
                findings.append({"nodeId": nid, "code": "BROKEN_EDGE", "message": f'decomposesInto target "{cid}" not found.'})
            else:
                parent_count[cid] = parent_count.get(cid, 0) + 1
                adj[cid].append(nid)
                indeg[nid] += 1

        for dep_raw in edges.get("dependsOn") or []:
            tid = dep_raw.get("targetId") if isinstance(dep_raw, dict) and isinstance(dep_raw.get("targetId"), str) else ""
            if tid == nid:
                findings.append({"nodeId": nid, "code": "SELF_EDGE", "message": "Self-edge in dependsOn."})
            elif tid not in by_id:
                findings.append({"nodeId": nid, "code": "BROKEN_EDGE", "message": f'dependsOn target "{tid}" not found.'})
            else:
                adj[tid].append(nid)
                indeg[nid] += 1

        for amp_raw in edges.get("amplifies") or []:
            tid = amp_raw.get("targetId") if isinstance(amp_raw, dict) and isinstance(amp_raw.get("targetId"), str) else ""
            lw = amp_raw.get("leverageWeight") if isinstance(amp_raw, dict) and isinstance(amp_raw.get("leverageWeight"), dict) else {}
            val = lw.get("value") if isinstance(lw.get("value"), (int, float)) and not isinstance(lw.get("value"), bool) else -1
            if tid == nid:
                findings.append({"nodeId": nid, "code": "SELF_EDGE", "message": "Self-edge in amplifies."})
            elif tid not in by_id:
                findings.append({"nodeId": nid, "code": "BROKEN_EDGE", "message": f'amplifies target "{tid}" not found.'})
            if val <= 0 or val > 1:
                findings.append({"nodeId": nid, "code": "INVALID_WEIGHT", "message": f'amplifies weight to "{tid}" must be in (0, 1].'})

    for cid, count in parent_count.items():
        if count > 1:
            findings.append({"nodeId": cid, "code": "MULTIPLE_PARENTS", "message": f"Node has {count} parents in decomposesInto (tree requires 1)."})

    queue = deque(nid for nid, deg in indeg.items() if deg == 0)
    visited = 0
    while queue:
        cur = queue.popleft()
        visited += 1
        for nxt in adj[cur]:
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                queue.append(nxt)
    if visited != len(by_id):
        findings.append(
            {
                "nodeId": "<graph>",
                "code": "STRUCTURAL_CYCLE",
                "message": f"Cycle detected in decomposesInto U dependsOn ({len(by_id) - visited} nodes stuck).",
            }
        )
    return findings


def _topo_order(nodes: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    by_id = {n["id"]: n for n in nodes}
    adj: dict[str, list[str]] = {n["id"]: [] for n in nodes}
    indeg: dict[str, int] = {n["id"]: 0 for n in nodes}
    for n in nodes:
        edges = n.get("edges") or {}
        for cid in edges.get("decomposesInto") or []:
            if cid in by_id:
                adj[cid].append(n["id"])
                indeg[n["id"]] += 1
        for dep in edges.get("dependsOn") or []:
            tid = dep["targetId"]
            if tid in by_id:
                adj[tid].append(n["id"])
                indeg[n["id"]] += 1
    queue = deque(sorted(nid for nid, d in indeg.items() if d == 0))
    order: list[Mapping[str, Any]] = []
    while queue:
        cur = queue.popleft()
        order.append(by_id[cur])
        for nxt in adj[cur]:
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                queue.append(nxt)
    if len(order) != len(nodes):
        raise ValueError("STRUCTURAL_CYCLE: cannot topologically evaluate graph")
    return order


def evaluate_graph(
    nodes: Sequence[Mapping[str, Any]],
    criterion_pass_map: Mapping[str, bool],
    *,
    overrides: Mapping[str, float] | None = None,
) -> dict[str, dict[str, Any]]:
    """Derive health, gating, transitive blockers, and truncated Katz cascade (K=6, alpha=0.85)."""
    order = _topo_order(nodes)
    ov = overrides or {}
    h: dict[str, float] = {}
    gate: dict[str, float] = {}
    realized: dict[str, float] = {}
    blocked: dict[str, set[str]] = {}
    meta: dict[str, tuple[int, int, int, float | None, bool]] = {}

    for n in order:
        nid = n["id"]
        criteria = n.get("criteria") or []
        total = len(criteria)
        passed = 0
        unwired = 0
        for c in criteria:
            if c.get("kind") == "UNWIRED":
                unwired += 1
            elif criterion_pass_map.get(c["id"]) is True:
                passed += 1
        own = (passed / total) if total > 0 else None
        children = (n.get("edges") or {}).get("decomposesInto") or []
        is_leaf = len(children) == 0
        if nid in ov:
            hi = float(ov[nid])
        elif is_leaf:
            hi = own if own is not None else 0.0
        else:
            child_mean = sum(h.get(cid, 0.0) for cid in children) / len(children)
            hi = child_mean if own is None else min(own, child_mean)

        gi = 1.0
        bset: set[str] = set()
        for dep in (n.get("edges") or {}).get("dependsOn") or []:
            tid = dep["targetId"]
            threshold = float(dep["threshold"])
            ht = h.get(tid, 0.0)
            gi *= min(1.0, ht / threshold) if threshold > 0 else 1.0
            if ht < threshold:
                bset.add(tid)
                bset.update(blocked.get(tid, ()))
        h[nid] = hi
        gate[nid] = gi
        realized[nid] = hi * gi
        blocked[nid] = bset
        meta[nid] = (passed, total, unwired, own, is_leaf)

    influence: dict[str, list[tuple[str, float]]] = {n["id"]: [] for n in nodes}
    for n in nodes:
        edges = n.get("edges") or {}
        children = edges.get("decomposesInto") or []
        for cid in children:
            influence[cid].append((n["id"], 1.0 / max(1, len(children))))
        for dep in edges.get("dependsOn") or []:
            influence[dep["targetId"]].append((n["id"], 1.0))
        for amp in edges.get("amplifies") or []:
            influence[n["id"]].append((amp["targetId"], float(amp["leverageWeight"]["value"])))

    v_map = {n["id"]: (1.0 - realized.get(n["id"], 0.0)) * LEVEL_WEIGHT.get(n["level"], 1) for n in nodes}
    r_map = dict(v_map)
    for _ in range(6):
        next_r: dict[str, float] = {}
        for n in nodes:
            nid = n["id"]
            total_inf = sum(w * r_map.get(to_id, 0.0) for to_id, w in influence[nid])
            next_r[nid] = v_map[nid] + 0.85 * total_inf
        r_map = next_r

    states: dict[str, dict[str, Any]] = {}
    for n in nodes:
        nid = n["id"]
        passed, total, unwired, own, is_leaf = meta[nid]
        ri = realized[nid]
        cascade = (1.0 - ri) * max(0.0, r_map[nid] - v_map[nid])
        states[nid] = {
            "id": nid,
            "level": n["level"],
            "domain": n["domain"],
            "title": n["title"],
            "criteriaPassed": passed,
            "criteriaTotal": total,
            "unwired": unwired,
            "ownScore": own,
            "derivedScore": _round4(h[nid]),
            "gate": _round4(gate[nid]),
            "realized": _round4(ri),
            "upstreamBlockedBy": sorted(blocked[nid]),
            "downstreamCascadeScore": _round4(cascade),
            "isLeaf": is_leaf,
        }
    return states


def top_bottlenecks(states: Mapping[str, Mapping[str, Any]], limit: int = 5) -> list[dict[str, Any]]:
    leaves = [dict(s) for s in states.values() if s.get("isLeaf")]
    leaves.sort(key=lambda s: (-s["downstreamCascadeScore"], s["id"]))
    return leaves[:limit]


def simulate_what_if(
    nodes: Sequence[Mapping[str, Any]],
    criterion_pass_map: Mapping[str, bool],
    target_id: str,
    to_score: float,
) -> dict[str, Any]:
    before = evaluate_graph(nodes, criterion_pass_map)
    if target_id not in before:
        raise ValueError(f'Unknown node "{target_id}"')
    target = before[target_id]
    after = evaluate_graph(nodes, criterion_pass_map, overrides={target_id: to_score})
    unlocked: list[dict[str, Any]] = []
    improved: list[dict[str, Any]] = []
    for n in nodes:
        nid = n["id"]
        if nid == target_id:
            continue
        b, a = before[nid], after[nid]
        if target_id in b["upstreamBlockedBy"] and target_id not in a["upstreamBlockedBy"]:
            unlocked.append({"id": nid, "stillBlockedBy": a["upstreamBlockedBy"]})
        delta = _round4(a["realized"] - b["realized"])
        if delta > 0.0001:
            improved.append({"id": nid, "before": b["realized"], "after": a["realized"], "delta": delta})
    node_obj = next(n for n in nodes if n["id"] == target_id)
    dh = max(0.0, to_score - target["derivedScore"])
    predicted = [
        {
            "targetId": amp["targetId"],
            "mechanism": amp["mechanism"],
            "predictedLift": _round4(float(amp["leverageWeight"]["value"]) * dh),
            "grade": amp["leverageWeight"]["grade"],
        }
        for amp in (node_obj.get("edges") or {}).get("amplifies") or []
    ]
    return {
        "targetId": target_id,
        "fromScore": target["derivedScore"],
        "toScore": _round4(to_score),
        "unlocked": sorted(unlocked, key=lambda x: x["id"]),
        "improvedRealized": sorted(improved, key=lambda x: (-x["delta"], x["id"])),
        "predictedAmplify": predicted,
    }


def _tokenize(text: str) -> list[str]:
    return [w for w in re.split(r"[^a-z0-9_-]+", text.lower()) if len(w) >= 3 and w not in _STOP_WORDS]


def extract_task_slice(
    nodes: Sequence[Mapping[str, Any]],
    states: Mapping[str, Mapping[str, Any]],
    goal: str,
    *,
    changed_paths: Sequence[str] = (),
    budget_bytes: int = 2048,
) -> dict[str, Any]:
    """Extract a deterministic <=2KB markdown task slice naming relevant problems, blockers, and guards."""
    terms = set(_tokenize(goal))
    by_id = {n["id"]: n for n in nodes}
    scored: list[tuple[int, str]] = []
    goal_lower = goal.lower()
    for n in nodes:
        if n["level"] not in ("L2_PROBLEM", "L3_ATOMIC"):
            continue
        score = 0
        triggers = n.get("triggers") or {}
        for cp in changed_paths:
            for tp in triggers.get("paths") or []:
                clean_tp = re.sub(r"^[a-z0-9-]+:", "", tp)
                if clean_tp in cp or cp in clean_tp:
                    score += 10
        for tt in triggers.get("terms") or []:
            tl = tt.lower()
            if tl in terms or tl in goal_lower:
                score += 4
        title_hay = f"{n['id']} {n['title']}".lower()
        stmt_hay = str(n.get("statement", "")).lower()
        for t in terms:
            if t in title_hay:
                score += 3
            elif t in stmt_hay:
                score += 1
        if score >= 3:
            scored.append((score, n["id"]))
    scored.sort(key=lambda x: (-x[0], x[1]))
    picked: list[str] = []
    picked_set: set[str] = set()
    for _, nid in scored[:4]:
        if nid not in picked_set:
            picked.append(nid)
            picked_set.add(nid)
    for nid in list(picked):
        for blk in states.get(nid, {}).get("upstreamBlockedBy", ()):
            if blk not in picked_set:
                picked.append(blk)
                picked_set.add(blk)

    guard_roles = {"guard", "dead-approach", "incident", "rule-row", "scar"}
    slice_nodes: list[dict[str, Any]] = []
    for nid in picked:
        n = by_id.get(nid)
        s = states.get(nid)
        if not n or not s:
            continue
        failing = [
            (f"{c['id']} [UNWIRED: {c.get('wireBy', 'pending')}]" if c.get("kind") == "UNWIRED" else f"{c['id']}: {c['predicate']}")
            for c in (n.get("criteria") or [])
            if c.get("kind") == "UNWIRED" or s["derivedScore"] < 1
        ][:3]
        must_pass = [
            c["cmd"]
            for c in (n.get("criteria") or [])
            if c.get("kind") == "command" and c.get("cost") == "cheap" and isinstance(c.get("cmd"), str) and c["cmd"]
        ][:2]
        guards = [
            b["ref"]
            for b in (n.get("dataBindings") or [])
            if b.get("role") in guard_roles or b.get("kind") in ("rule-row", "tombstone", "scar")
        ][:5]
        slice_nodes.append(
            {
                "id": nid,
                "title": n["title"],
                "derivedScore": s["derivedScore"],
                "blockedBy": list(s["upstreamBlockedBy"]),
                "failingCriteria": failing,
                "mustPass": must_pass,
                "guards": guards,
            }
        )

    def render(items: Sequence[Mapping[str, Any]]) -> str:
        lines = ["# Problem Graph Slice (derived, 0 B boot rent)"]
        for it in items:
            lines.append(f"## {it['id']} (h={it['derivedScore']}) — {it['title']}")
            if it["blockedBy"]:
                lines.append(f"- blockedBy: {', '.join(it['blockedBy'])}")
            if it["failingCriteria"]:
                lines.append(f"- criteria: {' | '.join(it['failingCriteria'])}")
            if it["mustPass"]:
                lines.append(f"- mustPass: {' ; '.join(it['mustPass'])}")
            if it["guards"]:
                lines.append(f"- guards/scars/tombstones: {', '.join(it['guards'])}")
        return "\n".join(lines) + "\n"

    cur = list(slice_nodes)
    truncated = False
    md = render(cur)
    while len(md.encode("utf-8")) > budget_bytes and len(cur) > 1:
        cur.pop()
        truncated = True
        md = render(cur)
    if len(md.encode("utf-8")) > budget_bytes:
        raw = md.encode("utf-8")[: max(0, budget_bytes - 20)].decode("utf-8", errors="ignore")
        md = raw + "\n[trimmed-to-budget]\n"
        truncated = True
    return {
        "bytes": len(md.encode("utf-8")),
        "budgetBytes": budget_bytes,
        "truncated": truncated,
        "markdown": md,
        "nodes": cur,
    }
