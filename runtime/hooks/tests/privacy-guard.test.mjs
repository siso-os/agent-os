import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { spawnSync } from 'node:child_process';
import { findPrivacyLeaks, redactPrivacy } from '../hooks/lib/privacy.mjs';

const root = resolve(import.meta.dirname, '..');
const hooks = join(root, 'hooks');

// Synthetic planted leaks built at runtime so static privacy scanners stay clean on this test file.
const TAIL_TOKEN = `tail${'1a2b3c'}`;
const BARE_TS_HOST = `mini.${TAIL_TOKEN}.t${'s'}.net`;
const HTTPS_TS_HOST = `https://${BARE_TS_HOST}:8443/api`;
const CGNAT_IP = [100, 77, 88, 99].join('.');
const MAC_HOME = `/Use${'rs'}/fakeuser/secret`;
const LINUX_HOME = `/ho${'me'}/fakeuser/secret`;

function runHook(file, args, payload, env = {}) {
  return spawnSync(process.execPath, [join(hooks, file), ...args], {
    input: JSON.stringify(payload),
    encoding: 'utf8',
    env: { ...process.env, SISO_OVERLAY: '0', ...env },
  });
}

test('redactPrivacy strips bare .ts.net, tailnet tokens, CGNAT 100.64/10, and home paths', () => {
  const sample = `ssh ${BARE_TS_HOST} curl ${HTTPS_TS_HOST} id=${TAIL_TOKEN} ip=${CGNAT_IP} mac=${MAC_HOME} lin=${LINUX_HOME}`;
  const cleaned = redactPrivacy(sample);
  for (const leak of [BARE_TS_HOST, TAIL_TOKEN, CGNAT_IP, 'fakeuser', `/Use${'rs'}/`, `/ho${'me'}/`]) {
    assert.equal(cleaned.includes(leak), false, `leak survived redaction: ${leak}`);
  }
  assert.match(cleaned, /<private-host>/);
  assert.match(cleaned, /<private-tailnet>/);
  assert.match(cleaned, /<private-ip>/);
  assert.match(cleaned, /<home>/);

  // Boundaries of 100.64.0.0/10
  assert.equal(redactPrivacy(`ip ${[100, 64, 0, 1].join('.')}`), 'ip <private-ip>');
  assert.equal(redactPrivacy(`ip ${[100, 127, 255, 254].join('.')}`), 'ip <private-ip>');
  const lowOut = [100, 63, 1, 1].join('.');
  const highOut = [100, 128, 0, 1].join('.');
  assert.equal(redactPrivacy(`ip ${lowOut}`), `ip ${lowOut}`);
  assert.equal(redactPrivacy(`ip ${highOut}`), `ip ${highOut}`);
});

test('findPrivacyLeaks detects all planted leak classes and stays quiet on clean text', () => {
  assert.deepEqual(findPrivacyLeaks('clean text 192.0.2.1 example.com'), []);
  assert.ok(findPrivacyLeaks(`ssh ${BARE_TS_HOST}`).includes('bare .ts.net host'));
  assert.ok(findPrivacyLeaks(`token ${TAIL_TOKEN}`).includes('tailnet token'));
  assert.ok(findPrivacyLeaks(`ping ${CGNAT_IP}`).includes('CGNAT 100.64.0.0/10 address'));
  assert.ok(findPrivacyLeaks(`cat ${MAC_HOME}`).includes('home path'));
  assert.ok(findPrivacyLeaks(`cat ${LINUX_HOME}`).includes('home path'));
});

test('safety-guard denies outbound commit/gh commands containing planted tailnet, CGNAT, or home leaks', () => {
  const blockedCommands = [
    `git commit -m "deploy to ${BARE_TS_HOST}"`,
    `git commit -m "tailnet ${TAIL_TOKEN}"`,
    `gh pr comment 12 --body "box ip ${CGNAT_IP}"`,
    `gh pr create --title "t" --body "read ${MAC_HOME}"`,
    `gh issue create --title "t" --body "path ${LINUX_HOME}"`,
  ];

  for (const cmd of blockedCommands) {
    const result = runHook('safety-guard.mjs', [], { tool_name: 'Bash', tool_input: { command: cmd } });
    assert.equal(result.status, 0, result.stderr);
    const out = JSON.parse(result.stdout);
    assert.equal(out.hookSpecificOutput.permissionDecision, 'deny', cmd);
    assert.match(out.hookSpecificOutput.permissionDecisionReason, /SISO privacy guard/);
    for (const secret of [BARE_TS_HOST, TAIL_TOKEN, CGNAT_IP, 'fakeuser']) {
      assert.equal(out.hookSpecificOutput.permissionDecisionReason.includes(secret), false);
    }
  }

  // Local working-directory selectors before clean commit messages remain allowed.
  for (const allowed of [
    `cd ${MAC_HOME} && git commit -m "clean commit message"`,
    `git -C ${LINUX_HOME} commit -m "clean commit message"`,
    `echo "local diagnostic ${CGNAT_IP}"`,
  ]) {
    const result = runHook('safety-guard.mjs', [], { tool_name: 'Bash', tool_input: { command: allowed } });
    assert.equal(result.status, 0, result.stderr);
    assert.equal(result.stdout.trim(), '', `should allow: ${allowed}`);
  }
});

test('telemetry hooks redact planted tailnet, CGNAT, and home leaks before persisting state', () => {
  const dir = mkdtempSync(join(tmpdir(), 'siso-privacy-hooks-'));
  try {
    const env = { SISO_STATE_HOME: dir };
    const dirtyCwd = `${MAC_HOME}/${BARE_TS_HOST}/${CGNAT_IP}`;

    const stateRes = runHook('agent-state.mjs', ['working'], { session_id: 'priv-1', cwd: dirtyCwd }, env);
    assert.equal(stateRes.status, 0, stateRes.stderr);

    const cpRes = runHook('checkpoint.mjs', [], { session_id: 'priv-1', cwd: dirtyCwd, trigger: `pre-${TAIL_TOKEN}` }, env);
    assert.equal(cpRes.status, 0, cpRes.stderr);

    const skillRes = runHook('skill-events.mjs', [], {
      session_id: 'priv-1',
      tool_name: 'Skill',
      cwd: `${LINUX_HOME}/repo`,
      tool_input: { skill: `deploy-${CGNAT_IP}`, args: BARE_TS_HOST },
    }, env);
    assert.equal(skillRes.status, 0, skillRes.stderr);

    const persisted = [
      readFileSync(join(dir, 'agent-state', 'priv-1.json'), 'utf8'),
      readFileSync(join(dir, 'checkpoints', 'priv-1.json'), 'utf8'),
      readFileSync(join(dir, 'telemetry', 'skill-events.jsonl'), 'utf8'),
    ].join('\n');

    for (const leak of [BARE_TS_HOST, TAIL_TOKEN, CGNAT_IP, 'fakeuser', `/Use${'rs'}/`, `/ho${'me'}/`]) {
      assert.equal(persisted.includes(leak), false, `persisted state leaked: ${leak}`);
    }
    assert.match(persisted, /<home>/);
    assert.match(persisted, /<private-host>/);
    assert.match(persisted, /<private-ip>/);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
