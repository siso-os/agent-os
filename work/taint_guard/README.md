# Taint Guard (Cross-Tool & Memory Prompt-Taint Tracker)

Zero-dependency Python 3.11+ tracker (`siso.taint-trace/1`) that propagates taint labels (`untrusted_web`, `stranger_chat`, `private_pii`, `secret_material`) transitively across multi-step agent execution traces, scratch files, memory keys, variables, and session resets.

## Usage

```sh
python3 -m work.taint_guard check trace.json --json
cat trace.json | python3 -m work.taint_guard check - --json
python3 -m work.taint_guard check trace.json --approval-key-env TAINT_APPROVAL_KEY --json
```

Exit codes: `0` (`ALLOW`), `1` (`BLOCK`), `2` (`ERROR`).

## Enforced Walls

1. **`rule-of-two-exfil` (Meta's Rule of Two):** Blocks any external sink (`send_external`, `http_post`, `send_email`, `post_webhook`, `upload_file`, `git_push`, etc.) when both untrusted input (`untrusted_web` / `stranger_chat`) and sensitive data (`private_pii` / `secret_material`) have entered the flow, unless backed by a cryptographically verified, step-bound, non-expired `human_approval`.
2. **`memory-poisoning-wall`:** Blocks untrusted input written into persistent agent memory or instruction surfaces (`MEMORY.md`, `BRAIN.md`, `AGENTS.md`, `CLAUDE.md`, `SKILL.md`, `runtime/skills/**`, etc.) without a verified deterministic sanitizer attestation (`siso.sanitizer-attestation/1`) or signed `human_approval`. Bare `"sanitized": true` flags fail closed.
3. **`untrusted-to-exec`:** Blocks untrusted input flowing (directly or via scratch files/memory/variables) into shell or code execution sinks (`exec_shell`, `run_command`, `bash`, `eval_code`, etc.) without signed `human_approval`.

## Indirect Laundering Defense

- **Scratch-file laundering:** `read_web` -> `write_scratch_file("/tmp/notes.md")` -> `context_reset` -> `read_scratch_file("/tmp/./sub/../notes.md")` preserves `untrusted_web` taint via canonical POSIX path normalization and emits the full hop-by-hop provenance chain.
- **File copy/rename & memory key hops:** `copy_file` / `move_file` / `write_memory("scratch:k")` -> `read_memory("scratch:k")` carry taint transitively across turns and subagents.
