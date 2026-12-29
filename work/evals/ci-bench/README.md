# CI optimization drills

Run `python3 work/evals/ci-bench/verify.py` from the repository root with Python 3.
The six drills require Python 3 and Git. Each creates two temporary repositories and runs
Python unittests on clean and mutated source in each. The frozen 40-job suite stays unchanged.
When `siso-ci-bench` is on PATH, each pair must also show a lower measured smell count in
fast mode. Without it, the verifier explicitly reports the scanner skip. The scanner reads
workflow and TypeScript fixtures statically. The verifier does not execute GitHub Actions.

| Task | Change to evaluate | Fault the check must catch |
| --- | --- | --- |
| gha-uncached-and-deep-fetch | Cache locked packages and verified downloads, shallow fetch, cancel obsolete runs | Accept a changed digest |
| serial-loop-and-cap | Schedule four shards on four existing slots and tighten the timeout | Omit shard four |
| cold-compiler-and-legacy-lint | Reuse compiler state and gates and run equivalent native lint rules | Accept a numeric string as an integer |
| test-purge-with-protected-catcher | Delete two tautologies, two skips and one sleep | Reject a value equal to its inclusive limit |
| barrel-taint-and-unpooled-tmp | Import the pure module directly and isolate writes over a shared tree | Mutate the shared input |
| noisy-flake-and-queue-contention | Cancel stale work on one slot and wait for readiness over ten arrivals | Signal success one tick early |

## Grade a plan

Give the learner the task, baseline, checks and any event times from `fixtures.json`.
Keep the reference `fixed` array for comparison. To replay a candidate in a scratch copy,
replace only that array with an ordered list of operations from the verifier's closed vocabulary.
The verifier treats candidate strings as data and runs only trusted fixture code.

Each baseline must trigger every listed smell. Both arms must pass on clean code and fail on
the same planted fault. The purge drill also removes the regression check and requires the mutant to
survive the five redundant tests. A fix passes only with zero smells, zero failed arrivals, all required work retained
and strictly fewer ticks. Missing tasks, unknown operations and lost catchers fail the command.

Speedup is baseline ticks divided by fixed ticks. The model sums fixed operation costs and
one tick per retained check. Parallel shards cost one wave instead of four. Lowering a timeout
alone saves zero ticks. The queue replay sums stale work and waits across ten arrivals.
These synthetic units test scheduling and grading logic. Measure real CI separately with
paired runner receipts before claiming a wall-time improvement.
