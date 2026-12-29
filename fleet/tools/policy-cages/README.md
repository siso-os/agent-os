# Policy Cages

Five fail-closed, zero-dependency policy guards (plus built-in planted-escape `selfcheck`) for coding agents. When input is ambiguous, out of bounds, or malformed, every guard refuses.

## Guards

1. **`toolCallGuard(input)`** — checks tool allow/deny lists, restricts path-like fields to declared workspace-relative roots (rejecting `../`, encoded traversal, absolute paths, backslashes, and `.git`), checks command args against optional `commands` allowlists + shell-escape walls, restricts hosts/URLs to `https://` allowlisted hosts, and blocks outgoing secrets in keys or values.
2. **`commandGuard(input)`** — enforces executable allow/deny lists, blocks shell chaining/pipes/subshells/redirects/newlines (`;`, `|`, `&`, `` ` ``, `$(`, `>`, `<`), rejects secret tokens, and confines path-like arguments to declared workspace-relative roots.
3. **`spendCapGuard(input)`** — tracks spend in whole integer micro-units (`Number.isSafeInteger`, no floating point), refusing cap breaches (`budget`), safe-integer overflow (`overflow`), or non-integer inputs.
4. **`jsonDepthGuard(raw, cap?)` / `parseBoundedJson(raw, cap?, integersOnly?)`** — scans UTF-8 byte length, nesting depth, and key count iteratively *before* calling `JSON.parse` (no recursion), then rejects duplicate object keys and numbers past `Number.MAX_SAFE_INTEGER`.
5. **`rateWindowGuard(input)`** — pure sliding-window rate limiter with caller-supplied `nowMs` (never reads the system clock), rejecting bursts past `limit`, out-of-order history, or future timestamps.

## CLI

```sh
bin/agent-os policy-cages --help
fleet/bin/siso-policy-cages selfcheck
bin/agent-os policy-cages toolCallGuard '{"tool":"read_file","args":{"path":"src/a.ts"},"allow":["read_file"],"paths":["src"]}'
bin/agent-os policy-cages commandGuard '{"command":"pytest tests/a.py","allow":["pytest"],"paths":["tests"]}'
bin/agent-os policy-cages spendCapGuard '{"spent":100,"amount":50,"cap":200}'
bin/agent-os policy-cages jsonDepthGuard < payload.json
bin/agent-os policy-cages rateWindowGuard '{"nowMs":1000,"windowMs":500,"limit":3,"events":[900,950]}'
```

### Exit codes

| Code | Meaning |
|---|---|
| `0` | Allow (`{"allow":true,...}`) |
| `2` | Refuse (`{"allow":false,"reason":"..."}`) |
| `1` | Malformed input or invalid invocation (`{"allow":false,"reason":"invalid-input","malformed":true}`) |

## Tests

```sh
node --test fleet/tools/policy-cages/policy-cages.test.ts
```
