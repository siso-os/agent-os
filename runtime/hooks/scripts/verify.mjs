#!/usr/bin/env node
import { existsSync, readFileSync } from 'node:fs';
import { join, resolve } from 'node:path';
import { spawnSync } from 'node:child_process';
import { findPrivacyLeaks } from '../hooks/lib/privacy.mjs';

const root = resolve(import.meta.dirname, '..');
const manifest = JSON.parse(readFileSync(join(root, 'hooks.manifest.json'), 'utf8'));
const failures = [];
const privatePatterns = [
  ['ANTHROPIC', 'AUTH', 'TOKEN'].join('_'),
  ['OPENAI', 'API', 'KEY'].join('_'),
  ['.minimax', 'key'].join('-')
];

const inventory = spawnSync('git', ['ls-files', '--cached', '--others', '--exclude-standard'], {
  cwd: root,
  encoding: 'utf8'
});
if (inventory.status !== 0) failures.push('could not enumerate publishable files');
for (const relativePath of inventory.stdout.split('\n').filter(Boolean)) {
  const path = join(root, relativePath);
  if (!existsSync(path)) continue;
  const source = readFileSync(path);
  if (source.includes(0)) continue;
  const text = source.toString('utf8');
  for (const pattern of privatePatterns) {
    if (text.includes(pattern)) failures.push(`${relativePath}: forbidden public pattern ${pattern}`);
  }
  for (const leakKind of findPrivacyLeaks(text, { allowPlaceholders: true })) {
    failures.push(`${relativePath}: forbidden privacy leak (${leakKind})`);
  }
}

for (const hook of manifest.hooks) {
  const path = join(root, hook.file);
  if (!existsSync(path)) {
    failures.push(`manifest file missing: ${hook.file}`);
    continue;
  }
  const syntax = spawnSync(process.execPath, ['--check', path], { encoding: 'utf8' });
  if (syntax.status !== 0) failures.push(`${hook.file}: syntax check failed`);
}

let hostProfiles = 0;
for (const [profileName, hostMap] of Object.entries(manifest.profiles || {})) {
  for (const [hostName, hostSpec] of Object.entries(hostMap || {})) {
    hostProfiles++;
    for (const mod of hostSpec.mods || []) {
      if (!existsSync(join(root, mod))) {
        failures.push(`profile ${profileName}.${hostName} references missing mod: ${mod}`);
      }
    }
    for (const entry of Object.values(hostSpec.events || {}).flat()) {
      if (!manifest.hooks.some((hook) => hook.id === entry.hook)) {
        failures.push(`profile ${profileName}.${hostName} references unknown hook: ${entry.hook}`);
      }
    }
  }
}

if (failures.length) {
  for (const failure of failures) console.error(`FAIL ${failure}`);
  process.exit(1);
}
console.log(
  `PASS hooks manifest: ${manifest.hooks.length} portable hooks, ${Object.keys(manifest.profiles).length} composable profiles (${hostProfiles} host entries)`
);
