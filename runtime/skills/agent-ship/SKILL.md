# Agent Ship

Ship scoped changes with zero GitHub polling, single-copy file leases, codegraph slicing, and 120k worker handoffs.

## When to Use

- Starting an edit in a shared repository where sibling agents may be active.
- Searching symbols or impact tests without scanning whole trees.
- Submitting a verified branch and exiting without waiting on CI loops.

## Commands

```sh
bin/agent-os lease claim --owner <id> --repo <org/repo> --paths <a,b>
bin/agent-os codegraph find <symbol>
bin/siso check --json
bin/siso ship --dry-run --json
bin/ship --repo <org/repo> --branch <branch> --title "<title>" --paths <a,b>
python3 work/lander/lander/budget.py --session-kind worker <transcript.jsonl>
```

## Core Discipline

1. **Single-copy file leases.** Claim exact target paths through `fleet/tools/control_plane/leases.py` (`bin/agent-os lease`) before editing, commit only claimed paths, and release leases on finish.
2. **Codegraph before broad grep.** Use `bin/agent-os codegraph` (`find`, `callers`, `impact_tests`) to slice context cleanly instead of rereading full trees.
3. **Zero-wait shipping.** Submit via `bin/ship` (or `bin/siso ship`) and end the turn. Let `bin/siso-lander` drain checks and merge at zero LLM tokens — never poll GitHub PR status in a loop.
4. **120k headless worker handoff.** Headless `worker` sessions check `budget.py` and hand over cleanly at 120,000 tokens (exit `3`) with a compact state summary. Interactive human chats are measured and never told to stop.
5. **Public-repo privacy fence.** Never commit home directories, CGNAT tailnet IPs, `.ts.net` hosts, credentials, or real client names.

## Verification Receipt

Report claimed/released paths, local check exit code `0`, `bin/ship` queue receipt or pushed branch SHA, and active worker token count.
