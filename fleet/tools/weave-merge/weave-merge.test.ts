import { test } from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync, spawnSync } from 'node:child_process';
import { chmodSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { mergeJson3Way } from './json-merge.ts';
import { findExternalWeaveDriver, runDriver } from './weave-driver.ts';

const repo = resolve(import.meta.dirname, '../../..');
const driverPath = join(import.meta.dirname, 'weave-driver.ts');
const agentOsCli = join(repo, 'bin/agent-os');

function makeTmp(t: import('node:test').TestContext, prefix = 'weave-merge-'): string {
  const dir = mkdtempSync(join(tmpdir(), prefix));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  return dir;
}

test('merges disjoint object additions cleanly while preserving base key order', () => {
  const base = { z: 1, a: 2, nested: { second: 'b', first: 'a' } };
  const ours = { z: 1, a: 2, nested: { second: 'b', first: 'a', oursKey: true }, addedOurs: 10 };
  const theirs = { z: 1, a: 2, nested: { second: 'b', first: 'a', theirsKey: true }, addedTheirs: 20 };

  const res = mergeJson3Way(base, ours, theirs);
  assert.equal(res.ok, true);
  assert.deepEqual(res.value, {
    z: 1,
    a: 2,
    nested: { second: 'b', first: 'a', oursKey: true, theirsKey: true },
    addedOurs: 10,
    addedTheirs: 20,
  });
  assert.deepEqual(Object.keys(res.value as Record<string, unknown>), ['z', 'a', 'nested', 'addedOurs', 'addedTheirs']);
  assert.deepEqual(
    Object.keys((res.value as { nested: Record<string, unknown> }).nested),
    ['second', 'first', 'oursKey', 'theirsKey'],
  );
});

test('convergent edits and clean deletions merge without conflict', () => {
  const base = { keep: 1, removeOurs: 2, removeTheirs: 3, bothSame: 'old' };
  const ours = { keep: 1, removeTheirs: 3, bothSame: 'new' };
  const theirs = { keep: 1, removeOurs: 2, bothSame: 'new' };

  const res = mergeJson3Way(base, ours, theirs);
  assert.equal(res.ok, true);
  assert.deepEqual(res.value, { keep: 1, bothSame: 'new' });
});

test('named sorted word lists join disjoint additions and respect deletions', () => {
  const base = { allowlist: ['alpha', 'gamma', 'omega'], notes: 'v1' };
  const ours = { allowlist: ['alpha', 'beta', 'gamma'], notes: 'v1' }; // added beta, deleted omega
  const theirs = { allowlist: ['alpha', 'delta', 'gamma', 'omega'], notes: 'v1' }; // added delta

  const res = mergeJson3Way(base, ours, theirs, { sortedLists: ['allowlist'] });
  assert.equal(res.ok, true);
  assert.deepEqual(res.value, { allowlist: ['alpha', 'beta', 'delta', 'gamma'], notes: 'v1' });

  // Pointer-scoped sortedLists matches only the named pointer
  const byPtr = mergeJson3Way(
    { a: ['x'], b: ['x'] },
    { a: ['x', 'y'], b: ['x', 'y'] },
    { a: ['x', 'z'], b: ['x', 'z'] },
    { sortedLists: ['/a'] },
  );
  assert.equal(byPtr.ok, false);
  assert.deepEqual(byPtr.conflicts.map(c => c.pointer), ['/b']);
});

test('conflicting leaf edits fail closed with RFC 6901 JSON pointers', () => {
  const base = { config: { 'a/b': 1, 'c~d': 'old' }, deleteMe: { flag: false } };
  const ours = { config: { 'a/b': 2, 'c~d': 'ours' } };
  const theirs = { config: { 'a/b': 3, 'c~d': 'theirs' }, deleteMe: { flag: true } };

  const res = mergeJson3Way(base, ours, theirs);
  assert.equal(res.ok, false);
  assert.deepEqual(
    res.conflicts.map(c => [c.pointer, c.reason]),
    [
      ['/config/a~1b', 'both-modified'],
      ['/config/c~0d', 'both-modified'],
      ['/deleteMe', 'modify-delete'],
    ],
  );
});

test('__proto__ keys are merged safely without prototype pollution', () => {
  const base = JSON.parse('{"safe":1}');
  const ours = JSON.parse('{"safe":1,"__proto__":{"polluted":true}}');
  const theirs = JSON.parse('{"safe":1,"other":2}');

  const res = mergeJson3Way(base, ours, theirs);
  assert.equal(res.ok, true);
  assert.equal(({} as Record<string, unknown>).polluted, undefined);
  assert.equal(Object.hasOwn(res.value as object, '__proto__'), true);
});

test('real shape: wiring-allowlist.json merges two parallel entry additions via Git merge driver', t => {
  const dir = makeTmp(t, 'weave-allowlist-');
  const git = (...args: string[]) => execFileSync('git', [
    '-c', 'user.name=Fixture',
    '-c', 'user.email=fixture@example.com',
    '-c', 'commit.gpgSign=false',
    ...args,
  ], { cwd: dir, encoding: 'utf8' });

  git('init', '-q', '-b', 'main');
  git('config', 'merge.weave-json.name', 'Weave JSON merge');
  git('config', 'merge.weave-json.driver', `node ${JSON.stringify(driverPath)} --sorted-list entries %O %A %B %P`);
  writeFileSync(join(dir, '.gitattributes'), 'wiring-allowlist.json merge=weave-json\n');

  const baseDoc = {
    schema: 'siso.wiring-allowlist/1',
    entries: ['bin/check-repo.py', 'fleet/bin/ci-run'],
  };
  writeFileSync(join(dir, 'wiring-allowlist.json'), JSON.stringify(baseDoc, null, 2) + '\n');
  git('add', '.gitattributes', 'wiring-allowlist.json');
  git('commit', '-q', '-m', 'base');

  git('checkout', '-q', '-b', 'branch-a');
  writeFileSync(join(dir, 'wiring-allowlist.json'), JSON.stringify({
    ...baseDoc,
    entries: ['bin/check-repo.py', 'fleet/bin/ci-run', 'fleet/tools/policy-cages/policy-cages.test.ts'],
  }, null, 2) + '\n');
  git('commit', '-q', '-am', 'add policy-cages test');

  git('checkout', '-q', 'main');
  git('checkout', '-q', '-b', 'branch-b');
  writeFileSync(join(dir, 'wiring-allowlist.json'), JSON.stringify({
    ...baseDoc,
    entries: ['bin/check-repo.py', 'fleet/bin/ci-run', 'fleet/tools/weave-merge/weave-merge.test.ts'],
  }, null, 2) + '\n');
  git('commit', '-q', '-am', 'add weave-merge test');

  git('merge', '-q', '--no-edit', 'branch-a');
  const merged = JSON.parse(readFileSync(join(dir, 'wiring-allowlist.json'), 'utf8'));
  assert.deepEqual(merged, {
    schema: 'siso.wiring-allowlist/1',
    entries: [
      'bin/check-repo.py',
      'fleet/bin/ci-run',
      'fleet/tools/policy-cages/policy-cages.test.ts',
      'fleet/tools/weave-merge/weave-merge.test.ts',
    ],
  });
});

test('real shape: ECOSYSTEM.json-shaped generated list merges two disjoint entries cleanly', () => {
  const realEco = JSON.parse(readFileSync(join(repo, 'ECOSYSTEM.json'), 'utf8'));
  const base = structuredClone(realEco);
  const ours = structuredClone(realEco);
  const theirs = structuredClone(realEco);

  ours.inspection.outputs = [...base.inspection.outputs, 'EXAMPLE-ALPHA.md'].sort();
  ours.inspection.capabilities = [
    ...base.inspection.capabilities,
    {
      evidence: { line: 91, path: 'bin/agent-os', pointer: null },
      id: 'example-alpha',
      kind: 'part',
      mode: 'unknown',
      owner: 'fleet',
    },
  ];

  theirs.inspection.outputs = [...base.inspection.outputs, 'EXAMPLE-BETA.md'].sort();
  theirs.inspection.capabilities = [
    ...base.inspection.capabilities,
    {
      evidence: { line: 92, path: 'bin/agent-os', pointer: null },
      id: 'example-beta',
      kind: 'part',
      mode: 'unknown',
      owner: 'fleet',
    },
  ];

  const merged = mergeJson3Way(base, ours, theirs, {
    sortedLists: ['/inspection/outputs'],
    keyedArrays: { '/inspection/capabilities': ['kind', 'id'] },
  });
  assert.equal(merged.ok, true);
  const ins = (merged.value as typeof realEco).inspection;
  assert.ok(ins.outputs.includes('EXAMPLE-ALPHA.md'));
  assert.ok(ins.outputs.includes('EXAMPLE-BETA.md'));
  assert.equal(ins.outputs.length, base.inspection.outputs.length + 2);
  assert.equal(ins.capabilities.length, base.inspection.capabilities.length + 2);
  assert.ok(ins.capabilities.some((c: { id: string }) => c.id === 'example-alpha'));
  assert.ok(ins.capabilities.some((c: { id: string }) => c.id === 'example-beta'));
});

test('driver leaves Git input %A untouched on JSON conflict and prints the pointer', t => {
  const dir = makeTmp(t, 'weave-conflict-');
  const baseFile = join(dir, 'base.json');
  const oursFile = join(dir, 'ours.json');
  const theirsFile = join(dir, 'theirs.json');
  const oursOriginal = '{\n  "version": "1.1.0",\n  "nested": {\n    "flag": true\n  }\n}\n';

  writeFileSync(baseFile, '{\n  "version": "1.0.0",\n  "nested": {\n    "flag": false\n  }\n}\n');
  writeFileSync(oursFile, oursOriginal);
  writeFileSync(theirsFile, '{\n  "version": "1.2.0",\n  "nested": {\n    "flag": false\n  }\n}\n');

  const errors: string[] = [];
  const code = runDriver([baseFile, oursFile, theirsFile, 'manifest.json'], process.env, {
    stderr: line => errors.push(line),
  });
  assert.equal(code, 1);
  assert.equal(readFileSync(oursFile, 'utf8'), oursOriginal);
  assert.ok(errors.some(line => line.includes('/version') && line.includes('both-modified')), errors.join('\n'));
});

test('code files: missing or wrong-version weave-driver leaves the file to git merge-file', t => {
  const dir = makeTmp(t, 'weave-code-');
  const baseFile = join(dir, 'base.ts');
  const oursFile = join(dir, 'ours.ts');
  const theirsFile = join(dir, 'theirs.ts');

  const resetFiles = () => {
    writeFileSync(baseFile, 'line 1\nline 2\nline 3\nline 4\nline 5\n');
    writeFileSync(oursFile, 'line 1 ours\nline 2\nline 3\nline 4\nline 5\n');
    writeFileSync(theirsFile, 'line 1\nline 2\nline 3\nline 4\nline 5 theirs\n');
  };

  // 1. Missing weave-driver -> falls back to git merge-file cleanly
  resetFiles();
  const cleanBin = join(dir, 'empty-bin');
  mkdirSync(cleanBin);
  const noWeaveEnv = { ...process.env, PATH: `${cleanBin}:/usr/bin:/bin` };
  assert.equal(findExternalWeaveDriver(noWeaveEnv).path, null);
  const missingErrs: string[] = [];
  const missingCode = runDriver([baseFile, oursFile, theirsFile, 'src/example.ts'], noWeaveEnv, {
    stderr: l => missingErrs.push(l),
  });
  assert.equal(missingCode, 0);
  assert.equal(readFileSync(oursFile, 'utf8'), 'line 1 ours\nline 2\nline 3\nline 4\nline 5 theirs\n');
  assert.ok(missingErrs.some(l => l.includes('not installed')), missingErrs.join('\n'));

  // 2. Wrong version weave-driver -> ignored, falls back to git merge-file
  resetFiles();
  const badBin = join(dir, 'bad-bin');
  mkdirSync(badBin);
  const badMarker = join(dir, 'bad-invoked');
  const badStub = join(badBin, 'weave-driver');
  writeFileSync(
    badStub,
    `#!/bin/sh\nif [ "$1" = "--version" ]; then echo "weave-driver 9.9.9"; exit 0; fi\ntouch ${JSON.stringify(badMarker)}\nexit 0\n`,
  );
  chmodSync(badStub, 0o755);
  const badEnv = { ...process.env, PATH: `${badBin}:/usr/bin:/bin` };
  const wrongErrs: string[] = [];
  const wrongCode = runDriver([baseFile, oursFile, theirsFile, 'src/example.ts'], badEnv, {
    stderr: l => wrongErrs.push(l),
  });
  assert.equal(wrongCode, 0);
  assert.equal(readFileSync(oursFile, 'utf8'), 'line 1 ours\nline 2\nline 3\nline 4\nline 5 theirs\n');
  assert.ok(wrongErrs.some(l => l.includes('incompatible')), wrongErrs.join('\n'));
  assert.throws(() => readFileSync(badMarker));

  // 3. Compatible weave-driver -> delegated to external binary
  resetFiles();
  const goodBin = join(dir, 'good-bin');
  mkdirSync(goodBin);
  const goodStub = join(goodBin, 'weave-driver');
  writeFileSync(
    goodStub,
    `#!/bin/sh\nif [ "$1" = "--version" ]; then echo "weave-driver 0.2.1"; exit 0; fi\nprintf "merged-by-external:%s\\n" "$4" > "$2"\nexit 0\n`,
  );
  chmodSync(goodStub, 0o755);
  const goodEnv = { ...process.env, PATH: `${goodBin}:/usr/bin:/bin` };
  const goodCode = runDriver([baseFile, oursFile, theirsFile, 'src/example.ts'], goodEnv);
  assert.equal(goodCode, 0);
  assert.equal(readFileSync(oursFile, 'utf8'), 'merged-by-external:src/example.ts\n');
});

test('CLI help works via bin/agent-os weave-merge', () => {
  const run = spawnSync(agentOsCli, ['weave-merge', '--help'], { encoding: 'utf8' });
  assert.equal(run.status, 0, run.stderr);
  assert.match(run.stdout, /usage: weave-driver/);
});
