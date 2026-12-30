import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { spawnSync } from 'node:child_process';
import { analyzeShellCommand, hasVerifiedPassOutput, isCodeMutationPayload, isMutationCommand, isVerificationCommand, responseSucceeded, showsFailure } from '../hooks/lib/verification.mjs';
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

test('hasVerifiedPassOutput distinguishes real pass summaries from failures, errors, and truncated output', () => {
  for (const out of [
    '# tests 5\n# pass 5\n# fail 0\n',
    '# fail 0\n# cancelled 0\n# skipped 0\n# duration_ms 12.3\n',
    'ℹ tests 9\nℹ pass 9\nℹ fail 0\n',
    'Ran 13 tests in 1.234s\n\nOK\n',
    'Ran 13 tests in 1.234s\n\nOK (skipped=1)\n',
    'check-repo: 1503 files, 7 checks, no problems\n',
    'check-repo: 1503 files, 7 checks, 0 problems\n',
    '50 passed in 0.84s\n',
    '\x1b[32m50 passed\x1b[0m in 0.84s\n',
    'test result: ok. 19 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.02s\n',
    'PASS hooks manifest: 26 portable hooks\n',
    'Found 0 warnings and 0 errors.\n',
    'All checks passed!\n',
    '✔ handles 1 failed retry cleanly\n# tests 5\n# pass 5\n# fail 0\n',
    { stdout: '50 passed in 0.5s\n', stderr: '' },
    { stdout: '', stderr: 'Ran 5 tests in 0.1s\n\nOK\n' }
  ]) assert.equal(hasVerifiedPassOutput(out), true, `expected pass output: ${JSON.stringify(out)}`);

  for (const out of [
    '',
    '   \n',
    'some log line\nstill running\n',
    '✔ expects 0 errors returned (1ms)\n✔ handles 10 passed items (2ms)\n',
    'tests/test_a.py::test_one PASSED\ntests/test_a.py::test_two PASSED\n',
    '# tests 5\n# pass 3\n# fail 2\n',
    'not ok 1 - broken\n# tests 1\n# pass 0\n# fail 1\n',
    '# tests 0\n# pass 0\n# fail 0\n',
    'Ran 0 tests in 0.000s\n\nOK\n',
    '49 passed, 1 failed in 1.2s\n',
    'Ran 5 tests in 0.2s\n\nFAILED (failures=1)\n',
    'test result: FAILED. 18 passed; 1 failed; 0 ignored\n',
    'check-repo: 1503 files, 7 checks, 2 problems\n',
    'bash: pytest: command not found\n',
    'sh: 1: pytest: not found\n',
    'Traceback (most recent call last):\n  File "t.py", line 1\nAssertionError: boom\n',
    'SyntaxError: unexpected token\n',
    'error[E0308]: mismatched types\n',
    'src/a.ts(3,5): error TS2322: Type string is not assignable\n',
    { stdout: '50 passed\n', stderr: 'bash: pytest: command not found\n' }
  ]) assert.equal(hasVerifiedPassOutput(out), false, `expected non-pass output: ${JSON.stringify(out)}`);
});

test('verify-stop piped output proof and git-truth temp-mutation handling', (t) => {
  const makeGitRepo = () => {
    const dir = mkdtempSync(join(tmpdir(), 'verify-stop-v2-'));
    t.after(() => rmSync(dir, { recursive: true, force: true }));
    const git = (...args) => spawnSync('git', ['-C', dir, '-c', 'user.name=t', '-c', 'user.email=t@x.invalid', ...args], { encoding: 'utf8' });
    assert.equal(git('init', '-q').status, 0);
    writeFileSync(join(dir, 'app.ts'), 'export const value = 1;\n');
    assert.equal(git('add', 'app.ts').status, 0);
    assert.equal(git('commit', '-q', '-m', 'init').status, 0);
    return { dir, git };
  };
  const home = mkdtempSync(join(tmpdir(), 'verify-stop-v2-state-'));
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

  // 1a. Piped checks WITH passing output summaries MUST ALLOW Stop (both PostToolUse state and transcript fallback).
  const pipedPasses = [
    ['node-tap', 'node --test a.test.ts | tail -12', '# tests 5\n# pass 5\n# fail 0\n'],
    ['check-repo-no-problems', 'python3 bin/check-repo.py | tail -5', 'check-repo: 1503 files, 7 checks, no problems\n'],
    ['check-repo-0-problems', 'python3 bin/check-repo.py | tail -5', '1503 files, 7 checks, 0 problems\n'],
    ['pytest-pass', 'pytest | tail -5', '50 passed in 0.8s\n']
  ];
  for (const [id, command, stdout] of pipedPasses) {
    const { dir } = makeGitRepo();
    writeFileSync(join(dir, 'app.ts'), `export const value = '${id}';\n`);
    runState({ session_id: `pipe-ok-${id}`, cwd: dir, tool_name: 'Edit', tool_input: { file_path: join(dir, 'app.ts') }, tool_response: { ok: true } });
    runState({ session_id: `pipe-ok-${id}`, cwd: dir, tool_name: 'Bash', tool_input: { command }, tool_response: { stdout, stderr: '', interrupted: false } });
    const res = runStop({ session_id: `pipe-ok-${id}`, cwd: dir, transcript_path: emptyTranscript, last_assistant_message: 'Fixed and complete.' });
    assert.equal(res.status, 0, res.stderr);
    assert.equal(res.stdout.trim(), '', `piped check with passing output must allow (${id})`);

    // Also verify transcript-only fallback path (no persisted state file).
    const tx = join(home, `tx-pipe-ok-${id}.jsonl`);
    writeFileSync(tx, [
      JSON.stringify({ message: { content: [{ type: 'tool_use', id: 'e1', name: 'Edit', input: { file_path: join(dir, 'app.ts') } }] } }),
      JSON.stringify({ message: { content: [{ type: 'tool_use', id: 't1', name: 'Bash', input: { command } }] } }),
      JSON.stringify({ message: { content: [{ type: 'tool_result', tool_use_id: 't1', is_error: false, content: stdout }] } }),
      JSON.stringify({ message: { content: [{ type: 'text', text: 'Fixed and complete.' }] } })
    ].join('\n'));
    const txRes = runStop({ session_id: `tx-pipe-ok-${id}`, cwd: dir, transcript_path: tx });
    assert.equal(txRes.status, 0, txRes.stderr);
    assert.equal(txRes.stdout.trim(), '', `transcript fallback piped check with passing output must allow (${id})`);
  }

  // 1b. Piped checks with failing output or truncated/empty output MUST BLOCK Stop.
  const pipedFailures = [
    ['node-fail-count', 'node --test a.test.ts | tail -12', '# tests 5\n# pass 3\n# fail 2\n'],
    ['node-not-ok', 'node --test a.test.ts | tail -12', 'not ok 1 - broken\n# fail 1\n'],
    ['node-empty', 'node --test a.test.ts | tail -12', ''],
    ['node-truncated', 'node --test a.test.ts | tail -12', 'running tests...\nstill going...\n'],
    ['pytest-fail', 'pytest | tail -5', '49 passed, 1 failed in 1.1s\n']
  ];
  for (const [id, command, stdout] of pipedFailures) {
    const { dir } = makeGitRepo();
    writeFileSync(join(dir, 'app.ts'), `export const value = '${id}';\n`);
    runState({ session_id: `pipe-bad-${id}`, cwd: dir, tool_name: 'Edit', tool_input: { file_path: join(dir, 'app.ts') }, tool_response: { ok: true } });
    runState({ session_id: `pipe-bad-${id}`, cwd: dir, tool_name: 'Bash', tool_input: { command }, tool_response: { stdout, stderr: '', interrupted: false } });
    const res = runStop({ session_id: `pipe-bad-${id}`, cwd: dir, transcript_path: emptyTranscript, last_assistant_message: 'Fixed and complete.' });
    assert.equal(res.status, 0, res.stderr);
    assert.equal(JSON.parse(res.stdout).decision, 'block', `piped check with failing/missing summary must block (${id})`);
  }

  // 2a. Temp-only shell mutations AFTER passing repo test leave repo unchanged -> Stop MUST ALLOW.
  for (const [id, tempCmd] of [
    ['sed-tmp', "sed -i 's/a/b/' /tmp/smoke.py"],
    ['mktemp-dir', 'd=$(mktemp -d) && echo x > "$d/f.py"']
  ]) {
    const { dir } = makeGitRepo();
    writeFileSync(join(dir, 'app.ts'), `export const value = '${id}';\n`);
    runState({ session_id: `temp-after-pass-${id}`, cwd: dir, tool_name: 'Edit', tool_input: { file_path: join(dir, 'app.ts') }, tool_response: { ok: true } });
    runState({ session_id: `temp-after-pass-${id}`, cwd: dir, tool_name: 'Bash', tool_input: { command: 'npm test' }, tool_response: { exit_code: 0 } });
    runState({ session_id: `temp-after-pass-${id}`, cwd: dir, tool_name: 'Bash', tool_input: { command: tempCmd }, tool_response: { exit_code: 0 } });
    const res = runStop({ session_id: `temp-after-pass-${id}`, cwd: dir, transcript_path: emptyTranscript, last_assistant_message: 'Fixed and complete.' });
    assert.equal(res.status, 0, res.stderr);
    assert.equal(res.stdout.trim(), '', `temp-only shell mutation after passing check must allow (${id})`);
  }

  // 2b. Clean repo with ONLY a temp-dir shell mutation (no repo changes, even in transcript fallback) -> Stop MUST ALLOW.
  {
    const { dir } = makeGitRepo();
    const tempCmd = 'd=$(mktemp -d) && echo x > "$d/f.py"';
    const tx = join(home, 'clean-temp-only.jsonl');
    writeFileSync(tx, [
      JSON.stringify({ message: { content: [{ type: 'tool_use', id: 'm1', name: 'Bash', input: { command: tempCmd } }] } }),
      JSON.stringify({ message: { content: [{ type: 'tool_result', tool_use_id: 'm1', is_error: false, content: '' }] } }),
      JSON.stringify({ message: { content: [{ type: 'text', text: 'Done and all set.' }] } })
    ].join('\n'));
    runState({ session_id: 'clean-temp-only', cwd: dir, tool_name: 'Bash', tool_input: { command: tempCmd }, tool_response: { exit_code: 0 } });
    const res = runStop({ session_id: 'clean-temp-only', cwd: dir, transcript_path: tx });
    assert.equal(res.status, 0, res.stderr);
    assert.equal(res.stdout.trim(), '', 'temp-only shell command in a clean repo must allow');
  }

  // 2c. Pass test on clean tree -> /tmp helper script that DOES edit a tracked repo file -> Stop MUST BLOCK!
  {
    const { dir } = makeGitRepo();
    const helperCmd = "cat > /tmp/p.py <<'EOF'\nfrom pathlib import Path\nPath('app.ts').write_text('export const value = 777;\\n')\nEOF\npython3 /tmp/p.py";
    runState({ session_id: 'tmp-helper-mutates-repo', cwd: dir, tool_name: 'Bash', tool_input: { command: 'npm test' }, tool_response: { exit_code: 0 } });
    writeFileSync(join(dir, 'app.ts'), 'export const value = 777;\n');
    runState({ session_id: 'tmp-helper-mutates-repo', cwd: dir, tool_name: 'Bash', tool_input: { command: helperCmd }, tool_response: { exit_code: 0 } });
    const res = runStop({ session_id: 'tmp-helper-mutates-repo', cwd: dir, transcript_path: emptyTranscript, last_assistant_message: 'Implemented and fixed.' });
    assert.equal(res.status, 0, res.stderr);
    assert.equal(JSON.parse(res.stdout).decision, 'block', '/tmp helper script mutating tracked repo file after clean-tree pass must block');
  }

  // 2d. Pass test on clean tree -> /tmp helper creates an UNTRACKED repo code file -> Stop MUST BLOCK!
  {
    const { dir } = makeGitRepo();
    runState({ session_id: 'untracked-code-file', cwd: dir, tool_name: 'Bash', tool_input: { command: 'npm test' }, tool_response: { exit_code: 0 } });
    writeFileSync(join(dir, 'helper.ts'), 'export const extra = 1;\n');
    const res = runStop({ session_id: 'untracked-code-file', cwd: dir, transcript_path: emptyTranscript, last_assistant_message: 'Implemented and complete.' });
    assert.equal(res.status, 0, res.stderr);
    assert.equal(JSON.parse(res.stdout).decision, 'block', 'new untracked repo code file after clean-tree pass must block');
  }

  // 2e. Pass test -> edit tracked repo file -> `git commit` without re-testing -> Stop MUST BLOCK (`HEAD` changed!).
  {
    const { dir, git } = makeGitRepo();
    const sid = 'commit-untested';
    runState({ session_id: sid, cwd: dir, tool_name: 'Bash', tool_input: { command: 'npm test' }, tool_response: { exit_code: 0 } });
    writeFileSync(join(dir, 'app.ts'), 'export const value = 888;\n');
    assert.equal(git('add', 'app.ts').status, 0);
    assert.equal(git('commit', '-q', '-m', 'untested edit').status, 0);
    runState({ session_id: sid, cwd: dir, tool_name: 'Bash', tool_input: { command: 'git add app.ts && git commit -m "untested edit"' }, tool_response: { exit_code: 0 } });
    const res = runStop({ session_id: sid, cwd: dir, transcript_path: emptyTranscript, last_assistant_message: 'Implemented and shipped.' });
    assert.equal(res.status, 0, res.stderr);
    assert.equal(JSON.parse(res.stdout).decision, 'block', 'committing unverified code changes must block even when working tree is clean');
  }

  // 2f. Edit tracked repo file -> pass test -> `git commit` verbatim (no further edits) -> Stop MUST ALLOW!
  {
    const { dir, git } = makeGitRepo();
    const sid = 'commit-after-pass';
    writeFileSync(join(dir, 'app.ts'), 'export const value = 999;\n');
    runState({ session_id: sid, cwd: dir, tool_name: 'Edit', tool_input: { file_path: join(dir, 'app.ts') }, tool_response: { ok: true } });
    runState({ session_id: sid, cwd: dir, tool_name: 'Bash', tool_input: { command: 'npm test' }, tool_response: { exit_code: 0 } });
    assert.equal(git('add', 'app.ts').status, 0);
    assert.equal(git('commit', '-q', '-m', 'tested edit').status, 0);
    runState({ session_id: sid, cwd: dir, tool_name: 'Bash', tool_input: { command: 'git add app.ts && git commit -m "tested edit"' }, tool_response: { exit_code: 0 } });
    const res = runStop({ session_id: sid, cwd: dir, transcript_path: emptyTranscript, last_assistant_message: 'Implemented and shipped.' });
    assert.equal(res.status, 0, res.stderr);
    assert.equal(res.stdout.trim(), '', 'committing already-verified code without further edits must allow');
  }
});

test('verify-stop 0-of-7 regressions: || true/colon, in-command mktemp writes, cp/mv destinations, and piped failure before later pass', (t) => {
  // Unit-level checks on analyzeShellCommand, isMutationCommand, and showsFailure.
  assert.equal(isMutationCommand('cp /tmp/new.py app.py'), true);
  assert.equal(isMutationCommand('mv /tmp/new.py app.py'), true);
  assert.equal(isMutationCommand('mv app.py /tmp/old.py'), true);
  assert.equal(isMutationCommand('cp -t . /tmp/new.py'), true);
  assert.equal(isMutationCommand('cp /tmp/a.py /tmp/b.py'), false);
  assert.equal(isMutationCommand('cp app.py /tmp/backup.py'), false);
  assert.equal(isMutationCommand('mv /tmp/a.py /tmp/b.py'), false);
  assert.equal(isMutationCommand('cp /tmp/a.py /tmp/../app.py'), true);

  assert.equal(showsFailure('# tests 5\n# pass 2\n# fail 3\n0 problems\n'), true);
  assert.equal(showsFailure('✔ handles 1 failed retry\n# tests 5\n# pass 5\n# fail 0\n0 problems\n'), false);
  assert.equal(showsFailure(''), false);

  // Case 1 (`agent-os-05`): `| tail -20 || true` / `|| :` proved by output; `|| echo OK` rejected even if output says OK.
  assert.equal(analyzeShellCommand('python3 -m pytest -q tests 2>&1 | tail -20 || true', { output: '50 passed in 0.8s\n' }).verifiedAtEnd, true);
  assert.equal(analyzeShellCommand('npm test || true', { output: '# tests 5\n# pass 5\n# fail 0\n' }).verifiedAtEnd, true);
  assert.equal(analyzeShellCommand('npm test || :', { output: '# tests 5\n# pass 5\n# fail 0\n' }).verifiedAtEnd, true);
  assert.equal(analyzeShellCommand('npm test || true', { output: '' }).verifiedAtEnd, false);
  assert.equal(analyzeShellCommand('npm test || true', { output: '# tests 5\n# pass 3\n# fail 2\n' }).verifiedAtEnd, false);
  assert.equal(analyzeShellCommand('npm test || echo OK', { output: 'OK\n' }).verifiedAtEnd, false);

  // Case 2 (`great-library-10`): temp-only writes under $(mktemp -d) in same command do not cancel earlier passing check; traversal/reassignment does.
  assert.equal(analyzeShellCommand('npm test && d=$(mktemp -d) && mkdir -p "$d/sub" && echo x > "$d/sub/f.py" && rm -rf "$d"').verifiedAtEnd, true);
  assert.equal(analyzeShellCommand("npm test && d=$(mktemp -d) && cat <<'EOF' > \"$d/smoke.py\"\nprint(1)\nEOF").verifiedAtEnd, true);
  assert.equal(analyzeShellCommand('npm test && d=$(mktemp -d) && echo x > "$d/../app.py"').verifiedAtEnd, false);
  assert.equal(analyzeShellCommand('npm test && d=$(mktemp -d) && d=src && echo x > "$d/app.py"').verifiedAtEnd, false);

  // Case 3: `cp /tmp/new.py app.py` (or `mv` touching repo) in same command cancels earlier passing check; `/tmp` dest does not.
  assert.equal(analyzeShellCommand('npm test && cp /tmp/new.py app.py').verifiedAtEnd, false);
  assert.equal(analyzeShellCommand('npm test && mv /tmp/new.py app.py').verifiedAtEnd, false);
  assert.equal(analyzeShellCommand('npm test && mv app.py /tmp/old.py').verifiedAtEnd, false);
  assert.equal(analyzeShellCommand('npm test && cp app.py /tmp/backup.py').verifiedAtEnd, true);

  // Case 4: earlier piped/masked failure is not covered by a later passing check.
  assert.equal(
    analyzeShellCommand('node --test a.test.ts | tail; python3 bin/check-repo.py', {
      output: '# tests 5\n# pass 2\n# fail 3\ncheck-repo: 1503 files, 7 checks, 0 problems\n'
    }).verifiedAtEnd,
    false
  );
  assert.equal(
    analyzeShellCommand('node --test a.test.ts || true; python3 bin/check-repo.py', {
      output: '# tests 5\n# pass 2\n# fail 3\ncheck-repo: 1503 files, 7 checks, 0 problems\n'
    }).verifiedAtEnd,
    false
  );
  assert.equal(
    analyzeShellCommand('node --test a.test.ts | tail; python3 bin/check-repo.py', {
      output: '✔ handles 1 failed retry\n# tests 5\n# pass 5\n# fail 0\ncheck-repo: 1503 files, 7 checks, 0 problems\n'
    }).verifiedAtEnd,
    true
  );

  // End-to-end verification-state.mjs + verify-stop.mjs checks for all 4 cases.
  const makeGitRepo = () => {
    const dir = mkdtempSync(join(tmpdir(), 'verify-stop-0of7-'));
    t.after(() => rmSync(dir, { recursive: true, force: true }));
    const git = (...args) => spawnSync('git', ['-C', dir, '-c', 'user.name=t', '-c', 'user.email=t@x.invalid', ...args], { encoding: 'utf8' });
    assert.equal(git('init', '-q').status, 0);
    writeFileSync(join(dir, 'app.py'), 'value = 1\n');
    assert.equal(git('add', 'app.py').status, 0);
    assert.equal(git('commit', '-q', '-m', 'init').status, 0);
    return dir;
  };
  const home = mkdtempSync(join(tmpdir(), 'verify-stop-0of7-state-'));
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

  const e2eCases = [
    ['case1-pytest-or-true-pass', 'python3 -m pytest -q tests 2>&1 | tail -20 || true', '50 passed in 0.8s\n', false, false],
    ['case1-or-colon-pass', 'npm test || :', '# tests 5\n# pass 5\n# fail 0\n', false, false],
    ['case1-or-echo-ok-block', 'npm test || echo OK', 'OK\n', false, true],
    ['case1-or-true-fail-block', 'python3 -m pytest -q tests 2>&1 | tail -20 || true', '49 passed, 1 failed in 0.8s\n', false, true],
    ['case2-same-cmd-mktemp-allow', 'npm test && d=$(mktemp -d) && echo x > "$d/f.py" && rm -rf "$d"', '# tests 5\n# pass 5\n# fail 0\n', false, false],
    ['case2-same-cmd-traversal-block', 'npm test && d=$(mktemp -d) && echo x > "$d/../app.py"', '# tests 5\n# pass 5\n# fail 0\n', true, true],
    ['case3-same-cmd-cp-to-repo-block', 'npm test && cp /tmp/new.py app.py', '# tests 5\n# pass 5\n# fail 0\n', true, true],
    ['case3-same-cmd-cp-to-tmp-allow', 'npm test && cp app.py /tmp/backup.py', '# tests 5\n# pass 5\n# fail 0\n', false, false],
    ['case4-piped-fail-then-pass-block', 'node --test a.test.ts | tail; python3 bin/check-repo.py', '# tests 5\n# pass 2\n# fail 3\ncheck-repo: 1503 files, 7 checks, 0 problems\n', false, true],
    ['case4-piped-pass-then-pass-allow', 'node --test a.test.ts | tail; python3 bin/check-repo.py', '# tests 5\n# pass 5\n# fail 0\ncheck-repo: 1503 files, 7 checks, 0 problems\n', false, false]
  ];
  for (const [id, command, stdout, mutateDisk, expectBlock] of e2eCases) {
    const dir = makeGitRepo();
    writeFileSync(join(dir, 'app.py'), `value = '${id}'\n`);
    runState({ session_id: id, cwd: dir, tool_name: 'Edit', tool_input: { file_path: join(dir, 'app.py') }, tool_response: { ok: true } });
    if (mutateDisk) writeFileSync(join(dir, 'app.py'), `value = '${id}-after'\n`);
    runState({ session_id: id, cwd: dir, tool_name: 'Bash', tool_input: { command }, tool_response: { stdout, stderr: '', interrupted: false } });
    const res = runStop({ session_id: id, cwd: dir, transcript_path: emptyTranscript, last_assistant_message: 'Fixed and complete.' });
    assert.equal(res.status, 0, res.stderr);
    if (expectBlock) assert.equal(JSON.parse(res.stdout).decision, 'block', `expected block for ${id}`);
    else assert.equal(res.stdout.trim(), '', `expected allow for ${id}`);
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

test('SISO_CHECK_SCRIPTS names a house test runner: a passing run counts, a failing or unread one does not', () => {
  const before = process.env.SISO_CHECK_SCRIPTS;
  const passed = { output: { stdout: ' Test Files  1 passed (1)\n      Tests  4 passed (4)', stderr: '' } };
  const failed = { output: { stdout: ' Test Files  1 failed (1)\n      Tests  1 failed | 3 passed (4)', stderr: '' } };
  const runs = [
    'bash bin/lane.sh src/a',
    'timeout 600 bin/lane.sh src/a 2>&1 | tail -5',
    'cd pkg/one && bash ../../bin/lane.sh src/a 2>&1 | grep -E "Tests|FAIL"'
  ];
  try {
    delete process.env.SISO_CHECK_SCRIPTS;
    for (const cmd of runs) assert.equal(analyzeShellCommand(cmd, passed).verifiedAtEnd, false, `unnamed: ${cmd}`);
    process.env.SISO_CHECK_SCRIPTS = 'other.sh, lane.sh';
    for (const cmd of runs) assert.equal(analyzeShellCommand(cmd, passed).verifiedAtEnd, true, cmd);
    for (const cmd of runs.slice(1)) assert.equal(analyzeShellCommand(cmd, failed).verifiedAtEnd, false, `failing: ${cmd}`);
    for (const cmd of ['cat bin/lane.sh', 'bash bin/lane.sh --help', 'bash /tmp/lane.sh a', 'bash bin/not-lane.sh a']) {
      assert.equal(analyzeShellCommand(cmd, passed).verifiedAtEnd, false, cmd);
    }
  } finally {
    if (before === undefined) delete process.env.SISO_CHECK_SCRIPTS;
    else process.env.SISO_CHECK_SCRIPTS = before;
  }
});
