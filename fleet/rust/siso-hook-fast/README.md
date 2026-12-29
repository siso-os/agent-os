# siso-hook-fast

An agent runs its hooks before every tool call, and each hook starts Node. This program stands in front of them. Where it can
prove what the JS hook in [`runtime/hooks`](../../../runtime/hooks) would say, it says that and exits. For every other call it
becomes the JS hook (`exec`, same stdin). The JS stays the one place where a rule is written.

```
cargo build --release
echo '{"tool_name":"Bash","tool_input":{"command":"git push --force"}}' |
  target/release/siso-hook-fast safety-guard --kit ../../../runtime/hooks --fallback "node ../../../runtime/hooks/hooks/safety-guard.mjs"
target/release/siso-hook-fast --help
```

## Switch it on

`bin/siso-native ensure --id siso-hook-fast` builds and links it. Then:

- **Managed seats:** `siso-seats update` or `install` puts it in front of the Claude and Antigravity hooks it can answer for. A Claude
  kit that folds its hooks into one line gets one line here too. Codex lines stay as they are: Codex drops a hook whose line
  changed until a person accepts it again.
- **`siso-hooks install --native`:** the same for a single home, Codex included. Codex then asks you to accept each line.

Off again: `SISO_NATIVE_DISABLE=1`, or `touch ~/.siso/native/off/siso-hook-fast` for everybody at once. Both work on the next call.

## Measured

Linux aarch64, 10 processors, 50 pairs a row, Node then Rust, whole processes, at a load average of 43 to 44
([`bench-receipt.json`](bench-receipt.json)). `python3 bench.py --out bench-receipt.json` measures again.

| Call | Node p50 / p95 | Rust p50 / p95 | Faster at p50 / p95 |
|---|---|---|---|
| safety-guard, allowed | 22.20 / 44.08 ms | 0.70 / 3.98 ms | 31.7x / 11.1x |
| safety-guard, refused | 31.70 / 54.95 ms | 0.77 / 6.06 ms | 41.2x / 9.1x |
| merge-guard, allowed | 29.66 / 68.10 ms | 0.72 / 4.99 ms | 41.2x / 13.6x |
| diet-router, nothing to do | 21.51 / 41.81 ms | 0.56 / 4.92 ms | 38.4x / 8.5x |
| diet-router, through `siso-diet-hook` | 15.86 / 40.88 ms | 0.70 / 4.29 ms | 22.7x / 9.5x |
| merge-guard, in doubt | 18.78 / 41.04 ms | 20.58 / 58.79 ms | 0.9x / 0.7x |

The last row is the price: a call in doubt costs Node and about 2 ms more. Of 1,000 shell commands taken from real agent chats,
42% were answered by safety-guard, merge-guard and diet-router together without Node (56%, 42% and 95% one by one). Most of the
rest use a variable, `$(...)`, a loop or a heredoc. When hooks are folded into one line, one hook in doubt sends the whole call to Node.

## Why it may be trusted

- **It only passes what it can read.** Plain words, quotes, `&&`, `||`, `;`, `|` and redirects to a file, and for the walls only programs
  it knows. Variables, substitutions, subshells, heredocs, unknown programs and broken input all go to the JS.
- **A changed hook is not answered for.** [`rules.json`](rules.json) has the SHA-256 of every file behind each hook. The installers wire
  a hook only while those files match. A wired line also names its release and its rules, and another of either means Node.
- **It fails towards the JS.** Without the program, after a crash or with an unreadable private overlay, the JS hook runs. Without
  `--fallback` a call in doubt is refused.
- **Refusals by merge-guard stay in the JS**, which also writes their receipt.

`cargo test` runs the proof (it needs Node and Python): the same calls through both sides, comparing answers and the state files
they leave, then 6,000 made-up command lines, of which every one answered here is put to the JS. `SISO_HOOK_FUZZ=50000:7 cargo test
made_up` makes more. After a change to a hook, run it and then `python3 pin.py`; `python3 pin.py --check` names the hooks to look at.
