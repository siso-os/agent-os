# Agent integrations

Experimental runtime adapters with explicit safety, evidence, promotion, and rollback contracts.

This repository is the public source home for integrations that are useful across the SISO Agent Stack but are not core runtime dependencies. An adapter remains experimental until its own promotion gate passes.

<!-- siso-bigger:start siso-agent-integrations. Written by bigger.py from bigger.json in SISO's platform repo. Edit it there, not here. -->
## The bigger picture

<a href="https://www.sisolabs.space/ecosystem/zoom/#siso-agent-integrations"><picture><source media="(max-width: 600px)" srcset="https://www.sisolabs.space/ecosystem/zoom/siso-agent-integrations-phone.svg"><img src="https://www.sisolabs.space/ecosystem/zoom/siso-agent-integrations.svg" width="820" alt="A slow zoom out from Agent Integrations, to the part of SISO it belongs to, to all seven parts, to every kind of business."></picture></a>

Agents are going to run a lot of the world's businesses. They'll need software that's right, tools they can trust, and somewhere to look things up. We build those parts, in the open where we can, and each one makes the others better. The aim: any business says how it works, and gets a system of its own.

| | Agent Integrations |
|---|---|
| **Where it fits** | One of eight tools in Agent Kit, which makes the agents good. |
| **Today** | Experiments, off until you switch them on. One measures how much of a conversation an agent could safely leave out. |
| **At 100 times the size** | Any agent works with any model, and sends only what the job needs. |
| **The impossible job** | The best mind for every job, for close to nothing. |

The last two rows are where we're heading, not what it does yet. [See how all the parts fit together](https://www.sisolabs.space/ecosystem/).
<!-- siso-bigger:end -->

## Packages

| Package | Current state | Purpose |
|---|---|---|
| [`context-core`](packages/context-core/) | Internal library | Shared message and provider-payload filtering primitives used by the Context Firewall. |
| [`context-firewall`](packages/context-firewall/) | Shadow only | Measures projected context savings without modifying request or response content. |
| [`headroom`](packages/headroom/) | Opt-in pilot | Runs a pinned, lossless Headroom sidecar without changing existing provider routes. |
| [`codex-claude-adapter`](packages/codex-claude-adapter/) | Opt-in pilot, parked | Hosts Claude models (Fable 5.1) inside the Codex CLI: Responses⇄Messages streaming adapter with output continuation, thinking round-trip, and retries. |

Neither package is globally enabled by installing this repository.

## Safety contract

- Loopback binds only.
- Existing provider routes remain unchanged unless the operator explicitly opts in.
- Request content must never enter aggregate telemetry.
- Transformations must fail open or fail closed according to the package contract.
- Promotion requires isolated tests, live canary evidence, and a documented rollback.
- A successful smoke test does not automatically make an adapter production-ready.

## Verify

```bash
npm test
```

The default suite exercises the Context Firewall in isolation and performs syntax checks on the staged Headroom package. Headroom's full Oracle and live-provider canaries require explicitly supplied local fixtures and provider configuration; see its package README.

## Library identity

- Section: Agents
- Catalog: <https://great-library-of-siso.vercel.app/works/siso-agent-integrations/>

## Provenance

The initial packages were extracted from the SISO Agent Base warehouse on 2026-07-30. Machine-specific launchd files, runtime state, credentials, and private fixture paths were deliberately excluded. See [`PROVENANCE.md`](PROVENANCE.md).

MIT licensed. Experimental status is about operational readiness, not source availability.

<!-- siso-os:ask -->
---

Want this set up for your business? [Talk to us](https://www.sisolabs.space/book-demo/?for=software&from=siso-agent-integrations)
<!-- /siso-os:ask -->
