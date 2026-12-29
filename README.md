<p align="center">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/siso-os/agent-os/media/hero-dark.webp">
      <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/siso-os/agent-os/media/hero-light.webp">
      <img src="https://raw.githubusercontent.com/siso-os/agent-os/media/hero-dark.webp" width="100%" alt="SISO Agent OS live terminal demo: task queue, file leases, offline repo check, zero-poll lander, and live status">
    </picture>
</p>

<h1 align="center">SISO Agent OS</h1>

<p align="center"><strong>The factory that turns what the world knows about building with agents into finished, landed work.</strong></p>

<p align="center">
  <a href="#start-in-one-minute">Start</a> ·
  <a href="#what-is-inside">What is inside</a> ·
  <a href="#goal-and-benchmarks">Benchmarks</a> ·
  <a href="#the-knowledge-behind-this">Knowledge</a> ·
  <a href="https://www.sisolabs.space">SISO Labs</a>
</p>

<p align="center">
  <a href="https://github.com/siso-os/agent-os/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/siso-os/agent-os/ci.yml?branch=main&label=CI&style=flat-square" alt="CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue?style=flat-square" alt="MIT License"></a>
</p>

<!-- video: a fleet taking a job from queue to landed goes here -->

## Why it exists

Agents spend much of their budget on things other than the work. In our study of 700 transcripts and 219,630 model calls,
verifying, landing and waiting took **51.8%** of weighted spend. Polling GitHub alone took **18.4%**, about 76 calls a pull request.
Agent OS gives that waiting to plain programs: leases, hooks, a task queue and a lander that needs no model.

**The aim:** every good practice, tool and lesson anyone has for running agents, tried, judged and built into one kit.
We are not there. What we hold is counted below.

## What is inside

<!-- BEGIN generated inventory -->
**Tracked inventory** · 12 modules · 25 hooks · 9 skill packs · 303 test files · 40 frozen eval jobs

**11 CLI verbs** · `bench` · `check` · `eval` · `have` · `inspect` · `map` · `ops` · `ship` · `site` · `ui` · `where`
<!-- END generated inventory -->

| Part | What it does | Command |
|---|---|---|
| [Hooks and sessions](runtime/hooks) | One hook kit for Claude Code, Codex and Antigravity, with [session redaction](runtime/sessions) | `bin/agent-os hooks` |
| [Fleet control](fleet) | File leases, machine headroom, model routing, context diet, code graph | `bin/agent-os lease` · `bin/agent-os room` |
| [Lander](work/lander) | Takes a pull request and lets the agent leave. No polling | `bin/ship` |
| [Task OS](work/task-os) | One queue for work from chats, GitHub and plans, plus trunk-direct FTS5 search, 7-alarm truth ledger, live-line `why` locator, and module scorecard | `bin/agent-os tasks` |
| [Agent Kit](work/kit) and [token meter](work/token-meter) | Skills and playbooks, and what each token cost | `bin/agent-os kit` · `bin/agent-os tokens` |
| [Evals](work/evals), [integrations](runtime/integrations), [voice](runtime/voice) | The beat-stock contract, adapters and local dictation | `bin/agent-os evals` |

The cockpit is [T3 Code](https://github.com/pingdotgg/t3code), kept upstream and pinned in [`SOURCES.json`](SOURCES.json). Nothing is copied in.

## Start in one minute

You need Python 3.12+, Node 22+, `git` and [ripgrep](https://github.com/BurntSushi/ripgrep). The lander also needs `gh` and
[gitleaks](https://github.com/gitleaks/gitleaks). These run offline:

```sh
git clone https://github.com/siso-os/agent-os && cd agent-os
python3 bin/check-repo.py                         # layout, sources, import edges, single copies, privacy leaks
bin/agent-os status                               # live counts, recorded receipts, honest eval status
bin/agent-os lease --db /tmp/leases.db claim --owner worker-1 --repo example/app --paths src/auth.ts
bin/agent-os hooks --help
bin/agent-os tasks --help
python3 work/task-os/trunk_fts.py search "leases" --repo . --db /tmp/trunk-fts.sqlite
python3 work/task-os/truth_alarms.py --repo . --json
python3 work/task-os/why_locate.py --help
python3 work/task-os/module_scorecard.py --repo . --module work/task-os:backend
bin/ship --help                                   # submit a change and leave
```

## Goal and benchmarks

Run `fleet/bin/ci-fleet-bench.py --input fleet.json --baseline yesterday.json --fail-on-drift` to write JSON and Markdown health reports. Omit the baseline on the first run. Use `--repos project-a,project-b --with-actions` in place of `--input fleet.json` to collect fresh data with `siso-ci-bench`.

Add `--out-actions actions.json` to write a `siso.ci-fleet-actions/1` queue. Each repository gets one entry with its cut plan, measurements and a shell-quoted `siso-prompt compose` command. The queue puts broken probes first, then compute regressions, then the longest measured waits or jobs. Review `actions[0]` before dispatch.

**Goal:** the same job done with less spend and no lower quality than the stock tool, proved on frozen jobs.

| Benchmark | Where it stands | Measure it |
|---|---|---|
| Beat the stock tool: at least 20% cheaper per passed job, no fewer passed ([contract](work/evals/contract.json)) | **Unproven. 0 of 40 jobs run** | `python3 work/evals/score.py` |
| Waiting and polling spend | 51.8% and 18.4% before the fix. No after figure yet | `bin/agent-os status` |
| Code graph speed | 2.44 s cold index, 69 ms reindex, 1.1 ms find, 0.9 ms callers (local receipt) | `bin/agent-os status` |
| Re-sent context | 95.7% of raw input tokens in the same study | `bin/siso site --native --json` |
| Layout, single copies, no private data | must pass | `python3 bin/check-repo.py` |

Run `python3 -B -m unittest discover -s work/evals/tests` to [verify the 40-job harness offline](work/evals/README.md#offline-verification). CI uses synthetic results and makes no model calls.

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

- `bin/siso inspect --json` and `bin/siso map --json` describe this checkout without running its code. Add `--ref HEAD` for a commit.
- [ECOSYSTEM.json](ECOSYSTEM.json) records the inventory and [site-facts.json](site-facts.json) the figures for sites. The [inspection schema](docs/inspection-v1.json) comes with examples.
- Edit boot rules in [docs/agents.in.md](docs/agents.in.md), then run `python3 -B bin/emit-site-facts.py`. Add `--check` to compare without writing.

[MIT](LICENSE); a subfolder's `LICENSE` applies to that folder. Third-party notices are in [`SOURCES.json`](SOURCES.json) and [docs/licenses](docs/licenses/README.md).
**SISO®** and **SISO Labs®** are trademarks of SISO Labs.
