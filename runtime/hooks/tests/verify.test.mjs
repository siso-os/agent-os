import test from 'node:test';
import assert from 'node:assert/strict';
import { cpSync, mkdtempSync, rmSync, unlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { spawnSync } from 'node:child_process';

const root = resolve(import.meta.dirname, '..');
const verifier = join(root, 'scripts', 'verify.mjs');

test('privacy verifier scans publishable files for home paths, bare .ts.net, tail tokens, and CGNAT IPs', (t) => {
  const baseline = spawnSync(process.execPath, [verifier], { cwd: root, encoding: 'utf8' });
  assert.equal(baseline.status, 0, baseline.stderr);

  const cases = [
    ['home path', `/Use${'rs'}/fakeuser/private`],
    ['bare .ts.net host', `mini.tail${'1a2b3c'}.t${'s'}.net`],
    ['tailnet token', `node tail${'1a2b3c'} status`],
    ['CGNAT 100.64.0.0/10 address', `host ${[100, 77, 88, 99].join('.')}`],
  ];

  // Pinned release tests copy the source tree concurrently. Never publish the planted leaks.
  const copy = mkdtempSync(join(tmpdir(), 'verify-hooks-'));
  t.after(() => rmSync(copy, { recursive: true, force: true }));
  cpSync(root, copy, { recursive: true });
  const init = spawnSync('git', ['init', '-q'], { cwd: copy, encoding: 'utf8' });
  assert.equal(init.status, 0, init.stderr);
  const fixture = join(copy, 'privacy-leak.fixture');
  for (const [label, content] of cases) {
    try {
      writeFileSync(fixture, content);
      const leaked = spawnSync(process.execPath, ['scripts/verify.mjs'], { cwd: copy, encoding: 'utf8' });
      assert.notEqual(leaked.status, 0, `verifier should reject planted ${label}`);
      assert.match(leaked.stderr, /privacy-leak\.fixture/);
    } finally {
      unlinkSync(fixture);
    }
  }
});
