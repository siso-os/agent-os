# Machine Ops

Operate host capacity gates, signed release receivers, and reversible database drills via `bedrock-machine` and fleet checks.

## When to Use

- Before launching parallel heavy builds, test suites, or container jobs on a workstation or build host.
- When staging or verifying TUF-signed releases and database schema migrations.
- When diagnosing disk pressure, cache bloat, or worktree exhaustion.

## Commands

```sh
bin/siso ops --dry-run --json             # preview ops & bedrock-machine dispatch
bin/siso ops --json                       # run local fleet admission and repo status
bin/agent-os room                         # check host CPU, RAM, and disk headroom
bin/agent-os route --help                 # verify pre-launch admission gates
bedrock-machine siso-disk --check         # verify free disk headroom and cache caps
```

## Core Discipline

1. **Host admission first.** Check `bin/agent-os room` and `siso-disk` capacity ceilings before admitting parallel workers or heavy builds onto any machine.
2. **TUF-signed release receiver.** Verify cryptographic TUF root, timestamp, snapshot, and target digests before activating any release bundle; reject version rollbacks and expired metadata.
3. **Expand-contract DB rollback drills.** Ship schema changes in three reversible steps: expand (add nullable/shadow column), dual-write + backfill, then contract only after a verified rollback drill passes.
4. **Least-privilege isolation.** Never run privileged deploy actions from untrusted pull requests; keep host credentials and overlays outside public repositories.
5. **Deterministic UTC operations.** Run maintenance scripts, backup checks, and release receipts with `TZ=UTC`.

## Verification Receipt

Report host headroom snapshot, disk budget status, signed release digest verification result, and expand-contract rollback drill exit code.
