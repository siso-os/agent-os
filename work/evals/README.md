# Does Agent OS beat the stock tool?

**No.** Both passed 40 of 40 jobs, and Agent OS cost 26.6% more per passed job. The verdict is `DOES_NOT_BEAT_STOCK`.

## Result

Measured on 29 December 2026 with `claude-sonnet-5-6` at medium effort, one run per job and arm. The rows are in
[results.jsonl](results.jsonl), and `python3 -B work/evals/score.py` works the verdict out from them.

| Arm | Jobs passed | Total cost | Cost per passed job |
|---|---|---|---|
| Agent OS hooks | 40 of 40 | $3.9454 | $0.0986 |
| Stock | 40 of 40 | $3.1156 | $0.0779 |

To win, Agent OS had to be at least 20% cheaper. It was cheaper in 7 of the 40 jobs.

**What this does and does not show**

- It measures the hooks and nothing else. `AGENTS.md`, the skills and the command line tools were not loaded.
- Every job passed in both arms, so this suite could not show a hook preventing a failure. It shows what the hooks cost.
- The hooks were those of commit `0575b66`. They have changed since, and the new ones have not been measured.

**Where the extra cost was.** The jobs were grouped after the run, so this points at causes and proves none.

| What the hooks did in the job | Jobs | Cost against stock | Extra |
|---|---|---|---|
| The Stop verify gate sent the agent back | 15 | 1.51 times | $0.493 |
| The safety wall refused `git stash` | 7 | 1.26 times | $0.200 |
| Another Stop hook objected to a closing question | 1 | 1.30 times | $0.018 |
| Nothing was said | 17 | 1.09 times | $0.119 |

Before those 15 Stop blocks, the agent had run a repo check that passed in 7 jobs, repo tests that did not all pass in 1,
and only its own script or test in 7. So the gate was wrong in 7 and had a case in 8. `bedrock-07` met both the Stop gate
and the stash wall, and is counted once, under the gate.

**What to change.** Commit `96bb424` made these three changes after the run. No paired run has measured them yet, and the rule
for a loss is to delete what does not help and run again on new jobs.

1. Stop verify gate: work out from git whether code changed, not from the text of the commands.
2. Stash wall: refuse only when the repo has more than one worktree. These checkouts had one.
3. `continual-learning`: keep its state file outside the repo. It left one in all 40 Agent OS patches.

**Runs that were repeated**

- `agency-os-04`, stock: try 1 hit the 900 s limit. It had reported $0.2363, but the harness threw that cost away and ran the job
  again. The row is try 2. With both tries charged to stock, Agent OS cost 17.7% more. With try 1 in place of try 2 it cost
  22.3% more, if try 1 would have passed: it was never graded. Agent OS loses in all three readings.
- `agent-os-06`, `agency-os-07` and `agent-os-07`, all Agent OS: cut from outside when the session that started them closed,
  then run once more. What the cut runs spent is unknown and not counted.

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
These checks make no model calls, run no hidden tests and leave the published result alone.

The [Bedrock contract](../../bedrock-ci.json) runs the compiler on edit. Pull requests, merge groups and main pushes also run
the eval tests and check both Bedrock pins and the [eval shard](offline.shard.json). To reproduce CI with a local
[Bedrock v3.43.2 checkout](https://github.com/siso-os/siso-ecosystem/tree/v3.43.2) (MIT), run
`node /path/to/bedrock/bin/siso-ci.ts run --clock pr` from the Agent OS root.

## The hidden tests

The tests live in a private repository, never here. Each job has three private files: a plant, a test and a reference fix.

- The **plant** is a patch on the frozen commit that puts the described fault into the code. Both arms and the grader
  get the same planted tree. Git is rebuilt after it, so no diff or old object shows what changed.
- The **test** has two kinds of check. On the planted tree every fail-to-pass check must fail and every pass-to-pass
  check must pass. With the reference fix all must pass. All 40 jobs were proved this way before the suite was frozen.
- `bundle_sha256` in [scars.json](scars.json) pins the test, the plant and their shared library. The grader refuses a
  bank that differs. `python3 -B work/evals/adapters/bank.py BANK` lists stale pins and `--pin` rewrites them.
  A changed test makes a new suite version.

`hidden_test_spec` and the public cases say what a test is for. The pinned files decide.

Version 3 replaced version 2 because version 2 could not measure anything: the described fault was really present
in only 3 of its 40 frozen commits. [contract.json](contract.json) lists what changed.

## Run both arms

`python3 -B work/evals/run_ab.py --plan` (also `--dry-run`) checks the 40 frozen jobs, pins, paired inputs
and scorer schema offline. It writes nothing. `--jobs` and `--tasks` accept copies of the frozen jobs and public cases.
The `siso.eval-plan/1` report validates all 80 rows. `batch_rows` counts the next chunk and
`provider_calls` counts planned calls in that chunk. A dry run makes zero calls. On resume it checks
journal spend against the cap and reports the remaining budget before any further work.
A run stays **UNPROVEN** until all 80 real attempts have independent hidden-test results.

```sh
python3 -B work/evals/run_ab.py --model MODEL --effort EFFORT --max-jobs 2 --max-cost 10 \
  --agent-os-cmd agent-adapter --stock-cmd stock-adapter --hidden-test-cmd test-adapter --results results.jsonl
python3 -B work/evals/run_ab.py --model MODEL --effort EFFORT --max-jobs 2 --resume results.jsonl --dry-run
```

### Built-in isolated execution & grading adapters

[work/evals/adapters/](adapters/) provides the zero-dependency Python 3.12+ adapter suite so `run_ab.py`
can execute both arms and grade patches end-to-end with zero manual glue:

- [workspace_runner.py](adapters/workspace_runner.py): creates depth-1 isolated `base_sha` checkouts
  (no future commits, host config, ledgers, or hidden tests in the agent environment), enforces
  `remaining_cost` pre-flight before model invocation, computes one shared canonical `checkout_sha256`
  tree digest and `task_sha256`, captures binary git patches, and stores content-addressed patches plus
  idempotent `(run_id, job, arm)` receipts atomically outside the repo.
- [arm_adapter.py](adapters/arm_adapter.py): serves both `--arm ours` (mounts the full `runtime/hooks/`
  tree including `hooks/`, `hooks/lib/`, and `hooks.manifest.json` into the isolated sandbox `HOME`,
  emits canonical `.claude/settings.json`, `.codex/hooks.json`, and `.gemini/config/hooks.json`
  hook configs, and validates pre-flight that every configured hook script and relative `hooks/lib/`
  module is present and loadable by Node) and `--arm stock` (verified clean stock sandbox with zero
  Agent OS hook configs) via `--backend-cmd` (invoked directly without a shell) or `--backend-mode offline-mock`
  for offline tests.
- [cli_backend.py](adapters/cli_backend.py): zero-dependency CLI model backend driver for
  `arm_adapter.py --backend-cmd` supporting three built-in non-interactive provider profiles
  (`--provider codex | claude | gemini`, plus `--bin PATH` for overrides). Delivers prompts via stdin
  (or `--prompt-delivery file` outside the checkout), kills child process groups cleanly on `--timeout`
  (a run that had already reported a cost keeps it as a minimum, is marked `timed_out` and is graded on the files it left;
  with no cost seen the command exits 124),
  logs raw CLI stdout/stderr to `--log-dir` outside the checkout, parses structured JSON/NDJSON usage
  with exact `Decimal` USD pricing (`--price-input-per-mtok`, `--price-cached-per-mtok`,
  `--price-output-per-mtok`), and fails closed if neither `cost_usd` nor token counts + pricing are
  present (unless `--allow-zero-cost` is passed for flat-rate subscription runs, recording
  `cost_usd: "0.000000"` and exact token counts).
- [sandbox_cli.py](adapters/sandbox_cli.py): runs the Claude CLI in a bubblewrap sandbox (Linux). The agent sees `/usr`,
  its own checkout, home and temporary folder, and one relayed socket to a local model gateway in `ANTHROPIC_BASE_URL`.
  Without it an agent runs as your user: it can read the hidden tests, fetch a later fix, and find your own tools on
  `PATH` in the stock arm. Use it for every run that counts.
- [grader_adapter.py](adapters/grader_adapter.py): verifies `artifact_sha256` against the saved patch,
  checks out a fresh isolated `base_sha`, applies the patch, verifies `test_bundle_sha256` against
  [scars.json](scars.json) and [tasks_40.jsonl](tasks_40.jsonl), runs the private hidden test suite
  (`--hidden-tests-dir` or `--grader-cmd`), and emits the 7-field grader report.

Run a budgeted live A/B batch using `cli_backend.py` (keep `--results`, `--artifact-dir`,
`--repo-cache-dir`, `--log-dir`, and `--hidden-tests-dir` outside the repository; pick `--provider`
`claude`, `codex`, or `gemini`, and pass `--price-*-per-mtok` when the CLI omits `total_cost_usd` or
`--allow-zero-cost` for flat-rate subscriptions):

```sh
EVAL_DIR=/tmp/agent-os-eval-run
mkdir -p "$EVAL_DIR/artifacts" "$EVAL_DIR/repos" "$EVAL_DIR/logs"

BANK=/path/to/private-hidden-tests
# The backend starts inside the job's checkout, so these two paths must be absolute.
BACKEND_CMD="python3 -B $PWD/work/evals/adapters/cli_backend.py --provider claude --bin $PWD/work/evals/adapters/sandbox_cli.py --timeout 1800 --log-dir $EVAL_DIR/logs --extra-arg=--output-format --extra-arg=stream-json --extra-arg=--verbose --extra-arg=--include-hook-events --extra-arg=--setting-sources --extra-arg=user"
# For Codex / Gemini with explicit Decimal USD pricing per 1M tokens:
# BACKEND_CMD="python3 -B $PWD/work/evals/adapters/cli_backend.py --provider codex --price-input-per-mtok 2.50 --price-cached-per-mtok 0.25 --price-output-per-mtok 10.00 --timeout 1800 --log-dir $EVAL_DIR/logs"

# 1. Dry-run plan (zero provider calls, zero writes)
python3 -B work/evals/run_ab.py --plan --model MODEL --effort EFFORT --max-jobs 2 --max-cost 10

# 2. Execute a budgeted 2-job batch with both arms + independent hidden-test grading
python3 -B work/evals/run_ab.py \
  --model MODEL --effort EFFORT --max-jobs 2 --max-cost 10 \
  --agent-os-cmd "python3 -B work/evals/adapters/arm_adapter.py --arm ours --artifact-dir $EVAL_DIR/artifacts --repo-cache-dir $EVAL_DIR/repos --allow-network --hidden-bank $BANK --pass-env ANTHROPIC_BASE_URL --pass-env ANTHROPIC_AUTH_TOKEN --backend-cmd '$BACKEND_CMD'" \
  --stock-cmd "python3 -B work/evals/adapters/arm_adapter.py --arm stock --artifact-dir $EVAL_DIR/artifacts --repo-cache-dir $EVAL_DIR/repos --allow-network --hidden-bank $BANK --pass-env ANTHROPIC_BASE_URL --pass-env ANTHROPIC_AUTH_TOKEN --backend-cmd '$BACKEND_CMD'" \
  --hidden-test-cmd "python3 -B work/evals/adapters/grader_adapter.py --artifact-dir $EVAL_DIR/artifacts --repo-cache-dir $EVAL_DIR/repos --allow-network --hidden-tests-dir $BANK" \
  --results "$EVAL_DIR/results.jsonl"

# 3. Preview remaining budget and resume the next batch
python3 -B work/evals/run_ab.py --model MODEL --effort EFFORT --max-jobs 2 --resume "$EVAL_DIR/results.jsonl" --dry-run
python3 -B work/evals/run_ab.py \
  --model MODEL --effort EFFORT --max-jobs 2 --max-cost 20 \
  --agent-os-cmd "python3 -B work/evals/adapters/arm_adapter.py --arm ours --artifact-dir $EVAL_DIR/artifacts --repo-cache-dir $EVAL_DIR/repos --allow-network --hidden-bank $BANK --pass-env ANTHROPIC_BASE_URL --pass-env ANTHROPIC_AUTH_TOKEN --backend-cmd '$BACKEND_CMD'" \
  --stock-cmd "python3 -B work/evals/adapters/arm_adapter.py --arm stock --artifact-dir $EVAL_DIR/artifacts --repo-cache-dir $EVAL_DIR/repos --allow-network --hidden-bank $BANK --pass-env ANTHROPIC_BASE_URL --pass-env ANTHROPIC_AUTH_TOKEN --backend-cmd '$BACKEND_CMD'" \
  --hidden-test-cmd "python3 -B work/evals/adapters/grader_adapter.py --artifact-dir $EVAL_DIR/artifacts --repo-cache-dir $EVAL_DIR/repos --allow-network --hidden-tests-dir $BANK" \
  --resume "$EVAL_DIR/results.jsonl"
```

Pass `--pass-env VAR` to `arm_adapter.py` to forward only explicit provider API key variables into the
sanitized sandbox environment. Pass `--repo-map SLUG=PATH` to bind pre-cloned local mirrors without
network access. A run remains **UNPROVEN** until all 40 jobs (80 rows) complete against real
live model runs and private hidden tests.

Each invocation takes the next `--max-jobs` unfinished jobs in frozen order (1 by default, up to 40).
`--only ID,ID` limits it to those jobs, so shards with their own results files can run side by side. Join the
results files and pass the joined file to `score.py`.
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
- **Order:** the arms take turns to go first, job by job. The provider caches the prompt they share, so the second one
  pays less for it. Make one throwaway call first, so that no job pays to fill the cache.
- **Score:** what an arm spent on every attempt, divided by the jobs that passed hidden tests.
- **To win:** at least 20% cheaper per passed job, **and** no fewer jobs passed. Cheap failures do not count.
- **If we lose:** delete the parts that do not help.

```sh
python3 work/evals/score.py                   # the published run
python3 work/evals/score.py /path/to/run.jsonl  # another run; exit 0 only for BEATS_STOCK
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
