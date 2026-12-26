# Does Agent OS beat the stock tool?

**Nobody knows yet.** The run has not happened. This folder holds the rules and the scorer, so the answer cannot be bent afterwards.

- **Jobs:** 40 real jobs that were already finished once. Freeze them in `jobs.jsonl` before the first run.
- **Two arms:** our setup, and the stock tool as it installs. Same model, effort, starting commit and job text.
- **Score:** what an arm spent on every attempt, divided by the jobs that passed hidden tests.
- **To win:** at least 20% cheaper per passed job, **and** no fewer jobs passed. Cheap failures do not count.
- **If we lose:** delete the parts that do not help.

```sh
python3 work/evals/score.py                   # what is missing before a run can count
python3 work/evals/score.py results.jsonl     # the verdict; exit 0 only for BEATS_STOCK
```

`jobs.jsonl` holds one job a line: `{"id", "repo", "base", "task", "hidden_tests_sha256"}`. The hidden tests stay out of the repo; the hash proves they did not change.

`results.jsonl` holds one line per job and arm: `{"job", "arm", "model", "effort", "cost", "passed"}`. `cost` covers every attempt, in one unit for the whole file.

| Verdict | Means |
|---|---|
| `UNPROVEN` | Jobs are not frozen, results are missing, or the arms were not run alike |
| `DOES_NOT_BEAT_STOCK` | A full run, and the bar was missed |
| `BEATS_STOCK` | A full run, 20% or more cheaper per passed job, and no fewer passed |

This is one run per job and arm. Agent runs vary, so repeat a close result on fresh jobs before you act on it.
