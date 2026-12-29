# Does Agent OS beat the stock tool?

**Unproven.** The 40 jobs are frozen. No live model runs have been scored.

## Offline verification

Run from the repository root with Python 3.12 or later.

```sh
python3 -B work/evals/scar_compiler.py --verify
python3 -B work/evals/run_ab.py --tasks work/evals/tasks_40.jsonl --dry-run --max-jobs 40
echo '{"exit":[3,0]}' | python3 -B work/evals/task_bank.py agent-os-04
python3 -B -m unittest discover -s work/evals/tests
```

[The public case bank](tasks_40.jsonl) joins each job by ID and fixture SHA-256 in frozen order.
Use the job's repo, base and prompt from [jobs.jsonl](jobs.jsonl) with the case's `input`.
Feed your observed JSON object to `task_bank.py JOB`. It exits 0 for the exact expected output,
1 for a mismatch and 2 for invalid input. Each `regression` shows an output the grader must reject.
The example above checks the worker and interactive exit codes at the token limit.
Only the job prompt goes to the model. Public examples never count toward the live score.

The compiler checks that the 40 jobs match `scars.json` byte for byte. The tests use synthetic results for both arms.
For `agent-os-10`, a temporary [OutcomeReceipt ledger](../../runtime/outcomes/README.md) records one planted failure.
The cheaper arm must lose with 39 passes against 40. Changing the scar's hidden test specification must invalidate the old results.
These checks make no model calls, run no hidden tests and leave the live verdict `UNPROVEN`.

The [Bedrock contract](../../bedrock-ci.json) runs the compiler on edit. Pull requests, merge groups and main pushes also run
the eval tests and check both Bedrock pins and the [eval shard](offline.shard.json). To reproduce CI with a local
[Bedrock v3.43.0 checkout](https://github.com/siso-os/siso-ecosystem/tree/v3.43.0) (MIT), run
`node /path/to/bedrock/bin/siso-ci.ts run --clock pr` from the Agent OS root.

## Run both arms

`python3 -B work/evals/run_ab.py --plan` (also `--dry-run`) checks the 40 frozen jobs, pins, paired inputs
and scorer schema offline. It writes nothing. `--jobs` and `--tasks` accept copies of the frozen jobs and public cases.
The `siso.eval-plan/1` report validates all 80 rows. `batch_rows` counts the next chunk and
`provider_calls` counts planned calls in that chunk. A dry run makes zero calls. On resume it checks
journal spend against the cap and reports the remaining budget before any further work.
The live verdict stays **UNPROVEN** until all 80 real attempts have independent hidden-test results.

```sh
python3 -B work/evals/run_ab.py --model MODEL --effort EFFORT --max-jobs 2 --max-cost 10 \
  --agent-os-cmd agent-adapter --stock-cmd stock-adapter --hidden-test-cmd test-adapter --results results.jsonl
python3 -B work/evals/run_ab.py --model MODEL --effort EFFORT --max-jobs 2 --resume results.jsonl --dry-run
```

Each invocation takes the next `--max-jobs` unfinished jobs in frozen order (1 by default, up to 40).
A partially finished pair counts as one job. A successful partial batch exits 0 with `UNPROVEN`.
Use `--dry-run` to see the next job IDs and planned provider calls without running commands or writing files.

Set `--max-cost` to cap cumulative cost in the adapters' common unit. The initial ceiling carries over
on resume. An explicit override applies to that invocation only. Journaled attempts count even when
testing was interrupted. Before each new attempt the provider receives the remaining allowance as
the decimal string `remaining_cost`. **The provider must enforce this limit before spending.** The runner
can only record an overrun and stop further calls once the provider reports it. A depleted budget
blocks new attempts with exit 2. Resume with a larger ceiling to continue.

Supply trusted external adapters. Commands run without a shell, read one JSON object on stdin and write one
JSON object on stdout. Exit zero for a completed operation, including a failing hidden test. A command error
or inconsistent report stops the run with `UNPROVEN` and exit 2.

1. Each arm receives `run_id`, `suite_id`, `job`, `arm` (`ours` for Agent OS or `stock`), `repo`, `base_sha`,
   `model`, `effort` and `task`. Start a fresh isolated checkout at the verified commit. Keep tests, other
   attempts and ledgers out of the agent's environment. Use `(run_id, job, arm)` as an idempotency key
   so an interrupted call returns the same work and total spend on retry.
2. Report the actual inputs, replacing `task` with `task_sha256` of its exact UTF-8 bytes. Include positive
   `cost`, integer `tokens`, `checkout_sha256` of the clean starting tree and `artifact_sha256` identifying
   the saved patch. Use the same tree digest convention in all adapters.
3. The hidden-test command receives only `job`, `repo`, `base_sha` and `artifact_sha256`. Verify the patch,
   apply it to a fresh base, run the private tests and return those four fields plus the starting
   `checkout_sha256`, the frozen specification hash `test_bundle_sha256` and boolean `passed`.
   The runner checks these reports. Isolation and accurate measurement depend on the adapters.

Keep both files outside the repo. The runner saves run metadata and usage in `results.jsonl.attempts`
before testing each patch. Replace `--results` with `--resume` and the same filename to validate both files,
skip completed pairs or individual arms and retry interrupted tests on saved patches. The runner invokes
`score.py` immediately after the final row and uses its exit code.

## Live scoring

- **Jobs:** 40 frozen fixtures in `jobs.jsonl` across four domains.
- **Two arms:** our setup, and the stock tool as it installs. Same model, effort, starting commit and job text.
- **Score:** what an arm spent on every attempt, divided by the jobs that passed hidden tests.
- **To win:** at least 20% cheaper per passed job, **and** no fewer jobs passed. Cheap failures do not count.
- **If we lose:** delete the parts that do not help.

```sh
python3 work/evals/score.py                   # what is missing before a run can count
python3 work/evals/score.py results.jsonl     # the verdict; exit 0 only for BEATS_STOCK
```

`jobs.jsonl` holds one job per line. Each job pins a repository, base commit and hash of the hidden test specification. The executable hidden tests stay outside the repo.

`results.jsonl` needs 80 rows, one per job and arm. Each row includes `job`, `arm`, `model`, `effort`, `cost`, `passed`,
`suite_id`, `base_sha`, `test_bundle_sha256` and `checkout_sha256`. The cost covers every attempt, in one unit for the whole file.

| Verdict | Means |
|---|---|
| `UNPROVEN` | Jobs are not frozen, results are missing, or the arms were not run alike |
| `DOES_NOT_BEAT_STOCK` | A full run, and the bar was missed |
| `BEATS_STOCK` | A full run, 20% or more cheaper per passed job, and no fewer passed |

This is one run per job and arm. Agent runs vary, so repeat a close result on fresh jobs before you act on it.
