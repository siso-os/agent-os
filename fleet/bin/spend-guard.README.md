# `spend-guard.mjs`

Multi-project GCP spend cut-off for ephemeral CI and drill boxes. Provider billing figures arrive hours late, so `spend-guard.mjs` counts cost directly from Compute Engine operation logs, Cloud Monitoring NAT meters, Cloud Run usage, Cloud Build minutes, Cloud Logging ingestion, and saved image storage.

This tool was originally built after a 29.7 million core-second Cloud Run spike (~GBP 510 at list price) and a cross-project blind spot closed a billing account. Every project attached to the billing account is counted inside one shared cap.

## Usage

```bash
# Run every minute (cron / systemd timer / launchd)
CI_BOX_PROJECT=your-ci-project node fleet/bin/spend-guard.mjs tick

# Dry-run: print current counts without writing state or stopping resources
CI_BOX_PROJECT=your-ci-project node fleet/bin/spend-guard.mjs look

# Pre-flight gate before starting a new box (exit 0 = allowed, exit 3 = blocked)
node fleet/bin/spend-guard.mjs check --for ci-pr-1
CI_BOX_PROJECT=your-ci-project node fleet/bin/spend-guard.mjs check --remote --for ci-pr-1

# Filter which box names belong to scheduled nights
node fleet/bin/spend-guard.mjs nights box-a ci-proof-plain

# Print current saved state JSON
node fleet/bin/spend-guard.mjs status
```

Exit codes: `0` allowed / ok, `1` one or more stop/delete actions failed (retried next tick), `2` invalid usage or missing `CI_BOX_PROJECT`, `3` blocked (`mayStart()` denied a new box).

## Configuration (no secrets or client IDs in source)

| Env var | Default | Purpose |
|---|---|---|
| `CI_BOX_PROJECT` | *(required for `tick`, `look`, `check --remote`)* | Primary GCP project ID |
| `CI_SPEND_STATE` | `$XDG_STATE_HOME/ci-boxes/spend.json` | Atomic state JSON path |
| `CI_SPEND_CONFIG_NAME` | `ci-credit-locked` | Active `gcloud` config name |
| `CI_SPEND_METER` | `https://monitoring.googleapis.com` | Cloud Monitoring API base URL |
| `CI_SPEND_PRIMARY_LABEL` | `primary house` | Label used in hold messages |
| `CI_SPEND_NIGHT_RE` | `^ci-proof-(practice(-(there\|new\d+))?\|plain\|drills\|app)$` | Regex matching scheduled-night box names |
| `CI_SPEND_CHECK_NAME` | `ci-pr-1` | Exact name of the trunk/PR check box |
| `CI_SPEND_DELETE_PURPOSE_RE` | `^(dev-sandbox\|ci-burst\|ci-box)$` | Regex of `labels.purpose` safe to delete on stop |
| `CI_SPEND_SECONDARY_PREFIX` | `siso-` | Prefix for secondary-house boxes and saved images |
| `CI_SPEND_DAY_LIMIT` | *(unset)* | Optional numeric override for fire drills |

## Cost Model (GBP)

- **VM compute:** `t2d` and `n2-highmem` Spot/full per-core-hour rates (`PRICING.SPOT_T2D`, `PRICING.SPOT_N2_HIGHMEM`, `PRICING.FULL_T2D`); unknown machine types fall back high (`SPOT_OTHER = 0.03`, `FULL_PRICE = 0.06` per core-hour; unknown core count defaults to 16).
- **Box overhead:** `BOX_EXTRA = 0.013` / box-hour (60 GB disk + gateway share).
- **NAT traffic:** `GB = 0.036` / GB both ways (`sent + received`). If the meter cannot be read for more than 30 minutes, `BLIND_HOUR = 0.8` / hour is added conservatively.
- **Standing daily cost:** `STANDING_DAY = 0.25` / UTC day present in `state.days` (saved images + gateway addresses).
- **Non-VM services:** Cloud Run CPU (`0.0000144` / core-s) and memory (`0.0000016` / GiB-s), Cloud Build (`0.052` / min), Cloud Logging (`0.4` / GB after the first `50` GB/month).
- **Secondary share:** `siso-*` boxes track compute + per-instance NAT (`sisoNetMax`, 50% network limiter) + saved image storage (`IMAGE_GB_DAY`).

## Lock & Unlock Behavior

- **Fail-closed staleness:** `mayStart()` denies new boxes if state has never been counted or is older than `STALE_MS` (15 minutes).
- **Daily lock (`kind: 'day'`):** Auto-unlocks at the next UTC midnight (`was.day !== today`).
- **Window lock (`kind: 'window'`):** Applies only while `now` is inside `[window.from, window.until)`. Spend inside the window is credited via `allowed()` so it is not double-counted against that UTC day after the window ends.
- **Permanent locks (`kind: 'total'` and `kind: 'date'`):** Stay locked across UTC midnight until a human deletes `stopped` from the state file (and re-enables Cloud Run if disabled).
- **Per-machine deny (`state.deny[name]`):** Blocks a single machine name until removed.
- **Daily slice holds (`HOLD`):** Reserves budget for scheduled nights (`07:30`–`15:00` UTC) and the trunk check box, with `HOLD.again` (`0.2` GBP) hysteresis so a stopped kind does not flap back on.
- **Stop plan (`plan()`):** Throwaway boxes matching `DELETE_PURPOSE_RE` are deleted; all other running machines are only stopped.

## Tests

```bash
node --test fleet/bin/tests/test_spend_guard.mjs
```
