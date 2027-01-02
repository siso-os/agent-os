import test from 'node:test';
import assert from 'node:assert/strict';
import { chmodSync, existsSync, mkdtempSync, readFileSync, writeFileSync, mkdirSync, readdirSync } from 'node:fs';
import { createHash } from 'node:crypto';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { spawnSync } from 'node:child_process';

const root = resolve(import.meta.dirname, '..');
const cli = join(root, 'bin', 'siso-hooks.mjs');

function command(home, operation, extra = []) {
  return spawnSync(process.execPath, [cli, operation, '--home', home, ...extra], { encoding: 'utf8' });
}

test('clean temporary-home install is idempotent and doctor passes', () => {
  const home = mkdtempSync(join(tmpdir(), 'siso-hooks-home-'));
  const first = command(home, 'install');
  assert.equal(first.status, 0, first.stderr);
  const second = command(home, 'install');
  assert.equal(second.status, 0, second.stderr);
  assert.equal(readdirSync(join(home, '.claude')).filter((name) => name.includes('.siso-backup-')).length, 0);
  assert.equal(readdirSync(join(home, '.codex')).filter((name) => name.includes('.siso-backup-')).length, 0);
  const doctor = command(home, 'doctor');
  assert.equal(doctor.status, 0, doctor.stderr);

  const settings = JSON.parse(readFileSync(join(home, '.claude', 'settings.json'), 'utf8'));
  const managed = Object.values(settings.hooks).flat().flatMap((group) => group.hooks)
    .filter((hook) => hook.command.includes('/.siso/agent-hooks/'));
  const manifest = JSON.parse(readFileSync(join(root, 'hooks.manifest.json'), 'utf8'));
  const expected = Object.values(manifest.profiles.baseline.claude.events).flat().length;
  assert.equal(managed.length, expected);
});

test('composable baseline + fleet profiles install, verify, and uninstall cleanly', () => {
  const home = mkdtempSync(join(tmpdir(), 'siso-hooks-composed-'));
  mkdirSync(join(home, '.gemini'), { recursive: true });
  const installed = command(home, 'install', ['--profile', 'all']);
  assert.equal(installed.status, 0, installed.stderr);
  const doctor = command(home, 'doctor', ['--profile', 'baseline,fleet']);
  assert.equal(doctor.status, 0, doctor.stderr);
  const manifest = JSON.parse(readFileSync(join(root, 'hooks.manifest.json'), 'utf8'));
  const claudeSettings = JSON.parse(readFileSync(join(home, '.claude', 'settings.json'), 'utf8'));
  const claudeManaged = Object.values(claudeSettings.hooks).flat().flatMap((g) => g.hooks)
    .filter((h) => h.command.includes('/.siso/agent-hooks/'));
  const expectedClaude = Object.values(manifest.profiles.baseline.claude.events).flat().length
    + Object.values(manifest.profiles.fleet.claude.events).flat().length;
  assert.equal(claudeManaged.length, expectedClaude);
  assert.ok(existsSync(join(home, '.gemini', 'config', 'hooks.json')));
  assert.ok(existsSync(join(home, '.siso', 'agent-hooks', manifest.version, 'mods', 'siso-warm', '.claude-plugin', 'plugin.json')));
  assert.equal(command(home, 'install', ['--profile', 'unknown']).status, 2);
});

test('install preserves unrelated existing hooks', () => {
  const home = mkdtempSync(join(tmpdir(), 'siso-hooks-home-'));
  mkdirSync(join(home, '.claude'), { recursive: true });
  writeFileSync(join(home, '.claude', 'settings.json'), JSON.stringify({
    hooks: { SessionStart: [{ hooks: [{ type: 'command', command: 'existing-hook' }] }] }
  }));
  assert.equal(command(home, 'install').status, 0);
  const settings = JSON.parse(readFileSync(join(home, '.claude', 'settings.json'), 'utf8'));
  assert.ok(settings.hooks.SessionStart.some((group) =>
    group.hooks.some((hook) => hook.command === 'existing-hook')));
  assert.ok(existsSync(join(home, '.codex', 'hooks.json')));
});

test('uninstall preserves unrelated commands that share a managed group', () => {
  const home = mkdtempSync(join(tmpdir(), 'siso-hooks-home-'));
  assert.equal(command(home, 'install').status, 0);
  const path = join(home, '.claude', 'settings.json');
  const settings = JSON.parse(readFileSync(path, 'utf8'));
  const managedGroup = settings.hooks.SessionStart.find((group) =>
    group.hooks.some((hook) => hook.command.includes('/.siso/agent-hooks/')));
  managedGroup.hooks.push({ type: 'command', command: 'keep-me' });
  writeFileSync(path, JSON.stringify(settings));
  assert.equal(command(home, 'uninstall').status, 0);
  const after = JSON.parse(readFileSync(path, 'utf8'));
  assert.ok(after.hooks.SessionStart.some((group) =>
    group.hooks.some((hook) => hook.command === 'keep-me')));
});

test('doctor requires exact commands in the exact event', () => {
  const home = mkdtempSync(join(tmpdir(), 'siso-hooks-home-'));
  assert.equal(command(home, 'install').status, 0);
  const path = join(home, '.claude', 'settings.json');
  const settings = JSON.parse(readFileSync(path, 'utf8'));
  const firstManaged = Object.values(settings.hooks).flat().find((group) =>
    group.hooks.some((hook) => hook.command.includes('/.siso/agent-hooks/')));
  firstManaged.hooks[0].command = `true # ${firstManaged.hooks[0].command}`;
  writeFileSync(path, JSON.stringify(settings));
  assert.notEqual(command(home, 'doctor').status, 0);
});

test('missing option values fail instead of targeting the real home', () => {
  const result = spawnSync(process.execPath, [cli, 'install', '--dry-run', '--home'], { encoding: 'utf8' });
  assert.notEqual(result.status, 0);
});

test('unknown and missing operations fail while explicit help succeeds', () => {
  assert.equal(spawnSync(process.execPath, [cli, 'instal'], { encoding: 'utf8' }).status, 2);
  assert.equal(spawnSync(process.execPath, [cli], { encoding: 'utf8' }).status, 2);
  assert.equal(spawnSync(process.execPath, [cli, 'help'], { encoding: 'utf8' }).status, 0);
});

test('doctor rejects duplicate managed groups and modified payload files', () => {
  const home = mkdtempSync(join(tmpdir(), 'siso-hooks-home-'));
  assert.equal(command(home, 'install').status, 0);
  const path = join(home, '.claude', 'settings.json');
  const settings = JSON.parse(readFileSync(path, 'utf8'));
  settings.hooks.SessionStart.push(structuredClone(settings.hooks.SessionStart.at(-1)));
  writeFileSync(path, JSON.stringify(settings));
  assert.notEqual(command(home, 'doctor').status, 0);

  assert.equal(command(home, 'install').status, 0);
  const manifest = JSON.parse(readFileSync(join(root, 'hooks.manifest.json'), 'utf8'));
  const installed = join(home, '.siso', 'agent-hooks', manifest.version, manifest.hooks[0].file);
  writeFileSync(installed, `${readFileSync(installed, 'utf8')}\n// altered\n`);
  assert.notEqual(command(home, 'doctor').status, 0);
});

test('doctor rejects stale SISO hook versions', () => {
  const home = mkdtempSync(join(tmpdir(), 'siso-hooks-home-'));
  assert.equal(command(home, 'install').status, 0);
  const path = join(home, '.codex', 'hooks.json');
  const settings = JSON.parse(readFileSync(path, 'utf8'));
  settings.hooks.Stop.push({ hooks: [{ type: 'command', command: "node '/tmp/seat/.siso/agent-hooks/0.0.9/hooks/verify-stop.mjs'" }] });
  writeFileSync(path, JSON.stringify(settings));
  assert.notEqual(command(home, 'doctor').status, 0);
});

test('install --native resolves SISO_NATIVE_BIN_DIR, skips non-executable files, and honors disable switches', () => {
  const home = mkdtempSync(join(tmpdir(), 'siso-hooks-native-'));
  const customDir = mkdtempSync(join(tmpdir(), 'siso-native-bin-'));
  const safetyFile = 'hooks/safety-guard.mjs';
  const safetySha = createHash('sha256').update(readFileSync(join(root, safetyFile))).digest('hex');
  const fakeBin = join(customDir, 'siso-hook-fast');
  const rulesJson = JSON.stringify({ id: 'deadbeef00000001', hooks: { 'safety-guard': { [safetySha]: safetyFile } } });
  writeFileSync(fakeBin, `#!/bin/sh\nif [ "$1" = "rules" ]; then printf '%s\\n' '${rulesJson}'; exit 0; fi\nexit 0\n`);
  chmodSync(fakeBin, 0o755);

  // Non-executable stub in default dir must be skipped in favor of SISO_NATIVE_BIN_DIR
  mkdirSync(join(home, '.siso', 'native', 'bin'), { recursive: true });
  writeFileSync(join(home, '.siso', 'native', 'bin', 'siso-hook-fast'), 'not executable\n');
  chmodSync(join(home, '.siso', 'native', 'bin', 'siso-hook-fast'), 0o644);

  const runEnv = (op, extraEnv = {}) => spawnSync(
    process.execPath,
    [cli, op, '--home', home, '--native'],
    { encoding: 'utf8', env: { ...process.env, SISO_NATIVE_BIN_DIR: customDir, SISO_NATIVE_DISABLE: '', SISO_NATIVE_DISABLE_IDS: '', ...extraEnv } }
  );

  assert.equal(runEnv('install').status, 0);
  assert.equal(runEnv('doctor').status, 0);
  const settings = JSON.parse(readFileSync(join(home, '.claude', 'settings.json'), 'utf8'));
  const safetyCmd = settings.hooks.PreToolUse.flatMap((g) => g.hooks).map((h) => h.command).find((c) => c.includes('hooks/safety-guard.mjs'));
  assert.ok(safetyCmd.includes(fakeBin) && safetyCmd.includes('--rules'), safetyCmd);

  // SISO_NATIVE_DISABLE_IDS (with whitespace) forces Node fallback
  assert.equal(runEnv('install', { SISO_NATIVE_DISABLE_IDS: 'other, siso-hook-fast' }).status, 0);
  const settingsOff = JSON.parse(readFileSync(join(home, '.claude', 'settings.json'), 'utf8'));
  const safetyOff = settingsOff.hooks.PreToolUse.flatMap((g) => g.hooks).map((h) => h.command).find((c) => c.includes('hooks/safety-guard.mjs'));
  assert.ok(safetyOff.startsWith('node '), safetyOff);

  // ~/.siso/native/off/siso-hook-fast forces Node fallback
  mkdirSync(join(home, '.siso', 'native', 'off'), { recursive: true });
  writeFileSync(join(home, '.siso', 'native', 'off', 'siso-hook-fast'), '');
  assert.equal(runEnv('install').status, 0);
  const settingsFileOff = JSON.parse(readFileSync(join(home, '.claude', 'settings.json'), 'utf8'));
  const safetyFileOff = settingsFileOff.hooks.PreToolUse.flatMap((g) => g.hooks).map((h) => h.command).find((c) => c.includes('hooks/safety-guard.mjs'));
  assert.ok(safetyFileOff.startsWith('node '), safetyFileOff);
});
