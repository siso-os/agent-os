# Agent OS

<!-- Generated from docs/agents.in.md by bin/emit-site-facts.py. -->

Agent OS runs coding agents. It never goes on a client's production box ([ADR-0001](docs/decisions/ADR-0001-agent-os-boundary.md)).

- **First check** — Run `python3 -B bin/check-repo.py` and the affected tests listed in `.github/workflows/ci.yml`.
- **Placement** — Follow `layers.json`. `runtime` uses nothing, `fleet` may use `runtime`, `work` may use both, and `bin` only starts things. Never add a seventh top-level folder.
- **Retired code** goes to `_archive/` with a line in its README. Nothing imports from there.
- **One copy.** Leases live in `fleet/tools/control_plane/leases.py`. Don't write a second one.
- **This repo is public.** No home paths, private hosts or addresses, chat ids, client or personal names, and no keys, not even split in two to get past a scanner. Fixtures use made-up names and `example.com`.
- **The 120,000-token cap is for `worker` sessions.** A session a person talks in is measured and never told to stop (`work/lander/lander/budget.py`).
- **No claim without a measurement.** "Beats stock" is only what `work/evals/score.py` says on the frozen jobs. Today it says `DOES_NOT_BEAT_STOCK`.

Read `bin/siso map --json` for inventory and `bin/siso inspect --ref HEAD --json` for committed evidence. Stage new inputs, edit policy in `docs/agents.in.md`, then run `python3 -B bin/emit-site-facts.py` and commit all generated changes together. Other changes leave the generated files alone: `--check-tree` lets their counts and digests lag, and `release/*` refreshes them for the strict `--check`.

<!-- BEGIN generated inventory -->
**Tracked inventory** · 18 modules · 26 hooks · 9 skill packs · 328 test files · 40 frozen eval jobs

**11 CLI verbs** · `bench` · `check` · `eval` · `have` · `inspect` · `map` · `ops` · `ship` · `site` · `ui` · `where`
<!-- END generated inventory -->
