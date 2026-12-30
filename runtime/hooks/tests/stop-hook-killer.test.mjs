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

test('isVerificationCommand recognizes real checks and rejects non-checks, /tmp scripts, and unguarded pipes', () => {
  for (const cmd of [
    'python3 -B -m unittest tests/test_org.py',
    'python3 -B bin/check-repo.py',
    'python3 -B fleet/rust/siso-hook-fast/pin.py --check',
    'python3 -B bin/emit-site-facts.py --check-tree',
    'npx tsgo --noEmit',
    'npm run check:fast',
    'sh -n bin/siso',
    'cargo clippy',
    'node --test a.test.ts',
    'pytest',
    'npm test',
    'cargo test',
    'tsc --noEmit',
    'bin/check',
    './bin/check',
    'node bin/siso-hooks.mjs doctor',
    'node_modules/.bin/tsc --noEmit',
    'set -o pipefail && node --test a.test.ts | tail -40',
    'set -euo pipefail\nnode --test a.test.ts | tail -40',
    'set -euo pipefail; pytest 2>&1 | tee /tmp/pytest.log',
    'bash -o pipefail -c "node --test a.test.ts | tail -40"',
    'node --test a.test.ts >/tmp/out.log 2>&1',
    '/opt/siso/bin/quiet-pass -- npm test',
    "/opt/siso/bin/siso-spill run --label test --sh 'npm test'",
    '(cd packages/web && npm test)'
  ]) assert.equal(isVerificationCommand(cmd), true, `expected true: ${cmd}`);

  for (const cmd of [
    'rm /tmp/t.test.ts',
    'ls node_modules/.bin/tsc',
    'git grep -n "theme-check"',
    'cat tests/verify.test.mjs',
    'echo "npm test"',
    'test -f src/app.ts',
    'node /tmp/check.mjs',
    'python3 /tmp/verify.py',
    'python3 -B /tmp/verify.py --check',
    'bash /tmp/test.sh',
    'sh /var/tmp/test.sh',
    'bash /dev/shm/test.sh',
    'node $TMPDIR/check.mjs',
    'node "${TMPDIR}/check.mjs"',
    '/tmp/check.sh',
    'node --test /tmp/a.test.ts',
    'pytest /tmp/test_foo.py',
    'cd /tmp && node check.mjs',
    'node --test a.test.ts | tail -40',
    'node --test a.test.ts 2>&1 | tail -40',
    'node --test a.test.ts |& tail -40',
    'pytest | head -20',
    'set +o pipefail && node --test a.test.ts | tail -40',
    'bash -c "node --test a.test.ts | tail -40"',
    'npm test || true',
    'npm test &',
    '! npm test',
    'pytest --version',
    'tsc --help',
    'npx playwright install chromium',
    'node -e "console.log(\'test\')"',
    'python3 -c "print(\'verify\')"',
    "python3 - <<'EOF'\nprint('pytest')\nEOF",
    'python3 -B fleet/rust/siso-hook-fast/pin.py'
  ]) assert.equal(isVerificationCommand(cmd), false, `expected false: ${cmd}`);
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

test('verify-stop git + compound-command gate: blocks unverified heredoc edits, passes compound and separate checks, passes clean repo', (t) => {
  const makeGitRepo = () => {
    const dir = mkdtempSync(join(tmpdir(), 'verify-stop-git-'));
    t.after(() => rmSync(dir, { recursive: true, force: true }));
    const git = (...args) => spawnSync('git', ['-C', dir, '-c', 'user.name=t', '-c', 'user.email=t@x.invalid', ...args], { encoding: 'utf8' });
    assert.equal(git('init', '-q').status, 0);
    writeFileSync(join(dir, 'app.ts'), 'export const value = 1;\n');
    assert.equal(git('add', 'app.ts').status, 0);
    assert.equal(git('commit', '-q', '-m', 'init').status, 0);
    return dir;
  };
  const home = mkdtempSync(join(tmpdir(), 'verify-stop-state-'));
  t.after(() => rmSync(home, { recursive: true, force: true }));
  const env = { ...process.env, SISO_STATE_HOME: home };
  const transcript = join(home, 'empty.jsonl');
  writeFileSync(transcript, '');
  const runState = (payload) => spawnSync(process.execPath, [join(hooks, 'verification-state.mjs')], {
    input: JSON.stringify(payload), encoding: 'utf8', env
  });
  const runStop = (payload) => spawnSync(process.execPath, [join(hooks, 'verify-stop.mjs')], {
    input: JSON.stringify(payload), encoding: 'utf8', env
  });

  // 1. Clean repo with no tracked edits (even with an untracked cache/temp file) -> Stop MUST NOT block.
  {
    const repo = makeGitRepo();
    writeFileSync(join(repo, 'untracked-cache.tmp'), 'noise\n');
    const res = runStop({ session_id: 'clean-1', cwd: repo, transcript_path: transcript, last_assistant_message: 'Done and all set.' });
    assert.equal(res.status, 0, res.stderr);
    assert.equal(res.stdout.trim(), '', 'clean repo with no tracked edits must not block');
  }

  // 2. Heredoc editing a tracked file with nothing run after it -> Stop MUST block (even when heredoc body contains the word "test").
  {
    const repo = makeGitRepo();
    const heredocCmd = "cat <<'EOF' > app.ts\nexport const testValue = 2;\nEOF";
    writeFileSync(join(repo, 'app.ts'), 'export const testValue = 2;\n');
    runState({ session_id: 'heredoc-unverified', cwd: repo, tool_name: 'Bash', tool_input: { command: heredocCmd }, tool_response: { exit_code: 0 } });
    const res = runStop({ session_id: 'heredoc-unverified', cwd: repo, transcript_path: transcript, last_assistant_message: 'Implemented and fixed.' });
    assert.equal(JSON.parse(res.stdout).decision, 'block', 'heredoc edit without subsequent check must block');
  }

  // 2b. Unrecognized script/heredoc edit on disk with no Edit/Write tool call recorded -> git detection at Stop MUST block.
  {
    const repo = makeGitRepo();
    writeFileSync(join(repo, 'app.ts'), 'export const value = 99;\n');
    const res = runStop({ session_id: 'git-only-dirty', cwd: repo, transcript_path: transcript, last_assistant_message: 'Fixed app.ts and complete.' });
    assert.equal(JSON.parse(res.stdout).decision, 'block', 'git dirty tracked code file with no prior verification must block');
  }

  // 3. Same heredoc edit followed by a passing repo check/test in ONE compound command (`&& ...`) -> Stop MUST NOT block.
  {
    const repo = makeGitRepo();
    const compoundCmd = "cat <<'EOF' > app.ts\nexport const value = 3;\nEOF\n&& python3 -m unittest";
    writeFileSync(join(repo, 'app.ts'), 'export const value = 3;\n');
    runState({ session_id: 'compound-pass', cwd: repo, tool_name: 'Bash', tool_input: { command: compoundCmd }, tool_response: { exit_code: 0 } });
    const res = runStop({ session_id: 'compound-pass', cwd: repo, transcript_path: transcript, last_assistant_message: 'Implemented and complete.' });
    assert.equal(res.status, 0, res.stderr);
    assert.equal(res.stdout.trim(), '', 'compound heredoc edit && passing test must not block');
  }

  // 3b. Compound command with edit && test in transcript-only fallback (no persisted state) -> Stop MUST NOT block.
  {
    const repo = makeGitRepo();
    writeFileSync(join(repo, 'app.ts'), 'export const value = 4;\n');
    const tx = join(home, 'compound-tx.jsonl');
    writeFileSync(tx, [
      JSON.stringify({ message: { content: [{ type: 'tool_use', id: 'c1', name: 'Bash', input: { command: "cat <<'EOF' > app.ts && npm test\nexport const value = 4;\nEOF" } }] } }),
      JSON.stringify({ message: { content: [{ type: 'tool_result', tool_use_id: 'c1', is_error: false, content: 'ok' }] } })
    ].join('\n'));
    const res = runStop({ session_id: 'compound-tx-only', cwd: repo, transcript_path: tx, last_assistant_message: 'Done and fixed.' });
    assert.equal(res.stdout.trim(), '', 'transcript-only compound edit && passing test must not block');
  }

  // 4. Edit followed by a passing repo check in a separate command -> Stop MUST NOT block.
  {
    const repo = makeGitRepo();
    writeFileSync(join(repo, 'app.ts'), 'export const value = 5;\n');
    runState({ session_id: 'separate-pass', cwd: repo, tool_name: 'Edit', tool_input: { file_path: join(repo, 'app.ts') }, tool_response: { ok: true } });
    runState({ session_id: 'separate-pass', cwd: repo, tool_name: 'Bash', tool_input: { command: 'npm test' }, tool_response: { exit_code: 0 } });
    const res = runStop({ session_id: 'separate-pass', cwd: repo, transcript_path: transcript, last_assistant_message: 'Fixed and complete.' });
    assert.equal(res.stdout.trim(), '', 'edit followed by passing test in separate command must not block');

    // Editing again after the passing test invalidates verification via git fingerprint -> Stop MUST block.
    writeFileSync(join(repo, 'app.ts'), 'export const value = 6;\n');
    const afterReEdit = runStop({ session_id: 'separate-pass', cwd: repo, transcript_path: transcript, last_assistant_message: 'All set.' });
    assert.equal(JSON.parse(afterReEdit.stdout).decision, 'block', 'unverified edit after passing test must block');
  }
});

test('verify-stop tightened gate: blocks non-checks, /tmp scripts, unguarded pipes, and clean-tree-pass then heredoc edit; allows real checks and pipefail pipes', (t) => {
  const makeGitRepo = () => {
    const dir = mkdtempSync(join(tmpdir(), 'verify-stop-tight-'));
    t.after(() => rmSync(dir, { recursive: true, force: true }));
    const git = (...args) => spawnSync('git', ['-C', dir, '-c', 'user.name=t', '-c', 'user.email=t@x.invalid', ...args], { encoding: 'utf8' });
    assert.equal(git('init', '-q').status, 0);
    writeFileSync(join(dir, 'app.ts'), 'export const value = 1;\n');
    assert.equal(git('add', 'app.ts').status, 0);
    assert.equal(git('commit', '-q', '-m', 'init').status, 0);
    return dir;
  };
  const home = mkdtempSync(join(tmpdir(), 'verify-stop-tight-state-'));
  t.after(() => rmSync(home, { recursive: true, force: true }));
  const env = { ...process.env, SISO_STATE_HOME: home };
  const emptyTranscript = join(home, 'empty.jsonl');
  writeFileSync(emptyTranscript, '');
  const runState = (payload) => spawnSync(process.execPath, [join(hooks, 'verification-state.mjs')], {
    input: JSON.stringify(payload), encoding: 'utf8', env
  });
  const runStop = (payload) => spawnSync(process.execPath, [join(hooks, 'verify-stop.mjs')], {
    input: JSON.stringify(payload), encoding: 'utf8', env
  });

  // 1-5: Non-check commands, /tmp scripts, and unguarded piped checks after an edit MUST block at Stop.
  const bogusProofs = [
    ['rm-tmp-test', 'rm /tmp/t.test.ts'],
    ['ls-tsc', 'ls node_modules/.bin/tsc'],
    ['git-grep-check', 'git grep -n "theme-check"'],
    ['node-tmp-script', 'node /tmp/check.mjs'],
    ['python-tmp-script', 'python3 /tmp/verify.py'],
    ['bash-tmp-script', 'bash /tmp/test.sh'],
    ['node-tmpdir-script', 'node $TMPDIR/check.mjs'],
    ['python-vartmp-script', 'python3 /var/tmp/verify.py'],
    ['bash-devshm-script', 'bash /dev/shm/test.sh'],
    ['piped-without-pipefail', 'node --test a.test.ts | tail -40']
  ];
  for (const [id, command] of bogusProofs) {
    const repo = makeGitRepo();
    writeFileSync(join(repo, 'app.ts'), `export const value = '${id}';\n`);
    runState({ session_id: `block-${id}`, cwd: repo, tool_name: 'Edit', tool_input: { file_path: join(repo, 'app.ts') }, tool_response: { ok: true } });
    runState({ session_id: `block-${id}`, cwd: repo, tool_name: 'Bash', tool_input: { command }, tool_response: { exit_code: 0 } });
    const res = runStop({ session_id: `block-${id}`, cwd: repo, transcript_path: emptyTranscript, last_assistant_message: 'Fixed and complete.' });
    assert.equal(res.status, 0, res.stderr);
    assert.equal(JSON.parse(res.stdout).decision, 'block', `expected Stop to block after edit + ${command}`);
  }

  // 6 & 8: Real repo checks and pipefail-guarded piped checks after an edit MUST allow Stop.
  const validProofs = [
    ['pipefail-and', 'set -o pipefail && node --test a.test.ts | tail -40'],
    ['pipefail-euo', 'set -euo pipefail\nnode --test a.test.ts | tail -40'],
    ['node-test', 'node --test a.test.ts'],
    ['pytest', 'pytest'],
    ['npm-test', 'npm test'],
    ['cargo-test', 'cargo test'],
    ['tsc-noemit', 'tsc --noEmit'],
    ['bin-check', 'bin/check']
  ];
  for (const [id, command] of validProofs) {
    const repo = makeGitRepo();
    writeFileSync(join(repo, 'app.ts'), `export const value = '${id}';\n`);
    runState({ session_id: `allow-${id}`, cwd: repo, tool_name: 'Edit', tool_input: { file_path: join(repo, 'app.ts') }, tool_response: { ok: true } });
    runState({ session_id: `allow-${id}`, cwd: repo, tool_name: 'Bash', tool_input: { command }, tool_response: { exit_code: 0 } });
    const res = runStop({ session_id: `allow-${id}`, cwd: repo, transcript_path: emptyTranscript, last_assistant_message: 'Fixed and complete.' });
    assert.equal(res.status, 0, res.stderr);
    assert.equal(res.stdout.trim(), '', `expected Stop to allow after edit + ${command}`);
  }

  // 7: Real repo test passes on clean tree, THEN `python3 - <<'EOF'` edits a tracked file -> Stop MUST block
  // (even when the older clean-tree pass is in the transcript and no Edit/Write tool was used).
  for (const withLastMessage of [true, false]) {
    const repo = makeGitRepo();
    const sid = `clean-then-heredoc-${withLastMessage ? 'msg' : 'tx'}`;
    const heredocEdit = "python3 - <<'EOF'\nfrom pathlib import Path\nPath('app.ts').write_text('export const value = 42;\\n')\nEOF";
    const tx = join(home, `${sid}.jsonl`);
    writeFileSync(tx, [
      JSON.stringify({ message: { content: [{ type: 'tool_use', id: 't1', name: 'Bash', input: { command: 'npm test' } }] } }),
      JSON.stringify({ message: { content: [{ type: 'tool_result', tool_use_id: 't1', is_error: false, content: 'ok' }] } }),
      JSON.stringify({ message: { content: [{ type: 'tool_use', id: 't2', name: 'Bash', input: { command: heredocEdit } }] } }),
      JSON.stringify({ message: { content: [{ type: 'tool_result', tool_use_id: 't2', is_error: false, content: '' }] } }),
      JSON.stringify({ message: { content: [{ type: 'text', text: 'Implemented and complete.' }] } })
    ].join('\n'));

    // Step 1: test passes on clean tree -> must persist git fingerprint ('clean').
    runState({ session_id: sid, cwd: repo, tool_name: 'Bash', tool_input: { command: 'npm test' }, tool_response: { exit_code: 0 } });
    // Step 2: heredoc edit mutates tracked app.ts without Edit/Write tool or shell redirect.
    writeFileSync(join(repo, 'app.ts'), 'export const value = 42;\n');
    runState({ session_id: sid, cwd: repo, tool_name: 'Bash', tool_input: { command: heredocEdit }, tool_response: { exit_code: 0 } });
    // Step 3: Stop MUST block despite the earlier clean-tree pass in state/transcript.
    const stopPayload = { session_id: sid, cwd: repo, transcript_path: tx };
    if (withLastMessage) stopPayload.last_assistant_message = 'Implemented and complete.';
    const res = runStop(stopPayload);
    assert.equal(res.status, 0, res.stderr);
    assert.equal(JSON.parse(res.stdout).decision, 'block', `clean-tree pass followed by python3 heredoc edit must block (${sid})`);
  }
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
