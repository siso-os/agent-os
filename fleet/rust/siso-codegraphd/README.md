# siso-codegraphd

Code graph of your repos, read from their syntax trees: who defines a symbol, who calls it, what a change reaches, and just
the lines of one function. One SQLite file per repo, a command line, and an MCP server over stdio.

Agents call `siso-codegraph` and `siso-codegraph-mcp`. Those two launchers in `bin/` run this program for `find`, `callers`,
`blast`, `slice`, `status` and `index`; `tools/codegraph` (Python) keeps the verbs that are [not here](#what-python-keeps).
`touch ~/.siso/native/off/siso-codegraphd` gives everything on that machine back to Python; remove the file to undo it.

```
siso-codegraphd find    <name | a few words> [--kind function,class] [--limit 20]
siso-codegraphd callers <symbol | Class.method> [--depth 1] [--limit 30]
siso-codegraphd blast   <file | symbol | file:symbol> [--depth 2] [--limit 40]
siso-codegraphd slice   <symbol | file:12 | file:10-40 | file:symbol> [--with-callers 5] [--full]
siso-codegraphd status
siso-codegraphd dead    [--min-lines 15] [--top 30]            # one repo
siso-codegraphd index   [--every] [--full]                     # only changed files are parsed; alias: reindex
siso-codegraphd serve                                          # the MCP server
```

A question goes to every repo in `~/.cache/siso-codegraphd/repos.json`: the main checkout of each, picked by
`siso-codegraph repos` and looked up again every hour. `--repo` asks one, by name or path. `--cwd` is for someone who is
editing: that checkout is brought up to date first and stands in for the main one of its repo. A checkout whose repo is not in
the list is asked too when you are in it. `--json` prints the field names of the Python tool.

An index older than 60 s is answered from as it is and updated behind the answer (`--no-refresh` turns that off). A repo that
has no index yet is named in the answer. `$SISO_CODEGRAPHD_HOME` moves the indexes; those of deleted checkouts are removed
when a new one is made. `SISO_CODEGRAPHD_ALIASES="old-name=repo,short=repo"` gives repos other names. The gateway starts one `serve` for the whole machine and ends it when nobody asks.

## How it works

- **Walk**: parallel, honours `.gitignore`, except for files that are committed anyway. The walls of
  `tools/codegraph/filters.py` apply unchanged (secrets, client data, vendored code; the client names come from `factory/overlay/tools-codegraph.json`). `slice` only reads indexed
  files, so a path cannot be used to get past them. A frozen checkout (by path or branch) or one in a client's private folder is refused whole.
- **Files off the disk**: a partial checkout (`git sparse-checkout`) keeps files off the disk. Their text is read from Git.
- **Parse**: tree-sitter, on all cores; shell scripts by a small reader of their own. Comments and strings are never mistaken for code. `import { a as b }` makes a call
  to `b` a caller of `a`.
- **Update**: a file with the same time and size is skipped; one with the same content hash is not parsed again. All changes
  land in one transaction.
- **Store**: every name once, edges as small integers clustered by the name they point at.
- **Imports** are resolved to files (relative paths, `@/`, workspace packages with `exports`, Python packages, Rust modules), so
  `blast` follows real imports and `callers` puts files that import the definition first.

A call is matched by name: there is no type checker. `callers` marks a file that has its own definition of the name
(`other def`) and puts it last.

## Measured

Apple M4 (10 cores), 25 December 2026, while other work ran on it (load 15.7). Both tools on the same checkout of one private
repo, so these numbers cannot be repeated from here. Made before it read shell scripts and files that are only in Git.

| | siso-codegraphd | siso-codegraph (Python) |
|---|---|---|
| Files indexed | 6,428 code | 10,101: the same 6,428 code, 298 shell, 3,375 text |
| Symbols / edges | 64,705 / 851,647 | 54,662 / 758,028 |
| Full index | 2.44 s (median of 3) | 8.45 s (1 run) |
| Index again, nothing changed | 69 ms | 165 ms |
| Index size | 32.6 MB | 154.3 MB |
| `find`, median / p95 | 1.1 / 2.7 ms | 3.5 / 4.8 ms |
| `callers` | 0.9 / 1.9 ms | 7.9 / 15.5 ms |
| `blast` | 1.5 / 2.3 ms | 210 / 284 ms (it also searches for text mentions) |
| `slice` | 1.0 / 1.6 ms | 11.2 / 16.7 ms |

Query times are MCP round trips.

**The size goal (10 to 30 times smaller) is not met.** On the same repo the index is 4.7 times smaller.
About half of our index is edges.

## What Python keeps

`slice-batch`, `dupes`, `dead` (it checks every repo), `salvage`, `impact-tests`, `coverage` and `repos`. The MCP server lists
those tools and runs `siso-codegraph.py` once per call. `siso-context-compile` and `siso_patch` use the Python parser directly.

## Tests

`CARGO_BUILD_JOBS=2 cargo test --release`
