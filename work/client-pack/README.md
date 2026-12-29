# Client Agent Pack (`siso-client-agent-pack`)

Ed25519-signed, leak-gated, zero-SISO-dependency client agent runtime pack builder, verifier, `own/` policy-cage preset, and 70% BYOK utilization governor.

## What it bundles (`siso.client-pack/1`)

1. **Clean MIT baseline hooks** from [`runtime/hooks/`](../../runtime/hooks/README.md) (`read-dedupe`, `session-cache-pin`, `token-budget`, `continual-learning`, `verify-stop`, `verification-state`, `agent-state`, `checkpoint`, `context-guard`, `skill-events`, `advisor`, `pending-stop`, plus client-isolated `safety-guard`, `end-check`, and `hooks/lib/`). Internal fleet skills, overlays, and `siso-os/kit` are never shipped.
2. **`own/` policy-cage preset** built on [`fleet/tools/policy-cages/guards.ts`](../../fleet/tools/policy-cages/guards.ts), confining client-box agents strictly inside `own/` and the client's declared relative data directory while blocking parent-repo, `.git`, absolute-path, secret, and system escapes.
3. **70% BYOK budget governor** (`byok-governor.mjs`): pure fail-closed governor enforcing a hard 70% utilization ceiling, optional throttle band, daily/monthly USD and token caps, and `ISOLATED_HOUSE` tenant isolation with zero failover to shared pools (`ALLOW | THROTTLE | BLOCK_402`).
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

## Tests

```sh
node --test work/client-pack/client-pack.test.mjs
```
