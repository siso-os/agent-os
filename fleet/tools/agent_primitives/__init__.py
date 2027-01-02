"""Zero-dependency agent primitives absorbed from Bedrock per ADR-0031.

Exports:
- ``cachelint``: KV-cache prefix drift, prompt-builder, budget, and price-drift linter
- ``trace_compile``: def-use miner, deterministic workflow compiler, and ``siso.trace-lock/1`` Spell locker/replayer
- ``problem_graph``: Living Problem Graph DAG linter, derived health + Katz cascade evaluator, what-if simulator, <=2KB slices
- ``gq023_meter``: GQ-023 cost-per-accepted-change meter and mature 14-day receipt evaluator
- ``stop_gate``: fail-closed compound-packet & intake stop gate + bounded ``StopLoopGuard``
- ``god_questions_bridge``: zero-dep adapter to ``great-library``'s unified ``engines/god-questions/gq.py``
"""
from __future__ import annotations

from .cachelint import (
    CacheFinding,
    DEFAULT_PRICES,
    KvCacheFinding,
    ModelCachePrice,
    check_price_drift,
    is_prompt_name,
    lint_budget,
    lint_code,
    lint_kv_prefix_content,
    lint_markdown,
    mask_code,
    mask_markdown,
    scan_paths,
)
from .god_questions_bridge import (
    ENV_GREAT_LIBRARY_ROOT,
    GodQuestionsBridge,
    GodQuestionsBridgeError,
    resolve_gq_script,
)
from .gq023_meter import (
    cost_per_accepted_change,
    divide_half_up,
    is_accepted,
    is_calendar_day,
    is_meta_only_path,
    measure_gq023,
    tally_changes,
    validate_receipts,
)
from .problem_graph import (
    FORBIDDEN_STORED_KEYS,
    evaluate_graph,
    extract_task_slice,
    lint_graph,
    simulate_what_if,
    top_bottlenecks,
)
from .stop_gate import (
    LEDGER_FILE,
    LoopDecision,
    PACKET_SCHEMA,
    StopLoopGuard,
    StopVerdict,
    extract_compound_packets,
    last_assistant_text,
    scan_intake_dir,
    stop_check,
    validate_compound_packet,
)
from .trace_compile import (
    TRACE_LOCK_SCHEMA,
    compile_trace,
    is_safe_relative_path,
    lock_trace,
    match_path_glob,
    mine_def_use,
    replay_spell,
    scan_text_for_secrets,
    verify_spell,
)

__all__ = [
    "CacheFinding",
    "DEFAULT_PRICES",
    "ENV_GREAT_LIBRARY_ROOT",
    "FORBIDDEN_STORED_KEYS",
    "GodQuestionsBridge",
    "GodQuestionsBridgeError",
    "KvCacheFinding",
    "LEDGER_FILE",
    "LoopDecision",
    "ModelCachePrice",
    "PACKET_SCHEMA",
    "StopLoopGuard",
    "StopVerdict",
    "TRACE_LOCK_SCHEMA",
    "check_price_drift",
    "compile_trace",
    "cost_per_accepted_change",
    "divide_half_up",
    "evaluate_graph",
    "extract_compound_packets",
    "extract_task_slice",
    "is_accepted",
    "is_calendar_day",
    "is_meta_only_path",
    "is_prompt_name",
    "is_safe_relative_path",
    "last_assistant_text",
    "lint_budget",
    "lint_code",
    "lint_graph",
    "lint_kv_prefix_content",
    "lint_markdown",
    "lock_trace",
    "mask_code",
    "mask_markdown",
    "match_path_glob",
    "measure_gq023",
    "mine_def_use",
    "replay_spell",
    "resolve_gq_script",
    "scan_intake_dir",
    "scan_paths",
    "scan_text_for_secrets",
    "simulate_what_if",
    "stop_check",
    "tally_changes",
    "top_bottlenecks",
    "validate_compound_packet",
    "validate_receipts",
    "verify_spell",
]
