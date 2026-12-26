# siso-os/agent-os
> **Domain:** Agent OS · **Role:** the factory: tools for running many coding agents on a few machines · **License:** MIT

**What breaks if you switch this off:** our own agents slow down. No client's business stops, which is why it is a domain of its own ([ADR-0001](docs/decisions/ADR-0001-agent-os-boundary.md)).
**Ships to client production:** No, never.
**Layout (6 folders, edges enforced by `layers.json`):** `runtime/` → `fleet/` → `work/` → `bin/` · `docs/` · `_archive/` (retired, import-forbidden).
**First check:** `python3 bin/check-repo.py` (offline, standard library only).
**North-star metric:** cost per change that survives 7 days, at least 20% below the stock tool on 40 frozen jobs. **Not measured yet**: see [work/evals](work/evals/README.md). Partner metric that must not fall: jobs whose hidden tests pass.
**Part of SISO Labs:** [github.com/siso-os](https://github.com/siso-os).

| Folder | What is in it |
|---|---|
| [`runtime/hooks`](runtime/hooks) | Lifecycle hooks for Claude Code and Codex, installed and verified from one manifest |
| [`runtime/sessions`](runtime/sessions) | Reads saved agent sessions, removes private text, scores what is left |
| [`runtime/integrations`](runtime/integrations) | Experimental adapters: context filtering, a lossless compression sidecar, Claude models in Codex |
| [`runtime/voice`](runtime/voice) | A macOS dictation app, forked from [FreeFlow](https://github.com/zachlatta/freeflow) |
| [`fleet`](fleet) | The control plane: file leases, routing, room checks before a heavy job, a code graph |
| [`work/kit`](work/kit) | Skills, spells and playbooks, with their checks |
| [`work/task-os`](work/task-os) | One list of the work people and agents dropped, from chats, GitHub and plans |
| [`work/lander`](work/lander) | Submits a change, then lands it with no model and no polling by agents |
| [`work/token-meter`](work/token-meter) | A ledger of tokens spent per machine and project |
| [`work/evals`](work/evals) | The contract and scorer for the 40-job test against the stock tool |

## Try it

Needs Python 3.14, a current Node 22 (22.23 is tested; 22.18 is too old for Task OS), git and [ripgrep](https://github.com/BurntSushi/ripgrep). The lander also needs `gh` and [gitleaks](https://github.com/gitleaks/gitleaks).

```sh
git clone https://github.com/siso-os/agent-os && cd agent-os
python3 bin/check-repo.py                         # the layout, the sources, the boundaries, private data
bin/agent-os                                      # every part, and the command behind it
bin/agent-os lease --db /tmp/leases.db claim --owner me --repo org/app --paths src/login.py
bin/agent-os tasks demo                           # Task OS on made-up data
bin/ship --help                                   # submit a change and exit
bin/siso-lander --once --dry-run                  # what the lander would do now
```

The cockpit we use is [T3 Code](https://github.com/pingdotgg/t3code). It stays upstream: [SOURCES.json](SOURCES.json) pins the commit and nothing of it is copied here.

## Where the code came from

This repo joins eight public repos and the lander from our private monorepo. [SOURCES.json](SOURCES.json) names each one's exact commit, licence and what was left out. The old repos are still up. History stays there. Third-party notices are in [docs/licenses](docs/licenses/README.md).

## License

[MIT](LICENSE). A subfolder's own `LICENSE` names its authors and applies to that folder.
