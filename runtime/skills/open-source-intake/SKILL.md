# Open-source intake

Disciplined intake of open-source ideas, algorithms, and code into Agent OS without license risk, citation drift, or benchmark theater.

## 1. Check what we already have first

Before searching external repositories, query local capabilities, skill packs, hooks, and tracked upstreams so we never duplicate an existing tool.

```sh
bin/siso have <keywords> --json
bin/siso map --json
```

Read `SOURCES.json` and check whether a matching module, single-copy owner (such as `fleet/tools/control_plane/leases.py`), or archived replacement already exists. If the local search returns nothing, record the search terms and proceed.

## 2. Enforce the permissive license fence

Only take code or verbatim designs from repositories with a verified permissive license:

- **Allowed:** `MIT`, `Apache-2.0`, `BSD-2-Clause`, `BSD-3-Clause`, `ISC`.
- **Refused:** `GPL`, `AGPL`, `LGPL`, `MPL`, `SSPL`, `BSL`, custom terms, or missing/ambiguous license files.
- **MIT-only surfaces:** Skill packs and `--mit-only` promotions accept `MIT` only.

Inspect the actual `LICENSE` file at the exact commit SHA rather than trusting a README badge or package registry field. When vendoring, pin a full 40-character commit SHA, snapshot date, license ID, and `LICENSE` copy in `SOURCES.json`.

## 3. Open the real file before citing it

Never cite or adopt behavior from memory, README hype, blog posts, or secondary summaries.

1. Open the actual implementation file and its tests at the pinned commit.
2. Verify edge cases, failure modes, platform assumptions, and hidden dependencies directly in source.
3. Cite exact repository, pinned commit SHA, and `path:line` only for files you have actually read.
4. Keep the minimum clean subset needed for our layer (`layers.json`); do not pull in whole frameworks or install binaries silently.

## 4. Separate real gains from staged benchmarks

Treat vendor speed claims as hypotheses until reproduced on our own workload. Watch for common traps:

- **Staged inputs:** tiny fixtures that fit in L1 cache, skip parsing/validation, or omit real disk, Git, or lock contention.
- **Asymmetric work:** fast paths that drop error handling, UTF-8 checks, safety guards, or durability guarantees.
- **Cherry-picked baselines:** comparing a tuned release build against an unoptimized or cold-start baseline.

Re-run before and after on identical inputs with identical correctness checks. Record exact commands, hardware notes, and raw timings; any unmeasured improvement stays UNPROVEN.

## Verification Receipt

Report the `bin/siso have` check, upstream repo + 40-char SHA + verified `LICENSE` path, exact source files read (`path:line`), and before/after measurements on our own workload.
