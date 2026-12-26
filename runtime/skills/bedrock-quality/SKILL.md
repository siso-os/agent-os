# Bedrock Quality

Enforce deterministic quality gates, mutation vaccines, and formal verification before any change ships.

## When to Use

- Before claiming a fix or refactor is complete in any Bedrock-governed repository.
- When build, verify, or test latency exceeds 100 ms per unit test or 5 s per cold check.
- When turning a resolved production regression into a permanent planted-fault vaccine.

## Commands

```sh
bin/siso bench --dry-run --json           # inspect bedrock bench dispatch
bedrock bench                             # run benchmark and diff-mutant budget checks
node bin/siso.ts speed-audit --scan-suite # zero-RAM static test latency X-ray
npm run prove                             # verify live features and diff mutants
npm run gates                             # enforce Trust Tier T3 and formal/DST gates
```

## Core Discipline

1. **Lowest-layer enforcement.** Stop recurring defects with a type, lint rule, gate, or planted-fault test — never by appending prose instructions.
2. **SCARS.json vaccines.** Every row in `SCARS.json` / `rules.json` must pair a deterministic gate with a planted-fault fixture the gate catches, and set `reviewBy` within 90 days.
3. **Code-grader and diff-mutants.** Changed lines must pass `code-grader` and meet the mutant-kill threshold; surviving mutants fail the build closed.
4. **Pure core + branded contracts.** Keep `*.core.ts` free of wall clock, randomness, and I/O. Untrusted JSON enters strictly through branded parsers.
5. **Formal and DST gates.** State machines and monotonic sequence logs must pass deterministic simulation testing (`packages/dst`) and formal model checks under `TZ=UTC`.
6. **Zero escapes.** No lint suppressions, `.only`, skipped tests, fixed sleeps, `any`, or non-null `!`.

## Verification Receipt

Report exact commands run, exit code `0`, fresh tree-hash receipt matching HEAD, `0` skipped tests, and any newly added `SCARS.json` planted-fault vaccine.
