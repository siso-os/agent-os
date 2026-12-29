# Task Grants (Scoped Per-Task Ephemeral Agent Grants)

Zero-dependency Python 3.11+ capability token issuer and fail-closed verifier (`siso.task-grant/1`). Binds every agent execution to a short-TTL, HMAC-SHA256 signed, least-privilege scope:

`(task_id, agent_role, allowed_repos, allowed_path_globs, allowed_actions, forbidden_houses, spend_cap_cents, expires_at)`

## Usage

```sh
# Issue a scoped 15-minute grant
python3 -m work.task_grants issue \
  --task-id wave6-4 --agent-role builder \
  --repo siso-os/agent-os --path-glob 'work/task_grants/**' \
  --action read_file --action write_file --action run_tests \
  --forbidden-house tenant-alpha --forbidden-house north-star \
  --spend-cap-cents 100 --ttl-seconds 900 \
  --key-env TASK_GRANT_KEY --out /tmp/grant.json --json

# Verify an action against the grant
python3 -m work.task_grants verify \
  --grant /tmp/grant.json \
  --action write_file --repo siso-os/agent-os --path work/task_grants/grants.py \
  --spend-cents 10 --key-env TASK_GRANT_KEY --json
```

Exit codes: `0` (`ALLOW` / issued), `1` (`DENY` / policy refusal), `2` (`ERROR`).

## Fail-Closed Guarantees

1. **Constant-time HMAC-SHA256 verification:** Any 1-byte mutation to claims or signature fails via `hmac.compare_digest`.
2. **Ephemeral TTL window:** Rejects expired grants (`now >= expires_at`), future-dated grants (`now < issued_at`), and grants exceeding `MAX_TTL_SECONDS` (24h).
3. **Wildcard/admin refusal:** Both `issue_grant` and `verify_action` reject `*`, `**`, `all`, `admin`, `root`, `org/*`, and unanchored globs (`**/*`, `/*`).
4. **Segment-aware path & traversal defense:** Rejects `../`, backslashes, URL-encoded `%2e%2e`, absolute paths, and prevents `*` from crossing `/`.
5. **Cross-house / cross-tenant isolation:** Enforces `forbidden_houses` across `house`, `repo`, `path`, and `target` with boundary-aware token and hyphen/underscore canonicalization (`north-star` / `north_star` -> `northstar`).
6. **Spend cap enforcement:** Rejects negative/boolean spend and cumulative spend exceeding `spend_cap_cents`.
