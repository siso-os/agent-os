# CI Benchmark

Benchmark any repository's CI across 7 edge cases (static smells, GHA queue vs compute, cold/warm/RSS clocks, N-run flake variance, commit fanout, test value, and physical speedup floor) and execute safe 10x CI cuts with mutation/proof parity.

## Measure off-laptop

Start in the target checkout on a Linux runner with ci-bench, GNU time, timeout and Bubblewrap.
Keep receipts outside the checkout. Use sibling checkouts for a fleet. Compare each repo separately.

```sh
siso-ci-bench --repo . --with-actions --mode full --runs 5 --save ../before.json --html ../before.html
siso-ci-bench --repos ../api,../web --with-actions --coverage --vs-oss --mode full --runs 5 --save ../fleet.json --html ../fleet.html
```

Set `--runner-slots` to actual capacity. Add `--coverage` to detect uncovered repos without CI baselines and `--vs-oss` to benchmark against published open-source reference ceilings. Repeat `--cmd "test=make test"` with each required project command if probes are missing. Match flags across runs.

## Monitor nine checkouts or the expanded global fleet

From the directory containing the checkouts, run the fleet driver. Its default list uses nine
directory names, including the neutral alias `product-dev`. Pass `--global-fleet` for the
expanded 18-repo public fleet, `--repos-file FILE` for a custom manifest, or set
`SISO_CI_FLEET_REPOS`. Add `--coverage --vs-oss` (auto-detected) to surface uncovered repos as P0
actions in `siso.ci-fleet-actions/1`.

```sh
agent-os/fleet/bin/ci-fleet-bench.py --global-fleet --with-actions --coverage --vs-oss --out-json today.json --out-actions cuts.json
agent-os/fleet/bin/ci-fleet-bench.py --repos-file fleet.txt --with-actions --baseline yesterday.json --fail-on-drift
```

## SOTA CI patterns & rules for a 10x–100x target

1. **Block-scoped workflow diffs & early cutoff.** Compare job definitions, shared settings and source inputs. Short-circuit downstream rebuilds via early cutoff when interface hashes are unchanged; run the job on missing history, parse errors or uncertainty.
2. **Runner-tier isolation.** Reserve scarce runners (macOS) for hardware-specific work. Shard free Linux jobs aggressively, separate short checks from long builds, and measure queue wait by tier.
3. **Persistent caches & compilation reuse.** Mount caches across disposable workers (`sccache` for Rust/C++, `NODE_COMPILE_CACHE`, `actions/cache`). Scope by platform, toolchain and trust. Restore trusted entries on PRs and save on green trunk.
4. **Fast linkers & next-gen runners.** Pair `mold` or `lld` (`-C link-arg=-fuse-ld=lld`) with `cargo-nextest` for Rust, plus `tsgo`, `oxlint`, `uv`, and `ruff`. Verify diagnostic parity before replacing stock tools.
5. **XDG isolation & honest LTG tracking.** Give each traced suite private `XDG_CACHE_HOME`/`XDG_STATE_HOME`. Track lead-time-to-green with `fleet/bin/ci-profile.py --repo owner/repo` (matched p50/p90) and surface uncovered repos as P0.

## Compose the Prompts OS stack

Run the read-only audits first. Feed their receipts into the cut mission.

```sh
siso-prompt compose --mission siso-ci-queue-audit,siso-ci-reuse-audit --repo . --max-chars 12000
siso-prompt compose --mission theo-ci-speed-wins,theo-kill-useless-tests,siso-speed-audit-ratchet,siso-ci-bench-and-cut --repo . --max-chars 12000
```

## Cut in order

1. Replay queue contention on fixed slots. Separate wait from compute. Bound speedup by the irreducible critical path.
2. Reuse proven work. Key caches and early-cutoff artifacts by inputs, toolchain and trust scope. Check cold misses.
3. Protect 30-day bug catchers. Run suspects 10 times. Fix flakes. Purge redundancy only after identical mutant kills and proof coverage.
4. Profile native drop-ins (`lld`/`mold`, `sccache`, `cargo-nextest`, `tsgo`, `oxlint`, `uv`, `ruff`) against the current hot path.
5. Lock the cut. Require a shorter matched critical path, zero regressions and exit 0.

```sh
siso-ci-bench --repo . --with-actions --mode full --runs 5 --compare ../before.json --fail-on-regression --save ../after.json --html ../after.html
```

Use formal tools such as Rattle for correctness contracts. Measure wall time separately.
Require 100% output, diagnostic and proof parity plus paired A/B evidence for experimental compilers.
Claim 10x only when the receipts show it. Mark missing evidence unknown.
