<p align="center">
  <a href="https://agent-os.sisolabs.space">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/siso-os/agent-os/media/hero-dark.webp">
      <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/siso-os/agent-os/media/hero-light.webp">
      <img src="https://raw.githubusercontent.com/siso-os/agent-os/media/hero-dark.webp" width="100%" alt="SISO Agent OS live terminal demo: task queue, file leases, offline repo check, zero-poll lander, and live status">
    </picture>
  </a>
</p>

<h1 align="center">SISO Agent OS</h1>

<p align="center"><strong>Your coding agents burn 51.8% of their budget waiting, retrying, and polling GitHub 76 times per PR. Agent OS cuts the polling loop to zero.</strong></p>

<p align="center">
  <a href="https://agent-os.sisolabs.space"><strong>Live Site</strong></a> ·
  <a href="#10-second-proof">10-Second Proof</a> ·
  <a href="#measured-proof">Measured Proof</a> ·
  <a href="#inside-the-box">Inside the Box</a> ·
  <a href="https://www.sisolabs.space">SISO Labs</a>
</p>

<p align="center">
  <a href="https://github.com/siso-os/agent-os/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/siso-os/agent-os/ci.yml?branch=main&label=CI&style=flat-square" alt="CI"></a>
  <a href="ECOSYSTEM.json"><img src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fraw.githubusercontent.com%2Fsiso-os%2Fagent-os%2Fmain%2FECOSYSTEM.json&query=%24.inspection.counts%5B%27capabilities.hook%27%5D&label=canonical%20hooks&color=ff6a2b&style=flat-square" alt="Canonical Hooks"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue?style=flat-square" alt="MIT License"></a>
</p>

---

## 10-Second Proof

Requires **Python 3.12+**, **Node 22+**, `git`, and [ripgrep](https://github.com/BurntSushi/ripgrep) (`work/lander` also uses `gh` and [gitleaks](https://github.com/gitleaks/gitleaks)). Everything below runs offline at `$0`:

```sh
git clone https://github.com/siso-os/agent-os && cd agent-os
python3 bin/check-repo.py                         # layout, sources, import edges, single copies, privacy leaks
bin/agent-os status                               # live counts, verified receipts, and honest eval status
bin/agent-os lease --db /tmp/leases.db claim --owner worker-1 --repo example/app --paths src/auth.ts
bin/agent-os hooks --help                         # 1 canonical hook kit (baseline + fleet profiles)
bin/agent-os tasks --help                         # unified queue across chats, GitHub, and plans
bin/ship --help                                   # submit a change and exit; zero agent polling
```

Run `bin/agent-os` to list the individual tools.

### Offline inspection

`bin/siso inspect --json` and `bin/siso map --json` produce identical reports for this checkout. Use `--ref HEAD` to inspect an immutable local commit, including sparse paths. The default reads Git's index and edits to tracked paths. Stage new inputs first. No checkout code is imported to discover verbs.

<!-- BEGIN generated inventory -->
**Tracked inventory** · 11 modules · 19 hooks · 6 skill packs · 286 test files · 40 frozen eval jobs

**11 CLI verbs** · `bench` · `check` · `eval` · `have` · `inspect` · `map` · `ops` · `ship` · `site` · `ui` · `where`
<!-- END generated inventory -->

[ECOSYSTEM.json](ECOSYSTEM.json) records the inventory and [site-facts.json](site-facts.json) projects its counts and results for sites. The [inspection schema and five conformance examples](docs/inspection-v1.json) distinguish the four domains from the five repositories. Bedrock Machine belongs to Bedrock. Empty examples are incomplete. Only the local inventory is verified here.

- Run `bin/siso site --json` for the public v2 facts or `bin/siso site --native --json` for the original v1 detail.
- Edit boot policy in [docs/agents.in.md](docs/agents.in.md). Run `python3 -B bin/emit-site-facts.py` to refresh both JSON files, the boot page and the README inventory. Add `--check` to compare bytes without writing.
- Use `bin/siso inspect --live --gateway --json` to check the loopback Code Mode facade separately. Only complete direct `tools/list` pages count. The result is never committed. Exit 0 confirms the requested evidence, 1 reports drift or contradiction and 2 reports missing inputs or unknown discovery.

---

## Measured Proof

Historical study and benchmark details remain in `bin/siso site --native --json`. Public v2 results require a tracked measurement receipt. Unrun benchmarks stay **`PENDING`**.

| Metric / System | Measured Result | Denominator / Contract | Evidence |
|---|---|---|---|
| **Verify, land & wait burn** | **51.8%** of weighted agent spend | **700** transcripts · **219,630** model calls | SISO forensic study (native facts) |
| **GitHub CI/PR polling tax** | **18.4%** of spend (**74,392** calls, ~**76**/PR) | Same **700**-transcript corpus; replaced by `work/lander` + hooks | [`work/lander`](work/lander) · [`runtime/hooks`](runtime/hooks) |
| **Context re-read tax** | **95.7%** of raw input tokens | Re-sent transcript history; capped by `diet-router` + `session-guard` | [`runtime/hooks`](runtime/hooks) · [`fleet`](fleet) |
| **`siso-codegraphd` (Rust)** | **2.44 s** cold index · **69 ms** reindex · **1.1 ms** `find` · **0.9 ms** `callers` | Local benchmark receipt vs full-tree grep | [`fleet/tools/codegraph`](fleet/tools/codegraph) · native facts |
| **Privacy & single-copy walls** | **19** canonical hooks (`baseline` + `fleet`), **0** duplicate manifests/landers | Blocks bare `*.ts.net`, `tail<6hex>`, CGNAT `100.64.0.0/10`, and home paths | [`bin/check-repo.py`](bin/check-repo.py) · [`runtime/sessions`](runtime/sessions) |
| **40-job Stock vs Agent OS eval** | **`PENDING (0/40 run yet)`** | Target: `>= 20%` lower cost per 7-day surviving change; hidden-test pass rate must not fall | [`work/evals`](work/evals/README.md) · [`contract.json`](work/evals/contract.json) |

---

## Inside the Box

Agent OS is organized into **6 strict top-level folders** (`runtime/` → `fleet/` → `work/` → `bin/`, plus `docs/` and import-forbidden `_archive/`), enforced on every commit by [`layers.json`](layers.json) and [`bin/check-repo.py`](bin/check-repo.py).

| Module | What It Does | Entry Point |
|---|---|---|
| **Hooks & Sessions** ([`runtime/hooks`](runtime/hooks), [`runtime/sessions`](runtime/sessions)) | One canonical manifest (`baseline` + `fleet` profiles) for Claude Code, Codex, and Antigravity, plus local session redaction & intelligence. | `bin/agent-os hooks` · `bin/agent-os sessions` |
| **Fleet Control Plane** ([`fleet`](fleet)) | SQLite file leases (`lease_claim`), machine headroom gates (`room`), model routing (`route`), context diet, and fast `codegraph` lookup. | `bin/agent-os lease` · `bin/agent-os room` · `bin/agent-os codegraph` |
| **Zero-Poll Lander** ([`work/lander`](work/lander)) | Submits a PR and exits so agents never sit in polling loops; deterministic lander drains the queue with zero LLM tokens. | `bin/ship` · `bin/siso-lander` |
| **Task OS** ([`work/task-os`](work/task-os)) | One live queue of work dropped across chats, GitHub, and plans, with atomic claim, preflight collision checks, and landing observation. | `bin/agent-os tasks` |
| **Token Meter & Agent Kit** ([`work/token-meter`](work/token-meter), [`work/kit`](work/kit)) | Multi-machine token lifetime ledger plus verified skills, spells, and playbooks. | `bin/agent-os tokens` · `bin/agent-os kit` |
| **Evals, Integrations & Voice** ([`work/evals`](work/evals), [`runtime/integrations`](runtime/integrations), [`runtime/voice`](runtime/voice)) | 40-job beat-stock contract & scorer (`PENDING`), context/adapter sidecars, and macOS local dictation fork. | `bin/agent-os evals` |

### SISO Labs 4-Domain Map

| Domain | Repo | Live Site | Role |
|---|---|---|---|
| **Bedrock** | [`siso-os/bedrock`](https://github.com/siso-os/bedrock) · [`bedrock-machine`](https://github.com/siso-os/bedrock-machine) | [`bedrock.sisolabs.space`](https://bedrock.sisolabs.space) | Code kernel, drills, planted scars, formal & verification gates |
| **Agency OS** | [`siso-os/agency-os`](https://github.com/siso-os/agency-os) | [`agency-os.sisolabs.space`](https://agency-os.sisolabs.space) | Modular business OS that ships to real client operations |
| **Agent OS** *(this repo)* | [`siso-os/agent-os`](https://github.com/siso-os/agent-os) | [`agent-os.sisolabs.space`](https://agent-os.sisolabs.space) | Multi-agent factory: leases, hooks, lander, tasks, token ledger |
| **Great Library** | [`siso-os/great-library`](https://github.com/siso-os/great-library) | [`library.sisolabs.space`](https://library.sisolabs.space) | Offline engineering knowledge, UI catalog, and public indexes |

Our cockpit is [T3 Code](https://github.com/pingdotgg/t3code), kept upstream and pinned in [`SOURCES.json`](SOURCES.json) (nothing copied in). Full provenance and third-party notices live in [`SOURCES.json`](SOURCES.json) and [`docs/licenses`](docs/licenses/README.md).

---

## Boundary & License

- **Switch-off contract ([ADR-0001](docs/decisions/ADR-0001-agent-os-boundary.md)):** Agent OS **never ships to client production** (`shipsToClients: false` in [`layers.json`](layers.json)). If you switch it off, coding agents slow down — zero client software breaks.
- **License & Trademarks:** Released under the [MIT License](LICENSE) (subfolder `LICENSE` files apply to their respective folders). **SISO® and SISO Labs® names and marks remain trademarks of SISO Labs.**
