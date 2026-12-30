# Agent hooks

Canonical lifecycle and fleet hooks for Claude Code, Codex, and Antigravity. One audited payload and one `hooks.manifest.json` with composable profiles (`baseline` + `fleet`) install host-specific configuration, preserve unrelated hooks, and verify every configured reference.

## Install

Requires Node.js 20 or newer.

```bash
node bin/siso-hooks.mjs install                         # baseline profile (default)
node bin/siso-hooks.mjs install --profile fleet         # fleet control-plane hooks
node bin/siso-hooks.mjs install --profile all           # baseline + fleet composed
node bin/siso-hooks.mjs doctor [--profile baseline|fleet|all]
```

The installer writes versioned source under `~/.siso/agent-hooks/`, merges SISO-managed entries into host configs (`~/.claude/settings.json`, `~/.codex/hooks.json`, and `~/.gemini/config/hooks.json` when `.gemini` exists), and writes a mode-`0600` backup before editing an existing file.

## Included hooks

| Hook | Profile | What it does |
| --- | --- | --- |
| `agent-state` | `baseline` | Records privacy-reduced working/idle lifecycle state for operator surfaces |
| `checkpoint` | `baseline` | Saves a privacy-reduced metadata-only recovery note before compaction |
| `context-guard` | `baseline` | Warns when the conversation crosses a configurable size threshold |
| `safety-guard` | `baseline` | Blocks destructive broad commands, privacy leaks in public commands, and cross-house T3 launches |
| `skill-events` | `baseline` | Logs privacy-reduced skill invocation telemetry without prompts or replies |
| `verify-stop` | `baseline` | Requires a post-mutation verification command before a completion claim. A test runner with a name of its own is named in `SISO_CHECK_SCRIPTS=lane.sh,other.sh` |
| `verification-state` | `baseline` | Tracks file mutations and verification commands from tool lifecycle events |
| `pending-stop` | `baseline` | Stops a turn ending while the session's own background command or PR is still open |
| `scar-distill` | `baseline` | Asks once a session for a test, a `SCARS.json` row or a `siso-scar capture` when a reply says a real fault was fixed and nothing guards it (`SISO_SCAR_DISTILL=0` turns it off) |
| `advisor` | `baseline` | Opt-in pre-completion advisor consult after code edits |
| `continual-learning` | `baseline` | Periodic memory-update prompt after completed turns |
| `read-dedupe` | `baseline` | Hints when a previously read file is unchanged (runtime env-gated) |
| `session-cache-pin` | `baseline` | Reports seat changes and idle gaps (runtime env-gated) |
| `token-budget` | `baseline` | Shows remaining context after tool calls (runtime env-gated) |
| `command-group` | `fleet` | Restores Linux command memory isolation for Claude Bash |
| `ui-kit` | `fleet` | Lays our look under a bare T3 HTML page and names what to start a new screen from |
| `lead-memory` | `fleet` | Injects standing-lead objectives, memory, and open task rows on session start/resume/compact |
| `diet-router` | `fleet` | Routes Bash/Read/Grep through `siso-diet-hook` for output capping and symbol hints (fails open) |
| `merge-guard` | `fleet` | Denies merges unless required checks passed on the head commit and enforces shell safety walls |
| `codex-wall` | `fleet` | merge-guard's walls in a Codex seat, under one command line a person accepts once |
| `model-guard` | `fleet` | Validates model names against `control_plane.route.launch_refusal`, enforces scout tiering, and caps concurrent writers |
| `subagent-no-ask` | `fleet` | Denies interactive question, permission, and secret popups across all supported hosts |
| `watch-guard` | `fleet` | Blocks passive PR watching on auto-landed repos, and any PR watch or bound PR sweep from a chat a person reads (it goes to the background `pr-plumber` lane) |
| `session-guard` | none | Not wired: a chat has no size limit, auto-compact makes the room. It told a chat to hand over at a token or item count |
| `ask-check` | `fleet` | Bounces closing replies that needlessly ask for permission on reversible DEV work, and closes that are only a PR ticker in a chat a person reads. `SISO_ROLE=exec` always guards a chat; `pr-plumber` or `builder` never |
| `end-check` | `fleet` | Runs `.agents/hooks/stop-verify.sh` on Codex/Antigravity turn end when code changed |

`hooks.manifest.json` is the single machine-readable event map (`layers.json` enforces a single copy across `agent-os`). Deprecated `ralph-loop` has been removed.

## Commands

```bash
node bin/siso-hooks.mjs install [--profile baseline|fleet|all] [--home PATH] [--dry-run]
node bin/siso-hooks.mjs doctor [--profile baseline|fleet|all] [--home PATH]
node bin/siso-hooks.mjs uninstall [--profile baseline|fleet|all] [--home PATH]
```

## Without Node on every call

[`siso-hook-fast`](../../fleet/rust/siso-hook-fast/README.md) answers the calls it can prove in under 1 ms at p50 and runs these hooks for the rest.
Once it is built, `siso-seats` wires it by itself; `siso-hooks install --native` does so for one home (then `doctor --native`). A hook
edited here runs in Node again until its parity tests have passed and `pin.py` has been run there.

## Develop

Run the full suite locally. To reproduce one CI job, use `npm test -- --shard 1` with the shard number from 1 to 4.

```bash
npm test
npm run verify
```

MIT licensed.

## Delivery to a fleet of seats

`bin/siso-seats` builds a release from your own private repo (`kit/` seat text and skills, `factory/overlay/` names) and, when
that repo holds `kit/agent-os.lock`, lays the pinned release of these hooks over it. The lock is
`{"version": "...", "url": "...tar.gz", "sha256": "...", "hosts": ["..."]}`.

- `siso-seats install` or `update`: builds, replays `selfcheck.json`, and only then moves the seats. A failure leaves the old release running.
- Every Claude seat whose instructions are the kit's gets the hooks, with a `settings.json` made where it has none (an
  existing one is only added to, by `update`). `status` and `update` fail for a managed seat with no hooks.
- Every Codex seat whose instructions are the kit's gets one hook line, `codex-wall`, after what it has. A person accepts it
  once per seat in Codex's `/hooks`; keep that line's text as it is.
- `siso-seats version`: the release running and the one before it.
- The installer links the command at `~/.local/bin/siso-seats`, through `current`, so it follows each release and `back`. A file of
  someone else's with that name is left alone. `install`, `update` and `status` fail when a login shell cannot find it.
- `siso-seats back`: one command back; nothing newer is installed until `update --retry` (or `install`) goes forward.

## Retiring a machine's own copy

```sh
python3 runtime/hooks/parity_check.py path/to/host-kit
```

It compares the `hooks/` and `bin/` folders there with this checkout, byte for byte, and deletes nothing. `only_in_host` and
`diverged_hash` have to be moved here or dropped first. `still_needed` files are the same as ours, but a file that stays names
them. `ready_to_retire` files can go once the release is installed. Exit 0 means the whole kit can. It finds uses by file name
inside the kit only, so search the machine's own settings for the path before you delete.

## Seat releases

To rehearse `hooks-v0.7.0` locally, run the following from the repository root.
The test builds HEAD twice, compares every file, executable bit and digest with Git, then
installs, updates and rolls back in a temporary home. It creates no tag or release.

```sh
python3 -B -m unittest runtime.hooks.tests.test_siso_seats.PinnedRelease.test_full_bundle_verifies_pinned_bytes_and_restores_overlay_on_back
```

From a clean checkout of the release commit, build the archive and publish it together with the checksum file.

```sh
python3 runtime/hooks/scripts/bundle.py agent-os-hooks.tar.gz > SHA256SUMS
sha256sum --check SHA256SUMS
```

The builder reads committed hooks, outcomes and fleet files from Git. It includes commands, tools, proofs, native sources and Rust crates. The per-file SHA-256 manifest covers the public archive. Set the private checkout's `kit/agent-os.lock` to the release version, URL and archive SHA-256. Deploy the updated installer there before switching the pin. A legacy installer only understands hooks and commands.

At install time `siso-seats` reads the private checkout's committed `factory/overlay/*.json` into the local release. Every overlay change creates a new release. No private overlay is published. Only commands named in `kit-seats.json` get links. Keep the old command in place until both the current and previous releases carry it.

Run `siso-seats update`, then `siso-seats version`. Use `siso-seats back` to check and switch to the previous release with its matching overlays. Manual rollback holds until `siso-seats update --retry`. Earlier hooks-only pins still use their pinned archive checksum.
