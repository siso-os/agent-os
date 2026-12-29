# Review gate

A model family misses the same things in its own work. This gate accepts a commit only when another family reviewed exactly
that commit. It works offline and calls no model.

```sh
python3 work/review_gate/gate.py receipt.json --repo . --base origin/main
```

```json
{"schema": "siso.review-receipt/1", "head_sha": "<40 hex>", "builder_model": "claude-opus-5-6",
 "reviewer_model": "gemini-4-neon", "verdict": "accept", "open_findings": 0, "reviewed_at": "2026-01-01T00:00:00Z"}
```

It prints `{"accepted": ..., "head": ..., "problems": [...]}` and exits 0 only when accepted. It refuses:

- a reviewer from the builder's family (Anthropic, OpenAI or Google), or a model it cannot place
- a reviewer whose family the commits themselves name in a `Co-Authored-By` line
- a review of any commit but HEAD, a changed or untracked file, and a HEAD that adds nothing to the base
- a verdict other than `accept`, open findings, and a review older than 24 hours (`--max-age-hours`) or from the future
- anything it cannot read

Keep the receipt outside the checkout, or it counts as an untracked file.

**What it does not do.** The receipt is not signed, so the gate stops mistakes and rubber stamps, not somebody who writes a
false receipt. Nothing calls it before a merge yet: the caller has to.
