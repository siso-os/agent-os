# Agent Primitives (`fleet/tools/agent_primitives`)

Zero-dependency Python 3.11+ agent primitives absorbed from Bedrock (`siso-os/siso-ecosystem`) into `siso-os/agent-os` per ADR-0031, plus a clean adapter to `great-library`'s unified God Questions engine.

See [`docs/MIGRATION-FROM-BEDROCK.md`](../../../docs/MIGRATION-FROM-BEDROCK.md) for the full 7-package + `stop-gate` audit and Bedrock cleanup verdict table.

## Modules

| Module | Absorbed From | What It Does |
| --- | --- | --- |
| `cachelint.py` | Bedrock `packages/cachelint` | Static KV-cache prefix drift linter: volatile clocks, entropy, unsorted keys, prompt file size/line budgets, first-60% KV killers, and `STACK-DECISIONS.json` cache-pricing drift |
| `trace_compile.py` | Bedrock `packages/trace-compile` | Exact single-source def-use miner, deterministic workflow compiler, and `siso.trace-lock/1` 0-LLM-token sealed Spell locker/verifier/replayer with secret scan + path-glob containment |
| `problem_graph.py` | Bedrock `packages/think/problem-graph.core.ts` | Living Problem Graph DAG linter (forbids stored scores/verdicts), topological health + gating evaluator, truncated Katz cascade (`K=6, alpha=0.85`), what-if simulator, and `<=2KB` task slices |
| `gq023_meter.py` | Bedrock `packages/think/{gq023-meter,token-ledger}.ts` | GQ-023 cost-per-accepted-change meter (14-day mature unreverted DEV-reaching receipts, 20% meta-churn falsifier, integer-exact half-up division, fail-closed `UNMEASURABLE`) |
| `stop_gate.py` | Bedrock `packages/compound/stop-gate.ts` | Fail-closed `siso.compound-packet/1` + undistilled intake stop-check and stateful bounded `StopLoopGuard` (retry cap + identical-failure cycle breaker) |
| `god_questions_bridge.py` | `great-library/engines/god-questions/gq.py` | Subprocess JSON bridge to `great-library`'s unified God Questions index (`query`, `next`, `record-ask`, `validate`, and bounded planning briefs) |

## Usage

```bash
# Run via the top-level Agent OS dispatcher
python3 bin/agent-os agent-primitives --help
python3 bin/agent-os agent-primitives cachelint AGENTS.md
python3 bin/agent-os agent-primitives gq023 --repo . --days 14
python3 bin/agent-os agent-primitives gq-plan "agent hook latency" --pillar agent-os

# Or invoke as a Python module directly
python3 -m fleet.tools.agent_primitives cachelint AGENTS.md

# Run unit + planted-fault tests
python3 -B -m unittest -v fleet/bin/tests/test_agent_primitives.py
```
