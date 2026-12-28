import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { chmodSync, mkdirSync, mkdtempSync, readFileSync, renameSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import test from 'node:test';
import { install } from '../hooks/command-group.mjs';

const line = 'if [ -n "${BASH_VERSION:-}" ] && [ -z "${POSIXLY_CORRECT:-}" ]; then . "$HOME/.config/siso/agent-command-group.sh"; fi';
const before = 'export KEEP=1';

function fixture(t) {
  const home = mkdtempSync(join(tmpdir(), 'command-group-'));
  t.after(() => rmSync(home, { recursive: true, force: true }));
  const script = join(home, '.config/siso/agent-command-group.sh');
  const config = join(home, 'seat with spaces');
  const file = join(config, 'session-env/abc-123/sessionstart-hook-0.sh');
  for (const path of [script, file]) mkdirSync(dirname(path), { recursive: true });
  writeFileSync(script, 'echo sourced\n');
  writeFileSync(file, before);
  return { HOME: home, BASH_ENV: script, CLAUDE_CONFIG_DIR: config, CLAUDE_ENV_FILE: file };
}

test('only Claude SessionStart installs command-group', () => {
  const { profiles } = JSON.parse(readFileSync(new URL('../hooks.manifest.json', import.meta.url)));
  const uses = [];
  for (const [profile, { events }] of Object.entries(profiles.fleet)) {
    for (const [event, rows] of Object.entries(events)) {
      for (const row of rows) if (row.hook === 'command-group') uses.push([profile, event]);
    }
  }
  assert.deepEqual(uses, [['claude', 'SessionStart']]);
});

test('preserves contents and appends the literal line once, only Bash sources it', t => {
  const env = fixture(t);
  install(env, 'linux');
  install(env, 'linux');
  assert.equal(readFileSync(env.CLAUDE_ENV_FILE, 'utf8'), before + '\n' + line + '\n');
  for (const shell of ['sh', 'bash']) {
    const output = execFileSync(shell, ['-ec', '. "$1"', shell, env.CLAUDE_ENV_FILE], { env: { HOME: env.HOME } });
    assert.equal(output.toString(), shell === 'bash' ? 'sourced\n' : '');
  }
});

test('creates a fresh hook file under the default config directory', t => {
  const env = fixture(t);
  env.CLAUDE_ENV_FILE = join(env.HOME, '.claude/session-env/id/sessionstart-hook-1.sh');
  delete env.CLAUDE_CONFIG_DIR;
  mkdirSync(dirname(env.CLAUDE_ENV_FILE), { recursive: true });
  install(env, 'linux');
  assert.equal(readFileSync(env.CLAUDE_ENV_FILE, 'utf8'), line + '\n');
});

test('ignores Darwin, missing settings and unrelated or unreadable scripts', t => {
  const env = fixture(t);
  install(env, 'darwin');
  install({}, 'linux');
  for (const BASH_ENV of [undefined, '/unrelated', env.BASH_ENV + '/../agent-command-group.sh']) {
    install({ ...env, BASH_ENV }, 'linux');
  }
  chmodSync(env.BASH_ENV, 0);
  install(env, 'linux');
  rmSync(env.BASH_ENV);
  install(env, 'linux');
  assert.equal(readFileSync(env.CLAUDE_ENV_FILE, 'utf8'), before);
});

for (const part of ['file', 'session', 'session-env', 'script']) {
  test('rejects symlinked ' + part, t => {
    const env = fixture(t);
    const file = env.CLAUDE_ENV_FILE;
    const path = { file, session: dirname(file), 'session-env': dirname(dirname(file)), script: env.BASH_ENV }[part];
    renameSync(path, path + '-real');
    symlinkSync(path + '-real', path);
    install(env, 'linux');
    assert.equal(readFileSync(file, 'utf8'), before);
  });
}

test('rejects traversal, outside files, extra components and malformed names', t => {
  const env = fixture(t);
  for (const suffix of ['outside.sh', 'session-env/id/../outside.sh', 'session-env/id/sub/file.sh',
    'session-env/id/a..b.sh', 'session-env/id/a\nb.sh', 'session-env/id/a.txt', 'session-env/id/a.sh\n']) {
    const file = env.CLAUDE_CONFIG_DIR + '/' + suffix;
    mkdirSync(dirname(file), { recursive: true });
    writeFileSync(file, before);
    install({ ...env, CLAUDE_ENV_FILE: file }, 'linux');
    assert.equal(readFileSync(file, 'utf8'), before, suffix);
  }
});
