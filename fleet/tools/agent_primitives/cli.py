#!/usr/bin/env python3
"""Unified offline CLI for ``agent_primitives``."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Sequence

if __package__ in (None, ""):
    _TOOLS_DIR = str(Path(__file__).resolve().parents[1])
    if _TOOLS_DIR not in sys.path:
        sys.path.insert(0, _TOOLS_DIR)
    from agent_primitives.cachelint import scan_paths
    from agent_primitives.god_questions_bridge import GodQuestionsBridge, GodQuestionsBridgeError
    from agent_primitives.gq023_meter import measure_gq023
    from agent_primitives.problem_graph import evaluate_graph, lint_graph, top_bottlenecks
    from agent_primitives.stop_gate import StopLoopGuard, last_assistant_text, stop_check
    from agent_primitives.trace_compile import verify_spell
else:
    from .cachelint import scan_paths
    from .god_questions_bridge import GodQuestionsBridge, GodQuestionsBridgeError
    from .gq023_meter import measure_gq023
    from .problem_graph import evaluate_graph, lint_graph, top_bottlenecks
    from .stop_gate import StopLoopGuard, last_assistant_text, stop_check
    from .trace_compile import verify_spell


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agent-primitives", description="Zero-dependency agent primitives absorbed from Bedrock.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_cache = sub.add_parser("cachelint", help="Lint files for KV-cache prefix drift, volatile tokens, and budget caps.")
    p_cache.add_argument("paths", nargs="+", help="Files to scan")

    p_gq23 = sub.add_parser("gq023", help="Measure GQ-023 cost per accepted change and meta-churn for a git repo.")
    p_gq23.add_argument("--repo", default=".")
    p_gq23.add_argument("--days", type=int, default=14)
    p_gq23.add_argument("--evidence", help="Path to evidence JSON file")

    p_pg = sub.add_parser("problem-graph", help="Lint and evaluate a Living Problem Graph JSON file.")
    p_pg.add_argument("graph_json")
    p_pg.add_argument("--now", required=True, help="ISO date YYYY-MM-DD")
    p_pg.add_argument("--criteria", help="Optional JSON map of criterionId -> bool")

    p_lock = sub.add_parser("trace-verify", help="Verify a sealed siso.trace-lock/1 Spell JSON manifest.")
    p_lock.add_argument("spell_json")
    p_lock.add_argument("--tree-digest", help="Expected 64-char sha256 inputTreeDigest")

    p_stop = sub.add_parser("stop-gate", help="Run fail-closed stop-check with optional bounded loop guard.")
    p_stop.add_argument("--file", help="Path to assistant reply text (reads stdin if omitted)")
    p_stop.add_argument("--hook", action="store_true", help="Parse Claude Code Stop-hook stdin JSON")
    p_stop.add_argument("--intake-dir", help="Optional intake dir to check against DISTILL-LEDGER.jsonl")
    p_stop.add_argument("--session-id", help="Optional session id to apply StopLoopGuard")
    p_stop.add_argument("--state-file", help="Optional JSON file persisting StopLoopGuard state")
    p_stop.add_argument("--max-blocks", type=int, default=3)

    p_gq = sub.add_parser("gq-plan", help="Pull highest-leverage God Questions from great-library for planning.")
    p_gq.add_argument("task", help="Task or architecture question")
    p_gq.add_argument("--pillar")
    p_gq.add_argument("--domain")
    p_gq.add_argument("--limit", type=int, default=3)
    p_gq.add_argument("--great-library-root")

    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.cmd == "cachelint":
        report = scan_paths([Path(p) for p in args.paths])
        print(json.dumps(report, indent=2))
        return 0 if report["ok"] else 1

    if args.cmd == "gq023":
        ev = json.loads(Path(args.evidence).read_text("utf-8")) if args.evidence else None
        report = measure_gq023(args.repo, window_days=args.days, evidence=ev)
        print(json.dumps(report, indent=2))
        return int(report["exit"])

    if args.cmd == "problem-graph":
        nodes = json.loads(Path(args.graph_json).read_text("utf-8"))
        findings = lint_graph(nodes, args.now)
        if findings:
            print(json.dumps({"ok": False, "findings": findings}, indent=2))
            return 1
        crit = json.loads(Path(args.criteria).read_text("utf-8")) if args.criteria else {}
        states = evaluate_graph(nodes, crit)
        print(json.dumps({"ok": True, "states": states, "topBottlenecks": top_bottlenecks(states)}, indent=2))
        return 0

    if args.cmd == "trace-verify":
        raw = json.loads(Path(args.spell_json).read_text("utf-8"))
        res = verify_spell(raw, expected_input_tree_digest=args.tree_digest)
        print(json.dumps(res, indent=2))
        return 0 if res["ok"] else 1

    if args.cmd == "stop-gate":
        raw_input = Path(args.file).read_text("utf-8") if args.file else sys.stdin.read()
        text = last_assistant_text(raw_input) if args.hook else raw_input
        verdict = stop_check(text, intake_dir=args.intake_dir)
        if args.session_id:
            guard = StopLoopGuard(max_consecutive_blocks=args.max_blocks, state_path=args.state_file)
            decision = guard.evaluate(args.session_id, verdict)
            print(json.dumps(decision.to_dict(), indent=2))
            return 0 if decision.action == "ALLOW" else (2 if decision.action == "BLOCK" else 3)
        print(json.dumps(verdict.to_dict(), indent=2))
        return 0 if verdict.ok else 2

    if args.cmd == "gq-plan":
        try:
            bridge = GodQuestionsBridge(great_library_root=args.great_library_root)
            brief = bridge.plan_brief(args.task, pillar=args.pillar, domain=args.domain, limit=args.limit)
        except GodQuestionsBridgeError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
            return 1
        print(json.dumps(brief, indent=2))
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(main())
