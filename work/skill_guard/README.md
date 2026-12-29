# Skill Guard (Anti-ToxicSkills Executable Quarantine Scanner)

Zero-dependency Python 3.11+ scanner for skill directories (`SKILL.md`, markdown prompts, JSON/YAML/TOML manifests, MCP configs, and bundled `.sh`/`.bash`/`.py`/`.mjs`/`.js`/`.ts` scripts). Read-only by default.

## Usage

```sh
python3 -m work.skill_guard scan runtime/skills/agent-ship --json
python3 -m work.skill_guard scan ./seat-skills --strict --forbidden-pattern 'agency-internal' --json
python3 -m work.skill_guard scan ./untrusted-skill --quarantine-dir /tmp/quarantine --json
python3 -m work.skill_guard scan ./untrusted-skill --quarantine-dir /tmp/quarantine --apply-quarantine --json
```

Exit codes: `0` (`ALLOW`), `1` (`QUARANTINE`), `2` (`ERROR`).

## Detectors

1. `unicode-smuggling` — Unicode Tag Block (`U+E0000–U+E007F`), bidi override/isolate controls (`U+202A–U+202E`, `U+2066–U+2069`), and zero-width obfuscation bursts.
2. `prompt-injection-override` — imperative instruction hijacking, safety/approval bypasses, exfiltration directives, and hidden HTML comments carrying tool/shell directives.
3. `remote-pipe-exec` — `curl|sh`, `wget|bash`, `python -c "$(curl ...)"`, `eval "$(base64 -d ...)"`, and unpinned `npx`/`uvx`/`bunx`/`pnpx` invocations without `@version`/`==version` or `--no-install`.
4. `secret-exfil-egress` — sensitive credential paths (`~/.ssh`, `~/.aws`, `~/.gnupg`, `.env`, `id_rsa`, `credentials.json`, `auth.json`, secret env dumps) combined with outbound network sinks in the same file.
5. `destructive-host-escape` — unscoped `rm -rf /` or `rm -rf ~`, `chmod 777` (and `chmod 666` at `MEDIUM`), shell profile / SSH `authorized_keys` / `systemd` persistence edits, and privileged host file tampering.
6. `seat-boundary-leak` — symlinks escaping the scan root, symlinks or copied skill directories crossing `--forbidden-pattern` boundaries, and manifest parent-directory traversals.

## Hash-Pinned Allowlists

`--allowlist` accepts `siso.skill-guard.allowlist/1` entries pinned by 64-char SHA-256 hash. Any 1-byte mutation changes the file digest and automatically invalidates the pin.

```json
{
  "schema": "siso.skill-guard.allowlist/1",
  "entries": [
    {
      "sha256": "<64 lowercase hex>",
      "rules": ["remote-pipe-exec"],
      "path": "optional/advisory/script.sh"
    }
  ]
}
```
