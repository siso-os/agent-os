import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { spawnSync } from 'node:child_process';
import { isCodeMutationPayload, isMutationCommand, isVerificationCommand, responseSucceeded } from '../hooks/lib/verification.mjs';
import { checkStop, needlessAsk } from '../hooks/ask-check.mjs';
import { execSignal } from '../hooks/lib/exec-signal.mjs';

const hooks = join(resolve(import.meta.dirname, '..'), 'hooks');

test('isMutationCommand ignores read-only redirects, arrows, quoted text, and /tmp pipes', () => {
  for (const cmd of [
    'git log --format="%h -> %s" -n 5',
    'grep -rn "install" src/ 2>/dev/null',
    "awk 'NF > 1' report.txt",
    'python3 -m unittest tests/ 2>&1 | tee /tmp/out.log',
    'npm test >/tmp/test.log 2>&1',
    'mkdir -p /tmp/scratch && ls /tmp/scratch'
  ]) assert.equal(isMutationCommand(cmd), false, cmd);

  for (const cmd of [
    'sed -i "s/a/b/" src/app.ts',
    'rm -f src/old.ts',
    'echo "x" > src/file.ts',
    'git checkout -- src/app.ts',
    'npm install lodash'
  ]) assert.equal(isMutationCommand(cmd), true, cmd);
});

test('isVerificationCommand recognizes unittest, tsgo, oxlint, check-repo, and --check', () => {
  for (const cmd of [
    'python3 -B -m unittest tests/test_org.py',
    'python3 -B bin/check-repo.py',
    'npx tsgo --noEmit',
    'npm run check:fast',
    'sh -n bin/siso',
    'cargo clippy'
  ]) assert.equal(isVerificationCommand(cmd), true, cmd);
});

test('responseSucceeded accepts passing Claude Code Bash stdout containing HTTP status or exit-code text', () => {
  assert.equal(responseSucceeded({ stdout: 'ok: HTTP status 200\nfixture expects exit code 2\n', stderr: '', interrupted: false }), true);
  assert.equal(responseSucceeded({ stdout: 'Command exited with code 1\n', stderr: '', interrupted: false }), false);
  assert.equal(responseSucceeded({ stdout: 'ok', stderr: '', interrupted: true }), false);
  assert.equal(responseSucceeded({ exit_code: 0 }), true);
  assert.equal(responseSucceeded({ exit_code: 1 }), false);
});

test('isCodeMutationPayload skips markdown, logs, and /tmp edits', () => {
  assert.equal(isCodeMutationPayload({ tool_input: { file_path: '/repo/README.md' } }), false);
  assert.equal(isCodeMutationPayload({ tool_input: { file_path: '/tmp/notes.ts' } }), false);
  assert.equal(isCodeMutationPayload({ tool_input: { file_path: '/repo/src/app.ts' } }), true);
});

test('verify-stop does not block on negated completion claims or re-block a later turn', (t) => {
  const home = mkdtempSync(join(tmpdir(), 'verify-stop-killer-'));
  t.after(() => rmSync(home, { recursive: true, force: true }));
  const transcript = join(home, 't.jsonl');
  writeFileSync(transcript, '');
  const env = { ...process.env, SISO_STATE_HOME: home };
  spawnSync(process.execPath, [join(hooks, 'verification-state.mjs')], {
    input: JSON.stringify({ session_id: 's1', tool_name: 'Edit', tool_input: { file_path: '/repo/src/a.ts' } }),
    encoding: 'utf8', env
  });
  const neg = spawnSync(process.execPath, [join(hooks, 'verify-stop.mjs')], {
    input: JSON.stringify({ session_id: 's1', transcript_path: transcript, last_assistant_message: 'Not done yet; nothing fixed so far.' }),
    encoding: 'utf8', env
  });
  assert.equal(neg.stdout.trim(), '');
  const first = spawnSync(process.execPath, [join(hooks, 'verify-stop.mjs')], {
    input: JSON.stringify({ session_id: 's1', transcript_path: transcript, last_assistant_message: 'Fixed src/a.ts.' }),
    encoding: 'utf8', env
  });
  assert.equal(JSON.parse(first.stdout).decision, 'block');
  const secondTurn = spawnSync(process.execPath, [join(hooks, 'verify-stop.mjs')], {
    input: JSON.stringify({ session_id: 's1', transcript_path: transcript, last_assistant_message: 'All set.' }),
    encoding: 'utf8', env
  });
  assert.equal(secondTurn.stdout.trim(), '');
});

test('ask-check & exec-signal respect negation, subagent agent_id, and SISO_EVAL_ARM', () => {
  assert.equal(needlessAsk("You don't need me to touch that file."), null);
  assert.equal(checkStop({ agent_id: 'sub-1', last_assistant_message: 'Want me to merge it?' }), null);
  assert.equal(execSignal('PR #51 merged. PR #52 merged.', {}, { env: { SISO_EVAL_ARM: 'treatment' } }), null);
});

test('pending-stop ignores failed gh pr create that prints an existing PR URL', (t) => {
  const home = mkdtempSync(join(tmpdir(), 'pending-stop-fail-'));
  t.after(() => rmSync(home, { recursive: true, force: true }));
  const transcript = join(home, 't.jsonl');
  writeFileSync(transcript, `${JSON.stringify({ type: 'user', message: { role: 'user', content: 'go' } })}\n`);
  const env = { ...process.env, SISO_STATE_HOME: home };
  delete env.SISO_PENDING_STOP;
  spawnSync(process.execPath, [join(hooks, 'pending-stop.mjs'), 'mark'], {
    input: JSON.stringify({
      session_id: 'f1', transcript_path: transcript, tool_name: 'Bash',
      tool_input: { command: 'gh pr create --fill' },
      tool_response: { exit_code: 1, stderr: 'a pull request already exists: https://github.com/example-org/siso/pull/990' }
    }),
    encoding: 'utf8', env
  });
  const out = spawnSync(process.execPath, [join(hooks, 'pending-stop.mjs'), 'stop'], {
    input: JSON.stringify({ session_id: 'f1', transcript_path: transcript, stop_hook_active: false }),
    encoding: 'utf8', env
  });
  assert.equal(out.stdout.trim(), '');
});
