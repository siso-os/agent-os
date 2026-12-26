---
name: siso-speed-audit
description: Diagnose slow CI, merge queues, builds, checks and tests. Separate queue delay from execution, find repeated work on existing capacity, prove unchanged results and remeasure after each cut.
triggers:
  - a CI pipeline, merge queue, build, check or test takes seconds or minutes and people wait for it
  - someone proposes bigger runners, extra machines or fewer tests to go faster
  - queue wait, repeated scans, cold worktrees or cache misses inflate time to verdict
---

# Find the time before you buy it

Slow checks and merge queues are usually a design problem. A bigger machine hides
them briefly, and skipping tests moves the failure cost onto users.

## Measure the wait before tuning the work

Use existing traces and a static inventory first. In read-only mode, skip commands
that write files, run work or fall back to probes. Run measurements only where
authorized. Keep capacity fixed unless changing it is explicitly in scope.

1. Name the clock, start event, required terminal verdict and target. Separate
   edit, PR, merge train, trunk and release. Capture comparable cold and warm
   cohorts, including failed, cancelled, retried and unfinished attempts.
2. Resolve the critical path from the last required completion. Split dependency
   or policy delay, eligible queue wait, setup, gate execution, teardown and
   result publication. Report `wait / elapsed`, sample size, p50 and p95, plus
   occupied slot-seconds and CPU-seconds when available. Missing events mean
   unknown. Never use summed job time as elapsed time.
3. For queued work, reconstruct effective slots, compatible ready heads, actual
   batch membership, oldest ticket and fairness by lane. Check stale revisions,
   trunk starvation, supersession and preemption without progress. Replay the
   same arrival stream on the same capacity.
4. For executing work, trace each required group through its wrappers. Check
   content-addressed pass lookup and publication, duplicate scans, worker
   startup, worktree materialization, install copies and shard imbalance.
   Separate mandatory fresh proof from wasted work.
5. Rank removable critical-path seconds and recoverable capacity separately.
   Require a counterexample for every proposed deletion. Preserve required
   proofs and discovery. Start with the largest defensible delay. Keep the next
   experiment small and reversible.

## Deterministic CI detectors

When Bedrock's speed-audit CLI supports them, run the deterministic CI detectors
in read-only mode first:

- `ACTIONS_WAIT_COMPUTE` — split eligible runner wait from setup and compute on the critical path.
- `SINGLE_BOX_CONTENTION` — detect slot saturation, CPU/RAM/I/O contention, and ready-but-idle gaps on fixed capacity.
- `MISSING_TEST_CAS` — flag deterministic gates or test groups re-running on identical inputs without validated pass reuse.
- `DUPLICATE_STATIC_SCAN` — flag semantically equivalent lint, syntax, or typecheck passes across umbrella and sibling jobs.
- `NODE22_STRIP_CACHE_MISSING` — verify warm cross-process TypeScript strip-cache hits on Node 22 child processes.

If an older Bedrock CLI lacks these flags, fall back explicitly to manual
read-only measurement: inspect workflow run/job timestamps, process trees,
cache hit logs, and workflow YAML without mutating files or running probes.

```sh
# Import supported timing rows only. Check for zero matches before invoking the CLI.
# Supported rows: `PASS|FAIL <id> <N> ms` and `<N> ms [(rc=N)] <id>`.
```

## Match the cause

| What you see | Usual cause | Fix |
|---|---|---|
| Eligible wait exceeds half the critical path | Pool saturation, batch underfill, stale tickets, or trunk starvation | Replay batching, staleness cleanup, and lane fairness on fixed slots |
| `THUNDERING_HERD_SEED_UPLOAD` | Concurrent cold-box packfile upload without a single-flight lock | Serialize seed uploads per box/commit with a single-flight lock or shared mirror |
| A program starts in every test | Launching a runtime or `git` in a loop | Call the function directly and keep one test of the command |
| Every file boots a database or browser | Nothing is shared | Boot one, give each test its own schema or tab |
| Copying the project into a temporary folder | Full copy or cross-device fallback instead of copy-on-write | Clone with isolated CoW on the same filesystem and verify writes stay private |
| Identical scanner runs in umbrella and sibling jobs | `DUPLICATE_STATIC_SCAN` without shared proof output | Consolidate only semantically identical scans and preserve required result names |
| Types are checked from zero each time | Incremental mode is off or cache discarded | Enable incremental mode and persist its cache across runs |
| Node 22 workers strip the same TS files repeatedly | `NODE22_STRIP_CACHE_MISSING` or missing child preload | Verify child hook inheritance, persistent writable cache, and second-process hits |
| Tests sleep | Waiting on a real clock | Pass in a clock the test controls |
| Independent steps run in a line | Habit | Run them side by side within the host slot budget |
| The fast suite holds slow work | Video, browsers or long simulations in the default run | Move them to their own run that still blocks a release |
| Unchanged work is proved again | `MISSING_TEST_CAS` or bypassed pass cache | Key verdicts to complete input + policy digests and validate before reuse |

## Give each clock its own work

1. **While editing:** under a second. Only what this edit can break.
2. **Before merging:** under a minute. Everything that could break others.
3. **Before release:** as long as it needs. Browsers, simulations, full scans.

Moving a check to a later clock is fine. Deleting it, or letting it stop
blocking, is not.

## Prove nothing got weaker

- Compare expected versus observed checks, test identities, findings, skips, and verdicts.
- Plant a fault on purpose and confirm the fast run still catches it.
- Replay a seeded sample cold (all reuse disabled) and verify single-input invalidation misses.

A cached pass that ignores one of its inputs is worse than a slow check.

## Reprofile immediately after each change

Freeze the original cohort. Measure unchanged repeats to establish noise.
Alternate old and new runs on matched inputs and capacity. Check expected versus
observed tasks, findings, verdicts, outputs, skips and planted failures. For
cache changes, repeat cold, warm and with a single changed input.

Accept a cut only with equivalent proof and a measured improvement beyond noise
in the named metric. Document regressions in other lanes. If elapsed time stays
flat, label any proven capacity gain separately. Discard unsafe changes. Rerun
the queue and critical-path analysis after each accepted cut, even when the
edited step is now fast.

Keep a row for each round with original, previous and current elapsed times,
wait share, slot-seconds, uncertainty, coverage, next largest delay and
rollback. Continue while a material safe opportunity remains within scope.
Record target met, measured lower bound, two independent searches with no
worthwhile candidate, missing evidence or budget exhausted. A plateau alone
cannot establish a physical limit.

## Done means

Report original, previous and current p50/p95 and wait share from repeated runs,
separate 30-day elapsed and runner hours, the dominant cause, proof that a
planted fault and cold replay still match, rollback steps, and the stop reason
or budget that now guards the win.
