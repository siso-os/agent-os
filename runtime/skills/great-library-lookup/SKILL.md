# Great Library Lookup

Perform selective, offline build-time lookups before writing new code, under a strict MIT promotion fence.

## When to Use

- Before implementing a utility, UI block, workflow, or integration that may already exist.
- When verifying provenance, SPDX license compatibility, or upstream commit pins for a dependency.

## Commands

```sh
bin/siso have <keywords> --json           # search local skills, hooks, and capabilities
python3 library.py search <keywords>      # offline Great Library index lookup
uihub promote --mit-only <slug>           # promote MIT-licensed asset with provenance
```

## Core Discipline

1. **Lookup before building.** Check installed skill packs (`bin/siso have`) and the offline Great Library catalog (`library.py`) before drafting net-new implementations.
2. **Build-time only.** Great Library is a reference shelf consulted while building; client production boxes must never call it at runtime.
3. **SPDX MIT-only promotion fence.** Promote only assets explicitly verified as `MIT`. Fail closed on missing licenses, unknown SPDX tags, or copyleft terms (`GPL`, `AGPL`, `LGPL`, `SSPL`, `BSL`).
4. **Abstain when empty.** When a query returns zero verified entries, emit an explicit empty abstention (`matches: []`) and stop. Never fabricate citations, APIs, or package names.
5. **Pinned provenance.** Every promoted or referenced upstream entry must record a full 40-character commit SHA, snapshot date, license file, and content SHA-256 digest.
6. **Zero stealth network.** Offline lookups must operate strictly on local indexed snapshots and report missing local indexes transparently.

## Verification Receipt

Report exact search terms, matched catalog slugs with pinned commit SHA and `MIT` SPDX status (or explicit abstention when zero matches exist).
