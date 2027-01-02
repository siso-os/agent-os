# Intent Ledger (Append-Safe Ask & Intent Kernel)

Zero-dependency Python 3.12+ append-only JSONL ledger (`siso.intent-ledger/1`) that ensures no user or operator ask is ever silently dropped.

## Guarantees

1. **Deterministic ask IDs:** `make_ask_id(channel, title, created_at, requester=..., source_ref=...)` produces stable `ask-<12 hex>` identifiers so intake retries do not create duplicate asks.
2. **Append-safe, hash-chained JSONL log:** Every `add` and `update` acquires a file lock, appends an immutable event with a monotonic `seq` and `prev_hash -> event_hash` SHA-256 chain, and `fsync`s to disk. Deleting or altering any line fails integrity verification immediately.
3. **Strict lifecycle transitions:** `open`, `in_progress`, `blocked`, `done`, and `dropped_explicit`.
   - Transitioning to `dropped_explicit` **requires** a non-empty `drop_reason`.
   - `done` and `dropped_explicit` are terminal states.
   - `in_progress` requires a non-empty `owner`.
4. **Drift & orphan detection (`check-drift`):** Flags corrupt/deleted ledger lines, expected ask IDs missing from the ledger (silent drops), active asks with no progress past `--stale-seconds`, and asks whose owner is missing from `--active-owner`.
5. **SLA enforcement (`check-sla`):** Fails (exit `1`) on any active ask past `due_at` and warns when a deadline is within `--warn-seconds`.

## Usage

```sh
# Add an ask with an SLA deadline
bin/agent-os intent-ledger add --ledger /tmp/asks.jsonl \
  --title "Rotate webhook signing key" --channel ops-chat \
  --requester alice --owner worker-1 --source-ref msg-1042 \
  --priority p1 --due-at 2027-01-02T12:00:00Z --json

# Transition to in_progress or done
python3 -m work.intent_ledger update --ledger /tmp/asks.jsonl \
  --id ask-xxxxxxxxxxxx --state in_progress --note "Started rollout" --json

# Check for silent drops, stale progress, and orphaned owners
python3 -m work.intent_ledger check-drift --ledger /tmp/asks.jsonl \
  --stale-seconds 3600 --active-owner worker-1 --json

# Check SLA breaches and warnings
python3 -m work.intent_ledger check-sla --ledger /tmp/asks.jsonl \
  --warn-seconds 1800 --json

# Machine-readable summary
python3 -m work.intent_ledger summary --ledger /tmp/asks.jsonl --json
```

Exit codes: `0` (clean / succeeded), `1` (drift, SLA breach, corrupt ledger, or illegal transition), `2` (usage or input error).
