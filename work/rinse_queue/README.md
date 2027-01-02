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
python3 -m work.rinse_queue ingest-scars --input SCARS.json --source-label example-app --enqueue-to /tmp/rinse.json --json
python3 -m work.rinse_queue status --queue /tmp/rinse.json --json
```

Exit codes: `0` pass/admit/abstention, `1` reject/fail-closed, `2` input or state error.

## `siso-scar`: an edge case becomes a check

`bin/siso-scar` takes a fault from "we saw it once" to a guard that is proved to catch it.

```sh
# 1. Record it. Refuses secrets and personal data, and never prints them. Run it in the checkout, or pass --ref.
bin/siso-scar capture --class linux-host-misnamed --owner agent-os \
  --symptom "a Linux server was read as the laptop" --repro "siso-room --json" --evidence fleet/bin/siso-room.py:142

# 2. Compile what was captured. One fault class makes one gate, however many agents hit it.
bin/siso-scar compile --out /tmp/gates --json

# 3. Paste the .scar.json row into SCARS.json, fill in its TODOs, and prove it.
bin/siso-scar verify . --json
```

Events go to `$SISO_EDGE_CASES_FILE`, or `~/.local/state/siso/edge-cases.jsonl` (mode `0600`). With `--out`, `compile` skips gates it has already written.

`verify` reads `SCARS.json` (`siso.scars/1`). For each scar it copies the working tree twice, puts the bug back in one copy, and runs the `machineGuard` in both. The guard must pass on the clean copy and fail on the planted one. Your checkout is only read. It fails when `plant.search` is not found exactly once (a stale scar), when the guard still passes with the bug in (a fake guard), when the guard is red on clean code, on a timeout, or when the planted file no longer parses. Guards run without your session's variables, so every seat gets the same answer.
