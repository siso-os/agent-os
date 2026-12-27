import { test } from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync, spawnSync } from 'node:child_process';
import { mkdirSync, mkdtempSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { generateManifest } from '../../tools/fleet-raid/manifest.ts';
import { aggregateReports, validateScoutReport } from '../../tools/fleet-raid/contract.ts';

const repo = resolve(import.meta.dirname, '../../..');
const cli = join(repo, 'bin/agent-os');
function fixture(t: import('node:test').TestContext) {
  const root = mkdtempSync(join(tmpdir(), 'fleet-raid-'));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  return root;
}

function write(root: string, path: string, body = 'a\nb') {
  mkdirSync(dirname(join(root, path)), { recursive: true });
  writeFileSync(join(root, path), body);
}

function benchmark(root: string, label: string) {
  const start = performance.now();
  const raw = Buffer.from(JSON.stringify(generateManifest(root)) + '\n');
  const ms = performance.now() - start;
  const manifest = JSON.parse(raw.toString());
  console.log(`${label} files=${manifest.files} bytes=${raw.length} ms=${ms.toFixed(1)}`);
  assert.ok(ms < 2000, `manifest took ${ms} ms`);
  assert.ok(raw.length <= 15_000);
  return manifest;
}

test('single walk counts engines, tests, LOC, hotspots and only requested research paths', t => {
  const root = fixture(t);
  for (const name of ['Cargo.toml', 'src/a.rs', 'src/b.blood', 'src/c.rat', 'src/formal-proof',
                      'lakefile.lean', 'lib/a.lean', 'lib/a.test.ts', 'lib/b.tsx', 'tools/c.py',
                      'research/notes.md', '.scratch/old.txt']) write(root, name);
  write(root, 'tools/big.py', 'é\n'.repeat(30_000));
  write(root, 'tools/empty.py', '');
  for (const name of ['.git', 'dist', 'target', 'node_modules', '.out']) write(root, 'src/' + name + '/bad.test.ts');
  symlinkSync(root, join(root, 'cycle'), 'dir');
  const m = generateManifest(root);
  assert.deepEqual([m.files, m.loc, m.tests], [14, 30018, 1]);
  assert.deepEqual(m.footprint, { rust: 2, cargo: 1, blood: 1, rattle: 2, lean: 2, typescript: 2, python: 3 });
  assert.deepEqual(m.largest[0], { path: 'tools/big.py', bytes: 90_000 });
  assert.equal(m.byFiles[0].path, 'src');
  assert.equal(m.byLoc[0].path, 'tools');
  assert.deepEqual(m.typescript, [{ path: 'lib', files: 2 }]);
  assert.deepEqual(m.python, [{ path: 'tools', files: 3 }]);
  assert.equal(m.scratch, undefined);
  assert.equal(m.recent, undefined);
  write(root, 'REPO-MANIFEST.json', JSON.stringify(m));
  assert.deepEqual(generateManifest(root), m);
  assert.deepEqual(generateManifest(root, { scratch: true }).scratch, ['.scratch/old.txt', 'research/notes.md']);
});

test('optional Git log includes the latest 15 subjects in commit order', t => {
  const root = fixture(t);
  const git = (...args: string[]) => execFileSync('git', ['-c', 'user.name=Fixture', '-c',
    'user.email=fixture@example.com', '-c', 'commit.gpgSign=false', ...args], { cwd: root });
  git('init', '-q');
  for (let i = 0; i < 16; i++) git('commit', '-q', '--allow-empty', '-m', 'change ' + i);
  const recent = generateManifest(root, { git: true }).recent!;
  assert.equal(recent.length, 15);
  assert.match(recent[0], / change 15$/);
  assert.match(recent[14], / change 1$/);
});

test('deep Unicode paths fit the byte budget with whole records and deterministic ordering', t => {
  const root = fixture(t);
  const path = 'research/' + ('界'.repeat(70) + '/').repeat(4);
  for (let i = 0; i < 30; i++) write(root, path + i + '.ts');
  const run = () => execFileSync(cli, ['fleet-raid', 'manifest', root, '--scratch']);
  const raw = run();
  assert.deepEqual(raw, run());
  assert.ok(raw.length <= 15_000);
  const m = JSON.parse(raw.toString());
  assert.equal(m.truncated, true);
  assert.equal(m.largest[0].path, path + '0.ts');
});

test('10,000-file fixture stays within the manifest time and byte budgets', t => {
  const root = fixture(t);
  for (let i = 0; i < 100; i++) {
    mkdirSync(join(root, String(i)));
    for (let j = 0; j < 100; j++) writeFileSync(join(root, String(i), j + '.ts'), 'let a = 1;\n'.repeat(100));
  }
  const m = benchmark(root, 'fixture');
  assert.deepEqual([m.files, m.loc, m.largest.length], [10000, 1000000, 25]);
  assert.equal(m.largest[0].path, '0/0.ts');
});

test('Agent OS checkout indexes its own tools and tests', () => {
  const m = benchmark(repo, 'self');
  assert.ok(m.files > 100 && m.tests > 0 && m.footprint.python && m.footprint.typescript);
  assert.ok(m.byFiles.some((d: { path: string }) => d.path === 'fleet'));
});

const lead = { target: 'parse', file_line: 'src/a.rs:9', before_ms: 21, physics_floor: '4 ms IO',
  blocker: 'copies', exact_files: ['src/a.rs'], confidence: 0.8 };
const scout = { agent: 'scout-1', lane: 'parser', engine: 'rust', leads: [lead] };

test('valid report round-trips at the exact UTF-8 boundary, empty leads allow abstention', () => {
  const raw = JSON.stringify(scout).padEnd(2048);
  assert.deepEqual(validateScoutReport(raw), scout);
  assert.equal(validateScoutReport({ ...scout, lane: 'AVX2' }).lane, 'AVX2');
  assert.deepEqual(validateScoutReport({ ...scout, leads: [] }).leads, []);
  assert.equal(spawnSync(cli, ['fleet-raid', 'validate', '-'], { input: raw }).status, 0);
});

test('planted oversized reports fail before whitespace removal or UTF-8 decoding', () => {
  const raw = JSON.stringify(scout).padEnd(2049);
  assert.throws(() => validateScoutReport(raw), /2048/);
  assert.throws(() => validateScoutReport({ ...scout, lane: '界'.repeat(700) }), /2048/);
  const result = spawnSync(cli, ['fleet-raid', 'validate', '-'], { input: raw });
  assert.equal(result.status, 2);
  assert.equal(result.stdout.length, 0);
});

test('planted missing evidence, unsupported fields, hype and unsafe paths fail closed', () => {
  const { file_line, ...missing } = lead;
  assert.throws(() => validateScoutReport({ ...scout, leads: [missing] }), /file_line/);
  for (const patch of [{ engine: 'other' }, { agent: '' }, { lane: null }, { notes: 'bonus' }, { leads: {} }])
    assert.throws(() => validateScoutReport({ ...scout, ...patch }));
  for (const patch of [{ file_line: 'a:0' }, { before_ms: -1 }, { confidence: 2 }, { physics_floor: '' },
                       { blocker: '10x faster' }, { target: 'speedup 2.5×' }, { extra: true }, { exact_files: [] }])
    assert.throws(() => validateScoutReport({ ...scout, leads: [{ ...lead, ...patch }] }));
  for (const path of ['../a', '/a', 'src//a', 'src/*', 'a,b', './a', 'a\\b', '.git/config'])
    assert.throws(() => aggregateReports([{ ...scout, leads: [{ ...lead, exact_files: [path] }] }]));
});

test('replays deduplicate, transitive overlaps are held and disjoint work remains ready', () => {
  const other = (agent: string, ...exact_files: string[]) =>
    ({ ...scout, agent, leads: [{ ...lead, exact_files }] });
  const batch = [scout, scout, other('b', 'src/b.rs'), other('c', 'src/A.rs', 'src/b.rs'), other('d', 'src/d.rs')];
  const plan = aggregateReports(batch);
  assert.deepEqual(aggregateReports(batch.reverse()), plan);
  assert.deepEqual(plan.ready.map(g => g.exact_files), [['src/d.rs']]);
  assert.equal(plan.conflicts.length, 1);
  assert.equal(plan.conflicts[0].findings.length, 3);
  assert.equal(aggregateReports([scout, other('b', 'src')]).ready.length, 0);
});

test('CLI flags an exact overlap and rejects a malformed batch without partial dispatch', t => {
  const root = fixture(t);
  write(root, 'a', JSON.stringify(scout));
  write(root, 'b', JSON.stringify({ ...scout, agent: 'scout-2' }));
  const run = () => spawnSync(cli, ['fleet-raid', 'aggregate', 'a', 'b'], { cwd: root, encoding: 'utf8' });
  const result = run();
  assert.equal(result.status, 1);
  assert.deepEqual(JSON.parse(result.stdout).conflicts[0].exact_files, ['src/a.rs']);
  assert.deepEqual(JSON.parse(result.stdout).ready, []);
  write(root, 'b', '{}');
  const invalid = run();
  assert.equal(invalid.status, 2);
  assert.equal(invalid.stdout, '');
});
