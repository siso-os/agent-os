#!/usr/bin/env node
// Pure, fail-closed 70% BYOK utilization ceiling & daily/monthly token/USD cap governor.
// Enforces ISOLATED_HOUSE tenant isolation with zero failover to shared pools.
import { readFileSync } from 'node:fs';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';

export const BYOK_HARD_CAP_PCT = 70;
export const ISOLATION_MODE = 'ISOLATED_HOUSE';
export const DECISIONS = Object.freeze({
  ALLOW: 'ALLOW',
  THROTTLE: 'THROTTLE',
  BLOCK_402: 'BLOCK_402',
});

const HOUSE_SLUG_RE = /^[a-z0-9][a-z0-9-]{0,62}$/;

function isFiniteNonNeg(v) {
  return typeof v === 'number' && Number.isFinite(v) && v >= 0;
}

function isPlainObject(v) {
  return Boolean(v) && typeof v === 'object' && !Array.isArray(v);
}

function buildResult({
  decision,
  allowed,
  httpStatus,
  reason,
  house = null,
  usedPct = null,
  capPct = BYOK_HARD_CAP_PCT,
  spendUsd = null,
  capUsd = null,
  metrics = {},
}) {
  return Object.freeze({
    decision,
    allowed,
    httpStatus,
    reason,
    house,
    isolationMode: ISOLATION_MODE,
    crossHouseFailover: false,
    crossHouseFailoverCount: 0,
    failoverPools: Object.freeze([]),
    usedPct,
    capPct,
    spendUsd,
    capUsd,
    ...metrics,
  });
}

function block402(reason, extra = {}) {
  return buildResult({
    decision: DECISIONS.BLOCK_402,
    allowed: false,
    httpStatus: 402,
    reason,
    ...extra,
  });
}

/**
 * Evaluate BYOK budget utilization, USD spend caps, token caps, and house isolation.
 * Fail-closed on malformed inputs, capPct > 70, isolation mode drift, house mismatch,
 * or any attempted shared-pool failover.
 *
 * Returns one of: ALLOW | THROTTLE | BLOCK_402
 */
export function checkByokBudget(input) {
  if (!isPlainObject(input)) {
    return block402('invalid-budget-input');
  }

  const {
    usedPct,
    capPct = BYOK_HARD_CAP_PCT,
    throttlePct,
    spendUsd,
    capUsd,
    throttleUsd,
    dailySpendUsd,
    dailyCapUsd,
    monthlySpendUsd,
    monthlyCapUsd,
    dailyTokens,
    dailyTokenCap,
    monthlyTokens,
    monthlyTokenCap,
    isolationMode = ISOLATION_MODE,
    house,
    expectedHouse,
    allowSharedFailover = false,
    fallbackPool = null,
  } = input;

  // 1. Hard isolation invariants — never allow shared-pool failover or non-isolated mode.
  if (isolationMode !== ISOLATION_MODE) {
    return block402('isolation-mode-violation', { house: typeof house === 'string' ? house : null });
  }
  if (allowSharedFailover === true || (fallbackPool !== null && fallbackPool !== undefined && fallbackPool !== '')) {
    return block402('shared-pool-failover-forbidden', { house: typeof house === 'string' ? house : null });
  }

  // 2. House slug enforcement when bound or supplied.
  if (expectedHouse !== undefined) {
    if (typeof expectedHouse !== 'string' || !HOUSE_SLUG_RE.test(expectedHouse)) {
      return block402('invalid-expected-house');
    }
    if (typeof house !== 'string' || !HOUSE_SLUG_RE.test(house) || house !== expectedHouse) {
      return block402('isolated-house-mismatch', { house: typeof house === 'string' ? house : null });
    }
  } else if (house !== undefined && (typeof house !== 'string' || !HOUSE_SLUG_RE.test(house))) {
    return block402('invalid-house-slug');
  }

  const cleanHouse = house ?? null;

  // 3. Validate 70% hard utilization ceiling (cannot be configured above 70%).
  if (!isFiniteNonNeg(usedPct) || !isFiniteNonNeg(capPct) || capPct === 0) {
    return block402('invalid-utilization-input', { house: cleanHouse });
  }
  if (capPct > BYOK_HARD_CAP_PCT) {
    return block402('cap-exceeds-70pct-ceiling', { house: cleanHouse, usedPct, capPct });
  }
  if (throttlePct !== undefined && (!isFiniteNonNeg(throttlePct) || throttlePct > capPct)) {
    return block402('invalid-throttle-pct', { house: cleanHouse, usedPct, capPct });
  }

  // 4. Validate optional USD & token caps fail-closed.
  const capPairs = [
    ['spend-cap-reached', spendUsd, capUsd],
    ['daily-spend-cap-reached', dailySpendUsd, dailyCapUsd],
    ['monthly-spend-cap-reached', monthlySpendUsd, monthlyCapUsd],
    ['daily-token-cap-reached', dailyTokens, dailyTokenCap],
    ['monthly-token-cap-reached', monthlyTokens, monthlyTokenCap],
  ];

  for (const [, actual, cap] of capPairs) {
    const hasActual = actual !== undefined;
    const hasCap = cap !== undefined;
    if (hasActual !== hasCap) {
      return block402('incomplete-cap-pair', { house: cleanHouse, usedPct, capPct });
    }
    if (hasActual && (!isFiniteNonNeg(actual) || !isFiniteNonNeg(cap) || cap === 0)) {
      return block402('invalid-cap-value', { house: cleanHouse, usedPct, capPct });
    }
  }

  if (throttleUsd !== undefined) {
    if (!isFiniteNonNeg(throttleUsd) || capUsd === undefined || throttleUsd > capUsd) {
      return block402('invalid-throttle-usd', { house: cleanHouse, usedPct, capPct });
    }
  }

  const baseMeta = {
    house: cleanHouse,
    usedPct,
    capPct,
    spendUsd: spendUsd ?? null,
    capUsd: capUsd ?? null,
    metrics: {
      remainingPct: Math.max(0, Number((capPct - usedPct).toFixed(4))),
      ...(capUsd !== undefined ? { remainingUsd: Math.max(0, Number((capUsd - spendUsd).toFixed(6))) } : {}),
    },
  };

  // 5. Hard cutoffs -> BLOCK_402 (zero failover to shared pools).
  if (usedPct >= capPct) {
    return block402('byok-utilization-cap-reached', baseMeta);
  }
  for (const [reason, actual, cap] of capPairs) {
    if (actual !== undefined && actual >= cap) {
      return block402(reason, baseMeta);
    }
  }

  // 6. Optional soft throttle band below hard cap -> THROTTLE.
  if (throttlePct !== undefined && usedPct >= throttlePct) {
    return buildResult({
      decision: DECISIONS.THROTTLE,
      allowed: true,
      httpStatus: 429,
      reason: 'byok-utilization-throttle',
      ...baseMeta,
    });
  }
  if (throttleUsd !== undefined && spendUsd !== undefined && spendUsd >= throttleUsd) {
    return buildResult({
      decision: DECISIONS.THROTTLE,
      allowed: true,
      httpStatus: 429,
      reason: 'byok-spend-throttle',
      ...baseMeta,
    });
  }

  // 7. Within safe bounds -> ALLOW.
  return buildResult({
    decision: DECISIONS.ALLOW,
    allowed: true,
    httpStatus: 200,
    reason: 'within-byok-budget',
    ...baseMeta,
  });
}

/**
 * Bind a governor permanently to a single sovereign client house.
 */
export function createHouseGovernor({
  house,
  capPct = BYOK_HARD_CAP_PCT,
  throttlePct,
  capUsd,
  dailyCapUsd,
  monthlyCapUsd,
  dailyTokenCap,
  monthlyTokenCap,
} = {}) {
  if (typeof house !== 'string' || !HOUSE_SLUG_RE.test(house)) {
    throw new Error('createHouseGovernor requires a valid lowercase house slug');
  }
  if (!isFiniteNonNeg(capPct) || capPct === 0 || capPct > BYOK_HARD_CAP_PCT) {
    throw new Error(`capPct must be in (0, ${BYOK_HARD_CAP_PCT}]`);
  }
  return Object.freeze({
    house,
    isolationMode: ISOLATION_MODE,
    capPct,
    evaluate(sample) {
      if (!isPlainObject(sample)) {
        return block402('invalid-budget-input', { house });
      }
      const next = {
        ...sample,
        expectedHouse: house,
        capPct: sample.capPct ?? capPct,
        ...(throttlePct !== undefined && sample.throttlePct === undefined ? { throttlePct } : {}),
        ...(capUsd !== undefined && sample.capUsd === undefined && sample.spendUsd !== undefined ? { capUsd } : {}),
        ...(dailyCapUsd !== undefined && sample.dailyCapUsd === undefined && sample.dailySpendUsd !== undefined ? { dailyCapUsd } : {}),
        ...(monthlyCapUsd !== undefined && sample.monthlyCapUsd === undefined && sample.monthlySpendUsd !== undefined ? { monthlyCapUsd } : {}),
        ...(dailyTokenCap !== undefined && sample.dailyTokenCap === undefined && sample.dailyTokens !== undefined ? { dailyTokenCap } : {}),
        ...(monthlyTokenCap !== undefined && sample.monthlyTokenCap === undefined && sample.monthlyTokens !== undefined ? { monthlyTokenCap } : {}),
      };
      return checkByokBudget(next);
    },
  });
}

/** Where the client box's meter writes current usage: one JSON object in the shape checkByokBudget() takes. */
export function usageFile(env = process.env) {
  return env.CLIENT_BYOK_USAGE_FILE || join(env.CLIENT_AGENT_STATE_HOME || join(homedir(), '.client-agent'), 'byok-usage.json');
}

/**
 * PreToolUse gate for every host. Usage that is missing, unreadable, for another house or at the cap denies the call:
 * a cap that opens when its meter is deleted is no cap.
 */
function runHook(argv) {
  let antigravity = false;
  try { antigravity = Boolean(JSON.parse(readFileSync(0, 'utf8'))?.toolCall); } catch { /* the cap holds whatever the payload */ }
  const at = argv.indexOf('--house');
  const file = usageFile();
  let result;
  try {
    const usage = JSON.parse(readFileSync(file, 'utf8'));
    result = checkByokBudget(isPlainObject(usage) ? { ...usage, expectedHouse: at < 0 ? '' : argv[at + 1] } : usage);
  } catch {
    result = block402('usage-unreadable');
  }
  if (result.allowed) return 0;
  const used = result.usedPct === null ? '' : ` (${result.usedPct}% used, cap ${result.capPct}%)`;
  const reason = `BYOK governor: ${result.reason}${used}. No tool runs until ${file} shows usage under the cap.`;
  process.stdout.write(JSON.stringify(antigravity ? { decision: 'deny', reason } : {
    hookSpecificOutput: { hookEventName: 'PreToolUse', permissionDecision: 'deny', permissionDecisionReason: reason },
  }));
  return 0;
}

function runCli(argv = process.argv.slice(2)) {
  if (argv.includes('--hook')) return runHook(argv);
  if (argv.includes('-h') || argv.includes('--help')) {
    process.stdout.write(
      'usage: byok-governor.mjs [json]\n' +
      '       byok-governor.mjs < budget.json\n' +
      '       byok-governor.mjs --hook --house <slug>   (PreToolUse gate; reads the usage file)\n\n' +
      'Evaluates BYOK utilization (<=70% ceiling), USD/token caps, and ISOLATED_HOUSE isolation.\n' +
      'Exit codes: 0=ALLOW, 3=THROTTLE, 2=BLOCK_402.\n'
    );
    return 0;
  }
  try {
    const raw = argv[0] ?? readFileSync(0, 'utf8');
    const parsed = JSON.parse(raw);
    const result = checkByokBudget(parsed);
    process.stdout.write(`${JSON.stringify(result)}\n`);
    if (result.decision === DECISIONS.ALLOW) return 0;
    if (result.decision === DECISIONS.THROTTLE) return 3;
    return 2;
  } catch {
    const result = block402('invalid-budget-input');
    process.stdout.write(`${JSON.stringify(result)}\n`);
    return 2;
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  process.exitCode = runCli();
}
