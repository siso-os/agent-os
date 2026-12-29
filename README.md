<p align="center">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/siso-os/agent-os/media/hero-dark.webp">
      <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/siso-os/agent-os/media/hero-light.webp">
      <img src="https://raw.githubusercontent.com/siso-os/agent-os/media/hero-dark.webp" width="100%" alt="SISO Agent OS live terminal demo: task queue, file leases, offline repo check, zero-poll lander, and live status">
    </picture>
</p>

<h1 align="center">SISO Agent OS</h1>

<p align="center"><strong>The deterministic operating layer for multi-agent coding fleets: hooks, file leases, admission, outcome ledgers, zero-poll landing, and an offline 40-job A/B eval harness.</strong></p>

<p align="center">
  <a href="#why-agent-os-exists">Why it exists</a> ·
  <a href="#what-is-inside">What is inside</a> ·
  <a href="#start-in-one-minute">Start</a> ·
  <a href="#what-it-beats-and-what-is-proven-vs-aim">Proven vs aim</a> ·
  <a href="#the-knowledge-behind-this">Knowledge</a> ·
  <a href="https://www.sisolabs.space">SISO Labs</a>
</p>

<p align="center">
  <a href="https://github.com/siso-os/agent-os/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/siso-os/agent-os/ci.yml?branch=main&label=CI&style=flat-square" alt="CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue?style=flat-square" alt="MIT License"></a>
</p>

<!-- video: a fleet taking a job from queue to landed goes here -->

## Why Agent OS exists

Unguarded coding agents burn a large share of their budget on coordination, waiting, and avoidable retries instead of writing verified code. In our study of 700 transcripts and 219,630 model calls, verifying, landing, and waiting took **51.8%** of weighted spend; polling GitHub alone took **18.4%** (about 76 calls per pull request), and re-sent context accounted for **95.7%** of raw input tokens.

Agent OS moves those recurring control loops out of model turns into plain, testable programs:

- **Lifecycle and safety hooks** ([`runtime/hooks`](runtime/hooks/README.md)) enforce verification, merge gates, and shell walls across Claude Code, Codex, and Antigravity from one canonical manifest.
- **Single-copy file leases and machine admission** ([`fleet`](fleet/README.md)) stop parallel workers from colliding on the same files or overloading a host.
- **Append-only outcome ledgers** ([`runtime/outcomes`](runtime/outcomes/README.md)) record attributed pass/fail receipts per worker role and artifact commit.
- **Zero-poll PR landing** ([`work/lander`](work/lander/README.md)) submits a verified change and lets the agent exit instead of burning model turns polling CI.
- **Offline 40-job A/B evaluation** ([`work/evals`](work/evals/README.md)) pins frozen tasks and hidden-test contracts so any claim that Agent OS beats stock tools must be earned on real runs.

Agent OS runs coding agents; it **never** ships onto a client's production machine ([ADR-0001](docs/decisions/ADR-0001-agent-os-boundary.md)).

## What is inside

Live disk component counts below are scanned directly from this checkout and enforced (along with every relative link in this README) by [`fleet/bin/siso-frontdoor-counts`](fleet/bin/siso-frontdoor-counts):

<!-- frontdoor-counts:start -->
| Component | Live count | Source |
|---|---|---|
| Canonical hooks | **25** | [`runtime/hooks/hooks/`](runtime/hooks/hooks) |
| Fleet CLI commands | **105** | [`fleet/bin/`](fleet/bin) |
| Rust crates | **1** (`siso-room-fast`) | [`fleet/rust/`](fleet/rust) |
| Frozen eval tasks | **40** (`UNPROVEN`: 0/40 live runs) | [`work/evals/jobs.jsonl`](work/evals/jobs.jsonl) |
| Pinned Bedrock | **`v3.43.2`** | [`wiring-gate.config.json`](wiring-gate.config.json) · [`ECOSYSTEM.json`](ECOSYSTEM.json) |
<!-- frontdoor-counts:end -->

Tracked repository inventory below is generated and byte-checked by [`bin/emit-site-facts.py`](bin/emit-site-facts.py):

<!-- BEGIN generated inventory -->
**Tracked inventory** · 13 modules · 25 hooks · 9 skill packs · 310 test files · 40 frozen eval jobs

**11 CLI verbs** · `bench` · `check` · `eval` · `have` · `inspect` · `map` · `ops` · `ship` · `site` · `ui` · `where`
<!-- END generated inventory -->

### Subsystems

| Subsystem | Layer | What it does | Entry point |
|---|---|---|---|
| [Hooks and seats](runtime/hooks/README.md) | `runtime` | Canonical lifecycle and fleet hook kit for Claude Code, Codex, and Antigravity, with atomic seat delivery (`siso-seats`) | `bin/agent-os hooks` |
| [Session redaction](runtime/sessions/README.md) | `runtime` | Reads saved agent sessions with private text stripped | `bin/agent-os sessions` |
| [Outcome receipts](runtime/outcomes/README.md) | `runtime` | Append-only outcome receipts and attribution-aware quality summaries | [`runtime/outcomes`](runtime/outcomes) |
| [Skill packs](runtime/skills) | `runtime` | MIT skill packs, each signed with Ed25519 ([`index.json`](runtime/skills/index.json), [public key](runtime/skills/keyring.json)). Sign a changed pack with [`sign.py`](runtime/skills/sign.py) | [`runtime/skills/verify.py`](runtime/skills/verify.py) |
| [Integrations](runtime/integrations/README.md) | `runtime` | Cross-runtime adapters and workstation glue | [`runtime/integrations`](runtime/integrations) |
| [Local voice](runtime/voice/README.md) | `runtime` | Local dictation runtime (macOS suite) | [`runtime/voice`](runtime/voice) |
| [Fleet control plane](fleet/README.md) | `fleet` | File leases ([`leases.py`](fleet/tools/control_plane/leases.py)), host headroom admission ([`siso-room-fast`](fleet/rust/siso-room-fast/README.md)), routing, context diet, code graph, MCP gateway, and CI runner | `bin/agent-os lease` · `bin/agent-os room` · `bin/agent-os route` |
| [Lander](work/lander/README.md) | `work` | Takes a pull request and lands it with no model polling, plus worker token-budget checks | `bin/ship` · `bin/agent-os budget` |
| [Task OS](work/task-os/README.md) | `work` | Unified queue from chats, GitHub, and plans, plus trunk-direct FTS5 search, 7-alarm truth ledger, live-line `why` locator, and module scorecard | `bin/agent-os tasks` |
| [Agent Kit](work/kit/README.md) | `work` | Reusable agent skills, playbooks, and installers | `bin/agent-os kit` |
| [Token meter](work/token-meter/README.md) | `work` | Per-machine and per-project token spend tracking | `bin/agent-os tokens` |
| [Client Pack](work/client-pack/README.md) | `work` | Ed25519-signed, leak-gated, zero-SISO-dependency client agent pack builder, verifier, `own/` policy-cage preset, and 70% BYOK governor | `bin/agent-os client-pack` |
| [40-job A/B evals](work/evals/README.md) | `work` | Frozen 40-job beat-stock contract, scar compiler, paired runner, and scorer | `bin/agent-os evals` |

The cockpit is [T3 Code](https://github.com/pingdotgg/t3code), kept upstream and pinned in [`SOURCES.json`](SOURCES.json). Nothing is vendored in.

## Start in one minute

You need Python 3.12+, Node 22+, `git`, and [ripgrep](https://github.com/BurntSushi/ripgrep). The lander also needs `gh` and [gitleaks](https://github.com/gitleaks/gitleaks). Everything below runs offline:

```sh
git clone https://github.com/siso-os/agent-os && cd agent-os
python3 -B bin/check-repo.py                          # layout, sources, import edges, single copies, privacy leaks
fleet/bin/siso-frontdoor-counts --check               # live disk component counts + zero broken README links
bin/agent-os status                                   # tracked inventory, receipts, honest eval status
bin/agent-os lease --db /tmp/leases.db claim --owner worker-1 --repo example/app --paths src/auth.ts
bin/agent-os hooks --help
bin/agent-os tasks --help
python3 work/task-os/trunk_fts.py search "leases" --repo . --db /tmp/trunk-fts.sqlite
python3 work/task-os/truth_alarms.py --repo . --json
python3 work/task-os/why_locate.py --help
python3 work/task-os/module_scorecard.py --repo . --module work/task-os:backend
bin/ship --help                                       # submit a change and leave
python3 -B -m unittest discover -s work/evals/tests   # offline 40-job harness verification (zero model calls)
```

## What it beats and what is proven vs aim

### Deterministic gates vs plain unguarded agents

| Failure mode in plain unguarded agents | Deterministic gate in Agent OS | Where it lives |
|---|---|---|
| Two parallel agents overwrite the same file | Single-copy SQLite/HTTP file lease plane blocks overlapping claims | [`fleet/tools/control_plane/leases.py`](fleet/tools/control_plane/leases.py) |
| Agent merges without green checks or runs destructive broad shell commands | Pre-tool `merge-guard`, `safety-guard`, `verify-stop`, and `codex-wall` hooks | [`runtime/hooks/hooks.manifest.json`](runtime/hooks/hooks.manifest.json) |
| Spawning workers onto an overloaded host triggers OOM or thrashing | Rust headroom gate (`siso-room-fast`) checks live host capacity before dispatch | [`fleet/rust/siso-room-fast`](fleet/rust/siso-room-fast/README.md) |
| Silent retries hide which role or commit introduced a defect | Append-only `OutcomeReceipt` ledger records role, artifact commit, and defect class | [`runtime/outcomes`](runtime/outcomes/README.md) |
| ~76 model calls per PR spent polling GitHub Actions | `work/lander` takes over PR submission and merge without holding a model session open | [`work/lander`](work/lander/README.md) |
| README counts drift and relative docs links rot silently | Live disk scanner + relative Markdown dead-link gate fails closed on any mismatch | [`fleet/bin/siso-frontdoor-counts`](fleet/bin/siso-frontdoor-counts) |
| Cross-layer imports, duplicate singletons, or private paths leak into public commits | Offline repo validator enforces `layers.json`, `SOURCES.json`, and privacy rules | [`bin/check-repo.py`](bin/check-repo.py) |

### Proven today vs aim

**Aim:** finish the same frozen engineering jobs at **>= 20% lower cost per passed job** with **no fewer jobs passed** than the stock tool, proved on independent hidden tests ([`work/evals/contract.json`](work/evals/contract.json)). If a component does not help, we delete it.

| Benchmark or gate | Status | Evidence / command |
|---|---|---|
| Beat stock tool (>= 20% cheaper per passed job, no fewer passed on 40 frozen jobs) | **`UNPROVEN` — 0/40 live runs executed** | `python3 -B work/evals/score.py` |
| Waiting & GitHub polling spend reduction | **Baseline only** (51.8% verify/land/wait, 18.4% GH polling in 700-transcript study; no post-fix A/B figure yet) | `bin/agent-os status` |
| Offline 40-job harness, scar compiler & public case bank | **Verified offline** (synthetic arms only; zero model calls; keeps live verdict `UNPROVEN`) | `python3 -B work/evals/scar_compiler.py --verify` · [offline verification](work/evals/README.md#offline-verification) |
| Repo layout, layer edges, single copies, privacy & byte-exact inventory | **Enforced in CI** | `python3 -B bin/check-repo.py` · `python3 -B bin/emit-site-facts.py --check` |
| Front-door component counts & relative link integrity | **Enforced locally via gate** | `fleet/bin/siso-frontdoor-counts --check` |
| Code graph speed (local benchmark receipt) | **Local receipt** (2.44 s cold index, 69 ms reindex, 1.1 ms find, 0.9 ms callers) | `bin/agent-os status` |
| Re-sent context baseline | **Measured baseline** (95.7% of raw input tokens in the 700-transcript study) | `bin/siso site --native --json` |

### Fleet CI benchmark driver

Run `fleet/bin/ci-fleet-bench.py --input fleet.json --baseline yesterday.json --fail-on-drift` to write JSON and Markdown health reports. Omit the baseline on the first run. Use `--repos project-a,project-b --with-actions` in place of `--input fleet.json` to collect fresh data with `siso-ci-bench`.

Add `--out-actions actions.json` to write a `siso.ci-fleet-actions/1` queue. Each repository gets one entry with its cut plan, measurements, and a shell-quoted `siso-prompt compose` command. The queue puts broken probes first, then compute regressions, then the longest measured waits or jobs. Review `actions[0]` before dispatch.

## The knowledge behind this

<!-- holdings:start -->
Counted 2026-12-28 by `engines/library/holdings.py` in [Great Library](https://github.com/siso-os/great-library).

| Collection | What it answers | Held today |
|---|---|---|
| [Agent tools and lessons](https://agents.sisolabs.space/) | What works when agents do the work | 156 tools judged, 62 answers |
| [Engineers' and founders' talks](https://source.sisolabs.space/) | What they said, linked to the second | 1,767 talks read into 127,336 quoted points |
| [Lauren Tan's talks](https://source.sisolabs.space/p/poteto/) | How to run large teams of coding agents | 12 talks, 1,125 points |
| [Bedrock's scars](https://github.com/siso-os/siso-ecosystem/blob/main/SCARS.json) | Mistakes already made, each turned into a lesson | 45 scars, 27 enforced rules |
| [AI models](https://models.sisolabs.space/) | Which model to buy and at what price | 1,446 models tested, 735 priced |
| [GitHub projects](https://library.sisolabs.space/repos/) | Who has already built it | 3,363,261 with 10 stars or more. 23,778 rated |
| [Software, paid and free](https://software.sisolabs.space/) | What can replace a paid product, and what you lose | 87,475 paid products, 74,186 open source projects, 5,747 compared one by one |
| [Frontier lab code](https://github.com/siso-os/great-library/tree/main/catalogs/frontier-labs) | What the best labs have published | 219 repositories |
| [Sit-on-top sources](https://github.com/siso-os/great-library/tree/main/catalogs/sit-on-top-atlas) | What to build on instead of rebuilding | 462 permissive sources |
| [God Questions](https://github.com/siso-os/great-library/tree/main/catalogs/god-questions) | What is still unsolved in engineering | 809 questions |
| [Security holes](https://radar.sisolabs.space/) | Which holes are being used now | 1,821 exploited holes listed |
| [Languages and toolchains](https://languages.sisolabs.space/) | What to write it in | 5,865 languages, 421 frameworks and toolchains |
<!-- holdings:end -->

## Where it sits

| Part | Its job | Runs in a client's business? |
|---|---|---|
| [Bedrock](https://github.com/siso-os/siso-ecosystem) and [Bedrock Machine](https://github.com/siso-os/bedrock-machine) | Checks, and a machine that recovers | Yes, as checks and recovery |
| [Agency OS](https://business-os.sisolabs.space) | The software a business runs on | Yes |
| **Agent OS** | The agents that build it | Never |
| [Great Library](https://github.com/siso-os/great-library) | What the agents read while building | Never |

Switch Agent OS off and building slows down. No client software breaks ([ADR-0001](docs/decisions/ADR-0001-agent-os-boundary.md), [`layers.json`](layers.json)).

## Working on it

- Run `fleet/bin/siso-frontdoor-counts --write` after adding hooks, fleet commands, Rust crates, eval tasks, or bumping Bedrock pins, and `fleet/bin/siso-frontdoor-counts --check` to verify counts and relative links.
- `bin/siso inspect --json` and `bin/siso map --json` describe this checkout without running its code. Add `--ref HEAD` for a commit.
- [`ECOSYSTEM.json`](ECOSYSTEM.json) records the tracked inventory and [`site-facts.json`](site-facts.json) the public site figures. The [inspection schema](docs/inspection-v1.json) includes conformance vectors.
- Edit boot rules in [`docs/agents.in.md`](docs/agents.in.md), stage new inputs, then run `python3 -B bin/emit-site-facts.py` (or `--check` to verify without writing).

[MIT](LICENSE); a subfolder's `LICENSE` applies to that folder. Third-party notices are in [`SOURCES.json`](SOURCES.json) and [`docs/licenses`](docs/licenses/README.md).
**SISO®** and **SISO Labs®** are trademarks of SISO Labs.
