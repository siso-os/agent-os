# Client Agent Pack (`siso-client-agent-pack`)

Ed25519-signed, leak-gated, zero-SISO-dependency client agent runtime pack builder, verifier, `own/` policy-cage preset, and 70% BYOK utilization governor.

## What it bundles (`siso.client-pack/1`)

1. **Clean MIT baseline hooks** from [`runtime/hooks/`](../../runtime/hooks/README.md) (`verify-stop`, `verification-state`, `agent-state`, `checkpoint`, `context-guard`, `skill-events`, and the opt-in `advisor`, `read-dedupe`, `session-cache-pin`, `token-budget`), plus client-isolated `safety-guard`, `end-check` and `hooks/lib/`. Hooks tied to the lab's own machines (`pending-stop`, `continual-learning`), fleet skills, overlays and private repositories are never shipped.
2. **`own/` policy-cage preset** built on [`fleet/tools/policy-cages/guards.ts`](../../fleet/tools/policy-cages/guards.ts), whose types are erased at build time: the pack is plain JavaScript and runs on Node 20. [`client-cage.mjs`](client-cage.mjs) reduces every Claude, Codex, Antigravity, Gemini and MCP-wrapped call to one canonical tool, then confines its paths and commands to `own/` and the declared data directory. A tool or payload it does not know is denied.
3. **70% BYOK budget governor** (`byok-governor.mjs`): fail-closed 70% utilization ceiling, optional throttle band, daily/monthly USD and token caps, and `ISOLATED_HOUSE` isolation with zero failover to shared pools (`ALLOW | THROTTLE | BLOCK_402`). It runs before every tool call.
4. **Deterministic archive + SHA-256 manifest + optional Ed25519 detached signature** (`manifest.json` + `manifest.sig`), protected by a fail-closed leak gate and zero-runtime-dependency import audit (`sisoRuntimeDeps === 0`).

## Usage

### Build a signed client pack

```sh
node work/client-pack/build-client-pack.mjs \
  --house example-client \
  --out /tmp/example-client-pack.tar.gz \
  --private-key /path/to/ed25519-private.pem \
  --json
```

### Verify a client pack (fail-closed)

```sh
node work/client-pack/verify-client-pack.mjs \
  --pack /tmp/example-client-pack.tar.gz \
  --public-key /path/to/ed25519-public.pem \
  --expected-house example-client \
  --json
```

### Evaluate the 70% BYOK governor

```sh
node work/client-pack/byok-governor.mjs '{"usedPct":69,"capPct":70,"house":"example-client"}'
node work/client-pack/byok-governor.mjs '{"usedPct":70,"capPct":70,"house":"example-client"}'
```

## On the client box

`hooks/hooks.client.json` lists the events to wire for each host (`profiles.client-baseline`), in the shape of `runtime/hooks/hooks.manifest.json`.

- **Usage file, needed before the first tool call.** The governor reads `~/.client-agent/byok-usage.json` (or `CLIENT_BYOK_USAGE_FILE`), for example `{"house":"example-client","usedPct":41}`. Nothing in the pack writes it: the client's meter must keep it fresh. If it is missing, unreadable or for another house, every tool is denied.
- **Workspace root.** Paths are judged against `CLIENT_WORKSPACE_ROOT`, else the host's project directory. That is the folder that holds `own/`, not `own/` itself.
- **Shell.** Only the programs in `policy-cages/own-preset.json` may run (`node`, `npm`, `npx`, `git`, `python3`), one at a time, with no pipes, variables or inline code.
- **Not a sandbox.** The cage judges tool calls. A program the agent may run can still open any file its user can read, so run the agent as a user that cannot read what it must not see.

## Tests

```sh
node --test work/client-pack/client-pack.test.mjs
CLIENT_PACK_NODE=/path/to/node20 node --test work/client-pack/client-pack.test.mjs   # run the shipped hooks on another Node
```
