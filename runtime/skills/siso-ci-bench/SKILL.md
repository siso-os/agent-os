# CI Benchmark

Benchmark any repository's CI across 7 edge cases (static smells, GHA queue vs compute, cold/warm/RSS clocks, N-run flake variance, commit fanout, test value, and physical speedup floor) and execute safe 10x CI cuts with mutation/proof parity.

## Measure off-laptop

Start in the target checkout on a Linux runner with ci-bench, GNU time, timeout and Bubblewrap.
Keep receipts outside the checkout. Use sibling checkouts for a fleet. Compare each repo separately.

```sh
siso ci-bench --repo . --with-actions --mode full --runs 5 --save ../before.json --html ../before.html
siso ci-bench --repos ../api,../web --with-actions --mode full --runs 5 --save ../fleet.json --html ../fleet.html
```

Set `--runner-slots` to actual capacity. Repeat `--cmd "test=make test"` with each required project command if probes are missing. Match flags across runs.

## Compose the Prompts OS stack

Run the read-only audits first. Feed their receipts into the cut mission.

```sh
siso-prompt compose --mission siso-ci-queue-audit,siso-ci-reuse-audit --repo . --max-chars 12000
siso-prompt compose --mission theo-ci-speed-wins,theo-kill-useless-tests,siso-speed-audit-ratchet,siso-ci-bench-and-cut --repo . --max-chars 12000
```

## Cut in order

1. Replay queue contention on fixed slots. Separate wait from compute. Bound speedup by the irreducible critical path.
2. Reuse proven work. Key caches and content-addressed storage by inputs, toolchain and trust scope. Check cold misses.
3. Protect 30-day bug catchers. Run suspects 10 times. Fix flakes. Purge redundancy only after identical mutant kills and proof coverage.
4. Profile Rust/Go drop-ins. Pair tsgo, oxlint, uv, ruff, nextest, sccache, mold or native crates against the current hot path.
5. Lock the cut. Require a shorter matched critical path, zero regressions and exit 0.

```sh
siso ci-bench --repo . --with-actions --mode full --runs 5 --compare ../before.json --fail-on-regression --save ../after.json --html ../after.html
```

Use formal tools such as Rattle for correctness contracts. Measure wall time separately.
Require 100% output, diagnostic and proof parity plus paired A/B evidence for experimental compilers.
Claim 10x only when the receipts show it. Mark missing evidence unknown.
