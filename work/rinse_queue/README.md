# Self-Verifying Rinse Queue & Failure-to-Gate Compiler

Zero-dependency (Python 3.11+ stdlib) deterministic queue and failure compiler implementing three T0 compounding contracts:

- **5-Gate Anti-Goodhart Admission Queue (`siso.rinse-queue/1`)**: consumes `siso.shard/1` shards or `great-library` `shard_compiler.py` batches, schedules deterministically by `(tier, -priority_score, slug)`, enforces `queued -> in_progress -> admitted | rejected`, and stamps every decision with a SHA-256 tamper-evident `siso.rinse-receipt/1` OutcomeReceipt.
- **5 Fail-Closed Gates**:
  1. `planted_bug_fails` — requires a planted-mutant failure before clean pass (rejects mock-only/tautology tests, skipped tests, and lying benchmarks).
  2. `clean_zero_fp` — requires clean corpus/baseline scan with `false_positives == 0`.
  3. `spdx_permissive` — requires every cited source/dependency to carry an allowlisted permissive SPDX license (`MIT`, `Apache-2.0`, `BSD-2-Clause`, `BSD-3-Clause`, `ISC`, `Unlicense`, `CC0-1.0`, `0BSD`).
  4. `no_slop_prose_bloat` — rejects unverified prose/wrapper bloat without a concrete runnable test or deletion receipt (`net_slop_ok`).
  5. `cross_family_receipt` — for T0/critical promotions, enforces non-self-family review (`author_family != reviewer_family`) via `work/review_gate`.
- **Failure-to-Gate Compiler (`siso.failure-event/1` -> `siso.gate-spec/1`)**: compiles production failures, git reverts, and CI red receipts into deduplicated ADR-0031 gate specs with planted-mutant test skeletons; fails closed on missing repro evidence, environmental noise, or PII/secrets.

## Usage

```sh
python3 -m work.rinse_queue enqueue --queue /tmp/rinse.json --input batch.json --json
python3 -m work.rinse_queue next --queue /tmp/rinse.json --limit 3 --claim --json
python3 -m work.rinse_queue admit --queue /tmp/rinse.json --slug <slug> --evidence evidence.json --json
python3 -m work.rinse_queue compile-failure --input failure.json --json
python3 -m work.rinse_queue status --queue /tmp/rinse.json --json
```

Exit codes: `0` pass/admit/abstention, `1` reject/fail-closed, `2` input or state error.
