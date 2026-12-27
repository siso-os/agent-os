# Fleet Raid

Use this for a parallel performance audit with independent edits. The six cuts come from a 60.2-minute audit with ten agents and a six-PR wave. Treat a tenfold speedup and zero compactions as goals. Record actual results for each run.

## 1. Index once

From Agent OS on Node 22.18+ run the following with the target checkout in REPO and a private output directory in RUN.

```sh
time bin/agent-os fleet-raid manifest "$REPO" > "$RUN/REPO-MANIFEST.json"
```

Budget two seconds for 10,000 ordinary source files and 15,000 bytes including the newline. The walk skips symlinks, .git, node_modules, target, .out and dist. Directory totals count regular files and physical source lines. Check the top 25 sources, test counts and engine markers. A truncated manifest omits lower-ranked records. Add --git for up to 15 recent subjects and --scratch for research or scratch paths only after checking disclosure scope. Keep all outputs outside version control.

## 2. Run two speeds

Pin a base SHA. Give fast Helium scouts the same manifest, separate lanes and one baseline command each. Read only the relevant source and tests. As each report arrives, validate and re-aggregate all current reports. Dispatch ready builders immediately while other scouts continue. Track dispatched groups so a replay cannot start another builder. A late conflict holds the newcomer while the current owner finishes.

Reserve Astras for contrarian judging only. Ask them to challenge the baseline, lower bound, workload equivalence and regression tests. Require a counterexample or an explicit account of what they tried.

## 3. Cap each scout at 2,048 UTF-8 bytes

Return one JSON object, including any whitespace in the budget. No logs, prose wrappers, extra fields or speedup multipliers. Use an empty leads array for no measured finding.

```json
{"agent":"scout-1","lane":"parser","engine":"rust","leads":[{"target":"parse","file_line":"src/parser.rs:42","before_ms":12,"physics_floor":"3 ms to read input","blocker":"duplicate copies","exact_files":["src/parser.rs"],"confidence":0.8}]}
```

Use a positive source line, nonnegative measured milliseconds, a physical bound in milliseconds or a short explanation, confidence from 0 to 1 and 1 to 64 exact repo-relative write paths. Use structural for cross-cutting work. Save benchmark commands and raw evidence separately under the lane ID.

```sh
bin/agent-os fleet-raid validate "$RUN/scouts/parser.json"
bin/agent-os fleet-raid aggregate "$RUN"/scouts/*.json > "$RUN/plan.json"
```

Exit 0 means ready. Exit 1 returns a plan with conflicts. Dispatch only ready groups. Resolve each conflict with one owner or split the scope and revalidate. Exit 2 invalidates the batch. Keep the plan on disk and send each builder only its group.

## 4. Claim and fail over

Run admission on each candidate host. Use a shared lease service across hosts. For each ready group set OWNER to a unique builder ID, SLUG to the repository slug and PATHS to the comma-joined exact_files.

```sh
bin/agent-os room check --heavy --json
bin/agent-os lease claim --owner "$OWNER" --repo "$SLUG" --paths "$PATHS" --json
```

Require a successful shared claim and dispatch one builder with isolation:"worktree" at the pinned SHA. Keep the lease alive. On host failure, automatically select the next healthy admitted host. Fence the previous writer and confirm release or expiry before reclaiming. Resume from a verified checkpoint. If ownership is uncertain, hold the group. Release with bin/agent-os lease release --id "$LEASE_ID" after the builder stops.

## 5. Reuse compiled work

For trusted Rust builds set RUSTC_WRAPPER=sccache with a shared cache and CARGO_TARGET_DIR outside the worktree. Partition by host, toolchain, target and profile. Give concurrent Cargo processes separate target slots when a shared directory locks. Check disk headroom and log cache hits, cold time and warm time separately.

## 6. Choose the engine

| Tri-Engine placement and proof support | Work |
|---|---|
| Rattle | Proofs and proved-skip rules that eliminate redundant work |
| Blood | SIMD, 64-lane mutants and hot-swap kernels |
| Rust | Runtimes, compilers, databases and daemons |
| Lean | Mathematical optimization and algorithmic proofs |

Record the base and head SHAs, exact paths, before and after timings on identical inputs, tests, counterexamples, compactions and rollback commit. Re-run the combined workload after integration before claiming a gain.
