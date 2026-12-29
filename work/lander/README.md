# Landing without an agent (V2)

`bin/ship` submits a change and exits. `bin/siso-lander` takes it to main with no model and wakes an agent only when the
change needs one. It is meant to replace agents asking GitHub "has it landed yet?", which spends tokens on every look.

```sh
bin/ship --repo example-org/app --branch fix/x --title "Fix x" --paths bin/a.py,bin/b.py --wake-thread <t3 thread id>
bin/ship status --json          # the local queue; asks GitHub nothing
bin/siso-lander --once          # one pass; --daemon --interval 45 keeps going; --dry-run changes nothing
python3 work/lander/lander/budget.py --session-kind worker <transcript.jsonl>     # exit 3: hand over now
```

## What ship does

It commits only the named paths and leaves other changes, staged or not, as they were. It refuses untracked files it was
not given by name, commits already on the branch that touch other files, and a checkout of another repo. It runs
`private-guard` and `gitleaks` on what goes out, pushes without force, opens or updates the PR and queues it.
Shipping again on the same branch replaces the queued commit; paths named earlier need no repeating.

## What the lander does with each change

| It sees | It does |
|---|---|
| Every required check passed, nothing failing or running, no conflict | Squash-merges that exact commit, writes a metrics row |
| Behind main | Asks GitHub to update the branch, at most twice per submission |
| A failed check, a conflict, or an hour on one commit | Sends one packet of at most 40 lines, once per commit |
| A commit on the branch that nobody shipped | Never merges it; says so once |
| A repo marked `external` | Only watches: that repo has its own lander |
| A change under one of the repo's `owner_paths` | Only watches: the owner merges |

It looks after 30, 60, 120 and then every 300 seconds, and parks a change after 200 looks. A red change stays queued, so
a rerun that passes still lands. After a STUCK packet, a later failure on the same commit sends nothing: ship again.
A PR closed without merging leaves the queue silently, as a `closed` row.

## One turn at a time

When every green change checks and lands at once, each landing makes all the others start over. `landing_turn.py` keeps
one line per repo, and only the front of it works. It calls no model and does not touch GitHub: it says what to do, and the
caller does it and reports back.

```sh
L=work/lander/landing_turn.py
$L request example-org/app 12 "$HEAD"                        # join the line; the same head keeps its place
$L next example-org/app --base "$MAIN" --by runner-1         # {"action": "check" | "land" | "wait" | "idle", "cars": [...]}
$L proof example-org/app --base "$MAIN" --heads "$HEAD" pass # what the check said
$L landed example-org/app 12 "$HEAD" --new-base "$NEW" --parent "$MAIN"
```

- The longest wait goes first. A new commit goes to the back.
- A change already proven on the commit main is on now gets `land` at once, with no second check.
- Up to 4 changes (`--train`) share one check. When it passes, the rest of the train stays proven after each landing, as long
  as main moved by that change and nothing else (`--parent`). When it fails, the front half is checked, down to one change.
- A change that failed alone leaves the line until it has a new commit, or `request --again` after a flake.
- A passed train proves its changes together. Main can hold only part of it for the moment between two merges.
- A turn lasts 45 minutes at most, so a runner that died holds nobody up.

In a simulation where every check passes, 12 waiting changes need 3 checks. If each rechecked after every landing it would be 78.

## Files, in `~/.local/state/siso-lander` (`--state-dir`)

`queue.json`, `metrics.jsonl`, `landing-turns.json`, `outbox/` (every packet, also when no thread was given), `heartbeat.json`, and an optional
`config.json`: `{"repos": {"owner/repo": {"external": true, "required": ["test"], "owner_paths": [], "repro": "cmd"}}}`.
`wake_command` there replaces `t3 thread send {thread} -`; the packet arrives on stdin.

## Numbers

A row holds `submit_to_main_sec`, `wake_count`, `failure_packet_lines` and `polling_calls_per_land`. The last is the
agent's own polling. The lander cannot see that, so it writes `null`; `budget.py` counts it from a transcript.
`lander_github_calls` is what the lander spent. The handoff cap of 120,000 tokens is for `worker` sessions. `interactive`
ones, where a person talks, are exempt. The caller must say which kind it is.

## Not done yet

- `siso-lander` does not ask `landing_turn.py` for its turn yet; a caller has to.
- No timer runs the lander. Until one does, `ship` says so in its receipt and nothing lands.
- The queue is local to one machine: ship on the machine where the lander runs.
- No long run has been measured yet. The bar we set is 50 changes in a row landed this way.
