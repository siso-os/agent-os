import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { test } from 'node:test';

import {
  HOLD,
  LIMITS,
  PRICING,
  STALE_MS,
  allowed,
  count,
  held,
  isSiso,
  kind,
  mayStart,
  others,
  perDay,
  plan,
  rate,
  sisoNetSpent,
  sisoSpent,
  spent,
  stretches,
  verdict,
} from '../spend-guard.mjs';

const CLI = resolve(import.meta.dirname, '..', 'spend-guard.mjs');
const HOUR = 3600_000;
const DAY = 24 * HOUR;
const t = iso => Date.parse(iso);

function tempState(ctx, data) {
  const dir = mkdtempSync(join(tmpdir(), 'spend-guard-test-'));
  ctx.after(() => rmSync(dir, { recursive: true, force: true }));
  const file = join(dir, 'spend.json');
  if (data !== undefined) writeFileSync(file, JSON.stringify(data));
  return { dir, file };
}

function runCli(args, env = {}) {
  return spawnSync(process.execPath, [CLI, ...args], {
    encoding: 'utf8',
    env: { PATH: process.env.PATH, ...env },
    timeout: 15_000,
  });
}

test('rate calculates Spot, Full, Highmem, and conservative fallback hourly GBP rates', () => {
  assert.ok(Math.abs(rate({ type: 't2d-standard-8', zone: 'europe-southwest1-a', spot: true }) - (0.045 + PRICING.BOX_EXTRA)) < 1e-12);
  assert.ok(Math.abs(rate({ type: 't2d-standard-8', zone: 'europe-west8-b', spot: true }) - (0.055 + PRICING.BOX_EXTRA)) < 1e-12);
  assert.ok(Math.abs(rate({ type: 'n2-highmem-4', zone: 'europe-west8-a', spot: true }) - (0.055 + PRICING.BOX_EXTRA)) < 1e-12);
  assert.ok(Math.abs(rate({ type: 't2d-standard-8', zone: 'europe-west8-a', spot: false }) - (8 * 0.042 + PRICING.BOX_EXTRA)) < 1e-12);
  // Unknown machine type defaults to 16 cores at conservative price
  assert.ok(Math.abs(rate({ type: 'custom-unknown', zone: 'us-central1-a', spot: true }) - (16 * PRICING.SPOT_OTHER + PRICING.BOX_EXTRA)) < 1e-12);
  assert.ok(Math.abs(rate({ type: 'custom-unknown', zone: 'us-central1-a', spot: false }) - (16 * PRICING.FULL_PRICE + PRICING.BOX_EXTRA)) < 1e-12);
});

test('stretches and perDay split intervals cleanly across UTC midnight and handle unclosed starts', () => {
  const ops = [
    { targetLink: 'projects/p/zones/z/instances/a', targetId: '1', operationType: 'insert', startTime: '2026-12-26T23:00:00Z' },
    { targetLink: 'projects/p/zones/z/instances/a', targetId: '1', operationType: 'delete', endTime: '2026-12-27T01:00:00Z' },
    // Unclosed start for a live box charges through `now`
    { targetLink: 'projects/p/zones/z/instances/b', targetId: '2', operationType: 'start', startTime: '2026-12-27T00:00:00Z' },
    // Failed operation is ignored
    { targetLink: 'projects/p/zones/z/instances/c', targetId: '3', operationType: 'insert', startTime: '2026-12-27T00:00:00Z', error: { errors: [] } },
  ];
  const live = [{ id: '2', status: 'RUNNING' }];
  const now = t('2026-12-27T02:00:00Z');
  const spans = stretches(ops, live, {}, now);
  assert.equal(spans.length, 2);
  const seen = {
    '1': { type: 't2d-standard-8', zone: 'europe-southwest1-a', spot: true },
    '2': { type: 'n2-highmem-4', zone: 'europe-west8-a', spot: true },
  };
  const days = perDay(spans, seen);
  const r1 = rate(seen['1']);
  const r2 = rate(seen['2']);
  assert.ok(Math.abs(days['2026-12-26'] - r1) < 1e-9);
  assert.ok(Math.abs(days['2026-12-27'] - (r1 + 2 * r2)) < 1e-9);
});

test('NAT traffic, standing day cost, blind-hour penalty, and Cloud Run/Logs/Builds math add up exactly', () => {
  const now = t('2026-12-26T12:00:00Z');
  const used = {
    '2026-12-25': { cpu: 1000, memory: 2000, logs: 40, builds: 10 },
    '2026-12-26': { cpu: 0, memory: 0, logs: 30, builds: 0 }, // monthly cumulative 70 GB -> 20 GB billable
  };
  const o = others(used);
  assert.ok(Math.abs(o['2026-12-25'] - (1000 * PRICING.RUN.cpu + 2000 * PRICING.RUN.memory + 10 * PRICING.BUILD_MIN)) < 1e-12);
  assert.ok(Math.abs(o['2026-12-26'] - (20 * PRICING.LOG_GB)) < 1e-12);

  const state = count({ days: {}, seen: {} }, [], [], now, LIMITS, { '2026-12-26': 100 }, used, {}, 0);
  assert.ok(Math.abs(state.net['2026-12-26'] - 100 * PRICING.GB) < 1e-12);
  const expectedTotal = PRICING.STANDING_DAY + state.net['2026-12-26'] + o['2026-12-25'] + o['2026-12-26'];
  assert.ok(Math.abs(spent(state, now) - expectedTotal) < 1e-12);

  // Unreadable NAT meter for > 30 min adds BLIND_HOUR penalty
  const blindLater = now + 2 * HOUR;
  assert.ok(Math.abs(spent(state, blindLater) - (expectedTotal + 2 * PRICING.BLIND_HOUR)) < 1e-12);
});

test('daily cap calculation honors day overrides and window allowance without double-counting', () => {
  const limits = {
    total: 100,
    day: 5,
    days: { '2026-12-24': 10 },
    lastDay: '2027-03-20',
    window: { from: '2026-12-22T18:00:00Z', until: '2026-12-23T18:00:00Z', stop: 21 },
  };
  // Normal day hits GBP 5 cap
  assert.equal(verdict({ days: { '2026-12-26': 4.99 } }, t('2026-12-26T10:00:00Z'), limits), null);
  assert.equal(verdict({ days: { '2026-12-26': 5.01 } }, t('2026-12-26T10:00:00Z'), limits)?.kind, 'day');
  // Override day allows GBP 9.50 and stops at 10.00
  assert.equal(verdict({ days: { '2026-12-24': 9.5 } }, t('2026-12-24T10:00:00Z'), limits), null);
  assert.equal(verdict({ days: { '2026-12-24': 10.0 } }, t('2026-12-24T10:00:00Z'), limits)?.kind, 'day');

  // Inside window: day cap is replaced by window cap; post-window subtracts allowed()
  const inside = { days: { '2026-12-23': 12 }, windowBase: 0, windowDay: { day: '2026-12-23', from: 0, to: 12 } };
  assert.equal(verdict(inside, t('2026-12-23T12:00:00Z'), limits), null);
  assert.equal(allowed(inside, '2026-12-23'), 12);
  // After window closes, GBP 12 spent inside window does not block GBP 3 spent after it
  assert.equal(verdict({ ...inside, days: { '2026-12-23': 15 } }, t('2026-12-23T19:00:00Z'), limits), null);
  // GBP 5 spent after window closes triggers the day lock
  assert.equal(verdict({ ...inside, days: { '2026-12-23': 17 } }, t('2026-12-23T19:00:00Z'), limits)?.kind, 'day');
  // Window stop triggers at window.stop
  assert.equal(verdict({ days: { '2026-12-23': 21 }, windowBase: 0 }, t('2026-12-23T12:00:00Z'), limits)?.kind, 'window');
});

test('lock and unlock behavior: day/window auto-lift, total/date persist until cleared, staleness fails closed', () => {
  const limits = {
    total: 44,
    day: 5,
    days: {},
    lastDay: '2027-03-20',
    window: { from: '2026-12-22T18:00:00Z', until: '2026-12-23T18:00:00Z', stop: 21 },
  };
  const dayLock = verdict({ days: { '2026-12-26': 5.1 } }, t('2026-12-26T15:00:00Z'), limits);
  assert.equal(dayLock?.kind, 'day');
  // Same UTC day stays locked
  assert.equal(verdict({ days: { '2026-12-26': 5.1 }, stopped: dayLock }, t('2026-12-26T23:59:00Z'), limits)?.kind, 'day');
  // Next UTC day unlocks automatically
  assert.equal(verdict({ days: { '2026-12-26': 5.1 }, stopped: dayLock }, t('2026-12-27T00:00:00Z'), limits), null);

  // Window lock auto-lifts when window ends (with windowDay crediting what the window already allowed)
  const winLock = verdict({ days: { '2026-12-23': 22 }, windowBase: 0 }, t('2026-12-23T17:00:00Z'), limits);
  assert.equal(winLock?.kind, 'window');
  assert.equal(
    verdict({ days: { '2026-12-23': 22 }, windowBase: 0, windowDay: { day: '2026-12-23', from: 0, to: 22 }, stopped: winLock }, t('2026-12-23T18:00:00Z'), limits),
    null,
  );

  // Total lock persists across midnight until operator removes `stopped`
  const totalLock = verdict({ days: { '2026-12-26': 45 } }, t('2026-12-26T12:00:00Z'), limits);
  assert.equal(totalLock?.kind, 'total');
  assert.equal(verdict({ days: { '2026-12-26': 1 }, stopped: totalLock }, t('2026-12-27T12:00:00Z'), limits)?.kind, 'total');
  assert.equal(verdict({ days: { '2026-12-26': 1 } }, t('2026-12-27T12:00:00Z'), limits), null);

  // Date lock persists until lastDay is raised and `stopped` cleared
  const dateLock = verdict({ days: {} }, t('2027-03-20T00:00:00Z'), limits);
  assert.equal(dateLock?.kind, 'date');
  assert.equal(verdict({ days: {}, stopped: dateLock }, t('2027-03-19T12:00:00Z'), limits)?.kind, 'date');

  // mayStart checks: never counted, stale, stopped, deny, secondary cap
  const now = t('2026-12-26T12:00:00Z');
  assert.match(mayStart(null, now), /never been counted/);
  assert.match(mayStart({ at: now - STALE_MS - 1 }, now), /minutes ago/);
  assert.match(mayStart({ at: now, stopped: dayLock }, now), /midnight UTC/);
  assert.match(mayStart({ at: now, deny: { 'box-x': 'manual hold' } }, now, 'box-x'), /manual hold/);
  assert.equal(mayStart({ at: now, deny: { 'box-x': 'manual hold' } }, now, 'box-y'), null);
  assert.match(mayStart({ at: now, held: { siso: 'secondary cap hit' } }, now, 'siso-ci-1'), /secondary cap hit/);
  assert.equal(mayStart({ at: now, held: { siso: 'secondary cap hit' } }, now, 'other-box'), null);
});

test('held enforces primary slice reservations with hysteresis and secondary NAT cap', () => {
  const limits = { ...LIMITS, total: 100, day: 5, days: {}, siso: 10, sisoNetMax: 7, sisoFrom: '2026-12-25T12:00:00Z' };
  // At 08:00 UTC: nights=1.5, check=min(1, 0.12*16)=1.0 -> other stops at 5 - 2.5 = 2.5
  const h1 = held({ days: { '2026-12-26': 2.5 } }, t('2026-12-26T08:00:00Z'), limits);
  assert.ok(h1.other);
  assert.equal(h1.check, undefined);
  // Hysteresis: once stopped, needs HOLD.again headroom before lifting
  const h2 = held({ at: t('2026-12-26T08:00:00Z'), held: { other: 'held' }, days: { '2026-12-26': 2.5 - HOLD.again + 0.01 } }, t('2026-12-26T08:01:00Z'), limits);
  assert.ok(h2.other);

  // Secondary NAT cap triggers even below secondary total cap
  const netState = { days: { '2026-12-26': 0.5 }, siso: { '2026-12-26': 1.0 }, sisoNet: { '2026-12-26': 7.1 }, sisoImage: {} };
  assert.equal(sisoNetSpent(netState, t('2026-12-26T09:00:00Z')), 7.1);
  assert.ok(Math.abs(sisoSpent(netState, t('2026-12-26T09:00:00Z')) - 8.1) < 1e-12);
  const hNet = held(netState, t('2026-12-26T09:00:00Z'), limits);
  assert.match(hNet.siso, /50% network limiter/);
});

test('kind, isSiso, and plan classify boxes safely and delete only throwaway test boxes', () => {
  assert.equal(isSiso('siso-ci-1'), true);
  assert.equal(isSiso('ci-pr-1'), false);
  assert.equal(kind('ci-proof-plain', 'proj-a', { project: 'proj-a' }), 'night');
  assert.equal(kind('ci-pr-1', 'proj-a', { project: 'proj-a' }), 'check');
  assert.equal(kind('ci-proof-plain', 'proj-b', { project: 'proj-a' }), 'other');

  const actions = plan([
    { name: 'ephemeral-1', zone: 'zones/europe-west8-a', status: 'RUNNING', labels: { purpose: 'ci-box' }, project: 'p1' },
    { name: 'stateful-1', zone: 'zones/europe-west8-a', status: 'RUNNING', labels: { purpose: 'db' }, project: 'p1' },
    { name: 'already-off', zone: 'zones/europe-west8-a', status: 'TERMINATED', labels: {}, project: 'p1' },
  ]);
  assert.deepEqual(actions, [
    { act: 'delete', name: 'ephemeral-1', zone: 'europe-west8-a', project: 'p1' },
    { act: 'stop', name: 'stateful-1', zone: 'europe-west8-a', project: 'p1' },
  ]);
});

test('CLI check exits 0 when fresh and under cap, 3 when stale or locked, and 2 on missing project/bad mode', ctx => {
  const now = Date.now();
  const fresh = tempState(ctx, { at: now, days: {}, seen: {}, held: {} });
  assert.equal(runCli(['check'], { CI_SPEND_STATE: fresh.file }).status, 0);
  const parsed = JSON.parse(runCli(['status'], { CI_SPEND_STATE: fresh.file }).stdout);
  assert.equal(parsed.at, now);

  const stale = tempState(ctx, { at: now - STALE_MS - 60_000, days: {}, seen: {} });
  const rStale = runCli(['check'], { CI_SPEND_STATE: stale.file });
  assert.equal(rStale.status, 3);
  assert.match(rStale.stderr, /no new box/);

  const missing = tempState(ctx);
  assert.equal(runCli(['check'], { CI_SPEND_STATE: missing.file }).status, 3);
  assert.equal(runCli(['nights', 'ci-proof-plain', 'random-box']).stdout.trim(), 'ci-proof-plain');
  assert.equal(runCli(['bogus']).status, 2);
  assert.equal(runCli(['look']).status, 2);
  assert.equal(runCli(['check', '--remote']).status, 2);
  const badRegex = runCli(['check'], { CI_SPEND_NIGHT_RE: '[invalid' });
  assert.notEqual(badRegex.status, 0);
  assert.match(badRegex.stderr, /invalid regex in CI_SPEND_NIGHT_RE/);
  assert.ok(DAY === 24 * HOUR);
});
