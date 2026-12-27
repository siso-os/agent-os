# Weave Merge

Three-way structural JSON merge driver with optional handoff to an installed `weave-driver` binary for code files.

## What it does

- **`json-merge.ts`** (`mergeJson3Way(base, ours, theirs, opts)`):
  - Merges JSON objects by key so disjoint additions on both branches merge cleanly.
  - Preserves base key order, followed by ours-added keys and theirs-added keys (or sorts keys with `sortKeys: true`).
  - Merges named lists of sorted words (`opts.sortedLists`) as 3-way sets, and optionally merges keyed object arrays (`opts.keyedArrays`).
  - Fails closed when both sides change the same leaf differently or collide on modify/delete, naming every conflict with its RFC 6901 JSON pointer.
  - Protects against prototype pollution on `__proto__` keys.
- **`weave-driver.ts`**:
  - Runs as an ordinary Git custom merge driver (`%O %A %B %P`).
  - Handles `.json` files with `mergeJson3Way`, preserving compact or indented formatting. On conflict, writes pointers to `stderr`, exits `1`, and leaves `%A` untouched.
  - For non-JSON code files, checks whether an external `weave-driver` binary is already installed on `PATH` with a compatible version (`0.1.0+` in major `0` by default). If it is missing or has an incompatible version, `weave-driver.ts` never installs anything and leaves the file to `git merge-file`.

## Git setup

```ini
# .git/config
[merge "weave-json"]
  name = Weave JSON 3-way merge
  driver = node fleet/tools/weave-merge/weave-driver.ts --sorted-list entries %O %A %B %P
```

```gitattributes
# .gitattributes
wiring-allowlist.json merge=weave-json
```

Or via the umbrella entry point:

```sh
bin/agent-os weave-merge --help
```

## Tests

```sh
node --test fleet/tools/weave-merge/weave-merge.test.ts
```
