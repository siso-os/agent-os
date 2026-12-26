# Eval and Audit

Verify defects repro-first, score Agent OS honestly on 40 frozen jobs, and strip slop before shipping.

## When to Use

- Fixing any bug or performance regression (prove red before writing the fix).
- Running or auditing the 40-job `BEATS_STOCK` benchmark harness (`work/evals/`).
- Reviewing prompts, diffs, or markdown specs for unsourced claims and dead code.

## Commands

```sh
bin/siso eval --verify --json             # validate 40 frozen scar-to-eval jobs
python3 work/evals/score.py               # honest status (UNPROVEN until full run)
python3 work/evals/score.py results.jsonl # score ours vs stock (exit 0 = BEATS_STOCK)
python3 work/evals/scar_compiler.py --export inspect
python3 work/evals/scar_compiler.py --export harbor
```

## Core Discipline

1. **Repro-first on real tiers.** Reproduce the failure red against a real command or fixture (not mocks), add a regression test, and verify the gate actually fails on a planted fault.
2. **Blinded cross-family evals.** Before promoting a prompt, skill, or model routing change, run isolated arms with neutral labels and grade with an independent cross-family judge.
3. **40-job BEATS_STOCK contract.** Both `ours` and `stock` arms must run the identical 40 frozen jobs (`work/evals/jobs.jsonl`), same model, effort, and base commit. Winning requires `>= 20%` lower total cost per hidden-test-passed job and `ours.passed >= stock.passed`.
4. **Zero fabricated numbers.** Until a full two-arm run exists, status stays `not_run` / `UNPROVEN` (`measured_runs: 0`). Never extrapolate or estimate scores.
5. **Anti-slop audit.** Delete dead code, compatibility shims, stale comments, and hype filler; every claimed metric must link to a reproducible receipt.

## Verification Receipt

Report planted-fault failure proof, green regression test count (`0` skipped), `scar_compiler --verify` pass, and exact `score.py` verdict.
