#!/usr/bin/env node
import { client, copyRule, checkRule } from './client.mjs';
import { createHash } from 'node:crypto';
import { accessSync, constants, cpSync, existsSync, mkdirSync, readFileSync, realpathSync, statSync, writeFileSync } from 'node:fs';
import { homedir } from 'node:os';
import { delimiter, dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { spawnSync } from 'node:child_process';
import { isDeepStrictEqual } from 'node:util';

const repositoryRoot = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const manifest = JSON.parse(readFileSync(join(repositoryRoot, 'hooks.manifest.json'), 'utf8'));
const AVAILABLE_PROFILES = Object.keys(manifest.profiles);
const command = process.argv[2] || '';
let options;
let selectedProfiles;
try {
  options = parseOptions(process.argv.slice(3));
  selectedProfiles = resolveProfiles(options.profile || 'baseline');
} catch (error) {
  console.error(`ERROR ${error.message}`);
  printUsage();
  process.exit(2);
}
const composedHosts = composeHostProfiles(selectedProfiles);
const targetHome = resolve(options.home || homedir());
const installRoot = options.client ? join(targetHome, '.siso-client-hooks') : join(targetHome, '.siso', 'agent-hooks', manifest.version);

function parseOptions(args) {
  const parsed = {};
  const valueAfter = (index, option) => {
    const value = args[index + 1];
    if (!value || value.startsWith('--')) throw new Error(`${option} requires a value`);
    return value;
  };
  for (let index = 0; index < args.length; index += 1) {
    if (args[index] === '--home') parsed.home = valueAfter(index++, '--home');
    else if (args[index] === '--profile') parsed.profile = valueAfter(index++, '--profile');
    else if (args[index] === '--dry-run') parsed.dryRun = true;
    else if (args[index] === '--claude-dir') (parsed.dirs ||= []).push(resolve(valueAfter(index++, '--claude-dir')));
    else if (args[index] === '--client') parsed.client = true;
    else if (args[index] === '--apply') parsed.apply = true;
    else if (args[index] === '--native') parsed.native = true;
    else if (args[index] === '--no-claude') parsed.noClaude = true;
    else if (args[index] === '--no-codex') parsed.noCodex = true;
    else if (args[index] === '--no-antigravity') parsed.noAntigravity = true;
    else throw new Error(`Unknown option: ${args[index]}`);
  }
  if (parsed.dirs && (!parsed.client || command !== 'install')) throw Error('--claude-dir requires install --client');
  if (parsed.apply && (!parsed.client || command !== 'install')) throw Error('--apply requires install --client');
  if (parsed.client && (!['install', 'doctor', 'undo'].includes(command) ||
      Object.keys(parsed).some(key => !['client', 'apply', 'dirs'].includes(key)))) {
    throw Error('use install --client [--claude-dir PATH ...] [--apply], doctor --client or undo --client');
  }
  return parsed;
}

function resolveProfiles(raw) {
  const names = raw === 'all' ? AVAILABLE_PROFILES : raw.split(',').map((name) => name.trim()).filter(Boolean);
  if (!names.length) throw new Error('At least one profile must be selected');
  const unique = [];
  for (const name of names) {
    if (!AVAILABLE_PROFILES.includes(name)) {
      throw new Error(`Unknown profile: ${name} (valid: ${AVAILABLE_PROFILES.join(', ')}, all)`);
    }
    if (!unique.includes(name)) unique.push(name);
  }
  return unique;
}

function composeHostProfiles(profileNames) {
  const hosts = {};
  for (const profileName of profileNames) {
    for (const [hostName, hostConfig] of Object.entries(manifest.profiles[profileName])) {
      if (!hosts[hostName]) {
        hosts[hostName] = {
          target: hostConfig.target,
          ...(hostConfig.format ? { format: hostConfig.format } : {}),
          ...(hostConfig.section ? { section: hostConfig.section } : {}),
          ...(hostConfig.optional_dir ? { optional_dir: hostConfig.optional_dir } : {}),
          mods: [...(hostConfig.mods || [])],
          events: {}
        };
      } else if (hostConfig.mods) {
        for (const mod of hostConfig.mods) {
          if (!hosts[hostName].mods.includes(mod)) hosts[hostName].mods.push(mod);
        }
      }
      for (const [event, entries] of Object.entries(hostConfig.events || {})) {
        hosts[hostName].events[event] ||= [];
        hosts[hostName].events[event].push(...entries);
      }
    }
  }
  return hosts;
}

function shellQuote(value) {
  return `'${String(value).replaceAll("'", "'\\''")}'`;
}

function printUsage() {
  console.log('Usage: siso-hooks <install|doctor|uninstall> [--profile baseline|fleet|all] [--home PATH] [--dry-run] [--native] [--no-claude] [--no-codex] [--no-antigravity]');
  console.log('Client: install --client [--claude-dir PATH ...] [--apply] | doctor --client | undo --client');
  console.log('--native puts siso-hook-fast (fleet/rust/siso-hook-fast) in front of the hooks it can answer for. Give it to doctor too. Codex asks a person to accept each changed line.');
}

function hookFilesById() {
  return new Map(manifest.hooks.map((hook) => [hook.id, hook.file]));
}

// siso-hook-fast, when --native asks for it and it is built: its path, its rules' id and the hooks whose installed files are the ones
// it was proven against. bin/siso-seats writes the same lines for managed seats.
const isTruthy = (value) => /^(?:1|true|yes|on)$/i.test(String(value || '').trim());
const runnable = (path) => {
  try { return statSync(path).isFile() && (accessSync(path, constants.X_OK), true); } catch { return false; }
};
function nativeDisabled() {
  if (isTruthy(process.env.SISO_NATIVE_DISABLE)) return true;
  const ids = String(process.env.SISO_NATIVE_DISABLE_IDS || '').split(',').map((s) => s.trim()).filter(Boolean);
  if (ids.includes('siso-hook-fast')) return true;
  return existsSync(join(targetHome, '.siso', 'native', 'off', 'siso-hook-fast'));
}
function findNativeHookFast() {
  const candidates = [];
  const envDir = String(process.env.SISO_NATIVE_BIN_DIR || '').trim();
  if (envDir) {
    const resolvedEnvDir = envDir.startsWith('~/') ? join(homedir(), envDir.slice(2)) : envDir;
    candidates.push(join(resolvedEnvDir, 'siso-hook-fast'));
  }
  candidates.push(join(targetHome, '.siso', 'native', 'bin', 'siso-hook-fast'));
  candidates.push(join(targetHome, '.local', 'bin', 'siso-hook-fast'));
  if (targetHome === resolve(homedir())) {
    for (const dir of String(process.env.PATH || '').split(delimiter).filter(Boolean)) {
      candidates.push(join(dir, 'siso-hook-fast'));
    }
  }
  return candidates.find(runnable) || null;
}

let fast;
function nativeHooks() {
  if (fast !== undefined) return fast;
  fast = null;
  if (!options.native || nativeDisabled()) return fast;
  const program = findNativeHookFast();
  if (!program) {
    console.error('siso-hook-fast is not built here, so every hook runs in Node. Build it: fleet/rust/siso-hook-fast/README.md');
    return fast;
  }
  if (!existsSync(installRoot)) return fast;
  let parsed = {};
  try {
    const res = spawnSync(program, ['rules'], { encoding: 'utf8', timeout: 5000 });
    if (res.status !== 0 || !res.stdout) return fast;
    parsed = JSON.parse(res.stdout);
  } catch {
    return fast;
  }
  const { id, hooks } = parsed;
  if (!id || !hooks || typeof hooks !== 'object') return fast;
  const isPinned = ([sha, file]) => {
    try { return createHash('sha256').update(readFileSync(join(installRoot, file))).digest('hex') === sha; } catch { return false; }
  };
  fast = { program, id, release: realpathSync(installRoot), proven: new Set(Object.keys(hooks).filter((hook) => Object.entries(hooks[hook]).every(isPinned))) };
  return fast;
}

const NATIVE_EVENTS = ['PreToolUse', 'PostToolUse', 'PreInvocation'];
const NATIVE_ARGS = { 'diet-router': ['--agy', '--agy-drain', '--no-spill'], 'watch-guard': ['--agy'], 'model-guard': ['--agy'], 'pending-stop': ['mark'] };
function inFront(command, entry, event, format) {
  const args = entry.args || [], known = NATIVE_ARGS[entry.hook] || [], native = nativeHooks();
  const can = args.length === 0 ? entry.hook !== 'pending-stop' : args.length === 1 && known.includes(args[0]);
  if (!native?.proven.has(entry.hook) || !NATIVE_EVENTS.includes(event) || entry.async || !can) return command;
  const program = shellQuote(native.program);
  const words = [entry.hook, ...args.filter((arg) => arg.startsWith('--')), '--kit', installRoot, '--release', native.release, '--rules', native.id, '--fallback', command];
  const line = `[ -x ${program} ] && exec ${program} ${words.map(shellQuote).join(' ')}; exec ${command}`;
  return format === 'antigravity' ? `sh -c ${shellQuote(line)}` : line;
}

function managedCommand(entry, files) {
  const file = files.get(entry.hook);
  if (!file) throw new Error(`Unknown hook id in profile: ${entry.hook}`);
  const args = (entry.args || []).map(shellQuote).join(' ');
  return `node ${shellQuote(join(installRoot, file))}${args ? ` ${args}` : ''}`;
}

function managedGroup(entry, files, format, event) {
  const line = {
    type: 'command',
    command: inFront(managedCommand(entry, files), entry, event, format),
    ...(entry.if ? { if: entry.if } : {}),
    ...(entry.timeout ? { timeout: entry.timeout } : {}),
    ...(entry.async ? { async: true } : {})
  };
  if (format === 'antigravity' && !entry.matcher) return line;
  const group = { hooks: [line] };
  if (entry.matcher) group.matcher = entry.matcher;
  return group;
}

function stripManagedHooks(group) {
  if (typeof group?.command === 'string') {
    return group.command.includes('/.siso/agent-hooks/') ? null : group;
  }
  const hooks = (group?.hooks || []).filter((hook) =>
    !(typeof hook.command === 'string' && hook.command.includes('/.siso/agent-hooks/')));
  return hooks.length ? { ...group, hooks } : null;
}

function hostSkipped(hostName, hostConfig) {
  if (hostName === 'claude' && options.noClaude) return true;
  if (hostName === 'codex' && options.noCodex) return true;
  if (hostName === 'antigravity' && options.noAntigravity) return true;
  if (hostConfig.optional_dir && !existsSync(join(targetHome, hostConfig.optional_dir))) return true;
  return false;
}

function applyHost(hostName, hostConfig, mode) {
  const target = join(targetHome, hostConfig.target);
  const section = hostConfig.section || 'hooks';
  const prior = existsSync(target) ? readFileSync(target, 'utf8') : null;
  const existing = prior ? JSON.parse(prior) : {};
  existing[section] ||= {};

  for (const event of Object.keys(existing[section])) {
    existing[section][event] = existing[section][event].map(stripManagedHooks).filter(Boolean);
    if (existing[section][event].length === 0) delete existing[section][event];
  }

  if (mode === 'install') {
    const files = hookFilesById();
    for (const [event, entries] of Object.entries(hostConfig.events)) {
      existing[section][event] ||= [];
      existing[section][event].push(...entries.map((entry) => managedGroup(entry, files, hostConfig.format, event)));
    }
  }

  if (options.dryRun) {
    console.log(`${mode}: would update ${target}`);
    return;
  }
  const next = `${JSON.stringify(existing, null, 2)}\n`;
  if (prior === next) {
    console.log(`${mode}: unchanged ${target}`);
    return;
  }
  mkdirSync(dirname(target), { recursive: true });
  if (existsSync(target)) {
    writeFileSync(`${target}.siso-backup-${Date.now()}`, readFileSync(target), { mode: 0o600 });
  }
  writeFileSync(target, next, { mode: 0o600 });
  console.log(`${mode}: updated ${target}`);
}

function install() {
  if (options.dryRun) console.log(`install: would copy portable hooks (${selectedProfiles.join('+')}) to ${installRoot}`);
  else {
    mkdirSync(installRoot, { recursive: true });
    copyRule(repositoryRoot, installRoot);
    cpSync(join(repositoryRoot, 'hooks'), join(installRoot, 'hooks'), { recursive: true });
    if (existsSync(join(repositoryRoot, 'mods'))) {
      cpSync(join(repositoryRoot, 'mods'), join(installRoot, 'mods'), { recursive: true });
    }
    cpSync(join(repositoryRoot, 'hooks.manifest.json'), join(installRoot, 'hooks.manifest.json'));
  }
  for (const [hostName, hostConfig] of Object.entries(composedHosts)) {
    if (!hostSkipped(hostName, hostConfig)) applyHost(hostName, hostConfig, 'install');
  }
}

function uninstall() {
  for (const [hostName, hostConfig] of Object.entries(composedHosts)) {
    if (!hostSkipped(hostName, hostConfig)) applyHost(hostName, hostConfig, 'uninstall');
  }
  console.log(`uninstall: payload preserved at ${installRoot}`);
}

function doctor() {
  const failures = [];
  try { checkRule(repositoryRoot, installRoot); } catch (error) { failures.push(error.message); }
  for (const hook of manifest.hooks) {
    const installed = join(installRoot, hook.file);
    if (!existsSync(installed)) failures.push(`missing installed hook: ${installed}`);
    else {
      const releaseSource = join(repositoryRoot, hook.file);
      if (!readFileSync(installed).equals(readFileSync(releaseSource))) {
        failures.push(`installed hook differs from release source: ${installed}`);
      }
      const result = spawnSync(process.execPath, ['--check', installed], { encoding: 'utf8' });
      if (result.status !== 0) failures.push(`syntax failure: ${installed}`);
    }
  }
  const files = hookFilesById();
  for (const [hostName, hostConfig] of Object.entries(composedHosts)) {
    if (hostSkipped(hostName, hostConfig)) continue;
    const target = join(targetHome, hostConfig.target);
    const section = hostConfig.section || 'hooks';
    if (!existsSync(target)) {
      failures.push(`missing config: ${target}`);
      continue;
    }
    const parsed = JSON.parse(readFileSync(target, 'utf8'));
    const expectedByEvent = new Map(Object.entries(hostConfig.events).map(([event, entries]) => [
      event,
      entries.map((entry) => managedGroup(entry, files, hostConfig.format, event))
    ]));
    for (const [event] of Object.entries(hostConfig.events)) {
      const configuredGroups = parsed[section]?.[event] || [];
      for (const expected of expectedByEvent.get(event)) {
        const matches = configuredGroups.filter((group) => isDeepStrictEqual(group, expected));
        if (matches.length !== 1) {
          const cmd = expected.command || expected.hooks?.[0]?.command;
          failures.push(`${hostName} ${event} expected exactly one canonical group for ${cmd}; found ${matches.length}`);
        }
      }
    }
    for (const [event, groups] of Object.entries(parsed[section] || {})) {
      for (const group of groups) {
        const containsManaged = typeof group?.command === 'string'
          ? group.command.includes('/.siso/agent-hooks/')
          : (group.hooks || []).some((hook) => typeof hook.command === 'string' && hook.command.includes('/.siso/agent-hooks/'));
        if (!containsManaged) continue;
        const canonical = (expectedByEvent.get(event) || []).some((expected) => isDeepStrictEqual(group, expected));
        if (!canonical) failures.push(`${hostName} ${event} contains a misplaced, altered, duplicate, or mixed managed group`);
      }
    }
  }
  if (failures.length) {
    for (const failure of failures) console.error(`FAIL ${failure}`);
    process.exit(1);
  }
  console.log(`PASS siso-agent-hooks ${manifest.version} (${selectedProfiles.join('+')}): payload and configured references verified`);
}

if (options.client) {
  const settings = {};
  for (const host of ['claude', 'codex']) {
    const events = manifest.profiles.baseline[host].events;
    const safety = events.PreToolUse.find(e => e.hook === 'safety-guard');
    const model = manifest.profiles.fleet.claude.events.PreToolUse.find(e => e.hook === 'model-guard');
    const stop = events.Stop.find(e => e.hook === 'verify-stop');
    const group = entry => managedGroup({ ...entry, args: ['--client'] }, hookFilesById());
    settings[host] = {
      PreToolUse: [group({ ...safety, matcher: '^(Bash|exec|exec_command|functions\\.exec)$' }), group(model)],
      Stop: [group(stop)]
    };
  }
  try {
    client(command, options, repositoryRoot, installRoot, settings,
      `node ${shellQuote(fileURLToPath(import.meta.url))} undo --client`);
  } catch (error) {
    console.error(`FAIL ${error.message}`);
    process.exitCode = 1;
  }
} else if (command === 'install') install();
else if (command === 'uninstall') uninstall();
else if (command === 'doctor') doctor();
else if (command === 'help' || command === '--help' || command === '-h') printUsage();
else {
  console.error(command ? `ERROR unknown operation: ${command}` : 'ERROR missing operation');
  printUsage();
  process.exit(2);
}
