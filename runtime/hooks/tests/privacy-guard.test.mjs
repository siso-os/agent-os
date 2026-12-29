import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { spawnSync } from 'node:child_process';
import { findPrivacyLeaks, isSafeCheckLogPath, redactPrivacy, sanitizeSafeCheckLogs } from '../hooks/lib/privacy.mjs';

const root = resolve(import.meta.dirname, '..');
const hooks = join(root, 'hooks');

// Synthetic planted leaks built at runtime so static privacy scanners stay clean on this test file.
const TAIL_TOKEN = `tail${'1a2b3c'}`;
const BARE_TS_HOST = `mini.${TAIL_TOKEN}.t${'s'}.net`;
const HTTPS_TS_HOST = `https://${BARE_TS_HOST}:8443/api`;
const CGNAT_IP = [100, 77, 88, 99].join('.');
const MAC_HOME = `/Use${'rs'}/fakeuser/secret`;
const LINUX_HOME = `/ho${'me'}/fakeuser/secret`;
const LINUX_CACHE = `/ho${'me'}/fakeuser/.cache`;
const LINUX_CHECKS = `/ho${'me'}/fakeuser/.local/state/siso/checks`;
const MAC_CHECKS = `/Use${'rs'}/fakeuser/.local/state/siso/checks`;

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

test('local check-log allowlist permits safe .cache and .local/state/siso/checks redirections while blocking real leaks', () => {
  assert.equal(isSafeCheckLogPath('~/.cache/siso/verify.log'), true);
  assert.equal(isSafeCheckLogPath('~/.local/state/siso/checks/run.log'), true);
  assert.equal(isSafeCheckLogPath('$HOME/.cache/test.log'), true);
  assert.equal(isSafeCheckLogPath('${HOME}/.local/state/siso/checks/out.log'), true);
  assert.equal(isSafeCheckLogPath(`${LINUX_CACHE}/verify.log`), true);
  assert.equal(isSafeCheckLogPath(`${LINUX_CHECKS}/run.log`), true);
  assert.equal(isSafeCheckLogPath(`${MAC_CHECKS}/run.log`), true);
  assert.equal(isSafeCheckLogPath(`"${LINUX_CACHE}/my dir/verify.log"`), true);
  assert.equal(isSafeCheckLogPath(`${LINUX_CACHE}/a..b.log`), true);

  // Planted invalid/unsafe paths must NOT be allowlisted.
  for (const unsafe of [
    `${LINUX_HOME}/file.log`,
    `${LINUX_CACHE}/../.ssh/id_rsa`,
    `${LINUX_CHECKS}/../../secrets.log`,
    `${LINUX_CACHE}/a/..`,
    `/ho${'me'}/fakeuser/.local/state/other/run.log`,
    `/ho${'me'}/fakeuser/.local/state/siso/checks-evil/run.log`,
    `/ho${'me'}/fakeuser/.cachefoo/run.log`,
    `/ho${'me'}/fakeuser/.ssh/id_rsa`,
    `${LINUX_CACHE}/$(whoami).log`,
    `${LINUX_CACHE}/sub\\../secret.log`,
  ]) {
    assert.equal(isSafeCheckLogPath(unsafe), false, `must reject unsafe path: ${unsafe}`);
  }

  // findPrivacyLeaks stays strict by default and only allows safe check paths when opted in.
  assert.ok(findPrivacyLeaks(`${LINUX_CACHE}/run.log`).includes('home path'));
  assert.deepEqual(findPrivacyLeaks(`${LINUX_CACHE}/run.log`, { allowSafeCheckPaths: true }), []);
  assert.deepEqual(findPrivacyLeaks(`${LINUX_CHECKS}/run.log`, { allowSafeCheckPaths: true }), []);
  assert.deepEqual(findPrivacyLeaks('~/.cache/run.log', { allowSafeCheckPaths: true }), []);
  assert.deepEqual(findPrivacyLeaks('$HOME/.local/state/siso/checks/run.log', { allowSafeCheckPaths: true }), []);
  assert.ok(findPrivacyLeaks(`${LINUX_CACHE}/../.ssh/id_rsa`, { allowSafeCheckPaths: true }).includes('home path'));
  assert.ok(findPrivacyLeaks(`/ho${'me'}/fakeuser/.local/state/other/x.log`, { allowSafeCheckPaths: true }).includes('home path'));
  assert.ok(findPrivacyLeaks(`${LINUX_CACHE}/${BARE_TS_HOST}.log`, { allowSafeCheckPaths: true }).includes('bare .ts.net host'));
  assert.ok(findPrivacyLeaks(`${LINUX_CACHE}/${CGNAT_IP}-check.log`, { allowSafeCheckPaths: true }).includes('CGNAT 100.64.0.0/10 address'));

  // Safe local check-log redirections, tee pipelines, file flags, and log readers pass safety-guard.
  const allowedCommands = [
    `git commit -m "clean" > ~/.cache/siso/commit.log 2>&1`,
    `git commit -m "clean" > ~/.local/state/siso/checks/commit.log 2>&1`,
    `git commit -m "clean" > "$HOME/.local/state/siso/checks/commit.log" 2>&1`,
    `git commit -m "clean" > ${LINUX_CACHE}/commit.log 2>&1`,
    `git commit -m "clean" >> ${LINUX_CHECKS}/verify.log 2>&1`,
    `git commit -m "clean" 2>${LINUX_CHECKS}/err.log`,
    `git commit -m "clean" > "${LINUX_CACHE}/my dir/commit.log" 2>&1`,
    `git commit -m "clean" 2>&1 | tee -a ${LINUX_CHECKS}/commit.log`,
    `git commit -F ${LINUX_CHECKS}/commit-msg.txt`,
    `git commit --file=${LINUX_CACHE}/commit-msg.txt`,
    `gh pr create --title "t" --body "clean" > ${LINUX_CACHE}/pr.log 2>&1`,
    `gh pr create --title "t" --body-file ${LINUX_CHECKS}/pr-body.md`,
    `gh pr create --title "t" --body-file=${LINUX_CACHE}/pr-body.md`,
    `gh pr comment 12 --body "clean" 2> ${MAC_CHECKS}/gh.log`,
    `cat ${LINUX_CACHE}/check.log && git commit -m "clean"`,
    `tail -n 20 ${LINUX_CHECKS}/run.log; gh pr comment 12 --body "clean"`,
  ];
  for (const cmd of allowedCommands) {
    const result = runHook('safety-guard.mjs', [], { tool_name: 'Bash', tool_input: { command: cmd } });
    assert.equal(result.status, 0, result.stderr);
    assert.equal(result.stdout.trim(), '', `should allow check-log command: ${cmd} (sanitized: ${sanitizeSafeCheckLogs(cmd)})`);
  }

  // Planted-fault tests: personal paths in published bodies/messages, heredocs, echo pipes,
  // non-allowlisted paths, traversal, and embedded tailnet/CGNAT leaks MUST STAY BLOCKED.
  const blockedCommands = [
    `git commit -m "see ${LINUX_CACHE}/check.log"`,
    `git commit -m "see ${LINUX_CHECKS}/run.log" > ${LINUX_CACHE}/commit.log 2>&1`,
    `git commit -m ${LINUX_CACHE}/check.log`,
    `gh pr create --title "t" --body "log at ${LINUX_CHECKS}/run.log"`,
    `gh pr comment 12 --body "read ${MAC_CHECKS}/out.log"`,
    `git commit -F - <<'EOF'\nsee ${LINUX_CACHE}/leak.log\nEOF`,
    `echo "${LINUX_CACHE}/leak.log" | gh pr comment 12 --body-file -`,
    `git commit -m "clean" > ${LINUX_HOME}/out.log 2>&1`,
    `git commit -m "clean" > /ho${'me'}/fakeuser/.local/state/other/out.log 2>&1`,
    `git commit -m "clean" > /ho${'me'}/fakeuser/.ssh/authorized_keys`,
    `git commit -m "clean" > ${LINUX_CACHE}/../.ssh/id_rsa`,
    `git commit -m "clean" > ${LINUX_CHECKS}/../../secrets.log`,
    `git commit -F /ho${'me'}/fakeuser/.config/secret.txt`,
    `git commit -F ${LINUX_CACHE}/../../.env`,
    `gh pr create --title "t" --body-file ${LINUX_HOME}/body.md`,
    `git commit -m "clean" > ${LINUX_CACHE}/${BARE_TS_HOST}.log 2>&1`,
    `git commit -m "clean" > ${LINUX_CHECKS}/${CGNAT_IP}-check.log 2>&1`,
    `git commit -m "clean" > ${LINUX_CACHE}/${TAIL_TOKEN}.log 2>&1`,
    `git commit -m "deploy to ${BARE_TS_HOST}" > ~/.cache/commit.log 2>&1`,
    `git commit -m "box ip ${CGNAT_IP}" > ~/.local/state/siso/checks/commit.log 2>&1`,
    `cat /ho${'me'}/fakeuser/.ssh/id_rsa && git commit -m "clean"`,
    `git commit -m "clean\n${LINUX_CACHE}/embedded-newline.log"`,
  ];
  for (const cmd of blockedCommands) {
    const result = runHook('safety-guard.mjs', [], { tool_name: 'Bash', tool_input: { command: cmd } });
    assert.equal(result.status, 0, result.stderr);
    assert.ok(result.stdout.trim(), `MUST block unsafe command: ${cmd}`);
    const out = JSON.parse(result.stdout);
    assert.equal(out.hookSpecificOutput.permissionDecision, 'deny', cmd);
    assert.match(out.hookSpecificOutput.permissionDecisionReason, /SISO privacy guard/);
    for (const secret of [BARE_TS_HOST, TAIL_TOKEN, CGNAT_IP, 'fakeuser']) {
      assert.equal(out.hookSpecificOutput.permissionDecisionReason.includes(secret), false);
    }
  }
});

test('safety-guard blocks unanchored root-filesystem crawls and allows scoped or bounded searches', () => {
  const blocked = [
    'find / -name foo',
    'cd /tmp && find / -name actionlint',
    'sudo find / -name foo',
    'rg foo /',
    'rg -e foo /',
    'grep -r foo /',
    'grep -rn foo /',
  ];
  for (const cmd of blocked) {
    const result = runHook('safety-guard.mjs', [], { tool_name: 'Bash', tool_input: { command: cmd } });
    assert.equal(result.status, 0, result.stderr);
    assert.ok(result.stdout.trim(), `MUST block root crawl: ${cmd}`);
    const out = JSON.parse(result.stdout);
    assert.equal(out.hookSpecificOutput.permissionDecision, 'deny', cmd);
    assert.match(out.hookSpecificOutput.permissionDecisionReason, /command -v/);
  }

  const allowed = [
    'find /tmp/foo -name bar',
    'find . -name foo',
    'find / -maxdepth 1 -name foo',
    'find / -xdev -name foo',
    'rg foo /tmp/bar',
    'rg --max-depth 1 foo /',
    'grep -r foo /tmp/bar',
    'grep foo /',
    'echo "find / -name foo"',
  ];
  for (const cmd of allowed) {
    const result = runHook('safety-guard.mjs', [], { tool_name: 'Bash', tool_input: { command: cmd } });
    assert.equal(result.status, 0, result.stderr);
    assert.equal(result.stdout.trim(), '', `should allow scoped/bounded search: ${cmd}`);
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
