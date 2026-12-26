# Agency Builder

Build and verify client-shipping Business OS and Agency OS surfaces with strict domain isolation and visual proof.

## When to Use

- Scaffolding or updating Business OS modules, client dashboards, or `@siso/site-kit` pages.
- Adding state transitions that require human approval (`PackTransition`).
- Promoting reusable MIT UI components from the Great Library catalog.

## Commands

```sh
bin/siso ui --json                        # inspect agency-builder & uihub entry points
uihub promote --mit-only <component>      # promote MIT-verified block into workspace
bin/siso where agency-os --json           # confirm ADR-0031 domain boundary
```

## Core Discipline

1. **Strict switch-off boundary.** Client-shipping Agency OS bundles may depend on `bedrock` primitives only — never import `agent-os` runtime modules or require `great-library` at client runtime.
2. **PackTransition approvals.** Any state transition touching money, external communication, or irreversible deletion must require an explicit `PackTransition` capability approval record.
3. **Money and permissions.** Represent all money as integer minor units (locale-safe parsing for zero-decimal currencies). Authorize via explicit capabilities, never role string names.
4. **@siso/site-kit tokens.** Build interfaces from kit primitives and design tokens; enforce WCAG AA contrast and responsive layouts across phone, tablet, and desktop viewports.
5. **MIT-only UI promotion.** Run `uihub promote --mit-only` so third-party copyleft blocks and stray brand strings are blocked before entering client code.
6. **Visual and data verification.** Capture before/after screenshots across light/dark modes, verify live rendered routes, and keep guest/tenant boundaries deny-by-default.

## Verification Receipt

Report the exact route/build check, `PackTransition` test status, MIT license receipt for promoted UI blocks, and verified viewport checks.
