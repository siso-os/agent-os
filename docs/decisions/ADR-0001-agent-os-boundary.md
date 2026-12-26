# ADR-0001. What Agent OS is, and where it stops

Date: 2026-12-26 · Status: accepted · Mirrors SISO Labs ADR-0031, "Four domains, and the one rule that places everything"

## Decision

SISO Labs has four domains. They are not a stack.

| Domain | What it is | On a client's production box? |
|---|---|---|
| `bedrock` | The floor: code checks, machine care, keys and receipts | Yes, the parts it needs |
| `agency-os` | The product a client's business runs on | Yes, with the two below switched off |
| **`agent-os`** | **The factory: the tools our coding agents work with** | **Never** |
| `great-library` | The shelf: catalogues to read while building | Never needed there |

Agent OS is the factory only. Nothing here is installed on a client's production box, and no product may call it at run time.

**The test:** switch it off. If only our own agents, or our own way of working, slow down, it belongs here. If a client's business stops, it does not.

## Six parts and nothing else

| Part | Its job | Where |
|---|---|---|
| Cockpit | Where people and agents talk: T3 Code, pinned upstream, never copied in | `SOURCES.json` |
| Admission | One gate for every new agent: memory, plan quota and what we can land | `fleet/` |
| Job card | The goal in the owner's own words, the proof wanted, the limits | `work/task-os/`, `work/kit/` |
| Lander | Owns a change from submit to main, with no model | `work/lander/` |
| Meter | What each change that survives has cost | `work/token-meter/` |
| Evals | The same jobs with our setup and without it | `work/evals/` |

`runtime/` is what those parts run on: hooks, saved sessions, adapters and voice.

## Rules

1. **Worker sessions hand over at 120,000 tokens of context.** Headless coding and batch sessions only. A session a person talks in is measured and never told to stop. The caller says which kind it is. In code: `work/lander/lander/budget.py`.
2. **No agent waits for GitHub.** It submits with `ship` and ends its turn. `siso-lander` wakes one only when a change needs it.
3. **We must beat the stock tool by at least 20%.** Same 40 frozen jobs, same model, scored on cost per job whose hidden tests pass, and passing no fewer jobs. If we do not, the parts that do not help are deleted. Until that run exists the claim is unproven. In code: `work/evals/`.
4. **At most six top-level folders,** and imports go one way, as `layers.json` says. In code: `bin/check-repo.py`.

## Resolved overlaps and retirements

- **Hook systems consolidated (`runtime/hooks/`):** `fleet/kit/hooks/` was merged into the single canonical `runtime/hooks/` with composable `baseline` + `fleet` profiles in `runtime/hooks/hooks.manifest.json` (enforced as a single copy by `layers.json` and `bin/check-repo.py`). Deprecated `ralph-loop.mjs` was deleted.
- **Legacy lander retired (`fleet/bin/omarchy-land`):** Removed in favor of the canonical `work/lander/` (`bin/ship` + `bin/siso-lander`). All landing workflows now route through `work/lander/` or native GitHub Merge Queue (`--auto --squash`).

## What would reopen this

- A client feature that has shipped needs a live call to something here.
- Something in real use has no home, or two, after an honest try at splitting it.
- The 40-job run shows a whole part does not help.
