import test from 'node:test';
import assert from 'node:assert/strict';
import { chmodSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { buildOutcomeReceipt, recordOutcomeReceipt, SCHEMA } from '../hooks/lib/outcome-receipt.mjs';

const hooksRoot = resolve(import.meta.dirname, '..');
const repoRoot = resolve(hooksRoot, '..', '..');
const receiptCli = join(repoRoot, 'runtime', 'outcomes', 'receipt.py');
const overlayDir = fileURLToPath(new URL('./fixtures/overlay', import.meta.url));

function runHook(relHook, payload, env = {}, args = []) {
  return spawnSync(process.execPath, [join(hooksRoot, 'hooks', relHook), ...args], {
    input: JSON.stringify(payload),
    encoding: 'utf8',
    env: { ...process.env, SISO_OVERLAY: overlayDir, ...env },
  });
}

function makeTempRepo(t, { broken = false } = {}) {
  const dir = mkdtempSync(join(tmpdir(), 'outcome-repo-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const put = (rel, text) => {
    mkdirSync(dirname(join(dir, rel)), { recursive: true });
    writeFileSync(join(dir, rel), text);
  };
  const git = (...args) =>
    assert.equal(
      spawnSync('git', ['-C', dir, '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', ...args]).status,
      0,
      args.join(' '),
    );
  put('src/app.ts', 'export const ok = true;\n');
  put(
    '.agents/hooks/stop-verify.sh',
    'grep -q broken src/app.ts || exit 0\necho "BLOCKED (stop-verify): src/app.ts failed" >&2\nexit 2\n',
  );
  git('init', '-q');
  git('add', '-A');
  git('commit', '-q', '-m', 'init');
  git('remote', 'add', 'origin', 'https://github.com/siso-os/example-demo.git');
  put('src/app.ts', broken ? 'export const broken = true;\n' : 'export const ok = 2;\n');
  return dir;
}

test('verify-stop, end-check, and merge-guard emit valid secret-free siso.outcome-receipt/1 rows readable by receipt.py', (t) => {
  const outDir = mkdtempSync(join(tmpdir(), 'siso-outcomes-'));
  const stateDir = mkdtempSync(join(tmpdir(), 'siso-outcome-state-'));
  t.after(() => {
    rmSync(outDir, { recursive: true, force: true });
    rmSync(stateDir, { recursive: true, force: true });
  });
  const baseEnv = { SISO_OUTCOMES_DIR: outDir, SISO_STATE_HOME: stateDir };

  // 1. verify-stop: block on unverified mutation, then pass on verified transcript
  const mutTranscript = join(stateDir, 'mut.jsonl');
  writeFileSync(
    mutTranscript,
    JSON.stringify({
      type: 'assistant',
      message: {
        content: [{ type: 'tool_use', id: 'u1', name: 'Edit', input: { file_path: 'src/a.ts' } }],
      },
    }) + '\n',
  );
  const vsBlock = runHook(
    'verify-stop.mjs',
    {
      session_id: 'vs-block',
      cwd: '/tmp/example-app',
      transcript_path: mutTranscript,
      last_assistant_message: 'Done and fixed.',
    },
    baseEnv,
  );
  assert.equal(vsBlock.status, 0, vsBlock.stderr);
  assert.equal(JSON.parse(vsBlock.stdout).decision, 'block');

  const okTranscript = join(stateDir, 'ok.jsonl');
  writeFileSync(
    okTranscript,
    [
      { type: 'assistant', message: { content: [{ type: 'tool_use', id: 'u2', name: 'Edit', input: { file_path: 'src/a.ts' } }] } },
      { type: 'assistant', message: { content: [{ type: 'tool_use', id: 'u3', name: 'Bash', input: { command: 'npm test' } }] } },
      { type: 'user', message: { content: [{ type: 'tool_result', tool_use_id: 'u3', is_error: false }] } },
    ]
      .map((row) => JSON.stringify(row))
      .join('\n') + '\n',
  );
  const vsPass = runHook(
    'verify-stop.mjs',
    {
      session_id: 'vs-pass',
      cwd: '/tmp/example-app',
      transcript_path: okTranscript,
      last_assistant_message: 'Done and fixed.',
    },
    baseEnv,
  );
  assert.equal(vsPass.status, 0, vsPass.stderr);
  assert.equal(vsPass.stdout.trim(), '');

  // 2. end-check: block on broken repo, then pass on clean repo
  const brokenRepo = makeTempRepo(t, { broken: true });
  const ecBlock = runHook('end-check.mjs', { hook_event_name: 'Stop', stop_hook_active: false, cwd: brokenRepo }, baseEnv);
  assert.equal(ecBlock.status, 0, ecBlock.stderr);
  assert.equal(JSON.parse(ecBlock.stdout).decision, 'block');

  const cleanRepo = makeTempRepo(t, { broken: false });
  const ecPass = runHook('end-check.mjs', { hook_event_name: 'Stop', stop_hook_active: false, cwd: cleanRepo }, baseEnv);
  assert.equal(ecPass.status, 0, ecPass.stderr);
  assert.equal(ecPass.stdout.trim(), '');

  // 3. merge-guard: block on force push, pass on green PR merge via stub gh
  const fakeGh = join(stateDir, 'gh-stub');
  writeFileSync(
    fakeGh,
    `#!/bin/sh
case "$*" in
  *"pr view"*) echo '{"number":7,"url":"https://github.com/siso-os/example-demo/pull/7","headRefOid":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","baseRefName":"main"}' ;;
  *"check-runs"*) echo '{"check_runs":[{"name":"ci","status":"completed","conclusion":"success","started_at":"2026-01-01T00:00:00Z"}]}' ;;
  *"/status"*) echo '{"statuses":[]}' ;;
  *) echo '[]' ;;
esac
`,
  );
  chmodSync(fakeGh, 0o755);

  const mgBlock = runHook(
    'merge-guard.mjs',
    { tool_name: 'Bash', cwd: cleanRepo, tool_input: { command: 'git push --force origin main' } },
    baseEnv,
  );
  assert.equal(mgBlock.status, 0, mgBlock.stderr);
  assert.equal(JSON.parse(mgBlock.stdout).hookSpecificOutput.permissionDecision, 'deny');

  const mgPass = runHook(
    'merge-guard.mjs',
    { tool_name: 'Bash', cwd: cleanRepo, tool_input: { command: 'gh pr merge 7 --repo siso-os/example-demo --squash' } },
    { ...baseEnv, SISO_MERGE_GUARD_GH: fakeGh },
  );
  assert.equal(mgPass.status, 0, mgPass.stderr);
  assert.equal(mgPass.stdout.trim(), '');

  // Verify ledger contents and cross-validate with runtime/outcomes/receipt.py
  const ledgerPath = join(outDir, 'receipts.jsonl');
  const raw = readFileSync(ledgerPath, 'utf8');
  const rows = raw.trim().split('\n').map((line) => JSON.parse(line));
  assert.equal(rows.length, 6);
  assert.deepEqual(
    rows.map((r) => [r.hook, r.verdict]),
    [
      ['verify-stop', 'block'],
      ['verify-stop', 'pass'],
      ['end-check', 'block'],
      ['end-check', 'pass'],
      ['merge-guard', 'block'],
      ['merge-guard', 'pass'],
    ],
  );
  for (const row of rows) {
    assert.equal(row.schema, SCHEMA);
    assert.deepEqual(Object.keys(row).sort(), ['duration_ms', 'hook', 'reason', 'repo', 'schema', 'ts', 'verdict']);
    assert.equal(typeof row.duration_ms, 'number');
    assert.ok(row.duration_ms >= 0);
  }

  const verified = spawnSync('python3', ['-B', receiptCli, 'verify', ledgerPath], { encoding: 'utf8' });
  assert.equal(verified.status, 0, verified.stderr);
  assert.deepEqual(JSON.parse(verified.stdout), { receipts: 6, valid: true });

  const summarized = spawnSync(
    'python3',
    ['-B', receiptCli, 'summarize', ledgerPath, '--declared-attribution-class', '1'],
    { encoding: 'utf8' },
  );
  assert.equal(summarized.status, 0, summarized.stderr);
  const summary = JSON.parse(summarized.stdout);
  assert.equal(summary.events, 6);
  assert.deepEqual(
    summary.targets.map((x) => [x.target_id, x.passes, x.failures]),
    [
      ['hook:end-check', 1, 1],
      ['hook:merge-guard', 1, 1],
      ['hook:verify-stop', 1, 1],
    ],
  );
});

test('outcome-receipt redacts secrets/home paths and never fails hooks when outcomes dir is unwritable', (t) => {
  const dir = mkdtempSync(join(tmpdir(), 'siso-outcomes-ro-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const blockingFile = join(dir, 'not-a-dir');
  writeFileSync(blockingFile, 'x');

  // Unwritable target fails open and returns null without throwing
  const skipped = recordOutcomeReceipt(
    { hook: 'verify-stop', repo: 'siso-os/agent-os', verdict: 'pass', reason: 'ok', durationMs: 3 },
    { SISO_OUTCOMES_DIR: blockingFile },
  );
  assert.equal(skipped, null);

  // Secret & path sanitization
  const fakeGh = ['ghp', '1234567890abcdefghij1234567890'].join('_');
  const fakeHome = '/home/user/project';
  const row = buildOutcomeReceipt({
    hook: 'merge-guard',
    cwd: fakeHome,
    verdict: 'block',
    reason: `denied at ${fakeHome} with token ${fakeGh} and api_key=supersecret99`,
    durationMs: 12.7,
  });
  assert.equal(row.repo, 'project');
  assert.equal(row.duration_ms, 13);
  assert.ok(!row.reason.includes(fakeGh));
  assert.ok(!row.reason.includes('/home/user'));
  assert.ok(!row.reason.includes('supersecret99'));
  assert.match(row.reason, /<home>/);
  assert.match(row.reason, /\[REDACTED\]/);
});
