# Does Agent OS beat the stock tool?

**Unproven.** The 40 jobs are frozen. No live model runs have been scored.

## Offline verification

Run from the repository root with Python 3.12 or later.

```sh
python3 -B work/evals/scar_compiler.py --verify
python3 -B -m unittest discover -s work/evals/tests
```

The compiler checks that the 40 jobs match `scars.json` byte for byte. The tests use synthetic results for both arms.
For `agent-os-10`, a temporary [OutcomeReceipt ledger](../../runtime/outcomes/README.md) records one planted failure.
The cheaper arm must lose with 39 passes against 40. Changing the scar's hidden test specification must invalidate the old results.
These checks make no model calls, run no hidden tests and leave the live verdict `UNPROVEN`.

The [Bedrock contract](../../bedrock-ci.json) runs the compiler on edit. Pull requests, merge groups and main pushes also run
the eval tests and check both Bedrock pins and the [eval shard](offline.shard.json). To reproduce CI with a local
[Bedrock v3.40.0 checkout](https://github.com/siso-os/siso-ecosystem/tree/v3.40.0) (MIT), run
`node /path/to/bedrock/bin/siso-ci.ts run --clock pr` from the Agent OS root.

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
