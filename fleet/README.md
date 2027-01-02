# SISO Fleet

The portable control plane [SISO Labs](https://www.sisolabs.space) uses to run many coding agents on a few machines:
who may edit which files, which agent gets which job, what each agent sees, and how a change is checked before it lands.

## What is here

| Part | Where | What it does |
|---|---|---|
| Test runner | `bin/ci-run` | Runs every suite in the repo side by side. Fails when a test file is neither run nor listed, with a reason, in `bin/ci-inventory.json`. |
| Leases | `bin/siso-lease-plane` | Reserves files before an agent edits them, so two agents never change the same file at once. |
| [Fleet Raid](../runtime/skills/fleet-raid/SKILL.md) | `../bin/agent-os fleet-raid` | Index a checkout, validate scout reports and flag conflicting edits before dispatch. |
| Routing | `bin/siso-route` | Checks who a job goes to before it starts, and what came back before it is accepted. |
| Versions | `bin/siso-versions` | Compare local machine and app snapshots with expected releases. |
| Owners | [`../bin/siso-org`](#who-owns-what), `org.py` | Says who owns a domain, repo or path, and fails when two owners overlap or something has none. |
| Thread health | `thread_health.py` | Reads a JSON snapshot of threads and leases; flags oversized threads, frozen children, overlapping leases and double owners. `bin/t3-fleet-audit` reads a live T3 database instead. |
| Code graph | `bin/siso-codegraph`, `tools/codegraph/` | Finds symbols, callers, near-duplicates and the tests a change can break, across repos. Also an MCP server: `bin/siso-codegraph-mcp`. |
| Hooks | `../runtime/hooks/` (`fleet` profile) | Canonical Node hooks installed from `runtime/hooks/hooks.manifest.json`, holding merges until checks pass and enforcing fleet walls. |
| Spend guard | [`bin/spend-guard.mjs`](bin/spend-guard.README.md) | Multi-project GCP VM, NAT, Cloud Run, Cloud Build, and Logs spending cut-off (`tick`, `look`, `check`, `nights`, `status`). |
| Phone harness | `bin/siso-phone-harness.mjs`, `bin/adb-phone.sh` | Generic USB/TCP Android device helper (`--check`, `--reverse`, `--open`, `--wake`, `--telemetry`), pure telemetry parser/readiness gate (battery, battery saver, thermal throttling), and CDP mobile probe builder. |
| Seats | [`siso-seats`](../runtime/hooks/bin/siso-seats) | Installs, updates and rolls back an agent's settings and hooks as one folder. |
| Rust tools | `rust/` | `siso-room-fast`: is there room for one more job? [`siso-hook-fast`](rust/siso-hook-fast/README.md): answers the per-call hooks in under 1 ms at p50 when it can prove their answer. Coming in v0.2: `siso-codegraphd` (code graph) and `siso-history` (search over saved chats). |
| Native tools | `native/`, `bin/siso-native` | Small C and Rust programs, built on first use and cached. |

## Try it

You need Python 3.12+, Node 22, git and [ripgrep](https://github.com/BurntSushi/ripgrep). The Rust tools also need a current
stable Rust. It all runs on Linux; on macOS the Linux-only cases are skipped.

```bash
bin/siso-machine-audit --summary   # read-only JSON counts with no process details
bin/siso-leverage board --json     # compare measured benchmarks
bin/siso-leverage measure --repo agent-os="$(git rev-parse --show-toplevel)" --dry
bin/laptop-cap-guard pick          # show the candidate without sending a signal
bin/laptop-cap-park                # preview moves and expiry
bin/adb-phone.sh --help            # generic USB/TCP Android device helper
bin/siso-phone-harness.mjs --selftest # telemetry parser, readiness gate, and CDP probe self-test
bin/ci-run --inventory     # every test file, and whether something runs it
bin/ci-run                 # run the suites
bin/ci-run --shard 1/2 --cache-dir ../.ci-passes  # run 2/2 on a second worker
bin/ci-run --no-zygote         # a new Python for every suite, not a fork of one warm Python (also SISO_PY_ZYGOTE=0)
bin/siso-lease-plane --db /tmp/leases.db claim --owner me --repo org/app --paths src/login.py
bin/siso-lease-plane --db /tmp/leases.db list
cargo test --manifest-path rust/siso-room-fast/Cargo.toml
cargo test --manifest-path rust/siso-hook-fast/Cargo.toml
```

Use `--shard K/N` or `CI_RUN_SHARD=K/N` for all K from 1 through N. Every worker checks
the full inventory. Give all workers the same checkout and optional `--timings FILE`
(JSON job keys to positive seconds, e.g. `{"test_ci_run.py": 12}`). Local caches never decide membership.
Keep pass records outside the checkout and only restore records from trusted runs.

From the parent of nine sibling checkouts, run `agent-os/fleet/bin/ci-fleet-bench.py --with-actions`.
Set `SISO_CI_FLEET_REPOS` or pass `--repos path-a,path-b` to override the checkout list.

The guard reads desktop pressure from `session.slice` while looking for large children in the agent slice.
Parked files expire after 24 hours without a write to the link or its contents. Set
`LAPTOP_CAP_PARK_EXPIRE_HOURS=0` to disable expiry while the link exists.

The scoreboard runs commands from [measured.jsonl](leverage/measured.jsonl) against the selected repository's
`origin/main`. Use trusted benchmark definitions only. Omit `--dry` to record results locally, or set
`SISO_SCOREBOARD_RUNS` to choose the output file. The supplied benchmark counts defined proof mutations.
The Bedrock PR check tests that each edit applies exactly once. Checking that the prover rejects each edit
requires Bedrock's `packages/formal/prove-core.sh` on Linux x86-64.

## Versions and return receipts

Run `bin/siso-versions --check-local-roots DIR --json --fail-behind` with the parent directory
of the four sibling checkouts in the [public estate](bin/manifests/public-estate.json).
Omit DIR to use the current directory. The publisher declares its package version. Each consumer
must pin the listed workflow calls, CI input and wiring gate to mapped Bedrock commits.
Missing sources and unmapped revisions count as drift. The command works offline.

Run `bin/siso-versions --repos .. --latest bedrock=v3.46.0` or
`bin/siso-versions --manifest fleet.json --json --fail-behind`. Paths are relative to the manifest.

```json
{
  "targets": [{"name": "example", "path": "snapshots/app"}],
  "latest": {"bedrock": "v3.46.0", "agent-os": "hooks-v0.6.0", "agency-os": "v1.2.0"},
  "history": {"bedrock": ["v3.46.0", "v3.45.2", "v3.45.1", "v3.45.0", "v3.44.0", "v3.43.2", "v3.43.1", "v3.43.0", "v3.42.1", "v3.42.0", "v3.41.1", "v3.41.0"]}
}
```

The scanner reads Bedrock workflow calls and refs in `basics.yml` and all `.github/workflows/` YAML files, `wiring-gate.config.json` (`pins.latest`),
`bedrock-ci.json`, root or `.siso/` ecosystem locks, `kit/agent-os.lock`, `package.json` and `RELEASE.json`.
App versions default to Agency OS unless the package or directory names another component.
Use stable tags and optionally map full commit IDs to tags in a `releases` object. For exact release counts
provide a newest-first `history`. Otherwise lag is the difference at the first unequal major, minor or patch
component. Missing versions or baselines show as unknown. Conflicting pins and versions ahead of the target
show as drift. `--fail-behind` exits 1 for lag or drift and 0 for current or unknown alone.

Use `bin/siso-route return route.json result.json --outcomes ledger.jsonl` or set `SISO_OUTCOMES_LEDGER`
to a separate path outside the checkout. [Outcome receipts](../runtime/outcomes/README.md) record the result
decision by role and artifact commit (gate commit for files without a commit). Failed checks count as quality
failures. Other rejections are binding defects. Duplicate delivery and confirmation steps add no observations.

## Who owns what

```bash
../bin/siso-org check                              # every problem, one a line; exit 1 if there is one
../bin/siso-org who agent-os/docs/decisions/x.md   # its owner and that owner's host
../bin/siso-org roster
python3 thread_health.py snapshot.json             # exit 1: a thread or lease needs somebody
```

The registry is one JSON file: `--org FILE` or `SISO_FLEET_ORG`. Without either you get the made-up [org.example.json](tools/fleet_watchdog/org.example.json).
[org.schema.json](tools/fleet_watchdog/org.schema.json) is its shape. Each domain has one owner, and every path in every listed repo has exactly one:
a claim takes a whole repo (`**`), a folder or a file, and `except` cuts out what another owner holds. A registry that fails
`check` answers nothing. Keep your real one out of a public repo.

## Your own settings

Private settings, such as your repo list, stay out of this repo in a folder of their own: the overlay.
Point `SISO_OVERLAY` at yours, or set `SISO_OVERLAY=0` to run without one.

## Changing it

This folder came from [siso-os/siso-fleet](https://github.com/siso-os/siso-fleet); `SOURCES.json` at the top of this repo names the commit.
Add a test for what you change, and run `bin/ci-run` before you open a pull request.

## License

[MIT](LICENSE)
