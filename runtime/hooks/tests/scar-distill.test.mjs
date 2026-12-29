import test from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync, spawnSync } from 'node:child_process';
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { check, claimsUnguardedFix, REASON } from '../hooks/scar-distill.mjs';

const HOOK = resolve(import.meta.dirname, '../hooks/scar-distill.mjs');
const FIX = 'Root cause found: the pool never released its handle. I fixed the crash in src/pool.js and pushed it.';
const OPS = 'The outage is over. I mitigated the incident by restarting the relay and freeing the disk.';

function desk(t, { repo = true } = {}) {
  const dir = mkdtempSync(join(tmpdir(), 'scar-distill-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const cwd = join(dir, 'work');
  mkdirSync(cwd);
  const env = { ...process.env, HOME: dir, SISO_STATE_HOME: join(dir, 'state'), SISO_EDGE_CASES_FILE: join(dir, 'edge-cases.jsonl'),
    SISO_SCAR_DISTILL: '', SISO_SCAR_DISTILL_GIT_MS: '30000', SISO_EVAL_ARM: '', SISO_OUTCOMES_DISABLE: '1', CLAUDE_PID: '1', GIT_CEILING_DIRECTORIES: dir };
  const git = (when, ...args) => execFileSync('git', ['-C', cwd, '-c', 'user.name=dev', '-c', 'user.email=dev@example.com', ...args],
    { env: { ...env, GIT_AUTHOR_DATE: when, GIT_COMMITTER_DATE: when }, stdio: 'pipe' });
  const write = (name, text = 'x\n') => { mkdirSync(dirname(join(cwd, name)), { recursive: true }); writeFileSync(join(cwd, name), text); };
  if (repo) {   // main already has somebody else's recent test in it
    git('2026-01-01T00:00:00Z', 'init', '-q');
    write('src/pool.js');
    write('tests/old.test.js');
    git('2026-01-01T00:00:00Z', 'add', '.');
    git('2026-01-01T00:00:00Z', 'commit', '-qm', 'start');
  }
  const transcript_path = join(dir, 'chat.jsonl');
  writeFileSync(transcript_path, '{}\n');
  const stop = (last_assistant_message, { env: more = {}, ...input } = {}) => {
    const done = spawnSync(process.execPath, [HOOK], { encoding: 'utf8', env: { ...env, ...more },
      input: JSON.stringify({ session_id: 's1', cwd, transcript_path, last_assistant_message, ...input }) });
    assert.equal(done.status, 0, done.stderr);
    return done.stdout;
  };
  return { stop, write, git, env, cwd };
}

const caught = (out) => assert.deepEqual(JSON.parse(out), { decision: 'block', reason: REASON });

test('(a) a bug fix with no test, no SCARS.json row and no capture is sent back', (t) => {
  const { stop, write } = desk(t);
  write('src/pool.js', 'fixed\n');
  caught(stop(FIX));
  assert.match(REASON, /SCARS\.json.*siso-scar capture --class <slug> --owner <repo> --symptom .* --repro/);
});

test('real fixes are recognised', () => {
  for (const text of [FIX, OPS,
    'Fixed the memory leak in the watcher.',
    'I patched the auth bypass on the export route. Deployed to DEV.',
    'Resolved: the worker was OOM-killed because the cache had no limit.',
    '- **Bug fixed on the way:** orders with no lines were silently left out of the total.',
    'The infinite loop is fixed. It came from the retry timer.',
    'Fixed the race condition between claim and release. No test was added.',
  ]) assert.ok(claimsUnguardedFix(text), text);
});

test('(b) a fix with a test or a SCARS.json row is silent, uncommitted or committed', (t) => {
  for (const name of ['SCARS.json', 'src/pool.test.js', 'tools/test_pool.py']) {
    const open = desk(t);
    open.write(name);
    assert.equal(open.stop(FIX), '', `uncommitted ${name}`);
    const kept = desk(t);
    kept.write(name);
    const later = new Date(Date.now() + 60_000).toISOString();
    kept.git(later, 'add', '.');
    kept.git(later, 'commit', '-qm', 'fix: pool');
    assert.equal(kept.stop(FIX), '', `committed ${name}`);
  }
  const { stop } = desk(t);
  assert.equal(stop(`${FIX} I added a regression test for it.`), '');
});

test('deleting a test is not a guard', (t) => {
  const { stop, cwd } = desk(t);
  rmSync(join(cwd, 'tests/old.test.js'));
  caught(stop(FIX));
});

test('(c) a live fix outside a checkout is caught, and is silent once it was captured in this session', (t) => {
  caught(desk(t, { repo: false }).stop(OPS));
  const row = (fields) => `${JSON.stringify({ schema: 'siso.failure-event/1', ...fields })}\n`;
  const now = new Date().toISOString();
  const mine = desk(t, { repo: false });
  writeFileSync(mine.env.SISO_EDGE_CASES_FILE, row({ session_id: 's1', captured_at: now }));
  assert.equal(mine.stop(OPS), '');
  const nameless = desk(t, { repo: false });
  writeFileSync(nameless.env.SISO_EDGE_CASES_FILE, row({ captured_at: now }));
  assert.equal(nameless.stop(OPS), '');
  const other = desk(t, { repo: false });
  writeFileSync(other.env.SISO_EDGE_CASES_FILE, row({ session_id: 's2', captured_at: now }) + row({ captured_at: '2026-01-01T00:00:00Z' }));
  caught(other.stop(OPS));
});

const BENIGN = [
  'Added the export button to the orders page. It downloads a CSV of the current filter.',
  'I read the three files. The scheduler starts in main.js and hands each job to a worker.',
  'All checks are green and PR 41 is open.',
  'Plan: first move the parser, then delete the old one. I would start with the parser.',
  'The header now has a fixed width of 240px, and the crash report page uses it.',
  'There are no open bugs in this module, and nothing needed to be fixed.',
  'The crash was fixed by another agent in PR 12. I only rebased on it.',
  'This leak is not fixed yet. The next step is to profile the watcher.',
  'Should I get the race condition fixed in this PR?',
  'That regression was already fixed on main, so I left it alone.',
  'Renamed the leak scanner to pack scanner and updated its docs.',
  'Resolved the merge conflicts and restored the original order of the imports.',
  'The review found two edge cases. They should be fixed before release.',
  'Closed the stale tabs and stopped the dev server.',
  'Here is the comparison: option A costs less, option B recovers faster after an outage.',
  'I wrote the incident report. The timeline and the owners are filled in.',
  'If the deadlock comes back, it can be fixed by raising the pool size.',
];

test('(d) features, reading, plans and status replies are silent', (t) => {
  assert.ok(BENIGN.length >= 15);
  const { stop } = desk(t);
  for (const text of BENIGN) {
    assert.equal(claimsUnguardedFix(text), false, text);
    assert.equal(stop(text), '', text);
  }
});

test('(e) it speaks once a session, however the session goes on', (t) => {
  const { stop } = desk(t);
  caught(stop(FIX));
  assert.equal(stop(FIX, { stop_hook_active: true }), '');
  for (let i = 0; i < 3; i += 1) assert.equal(stop(FIX), '');
  caught(stop(FIX, { session_id: 's2' }));
});

test('silent when switched off, in a helper or an eval, and whenever it cannot tell', (t) => {
  const { stop, env } = desk(t);
  assert.equal(stop(FIX, { env: { SISO_SCAR_DISTILL: '0' } }), '');
  assert.equal(stop(FIX, { env: { SISO_EVAL_ARM: 'stock' } }), '');
  assert.equal(stop(FIX, { agent_id: 'a1' }), '');
  assert.equal(stop(FIX, { stop_hook_active: true }), '');
  assert.equal(stop(FIX, { session_id: undefined }), '');
  assert.equal(stop(FIX, { env: { PATH: '/nonexistent' } }), '', 'no git');
  writeFileSync(join(dirname(env.SISO_STATE_HOME), 'file'), '');
  assert.equal(stop(FIX, { env: { SISO_STATE_HOME: join(dirname(env.SISO_STATE_HOME), 'file') } }), '', 'state cannot be kept');
  assert.equal(spawnSync(process.execPath, [HOOK], { input: '{broken', encoding: 'utf8', env }).stdout, '');
});

test('an ordinary turn costs well under 5 ms of its own', () => {
  const long = `${BENIGN.join(' ')}\n`.repeat(20);
  const times = Array.from({ length: 50 }, () => {
    const start = performance.now();
    check({ session_id: 's', last_assistant_message: long }, {});
    return performance.now() - start;
  }).sort((a, b) => a - b);
  assert.ok(times[25] < 5, `median ${times[25]} ms`);
});
