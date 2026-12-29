// Hooks ported from Cursor's plugins (advisor, continual-learning): feed each sample Claude Code inputs in
// a temporary project and assert continue, stay quiet, or record. Touches no real project.
import test from 'node:test';
import assert from 'node:assert/strict';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { spawnSync } from 'node:child_process';

const root = resolve(import.meta.dirname, '..');
const hooks = join(root, 'hooks');

function project() {
  return mkdtempSync(join(tmpdir(), 'upstream-hooks-'));
}

function run(hook, args, payload, dir, extraEnv = {}) {
  const env = { ...process.env, CLAUDE_PROJECT_DIR: dir, ...extraEnv };
  delete env.SISO_ADVISOR;
  const result = spawnSync(process.execPath, [join(hooks, hook), ...args], {
    input: JSON.stringify(payload), encoding: 'utf8', env, timeout: 5000
  });
  assert.equal(result.status, 0, result.stderr);
  return result.stdout.trim() ? JSON.parse(result.stdout) : null;
}

test('deprecated ralph-loop hook is removed from disk and manifest', () => {
  assert.equal(existsSync(join(hooks, 'ralph-loop.mjs')), false);
  const manifest = JSON.parse(readFileSync(join(root, 'hooks.manifest.json'), 'utf8'));
  assert.equal(manifest.hooks.some((entry) => entry.id === 'ralph-loop'), false);
});

test('no duplicate or stale ralph-loop stop-hook competes with canonical stop-gate', () => {
  const manifest = JSON.parse(readFileSync(join(root, 'hooks.manifest.json'), 'utf8'));
  assert.equal(existsSync(join(hooks, 'ralph-loop.mjs')), false);
  assert.equal(existsSync(join(hooks, 'ralph-loop.sh')), false);
  assert.equal(
    manifest.hooks.some((entry) => /ralph[-_]?loop/i.test(entry.id) || /ralph[-_]?loop/i.test(entry.file)),
    false,
    'manifest must not register any ralph-loop hook'
  );
  const hookIds = manifest.hooks.map((entry) => entry.id);
  assert.equal(new Set(hookIds).size, hookIds.length, 'manifest hook ids must be unique');
  for (const [profileName, hosts] of Object.entries(manifest.profiles || {})) {
    for (const [hostName, spec] of Object.entries(hosts || {})) {
      const stopEntries = spec.events?.Stop || [];
      assert.equal(
        stopEntries.some((entry) => /ralph[-_]?loop/i.test(entry.hook)),
        false,
        `${profileName}.${hostName} Stop event must not invoke ralph-loop`
      );
      const stopHookIds = stopEntries.map((entry) => entry.hook);
      assert.equal(
        new Set(stopHookIds).size,
        stopHookIds.length,
        `${profileName}.${hostName} Stop event must not register duplicate stop hooks`
      );
    }
  }
});

function advisorState(dir, state = {}) {
  mkdirSync(join(dir, '.claude', 'advisor'), { recursive: true });
  writeFileSync(join(dir, '.claude', 'advisor', 'state.json'), JSON.stringify({ enabled: true, model: 'opus', ...state }));
}
const advisor = (dir, mode, extra = {}) => run('advisor.mjs', [mode], { session_id: 's1', ...extra }, dir);
const edit = (dir, file = '/repo/src/a.ts', extra = {}) => advisor(dir, 'mark', { hook_event_name: 'PostToolUse', tool_name: 'Edit', tool_input: { file_path: file }, ...extra });

test('advisor: off unless state.json is enabled', () => {
  const dir = project();
  advisorState(dir, { enabled: false });
  edit(dir);
  assert.equal(existsSync(join(dir, '.claude', 'advisor', 'pending')), false);
  assert.equal(advisor(dir, 'stop', { last_assistant_message: 'done' }), null);
});

test('advisor: edits then a stop ask for the consult once per batch', () => {
  const dir = project();
  advisorState(dir);
  edit(dir);
  const out = advisor(dir, 'stop', { last_assistant_message: 'Done.' });
  assert.equal(out.decision, 'block');
  assert.match(out.reason, /^\[Advisor\] Files changed since the last advisor consult/);
  assert.match(out.reason, /\(model: opus\)/);
  assert.equal(advisor(dir, 'stop', { last_assistant_message: 'Done.' }), null);
});

test('advisor: a reply ending in a question stays quiet and keeps the marker armed', () => {
  const dir = project();
  advisorState(dir);
  edit(dir);
  assert.equal(advisor(dir, 'stop', { last_assistant_message: 'Which one do you want?' }), null);
  assert.equal(existsSync(join(dir, '.claude', 'advisor', 'pending')), true);
});

test('advisor: a consult by advisor-subagent clears the marker and is logged', () => {
  const dir = project();
  advisorState(dir);
  edit(dir);
  advisor(dir, 'record', { hook_event_name: 'SubagentStop', agent_type: 'advisor-subagent', last_assistant_message: 'Verdict: ship.' });
  assert.equal(existsSync(join(dir, '.claude', 'advisor', 'pending')), false);
  assert.match(readFileSync(join(dir, '.claude', 'advisor', 'log.md'), 'utf8'), /Verdict: ship\./);
  assert.equal(JSON.parse(readFileSync(join(dir, '.claude', 'advisor', 'state.json'), 'utf8')).consults, 1);
});

test('advisor: its own state files and other sessions do not arm it', () => {
  const dir = project();
  advisorState(dir);
  edit(dir, join(dir, '.claude', 'advisor', 'state.json'));
  assert.equal(existsSync(join(dir, '.claude', 'advisor', 'pending')), false);
  edit(dir, '/repo/b.ts', { session_id: 's1' });
  edit(dir, '/repo/c.ts', { session_id: 's2' });
  assert.equal(advisor(dir, 'stop', { session_id: 's2', last_assistant_message: 'Done.' }), null);
});

test('continual-learning: asks for the memory update only after enough turns, then resets', () => {
  const dir = project();
  const stateDir = project();
  const transcript = join(dir, 't.jsonl');
  const env = { CONTINUAL_LEARNING_MIN_TURNS: '2', CONTINUAL_LEARNING_MIN_MINUTES: '1', SISO_HOOK_STATE_DIR: stateDir };
  const stop = (n) => {
    writeFileSync(transcript, `${n}\n`);
    return run('continual-learning.mjs', [], { session_id: 's1', transcript_path: transcript, stop_hook_active: false }, dir, env);
  };
  assert.equal(stop(1), null);
  const out = stop(2);
  assert.equal(out.decision, 'block');
  assert.match(out.reason, /^Run the `continual-learning` skill now\./);
  assert.equal(stop(3), null);
});

test('continual-learning: keeps working git repo completely clean and persists state under XDG_STATE_HOME / SISO_HOOK_STATE_DIR', () => {
  const repo = project();
  const xdgState = project();
  const transcriptDir = project();
  const transcript = join(transcriptDir, 't.jsonl');
  const git = (...args) => spawnSync('git', ['-C', repo, '-c', 'user.name=t', '-c', 'user.email=t@x.invalid', ...args], { encoding: 'utf8' });
  assert.equal(git('init', '-q').status, 0);
  writeFileSync(join(repo, 'app.ts'), 'export const x = 1;\n');
  assert.equal(git('add', 'app.ts').status, 0);
  assert.equal(git('commit', '-q', '-m', 'init').status, 0);

  const env = { CONTINUAL_LEARNING_MIN_TURNS: '2', CONTINUAL_LEARNING_MIN_MINUTES: '1', XDG_STATE_HOME: xdgState };
  delete env.SISO_HOOK_STATE_DIR;
  const stop = (n) => {
    writeFileSync(transcript, `${n}\n`);
    return run('continual-learning.mjs', [], { session_id: 's1', cwd: repo, transcript_path: transcript, stop_hook_active: false }, repo, env);
  };

  assert.equal(stop(1), null);
  assert.equal(git('status', '--short').stdout.trim(), '', 'git status must remain completely empty after turn 1');
  assert.equal(existsSync(join(repo, '.claude')), false, '.claude must never be created inside the repo');

  const out = stop(2);
  assert.equal(out.decision, 'block', 'state must persist across turns for the same repo');
  assert.equal(out.reason.includes(join(xdgState, 'siso', 'hooks', 'continual-learning')), true, 'index path must live outside the repo');
  assert.equal(git('status', '--short').stdout.trim(), '', 'git status must remain completely empty after turn 2');
  assert.equal(existsSync(join(repo, '.claude')), false);
});
