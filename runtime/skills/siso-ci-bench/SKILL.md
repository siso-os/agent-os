# CI Benchmark

Benchmark any repository's CI across 7 edge cases (static smells, GHA queue vs compute, cold/warm/RSS clocks, N-run flake variance, commit fanout, test value, and physical speedup floor) and execute safe 10x CI cuts with mutation/proof parity.

## Measure off-laptop

Start in the target checkout on a Linux runner with ci-bench, GNU time, timeout and Bubblewrap.
Keep receipts outside the checkout. Use sibling checkouts for a fleet. Compare each repo separately.

```sh
siso-ci-bench --repo . --with-actions --mode full --runs 5 --save ../before.json --html ../before.html
siso-ci-bench --repos ../api,../web --with-actions --mode full --runs 5 --save ../fleet.json --html ../fleet.html
```

Set `--runner-slots` to actual capacity. Repeat `--cmd "test=make test"` with each required project command if probes are missing. Match flags across runs.

## Monitor nine checkouts or a larger fleet

From the directory containing the checkouts, run the fleet driver. Its default list uses nine
directory names, including the neutral alias `product-dev`. Set `SISO_CI_FLEET_REPOS` to a
comma-separated list of local paths for a different layout. Explicit `--repos` takes precedence.

```sh
agent-os/fleet/bin/ci-fleet-bench.py --with-actions --out-json today.json --out-actions cuts.json
agent-os/fleet/bin/ci-fleet-bench.py --with-actions --baseline yesterday.json --fail-on-drift
```

## Five rules for a 10x CI target

1. **Block-scoped workflow diffs.** Compare job definitions, shared settings and source inputs. Run the job on missing history, parse errors or uncertainty. Test an unrelated pin and a real edit.
2. **Runner-tier isolation.** Reserve scarce runners for hardware-specific work. Separate short checks from long builds and measure queue wait by tier.
3. **Persistent cache volumes.** Mount caches across disposable workers. Scope by platform, toolchain and trust. Restore trusted entries on pull requests and save on green trunk. Plant a failure after warming.
4. **XDG cache isolation.** Give each traced suite private `XDG_CACHE_HOME` and `XDG_STATE_HOME` directories under its temporary directory. Keep external writes ineligible for reuse.
5. **Honest LTG tracking.** Use `fleet/bin/ci-profile.py --repo owner/repo` to measure lead time from PR head to the first green trunk containing it. Compare matched p50 and p90, count uncovered changes at their current age and report unread changes separately. A faster job alone cannot prove a fleet speedup.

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
siso-ci-bench --repo . --with-actions --mode full --runs 5 --compare ../before.json --fail-on-regression --save ../after.json --html ../after.html
```

Use formal tools such as Rattle for correctness contracts. Measure wall time separately.
Require 100% output, diagnostic and proof parity plus paired A/B evidence for experimental compilers.
Claim 10x only when the receipts show it. Mark missing evidence unknown.
