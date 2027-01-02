import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { chmodSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { test } from 'node:test';

import {
  buildClickPointExpr,
  buildEnabledExpr,
  buildPhoneProbePlan,
  buildStorageSeedScript,
  buildVisibleExpr,
  buildWireRecorderScript,
  createCdpWireSummary,
  evaluateDeviceReadiness,
  formatTelemetryReport,
  parseAdbBattery,
  parseAdbScreenState,
  parseAdbThermal,
  parseTelemetryBundle,
  resolveThermalThreshold,
} from '../siso-phone-harness.mjs';

const ADB_SH = resolve(import.meta.dirname, '..', 'adb-phone.sh');
const HARNESS = resolve(import.meta.dirname, '..', 'siso-phone-harness.mjs');

const BATTERY_HEALTHY = `Current Battery Service state:
  AC powered: false
  USB powered: true
  Wireless powered: false
  Dock powered: false
  Max charging current: 500000
  status: 2
  health: 2
  present: true
  level: 85
  scale: 100
  voltage: 4230
  temperature: 298
  technology: Li-ion`;

const BATTERY_LOW_DISCHARGING = `Current Battery Service state:
  AC powered: false
  USB powered: false
  Wireless powered: false
  status: 3
  health: 2
  present: true
  level: 19
  scale: 100
  voltage: 3690
  temperature: 342
  technology: Li-ion`;

const THERMAL_NORMAL = `IsStatusOverride: false
ThermalEventListeners:
  callbacks: 1
Thermal Status: 0
Cached temperatures:
  Temperature{mValue=60.0, mType=0, mName=cached-old, mStatus=3}
HAL Ready: true
Current temperatures from HAL:
  Temperature{mValue=33.4, mType=0, mName=cpu-0, mStatus=0}
  Temperature{mValue=29.8, mType=2, mName=battery, mStatus=0}`;

const THERMAL_MODERATE = `IsStatusOverride: false
Thermal Status: 2
HAL Ready: true
Current temperatures from HAL:
  Temperature{mValue=45.6, mType=3, mName=skin, mStatus=2}
  Temperature{mValue=39.1, mType=2, mName=battery, mStatus=1}`;

const POWER_AWAKE = `Power Manager State:
  mWakefulness=Awake
  mSettingBatterySaverEnabled=false
  Display Power: state=ON`;

const POWER_ASLEEP_SAVER = `Power Manager State:
  mWakefulness=Asleep
  mSettingBatterySaverEnabled=true
  Display Power: state=OFF`;

function makeTempDir(ctx) {
  const dir = mkdtempSync(join(tmpdir(), 'phone-harness-test-'));
  ctx.after(() => rmSync(dir, { recursive: true, force: true }));
  return dir;
}

function makeFakeAdb(dir, { state = 'device', startStatus = 'Status: ok', telemetry = '' } = {}) {
  const logFile = join(dir, 'adb-calls.log');
  const scriptPath = join(dir, 'adb');
  const batteryText = telemetry || BATTERY_HEALTHY;
  const code = `#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >> ${JSON.stringify(logFile)}
args=("$@")
# Strip optional transport selector (-d or -s <id>)
if [[ \${args[0]:-} == "-d" ]]; then
  args=("\${args[@]:1}")
elif [[ \${args[0]:-} == "-s" ]]; then
  args=("\${args[@]:2}")
fi
case "\${args[0]:-}" in
  connect)
    printf 'connected to %s\\n' "\${args[1]:-}"
    ;;
  get-state)
    printf '%s\\n' ${JSON.stringify(state)}
    ;;
  reverse)
    printf 'ok\\n'
    ;;
  shell)
    shift_cmd="\${args[*]:1}"
    case "$shift_cmd" in
      "getprop ro.product.model") printf 'Reference Phone\\n' ;;
      "getprop ro.product.manufacturer") printf 'ExampleCorp\\n' ;;
      "getprop ro.build.version.release") printf '14\\n' ;;
      "getprop ro.build.version.sdk") printf '34\\n' ;;
      "dumpsys battery") cat <<'__BAT__'
${batteryText}
__BAT__
        ;;
      "dumpsys thermalservice") cat <<'__THM__'
${THERMAL_NORMAL}
__THM__
        ;;
      "dumpsys power") cat <<'__PWR__'
${POWER_AWAKE}
__PWR__
        ;;
      "settings get global low_power") printf '0\\n' ;;
      am\\ start*)
        printf '%s\\n' ${JSON.stringify(startStatus)}
        ;;
      *)
        exit 0
        ;;
    esac
    ;;
esac
`;
  writeFileSync(scriptPath, code, 'utf8');
  chmodSync(scriptPath, 0o755);
  return { binDir: dir, logFile };
}

function makeHealthyBundle() {
  return [
    '=== props ===',
    'model=Reference Phone',
    'manufacturer=ExampleCorp',
    'android_version=14',
    'sdk_int=34',
    '=== battery ===',
    BATTERY_HEALTHY,
    '=== thermal ===',
    THERMAL_NORMAL,
    '=== power ===',
    POWER_AWAKE,
    '=== battery_saver ===',
    'low_power=0',
  ].join('\n');
}

function makeEmptyBinDir(ctx) {
  const dir = makeTempDir(ctx);
  // Expose bash/env only (no adb) so scripts execute and hit the fail-closed adb check.
  for (const bin of ['bash', 'env']) {
    const found = spawnSync('which', [bin], { encoding: 'utf8' }).stdout.trim();
    if (found) symlinkSync(found, join(dir, bin));
  }
  return dir;
}

test('adb-phone.sh passes bash -n syntax check and --help works with no phone attached', () => {
  const syntax = spawnSync('bash', ['-n', ADB_SH], { encoding: 'utf8' });
  assert.equal(syntax.status, 0, syntax.stderr);

  const help = spawnSync('bash', [ADB_SH, '--help'], { encoding: 'utf8' });
  assert.equal(help.status, 0, help.stderr);
  assert.match(help.stdout, /--check/);
  assert.match(help.stdout, /--reverse PORT/);
  assert.match(help.stdout, /--open URL/);
  assert.match(help.stdout, /--wake/);
  assert.match(help.stdout, /--telemetry/);
});

test('adb-phone.sh fails closed when adb is missing from PATH', (ctx) => {
  const emptyDir = makeEmptyBinDir(ctx);
  for (const args of [['--check'], ['--wake'], ['--telemetry'], ['--reverse', '8080'], ['--open', 'https://app.example.com/']]) {
    const res = spawnSync('bash', [ADB_SH, ...args], {
      encoding: 'utf8',
      env: { PATH: emptyDir, LC_ALL: 'C' },
    });
    assert.notEqual(res.status, 0, `expected failure for ${args.join(' ')}`);
    assert.match(res.stderr, /adb binary not found/);
  }
});

test('adb-phone.sh validates transport state, ports, URLs, and redacts failed open URLs', (ctx) => {
  const dir = makeTempDir(ctx);
  const { binDir, logFile } = makeFakeAdb(dir, { state: 'device' });
  const env = { PATH: `${binDir}:${process.env.PATH}`, LC_ALL: 'C' };

  const check = spawnSync('bash', [ADB_SH, '--check'], { encoding: 'utf8', env });
  assert.equal(check.status, 0, check.stderr);
  assert.match(check.stdout, /ok model=Reference Phone android=14/);

  const rev = spawnSync('bash', [ADB_SH, '--reverse', '8080'], { encoding: 'utf8', env });
  assert.equal(rev.status, 0, rev.stderr);

  const badPort = spawnSync('bash', [ADB_SH, '--reverse', '99999'], { encoding: 'utf8', env });
  assert.equal(badPort.status, 2);

  const badUrl = spawnSync('bash', [ADB_SH, '--open', 'javascript:alert(1)'], { encoding: 'utf8', env });
  assert.equal(badUrl.status, 2);

  const credUrl = spawnSync('bash', [ADB_SH, '--open', 'https://user:pass@app.example.com/'], { encoding: 'utf8', env });
  assert.equal(credUrl.status, 2);

  const deniedOrigin = spawnSync(
    'bash',
    [ADB_SH, '--allow-origin', 'https://allowed.example.com', '--open', 'https://other.example.com/'],
    { encoding: 'utf8', env },
  );
  assert.equal(deniedOrigin.status, 2);

  const openOk = spawnSync(
    'bash',
    [ADB_SH, '--allow-origin', 'https://app.example.com', '--open', 'https://app.example.com/probe'],
    { encoding: 'utf8', env },
  );
  assert.equal(openOk.status, 0, openOk.stderr);

  const tcpOk = spawnSync('bash', [ADB_SH, '--tcp', '127.0.0.1:5555', '--check'], { encoding: 'utf8', env });
  assert.equal(tcpOk.status, 0, tcpOk.stderr);

  const badTcp = spawnSync('bash', [ADB_SH, '--tcp', 'not-a-host-port', '--check'], { encoding: 'utf8', env });
  assert.equal(badTcp.status, 2);

  const tel = spawnSync('bash', [ADB_SH, '--telemetry'], { encoding: 'utf8', env });
  assert.equal(tel.status, 0, tel.stderr);
  assert.match(tel.stdout, /=== props ===/);
  assert.match(tel.stdout, /=== battery ===/);
  assert.match(tel.stdout, /=== thermal ===/);
  assert.match(tel.stdout, /=== power ===/);
  assert.match(tel.stdout, /=== battery_saver ===/);

  const calls = readFileSync(logFile, 'utf8');
  assert.match(calls, /-d reverse tcp:8080 tcp:8080/);
  assert.match(calls, /connect 127\.0\.0\.1:5555/);

  // Unauthorized device fails closed.
  const unauthDir = makeTempDir(ctx);
  makeFakeAdb(unauthDir, { state: 'unauthorized' });
  const unauth = spawnSync('bash', [ADB_SH, '--check'], {
    encoding: 'utf8',
    env: { PATH: `${unauthDir}:${process.env.PATH}`, LC_ALL: 'C' },
  });
  assert.equal(unauth.status, 1);
  assert.match(unauth.stderr, /unauthorized/);

  // Failed browser open must not echo secret path token.
  const failDir = makeTempDir(ctx);
  makeFakeAdb(failDir, {
    state: 'device',
    startStatus: 'Error: Activity not started for https://app.example.com/secret-token-123',
  });
  const failOpen = spawnSync('bash', [ADB_SH, '--open', 'https://app.example.com/secret-token-123'], {
    encoding: 'utf8',
    env: { PATH: `${failDir}:${process.env.PATH}`, LC_ALL: 'C' },
  });
  assert.equal(failOpen.status, 1);
  assert.doesNotMatch(failOpen.stderr, /secret-token-123/);
});

test('parseAdbBattery parses real dumpsys battery fixtures and handles edge cases', () => {
  const healthy = parseAdbBattery(BATTERY_HEALTHY);
  assert.equal(healthy.ok, true);
  assert.equal(healthy.levelPct, 85);
  assert.equal(healthy.charging, true);
  assert.equal(healthy.usbPowered, true);
  assert.equal(healthy.temperatureC, 29.8);
  assert.equal(healthy.voltageMv, 4230);
  assert.equal(healthy.technology, 'Li-ion');

  const low = parseAdbBattery(BATTERY_LOW_DISCHARGING);
  assert.equal(low.ok, true);
  assert.equal(low.levelPct, 19);
  assert.equal(low.charging, false);
  assert.equal(low.temperatureC, 34.2);

  const scaled = parseAdbBattery('  level: 15\n  scale: 50\n  status: 3\n');
  assert.equal(scaled.levelPct, 30);

  const empty = parseAdbBattery('');
  assert.equal(empty.ok, false);
  assert.equal(empty.levelPct, null);

  const zeroScale = parseAdbBattery('  level: 50\n  scale: 0\n');
  assert.equal(zeroScale.ok, false);
  assert.equal(zeroScale.levelPct, null);
});

test('parseAdbThermal ignores cached temperatures and parses status codes accurately', () => {
  const normal = parseAdbThermal(THERMAL_NORMAL);
  assert.equal(normal.ok, true);
  assert.equal(normal.statusCode, 0);
  assert.equal(normal.statusName, 'none');
  assert.equal(normal.halReady, true);
  // Cached severe sensor (60.0 C) must not pollute current HAL readings.
  assert.equal(normal.sensorCount, 2);
  assert.equal(normal.maxTemperatureC, 33.4);

  const mod = parseAdbThermal(THERMAL_MODERATE);
  assert.equal(mod.ok, true);
  assert.equal(mod.statusCode, 2);
  assert.equal(mod.statusName, 'moderate');
  assert.equal(mod.maxTemperatureC, 45.6);

  const fallback = parseAdbThermal('mThermalStatus=3');
  assert.equal(fallback.ok, true);
  assert.equal(fallback.statusCode, 3);
  assert.equal(fallback.statusName, 'severe');

  const empty = parseAdbThermal('no thermal data');
  assert.equal(empty.ok, false);
  assert.equal(empty.statusName, 'unknown');

  assert.equal(resolveThermalThreshold('moderate'), 2);
  assert.equal(resolveThermalThreshold('3'), 3);
  assert.throws(() => resolveThermalThreshold('invalid'));
});

test('parseAdbScreenState and parseTelemetryBundle handle awake and battery-saver states', () => {
  const awake = parseAdbScreenState(POWER_AWAKE, 'low_power=0');
  assert.equal(awake.screenOn, true);
  assert.equal(awake.wakefulness, 'Awake');
  assert.equal(awake.displayState, 'ON');
  assert.equal(awake.lowPowerMode, false);

  const asleep = parseAdbScreenState(POWER_ASLEEP_SAVER, 'low_power=null');
  assert.equal(asleep.screenOn, false);
  assert.equal(asleep.displayState, 'OFF');
  assert.equal(asleep.lowPowerMode, true);

  const bundle = parseTelemetryBundle(makeHealthyBundle());
  assert.equal(bundle.device.model, 'Reference Phone');
  assert.equal(bundle.device.manufacturer, 'ExampleCorp');
  assert.equal(bundle.device.androidVersion, '14');
  assert.equal(bundle.device.sdkInt, 34);
  assert.equal(bundle.battery.levelPct, 85);
  assert.equal(bundle.thermal.statusCode, 0);
  assert.equal(bundle.screen.screenOn, true);
});

test('evaluateDeviceReadiness enforces battery, saver, thermal, screen, and missing-telemetry gates', () => {
  const base = parseTelemetryBundle(makeHealthyBundle());
  assert.equal(evaluateDeviceReadiness(base).ready, true);

  // Boundary: exactly 20% passes, 19.9% blocks.
  const at20 = { ...base, battery: { ...base.battery, levelPct: 20 } };
  assert.equal(evaluateDeviceReadiness(at20).ready, true);
  const below20 = { ...base, battery: { ...base.battery, levelPct: 19.9 } };
  const below20Res = evaluateDeviceReadiness(below20);
  assert.equal(below20Res.ready, false);
  assert.deepEqual(below20Res.blockers.map((b) => b.code), ['low_battery']);

  // Light thermal warns but stays ready; moderate and above block.
  const light = { ...base, thermal: { ...base.thermal, statusCode: 1, statusName: 'light' } };
  const lightRes = evaluateDeviceReadiness(light);
  assert.equal(lightRes.ready, true);
  assert.deepEqual(lightRes.warnings.map((w) => w.code), ['thermal_elevated']);

  const moderate = { ...base, thermal: { ...base.thermal, statusCode: 2, statusName: 'moderate' } };
  const modRes = evaluateDeviceReadiness(moderate);
  assert.equal(modRes.ready, false);
  assert.deepEqual(modRes.blockers.map((b) => b.code), ['thermal_throttling']);

  // Battery saver blocks by default, warns when allowed.
  const saver = { ...base, screen: { ...base.screen, lowPowerMode: true }, battery: { ...base.battery, batterySaver: true } };
  assert.deepEqual(evaluateDeviceReadiness(saver).blockers.map((b) => b.code), ['battery_saver']);
  const saverAllowed = evaluateDeviceReadiness(saver, { blockBatterySaver: false });
  assert.equal(saverAllowed.ready, true);
  assert.deepEqual(saverAllowed.warnings.map((w) => w.code), ['battery_saver']);

  // Screen awake gate when opted in.
  const asleep = { ...base, screen: { ...base.screen, screenOn: false, wakefulness: 'Asleep', displayState: 'OFF' } };
  assert.equal(evaluateDeviceReadiness(asleep).ready, true);
  assert.deepEqual(
    evaluateDeviceReadiness(asleep, { requireScreenAwake: true }).blockers.map((b) => b.code),
    ['screen_asleep'],
  );

  // Missing telemetry fails closed.
  const missing = evaluateDeviceReadiness({ battery: { ok: false }, thermal: { ok: false }, screen: { ok: false } });
  assert.equal(missing.ready, false);
  assert.deepEqual(
    missing.blockers.map((b) => b.code).sort(),
    ['battery_telemetry_missing', 'thermal_telemetry_missing'],
  );
});

test('CDP probe builder emits valid scripts and rejects unsafe URLs', () => {
  const plan = buildPhoneProbePlan({
    url: 'https://app.example.com/mobile',
    profile: 'ios-safari',
    wirePathPrefix: '/v1/',
    seedStorage: { onboarded: '1', prefs: { theme: 'dark' } },
    assertSelectors: ['[data-ready]'],
  });
  assert.equal(plan.profile.id, 'ios-safari');
  assert.equal(plan.commands.length, 5);
  assert.equal(plan.commands[0].method, 'Emulation.setDeviceMetricsOverride');
  assert.equal(plan.commands[4].method, 'Page.navigate');
  assert.equal(plan.assertions.length, 1);

  // Generated JS snippets parse cleanly.
  assert.doesNotThrow(() => new Function(buildWireRecorderScript('/v1/')));
  assert.doesNotThrow(() => new Function(buildStorageSeedScript({ k: 'v' })));
  assert.doesNotThrow(() => new Function(`return ${buildVisibleExpr('[data-x]')}`));
  assert.doesNotThrow(() => new Function(`return ${buildEnabledExpr('button')}`));
  assert.doesNotThrow(() => new Function(`return ${buildClickPointExpr('button.go')}`));

  assert.throws(() => buildPhoneProbePlan({ url: 'file:///etc/passwd' }));
  assert.throws(() => buildPhoneProbePlan({ url: 'javascript:alert(1)' }));
  assert.throws(() => buildPhoneProbePlan({ url: 'https://a:b@app.example.com/' }));
  assert.throws(() => buildPhoneProbePlan({ url: 'https://app.example.com/', profile: 'unknown' }));
  assert.throws(() => buildWireRecorderScript('api/'));

  const summary = createCdpWireSummary([
    { method: 'get', path: '/v1/state', status: 200 },
    { method: 'post', path: '/v1/items', status: 500 },
  ]);
  assert.equal(summary.total, 2);
  assert.equal(summary.errorCount, 1);
  assert.equal(summary.ok, false);
  assert.deepEqual(summary.tail, ['GET /v1/state:200', 'POST /v1/items:500']);

  const report = formatTelemetryReport({ readiness: evaluateDeviceReadiness(parseTelemetryBundle(makeHealthyBundle())), probe: plan });
  assert.equal(report.ok, true);
  assert.equal(report.schema, 'siso.phone-harness/1');
});

test('siso-phone-harness.mjs CLI modes exit with expected codes', (ctx) => {
  const help = spawnSync(process.execPath, [HARNESS, '--help'], { encoding: 'utf8' });
  assert.equal(help.status, 0);

  const self = spawnSync(process.execPath, [HARNESS, '--selftest'], { encoding: 'utf8' });
  assert.equal(self.status, 0, self.stderr);
  assert.equal(JSON.parse(self.stdout).ok, true);

  const dir = makeTempDir(ctx);
  const healthyFile = join(dir, 'healthy.txt');
  writeFileSync(healthyFile, makeHealthyBundle(), 'utf8');
  const parseOk = spawnSync(process.execPath, [HARNESS, '--parse', healthyFile], { encoding: 'utf8' });
  assert.equal(parseOk.status, 0, parseOk.stderr);
  assert.equal(JSON.parse(parseOk.stdout).readiness.ready, true);

  const stressedFile = join(dir, 'stressed.txt');
  writeFileSync(
    stressedFile,
    makeHealthyBundle()
      .replace('level: 85', 'level: 10')
      .replace('Thermal Status: 0', 'Thermal Status: 3')
      .replace('low_power=0', 'low_power=1'),
    'utf8',
  );
  const parseBlocked = spawnSync(process.execPath, [HARNESS, '--parse', stressedFile], { encoding: 'utf8' });
  assert.equal(parseBlocked.status, 3);
  const blockedJson = JSON.parse(parseBlocked.stdout);
  assert.equal(blockedJson.readiness.ready, false);
  assert.deepEqual(
    blockedJson.readiness.blockers.map((b) => b.code).sort(),
    ['battery_saver', 'low_battery', 'thermal_throttling'],
  );

  const probe = spawnSync(
    process.execPath,
    [HARNESS, '--probe-plan', '--url', 'https://app.example.com/probe', '--profile', 'android-chrome'],
    { encoding: 'utf8' },
  );
  assert.equal(probe.status, 0, probe.stderr);
  assert.equal(JSON.parse(probe.stdout).url, 'https://app.example.com/probe');

  // --check-device with missing adb fails closed with exit 1.
  const emptyDir = makeEmptyBinDir(ctx);
  const noAdb = spawnSync(process.execPath, [HARNESS, '--check-device', '--adb-script', ADB_SH], {
    encoding: 'utf8',
    env: { PATH: emptyDir, LC_ALL: 'C' },
  });
  assert.equal(noAdb.status, 1);
  assert.match(noAdb.stderr, /adb binary not found/);

  // --check-device with fake adb succeeds with exit 0.
  const fakeDir = makeTempDir(ctx);
  makeFakeAdb(fakeDir, { state: 'device' });
  const checkOk = spawnSync(process.execPath, [HARNESS, '--check-device', '--adb-script', ADB_SH], {
    encoding: 'utf8',
    env: { PATH: `${fakeDir}:${process.env.PATH}`, LC_ALL: 'C' },
  });
  assert.equal(checkOk.status, 0, `${checkOk.stderr}\n${checkOk.stdout}`);
  assert.equal(JSON.parse(checkOk.stdout).readiness.ready, true);
});
