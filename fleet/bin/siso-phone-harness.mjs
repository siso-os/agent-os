#!/usr/bin/env node
// siso-phone-harness: pure zero-dependency Android telemetry parser, readiness gate,
// and generic CDP mobile probe builder for physical-phone fleet verification.
import { spawnSync } from 'node:child_process';
import { existsSync, readFileSync, realpathSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { parseArgs } from 'node:util';

const SCRIPT_DIR = dirname(realpathSync(fileURLToPath(import.meta.url)));
const DEFAULT_ADB_SCRIPT = join(SCRIPT_DIR, 'adb-phone.sh');

export const SCHEMA_VERSION = 'siso.phone-harness/1';

export const THERMAL_STATUS_NAMES = Object.freeze([
  'none',
  'light',
  'moderate',
  'severe',
  'critical',
  'emergency',
  'shutdown',
]);

export const DEFAULT_READINESS_THRESHOLDS = Object.freeze({
  minBatteryPct: 20,
  maxThermalStatus: 2, // Flags moderate (>= 2) and above.
  blockBatterySaver: true,
  requireScreenAwake: false,
  requireBatteryData: true,
  requireThermalData: true,
});

export const DEFAULT_PHONE_PROFILES = Object.freeze({
  'android-chrome': Object.freeze({
    id: 'android-chrome',
    width: 390,
    height: 844,
    deviceScaleFactor: 2.75,
    mobile: true,
    platform: 'Android',
    userAgent:
      'Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131 Mobile Safari/537.36',
  }),
  'ios-safari': Object.freeze({
    id: 'ios-safari',
    width: 390,
    height: 844,
    deviceScaleFactor: 3,
    mobile: true,
    platform: 'iPhone',
    userAgent:
      'Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Mobile/15E148 Safari/604.1',
  }),
});

const USAGE = `usage: siso-phone-harness.mjs [mode] [options]

Modes:
  --selftest               Run built-in fixture checks and emit JSON summary.
  --parse FILE|-           Parse captured adb-phone.sh --telemetry output (or stdin '-') and gate readiness.
  --check-device           Invoke adb-phone.sh --telemetry, parse telemetry, and gate readiness.
  --probe-plan             Build a generic JSON CDP mobile probe plan for --url.
  --help, -h               Show this help text.

Readiness options:
  --min-battery N          Minimum allowed battery percentage (default: 20).
  --max-thermal N|NAME     Fail at or above this thermal status (0..6 or none..shutdown; default: moderate/2).
  --allow-battery-saver    Treat battery saver as a warning instead of a blocker.
  --require-awake          Block when device screen is asleep or off.

Device / probe options:
  --adb-script PATH        Path to adb-phone.sh (default: sibling fleet/bin/adb-phone.sh).
  --serial ID              Target specific adb serial via --serial.
  --tcp HOST:PORT          Target TCP adb endpoint via --tcp.
  --url URL                Target http(s) URL for --probe-plan.
  --profile NAME           Phone profile for --probe-plan (android-chrome | ios-safari).
  --wire-prefix PATH       Path prefix captured by CDP wire recorder (default: /api/).

Exit codes:
  0  Ready / selftest passed / probe plan emitted
  1  Device or adb command unavailable (fail-closed)
  2  Invalid arguments or unparseable input
  3  Device telemetry read successfully, but blocked by readiness gate
`;

function parseBool(value) {
  if (typeof value !== 'string') return null;
  const v = value.trim().toLowerCase();
  if (v === 'true' || v === '1' || v === 'yes') return true;
  if (v === 'false' || v === '0' || v === 'no') return false;
  return null;
}

function parseIntOrNull(value) {
  if (typeof value !== 'string') return null;
  const trimmed = value.trim();
  if (!/^-?\d+$/.test(trimmed)) return null;
  const n = Number.parseInt(trimmed, 10);
  return Number.isSafeInteger(n) ? n : null;
}

function parseFloatOrNull(value) {
  if (typeof value !== 'string') return null;
  const trimmed = value.trim();
  if (!/^-?\d+(?:\.\d+)?$/.test(trimmed)) return null;
  const n = Number.parseFloat(trimmed);
  return Number.isFinite(n) ? n : null;
}

function thermalNameForCode(code) {
  if (typeof code !== 'number' || !Number.isInteger(code) || code < 0) return 'unknown';
  return THERMAL_STATUS_NAMES[code] ?? 'unknown';
}

export function resolveThermalThreshold(raw) {
  if (typeof raw === 'number' && Number.isInteger(raw) && raw >= 0 && raw < THERMAL_STATUS_NAMES.length) {
    return raw;
  }
  if (typeof raw === 'string') {
    const trimmed = raw.trim().toLowerCase();
    const byName = THERMAL_STATUS_NAMES.indexOf(trimmed);
    if (byName !== -1) return byName;
    if (/^\d+$/.test(trimmed)) {
      const n = Number.parseInt(trimmed, 10);
      if (n >= 0 && n < THERMAL_STATUS_NAMES.length) return n;
    }
  }
  throw new Error(`Invalid thermal status threshold: ${String(raw)}`);
}

function parseKeyValues(raw) {
  const map = new Map();
  for (const line of String(raw ?? '').split(/\r?\n/)) {
    const idx = line.indexOf(':');
    if (idx === -1) continue;
    const key = line.slice(0, idx).trim().toLowerCase();
    const val = line.slice(idx + 1).trim();
    if (key) map.set(key, val);
  }
  return map;
}

function parseEqualsSection(raw) {
  const out = {};
  for (const line of String(raw ?? '').split(/\r?\n/)) {
    const idx = line.indexOf('=');
    if (idx === -1) continue;
    const key = line.slice(0, idx).trim();
    const val = line.slice(idx + 1).trim();
    if (key) out[key] = val;
  }
  return out;
}

export function splitTelemetrySections(raw) {
  const sections = {};
  let current = 'default';
  const buckets = { default: [] };
  for (const line of String(raw ?? '').split(/\r?\n/)) {
    const m = /^===\s*([a-z0-9_-]+)\s*===$/i.exec(line.trim());
    if (m) {
      current = m[1].toLowerCase();
      if (!buckets[current]) buckets[current] = [];
      continue;
    }
    buckets[current].push(line);
  }
  for (const [key, lines] of Object.entries(buckets)) {
    if (key === 'default' && lines.every((l) => !l.trim())) continue;
    sections[key] = lines.join('\n').trim();
  }
  return sections;
}

export function parseAdbBattery(raw, options = {}) {
  const text = String(raw ?? '');
  const kv = parseKeyValues(text);

  const acPowered = parseBool(kv.get('ac powered'));
  const usbPowered = parseBool(kv.get('usb powered'));
  const wirelessPowered = parseBool(kv.get('wireless powered'));
  const dockPowered = parseBool(kv.get('dock powered'));

  const level = parseIntOrNull(kv.get('level'));
  const scale = parseIntOrNull(kv.get('scale'));
  const statusCode = parseIntOrNull(kv.get('status'));
  const healthCode = parseIntOrNull(kv.get('health'));
  const voltageMv = parseIntOrNull(kv.get('voltage'));
  const tempTenths = parseIntOrNull(kv.get('temperature'));
  const technology = kv.get('technology') || null;
  const present = parseBool(kv.get('present'));

  let levelPct = null;
  if (level !== null) {
    if (scale !== null && scale > 0) {
      levelPct = Math.round((level / scale) * 1000) / 10;
    } else if (scale === null && level >= 0 && level <= 100) {
      levelPct = level;
    }
  }

  const charging =
    acPowered === true ||
    usbPowered === true ||
    wirelessPowered === true ||
    dockPowered === true ||
    statusCode === 2 ||
    statusCode === 5;

  let batterySaver = null;
  if (typeof options.batterySaver === 'boolean') {
    batterySaver = options.batterySaver;
  } else {
    const lowPowerRaw = kv.get('low_power') ?? kv.get('battery saver');
    if (lowPowerRaw !== undefined) {
      batterySaver = parseBool(lowPowerRaw);
    }
  }

  const ok = levelPct !== null;
  return {
    ok,
    level,
    scale,
    levelPct,
    statusCode,
    healthCode,
    present,
    charging,
    acPowered: acPowered ?? false,
    usbPowered: usbPowered ?? false,
    wirelessPowered: wirelessPowered ?? false,
    dockPowered: dockPowered ?? false,
    voltageMv,
    temperatureC: tempTenths !== null ? Math.round((tempTenths / 10) * 10) / 10 : null,
    technology,
    batterySaver,
  };
}

export function parseAdbThermal(raw) {
  const text = String(raw ?? '');
  let statusCode = null;
  let halReady = null;

  const halMatch = /HAL\s+Ready\s*:\s*(true|false)/i.exec(text);
  if (halMatch) halReady = halMatch[1].toLowerCase() === 'true';

  const statusPatterns = [
    /Thermal\s+Status\s*:\s*(\d+)/i,
    /mThermalStatus\s*=\s*(\d+)/i,
    /currentThermalStatus\s*[:=]\s*(\d+)/i,
  ];
  for (const re of statusPatterns) {
    const m = re.exec(text);
    if (m) {
      statusCode = Number.parseInt(m[1], 10);
      break;
    }
  }

  const currentSensors = [];
  const otherSensors = [];
  const tempRe =
    /Temperature\{[^}]*mValue=([-\d.]+)\s*,\s*mType=(\d+)\s*,\s*mName=([^,}\s]+)\s*,\s*mStatus=(\d+)[^}]*\}/g;
  let section = 'other';
  let sawCurrentBlock = false;

  for (const line of text.split(/\r?\n/)) {
    if (/Current temperatures from HAL:/i.test(line)) {
      section = 'current';
      sawCurrentBlock = true;
      continue;
    }
    if (/Cached temperatures/i.test(line)) {
      section = 'cached';
      continue;
    }
    if (/Current cooling devices|Temperature static thresholds|HAL Ready|Thermal Status/i.test(line)) {
      section = 'other';
      continue;
    }
    if (section === 'cached') continue;

    for (const m of line.matchAll(tempRe)) {
      const valueC = parseFloatOrNull(m[1]);
      const typeCode = Number.parseInt(m[2], 10);
      const name = m[3];
      const sensorStatus = Number.parseInt(m[4], 10);
      const entry = {
        name,
        typeCode,
        valueC,
        statusCode: sensorStatus,
        statusName: thermalNameForCode(sensorStatus),
      };
      if (section === 'current') currentSensors.push(entry);
      else otherSensors.push(entry);
    }
  }

  const sensors = sawCurrentBlock ? currentSensors : otherSensors;
  let maxSensorStatus = -1;
  let maxTemperatureC = null;
  for (const sensor of sensors) {
    if (sensor.statusCode > maxSensorStatus) maxSensorStatus = sensor.statusCode;
    if (sensor.valueC !== null && (maxTemperatureC === null || sensor.valueC > maxTemperatureC)) {
      maxTemperatureC = Math.round(sensor.valueC * 10) / 10;
    }
  }

  if (statusCode === null && maxSensorStatus >= 0) {
    statusCode = maxSensorStatus;
  }

  const ok = statusCode !== null;
  return {
    ok,
    statusCode,
    statusName: statusCode !== null ? thermalNameForCode(statusCode) : 'unknown',
    halReady,
    maxTemperatureC,
    sensorCount: sensors.length,
    sensors,
  };
}

export function parseAdbScreenState(powerRaw, batterySaverRaw = '') {
  const powerText = String(powerRaw ?? '');
  const saverText = String(batterySaverRaw ?? '');

  const wakeMatch = /\bmWakefulness=([A-Za-z]+)/.exec(powerText);
  const displayMatch = /Display Power:\s*state=([A-Z_]+)/i.exec(powerText);
  const wakefulness = wakeMatch ? wakeMatch[1] : null;
  const displayState = displayMatch ? displayMatch[1].toUpperCase() : null;

  let lowPowerMode = null;
  const saverKV = parseEqualsSection(saverText);
  if (saverKV.low_power !== undefined && saverKV.low_power !== 'null') {
    lowPowerMode = parseBool(saverKV.low_power);
  }
  if (lowPowerMode === null) {
    const powerSaverMatch = /\bmSettingBatterySaverEnabled=(true|false)/i.exec(powerText);
    if (powerSaverMatch) {
      lowPowerMode = powerSaverMatch[1].toLowerCase() === 'true';
    } else {
      const legacyMatch = /\bmLowPowerModeEnabled=(true|false)/i.exec(powerText);
      if (legacyMatch) lowPowerMode = legacyMatch[1].toLowerCase() === 'true';
    }
  }

  let screenOn = null;
  if (displayState !== null) {
    screenOn = displayState === 'ON';
  } else if (wakefulness !== null) {
    screenOn = wakefulness.toLowerCase() === 'awake';
  }

  return {
    ok: wakefulness !== null || displayState !== null || lowPowerMode !== null,
    wakefulness,
    displayState,
    screenOn,
    lowPowerMode,
  };
}

export function parseTelemetryBundle(raw) {
  const sections = splitTelemetrySections(raw);
  const props = parseEqualsSection(sections.props ?? '');
  const screen = parseAdbScreenState(sections.power ?? '', sections.battery_saver ?? '');
  const battery = parseAdbBattery(sections.battery ?? (sections.default ?? ''), {
    batterySaver: screen.lowPowerMode,
  });
  const thermal = parseAdbThermal(sections.thermal ?? (sections.default ?? ''));
  return {
    device: {
      model: props.model || null,
      manufacturer: props.manufacturer || null,
      androidVersion: props.android_version || null,
      sdkInt: parseIntOrNull(props.sdk_int),
    },
    battery,
    thermal,
    screen,
  };
}

export function evaluateDeviceReadiness(telemetry, options = {}) {
  const thresholds = {
    minBatteryPct: options.minBatteryPct ?? DEFAULT_READINESS_THRESHOLDS.minBatteryPct,
    maxThermalStatus: resolveThermalThreshold(
      options.maxThermalStatus ?? DEFAULT_READINESS_THRESHOLDS.maxThermalStatus,
    ),
    blockBatterySaver: options.blockBatterySaver ?? DEFAULT_READINESS_THRESHOLDS.blockBatterySaver,
    requireScreenAwake: options.requireScreenAwake ?? DEFAULT_READINESS_THRESHOLDS.requireScreenAwake,
    requireBatteryData: options.requireBatteryData ?? DEFAULT_READINESS_THRESHOLDS.requireBatteryData,
    requireThermalData: options.requireThermalData ?? DEFAULT_READINESS_THRESHOLDS.requireThermalData,
  };

  const blockers = [];
  const warnings = [];
  const battery = telemetry?.battery ?? null;
  const thermal = telemetry?.thermal ?? null;
  const screen = telemetry?.screen ?? null;

  if (!battery || !battery.ok || typeof battery.levelPct !== 'number') {
    const issue = {
      code: 'battery_telemetry_missing',
      message: 'Battery level telemetry is missing or unparseable.',
      value: null,
      threshold: thresholds.minBatteryPct,
    };
    if (thresholds.requireBatteryData) blockers.push(issue);
    else warnings.push(issue);
  } else if (battery.levelPct < thresholds.minBatteryPct) {
    blockers.push({
      code: 'low_battery',
      message: `Battery level ${battery.levelPct}% is below minimum ${thresholds.minBatteryPct}%.`,
      value: battery.levelPct,
      threshold: thresholds.minBatteryPct,
    });
  }

  const batterySaverActive =
    battery?.batterySaver === true || screen?.lowPowerMode === true;
  if (batterySaverActive) {
    const issue = {
      code: 'battery_saver',
      message: 'Battery saver / low-power mode is enabled on the device.',
      value: true,
      threshold: false,
    };
    if (thresholds.blockBatterySaver) blockers.push(issue);
    else warnings.push(issue);
  }

  if (!thermal || !thermal.ok || typeof thermal.statusCode !== 'number') {
    const issue = {
      code: 'thermal_telemetry_missing',
      message: 'Thermal status telemetry is missing or unparseable.',
      value: null,
      threshold: thermalNameForCode(thresholds.maxThermalStatus),
    };
    if (thresholds.requireThermalData) blockers.push(issue);
    else warnings.push(issue);
  } else if (thermal.statusCode >= thresholds.maxThermalStatus) {
    blockers.push({
      code: 'thermal_throttling',
      message: `Thermal status ${thermal.statusName} (${thermal.statusCode}) meets or exceeds limit ${thermalNameForCode(thresholds.maxThermalStatus)} (${thresholds.maxThermalStatus}).`,
      value: thermal.statusCode,
      threshold: thresholds.maxThermalStatus,
    });
  } else if (thermal.statusCode >= 1) {
    warnings.push({
      code: 'thermal_elevated',
      message: `Thermal status is ${thermal.statusName} (${thermal.statusCode}).`,
      value: thermal.statusCode,
      threshold: thresholds.maxThermalStatus,
    });
  }

  if (thresholds.requireScreenAwake && screen?.screenOn !== true) {
    blockers.push({
      code: 'screen_asleep',
      message: `Device screen is not awake (wakefulness=${screen?.wakefulness ?? 'unknown'}, display=${screen?.displayState ?? 'unknown'}).`,
      value: screen?.screenOn ?? null,
      threshold: true,
    });
  }

  const ready = blockers.length === 0;
  return {
    ready,
    status: ready ? 'ready' : 'blocked',
    blockers,
    warnings,
    device: telemetry?.device ?? {
      model: null,
      manufacturer: null,
      androidVersion: null,
      sdkInt: null,
    },
    battery,
    thermal,
    screen,
    thresholds: {
      minBatteryPct: thresholds.minBatteryPct,
      maxThermalStatus: thresholds.maxThermalStatus,
      maxThermalStatusName: thermalNameForCode(thresholds.maxThermalStatus),
      blockBatterySaver: thresholds.blockBatterySaver,
      requireScreenAwake: thresholds.requireScreenAwake,
    },
  };
}

export function buildVisibleExpr(selector) {
  const q = JSON.stringify(String(selector));
  return `(() => { const e = document.querySelector(${q}); return !!e && e.getClientRects().length > 0; })()`;
}

export function buildEnabledExpr(selector) {
  const q = JSON.stringify(String(selector));
  return `(() => { const e = document.querySelector(${q}); return !!e && e.getClientRects().length > 0 && !e.disabled; })()`;
}

export function buildClickPointExpr(selector) {
  const q = JSON.stringify(String(selector));
  return `(() => { const el = document.querySelector(${q}); if (!el) return null;
el.scrollIntoView({ block: 'center', inline: 'center' });
const r = el.getBoundingClientRect();
const vv = window.visualViewport;
const z = vv ? vv.scale : 1;
const ox = vv ? vv.offsetLeft : 0;
const oy = vv ? vv.offsetTop : 0;
return { x: (r.left + r.width / 2 - ox) * z, y: (r.top + r.height / 2 - oy) * z, w: r.width, h: r.height }; })()`;
}

export function buildWireRecorderScript(pathPrefix = '/api/') {
  const prefix = String(pathPrefix || '/');
  if (!prefix.startsWith('/')) {
    throw new Error(`wirePathPrefix must start with '/': ${prefix}`);
  }
  const q = JSON.stringify(prefix);
  return `(() => {
  const real = window.fetch;
  window.__wire = window.__wire || [];
  window.fetch = async function (input, init) {
    const rawUrl = typeof input === 'string' ? input : (input && input.url ? input.url : '');
    const url = new URL(rawUrl, location.href);
    const method = ((init && init.method) || (input && input.method) || 'GET').toUpperCase();
    const res = await real.apply(this, arguments);
    if (url.pathname.startsWith(${q})) {
      window.__wire.push({ method, path: url.pathname, status: res.status });
    }
    return res;
  };
})();`;
}

export function buildStorageSeedScript(entries) {
  if (!entries || typeof entries !== 'object') return '';
  const pairs = Object.entries(entries).map(([k, v]) => [String(k), typeof v === 'string' ? v : JSON.stringify(v)]);
  if (pairs.length === 0) return '';
  const q = JSON.stringify(pairs);
  return `try { for (const [k, v] of ${q}) { localStorage.setItem(k, v); } } catch {}`;
}

export function validateProbeUrl(rawUrl) {
  let parsed;
  try {
    parsed = new URL(String(rawUrl));
  } catch {
    throw new Error(`Invalid probe URL: ${String(rawUrl)}`);
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
    throw new Error(`Refused probe URL scheme: ${parsed.protocol}`);
  }
  if (parsed.username || parsed.password) {
    throw new Error('Refused probe URL with embedded credentials');
  }
  return parsed.toString();
}

export function buildPhoneProbePlan(options = {}) {
  const url = validateProbeUrl(options.url);
  const profileKey = options.profile ?? 'android-chrome';
  const baseProfile = DEFAULT_PHONE_PROFILES[profileKey];
  if (!baseProfile) {
    throw new Error(`Unknown phone profile: ${String(profileKey)}`);
  }

  const width = options.viewport?.width ?? baseProfile.width;
  const height = options.viewport?.height ?? baseProfile.height;
  const deviceScaleFactor = options.viewport?.deviceScaleFactor ?? baseProfile.deviceScaleFactor;
  const userAgent = options.userAgent ?? baseProfile.userAgent;
  const platform = options.platform ?? baseProfile.platform;
  const wirePathPrefix = options.wirePathPrefix ?? '/api/';
  const settleMs = options.settleMs ?? 20;
  const waitUntilMs = options.waitUntilMs ?? 15_000;

  const commands = [
    {
      method: 'Emulation.setDeviceMetricsOverride',
      params: {
        width,
        height,
        deviceScaleFactor,
        mobile: true,
      },
    },
    {
      method: 'Emulation.setUserAgentOverride',
      params: {
        userAgent,
        platform,
      },
    },
  ];

  const seedScript = buildStorageSeedScript(options.seedStorage);
  if (seedScript) {
    commands.push({
      method: 'Page.addScriptToEvaluateOnNewDocument',
      params: { source: seedScript },
    });
  }

  commands.push({
    method: 'Page.addScriptToEvaluateOnNewDocument',
    params: { source: buildWireRecorderScript(wirePathPrefix) },
  });

  commands.push({
    method: 'Page.navigate',
    params: { url },
  });

  const selectors = Array.isArray(options.assertSelectors)
    ? options.assertSelectors.map((selector) => ({
        selector: String(selector),
        visibleExpr: buildVisibleExpr(selector),
      }))
    : [];

  return {
    schema: SCHEMA_VERSION,
    url,
    profile: {
      id: baseProfile.id,
      width,
      height,
      deviceScaleFactor,
      platform,
    },
    timings: {
      settleMs,
      waitUntilMs,
      settleExpr: `new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(() => setTimeout(r, ${Number(settleMs)}))))`,
    },
    wirePathPrefix,
    commands,
    assertions: selectors,
  };
}

export function createCdpWireSummary(entries, maxTail = 8) {
  const list = Array.isArray(entries) ? entries : [];
  const normalized = list
    .filter((entry) => entry && typeof entry === 'object')
    .map((entry) => ({
      method: typeof entry.method === 'string' ? entry.method.toUpperCase() : 'GET',
      path: typeof entry.path === 'string' ? entry.path : '',
      status: Number.isInteger(entry.status) ? entry.status : 0,
    }));
  const errors = normalized.filter((entry) => entry.status >= 400);
  const tail = normalized
    .slice(-Math.max(0, maxTail))
    .map((entry) => `${entry.method} ${entry.path}:${entry.status}`);
  return {
    total: normalized.length,
    errorCount: errors.length,
    ok: errors.length === 0,
    tail,
  };
}

export function formatTelemetryReport({ readiness, probe = null, ok = null, now = new Date() }) {
  const effectiveOk = ok === null ? Boolean(readiness?.ready) : Boolean(ok);
  return {
    schema: SCHEMA_VERSION,
    generatedAt: now instanceof Date ? now.toISOString() : String(now),
    ok: effectiveOk,
    readiness: readiness ?? null,
    probe: probe ?? null,
  };
}

export function runSelfTest() {
  const healthyBundle = [
    '=== props ===',
    'model=Reference Phone',
    'manufacturer=ExampleCorp',
    'android_version=14',
    'sdk_int=34',
    '=== battery ===',
    'Current Battery Service state:',
    '  AC powered: false',
    '  USB powered: true',
    '  Wireless powered: false',
    '  status: 2',
    '  health: 2',
    '  present: true',
    '  level: 82',
    '  scale: 100',
    '  voltage: 4210',
    '  temperature: 305',
    '  technology: Li-ion',
    '=== thermal ===',
    'IsStatusOverride: false',
    'Thermal Status: 0',
    'HAL Ready: true',
    'Current temperatures from HAL:',
    '  Temperature{mValue=31.2, mType=2, mName=battery, mStatus=0}',
    '=== power ===',
    '  mWakefulness=Awake',
    '  Display Power: state=ON',
    '  mSettingBatterySaverEnabled=false',
    '=== battery_saver ===',
    'low_power=0',
  ].join('\n');

  const stressedBundle = healthyBundle
    .replace('level: 82', 'level: 14')
    .replace('Thermal Status: 0', 'Thermal Status: 2')
    .replace('low_power=0', 'low_power=1');

  const healthyTelemetry = parseTelemetryBundle(healthyBundle);
  const healthyCheck = evaluateDeviceReadiness(healthyTelemetry);
  const stressedTelemetry = parseTelemetryBundle(stressedBundle);
  const stressedCheck = evaluateDeviceReadiness(stressedTelemetry);
  const probe = buildPhoneProbePlan({
    url: 'https://app.example.com/probe',
    profile: 'android-chrome',
    assertSelectors: ['[data-ready]'],
  });

  const blockerCodes = stressedCheck.blockers.map((b) => b.code).sort();
  const checks = [
    { name: 'healthy_ready', pass: healthyCheck.ready === true && healthyCheck.blockers.length === 0 },
    { name: 'battery_temp_c', pass: healthyTelemetry.battery.temperatureC === 30.5 },
    { name: 'thermal_none', pass: healthyTelemetry.thermal.statusName === 'none' },
    {
      name: 'stressed_blocks_all',
      pass:
        stressedCheck.ready === false &&
        blockerCodes.join(',') === 'battery_saver,low_battery,thermal_throttling',
    },
    { name: 'probe_plan_commands', pass: Array.isArray(probe.commands) && probe.commands.length === 4 },
  ];

  const ok = checks.every((c) => c.pass);
  return {
    schema: SCHEMA_VERSION,
    ok,
    checks,
  };
}

function readThresholds(values) {
  const opts = {};
  if (values['min-battery'] !== undefined) {
    const n = Number(values['min-battery']);
    if (!Number.isFinite(n) || n < 0 || n > 100) {
      throw new Error(`Invalid --min-battery value: ${values['min-battery']} (expected 0..100)`);
    }
    opts.minBatteryPct = n;
  }
  if (values['max-thermal'] !== undefined) {
    opts.maxThermalStatus = resolveThermalThreshold(values['max-thermal']);
  }
  if (values['allow-battery-saver']) {
    opts.blockBatterySaver = false;
  }
  if (values['require-awake']) {
    opts.requireScreenAwake = true;
  }
  return opts;
}

export function main(argv = process.argv.slice(2)) {
  let values;
  try {
    ({ values } = parseArgs({
      args: argv,
      options: {
        help: { type: 'boolean', short: 'h', default: false },
        selftest: { type: 'boolean', default: false },
        parse: { type: 'string' },
        'check-device': { type: 'boolean', default: false },
        'probe-plan': { type: 'boolean', default: false },
        'min-battery': { type: 'string' },
        'max-thermal': { type: 'string' },
        'allow-battery-saver': { type: 'boolean', default: false },
        'require-awake': { type: 'boolean', default: false },
        'adb-script': { type: 'string' },
        serial: { type: 'string' },
        tcp: { type: 'string' },
        url: { type: 'string' },
        profile: { type: 'string' },
        'wire-prefix': { type: 'string' },
      },
      allowPositionals: false,
    }));
  } catch (err) {
    process.stderr.write(`siso-phone-harness: ${err.message}\n${USAGE}`);
    return 2;
  }

  if (values.help) {
    process.stdout.write(USAGE);
    return 0;
  }

  const modes = [
    values.selftest ? 'selftest' : null,
    values.parse !== undefined ? 'parse' : null,
    values['check-device'] ? 'check-device' : null,
    values['probe-plan'] ? 'probe-plan' : null,
  ].filter(Boolean);

  if (modes.length !== 1) {
    process.stderr.write(`siso-phone-harness: specify exactly one mode\n${USAGE}`);
    return 2;
  }

  const mode = modes[0];
  try {
    if (mode === 'selftest') {
      const result = runSelfTest();
      process.stdout.write(`${JSON.stringify(result, null, 2)}\n`);
      return result.ok ? 0 : 1;
    }

    if (mode === 'probe-plan') {
      if (!values.url) {
        process.stderr.write('siso-phone-harness: --probe-plan requires --url\n');
        return 2;
      }
      const plan = buildPhoneProbePlan({
        url: values.url,
        profile: values.profile ?? 'android-chrome',
        wirePathPrefix: values['wire-prefix'] ?? '/api/',
      });
      process.stdout.write(`${JSON.stringify(plan, null, 2)}\n`);
      return 0;
    }

    const thresholds = readThresholds(values);

    if (mode === 'parse') {
      const source = values.parse;
      let raw;
      if (source === '-') {
        raw = readFileSync(0, 'utf8');
      } else {
        if (!existsSync(source)) {
          process.stderr.write(`siso-phone-harness: telemetry file not found: ${source}\n`);
          return 2;
        }
        raw = readFileSync(source, 'utf8');
      }
      const telemetry = parseTelemetryBundle(raw);
      const readiness = evaluateDeviceReadiness(telemetry, thresholds);
      const report = formatTelemetryReport({ readiness });
      process.stdout.write(`${JSON.stringify(report, null, 2)}\n`);
      return readiness.ready ? 0 : 3;
    }

    // --check-device
    const adbScript = resolve(values['adb-script'] ?? DEFAULT_ADB_SCRIPT);
    if (!existsSync(adbScript)) {
      process.stderr.write(`siso-phone-harness: adb helper script not found: ${adbScript}\n`);
      return 1;
    }
    const args = [];
    if (values.serial) args.push('--serial', values.serial);
    if (values.tcp) args.push('--tcp', values.tcp);
    args.push('--telemetry');

    const res = spawnSync(adbScript, args, {
      encoding: 'utf8',
      timeout: 20_000,
    });
    if (res.error) {
      process.stderr.write(`siso-phone-harness: failed to run adb helper: ${res.error.message}\n`);
      return 1;
    }
    if (res.status !== 0) {
      const errMsg = (res.stderr || res.stdout || '').trim();
      process.stderr.write(`${errMsg || 'siso-phone-harness: adb telemetry command failed'}\n`);
      return 1;
    }

    const telemetry = parseTelemetryBundle(res.stdout);
    const readiness = evaluateDeviceReadiness(telemetry, thresholds);
    const report = formatTelemetryReport({ readiness });
    process.stdout.write(`${JSON.stringify(report, null, 2)}\n`);
    return readiness.ready ? 0 : 3;
  } catch (err) {
    process.stderr.write(`siso-phone-harness: ${err.message}\n`);
    return 2;
  }
}

if (import.meta.main) {
  process.exitCode = main();
}
