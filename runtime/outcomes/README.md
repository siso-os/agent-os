# Outcome receipts

Run on the agent side of the production boundary (ADR-0031). A hook can send one sanitized JSON object on stdin. Keep ledger files outside the checkout. Use opaque identifiers and a short reason code for detail. Omit client data, credentials and log bodies.

```sh
ledger="$(mktemp)"
python3 runtime/outcomes/receipt.py record "$ledger" <<'JSON'
{"schema":"siso.outcome-receipt/1","receipt_id":"build-17","timestamp":"2026-01-01T00:00:00Z","pillar":"agent-os","target_id":"example","release_sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","signal_class":"quality","cause_id":null,"attribution_granularity":1,"outcome":"pass","detail":"fixture"}
JSON
python3 runtime/outcomes/receipt.py verify "$ledger"
python3 runtime/outcomes/receipt.py summarize "$ledger" --declared-attribution-class 1 --target agent-os example --since 2026-01-01T00:00:00Z
```

The release SHA is a full lowercase Git object ID. Use UTC timestamps ending in Z. Pillars are `bedrock`, `agency-os`, `agent-os` and `great-library`. A retry with identical content is a no-op. Conflicting IDs, incomplete lines and invalid rows fail closed. Verification checks schema and uniqueness. The ledger uses local advisory file locks and provides no signature or tamper evidence.

Supply the target's declared attribution class from its contract. Both levels are nonnegative integers, increasing from broad to fine. Only `quality` at or below that ceiling contributes to `rank_delta` (passes minus failures). Use separate calls for targets with different ceilings. `environmental`, `contract_defect`, `binding_defect` and `correlated` are diagnostic only. Give each incident a globally unique cause ID, required for correlated signals. Failures sharing it count as one event across targets. A failure with multiple eligible owners changes no rank.

The inclusive time window applies to the ledger totals and per-target evidence. `--target` limits the target list and can name a never-seen target. With no eligible evidence the status is `unproven` and the delta is zero. No retirement or promotion runs automatically.
