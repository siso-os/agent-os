import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { chmodSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { test } from 'node:test';

import {
  END_MARKER,
  START_MARKER,
  checkFrontdoor,
  collectFrontdoorCounts,
  writeFrontdoor,
} from '../siso-frontdoor-counts.mjs';

const SCRIPT_MJS = resolve(import.meta.dirname, '..', 'siso-frontdoor-counts.mjs');
const WRAPPER = resolve(import.meta.dirname, '..', 'siso-frontdoor-counts');
const REPO_ROOT = resolve(import.meta.dirname, '..', '..', '..');

function writeExec(filePath, content = '#!/usr/bin/env bash\nexit 0\n') {
  mkdirSync(resolve(filePath, '..'), { recursive: true });
  writeFileSync(filePath, content, 'utf8');
  chmodSync(filePath, 0o755);
}

function writeFile(filePath, content = '') {
  mkdirSync(resolve(filePath, '..'), { recursive: true });
  writeFileSync(filePath, content, 'utf8');
}

function makeFixture(t, { ecoBedrockVersion = null } = {}) {
  const dir = realpathSync(mkdtempSync(join(tmpdir(), 'siso-frontdoor-')));
  t.after(() => rmSync(dir, { recursive: true, force: true }));

  // 2 canonical hooks (plus a helper subdir that must not be counted)
  writeFile(join(dir, 'runtime', 'hooks', 'hooks', 'safety-guard.mjs'), 'export {};\n');
  writeFile(join(dir, 'runtime', 'hooks', 'hooks', 'merge-guard.mjs'), 'export {};\n');
  writeFile(join(dir, 'runtime', 'hooks', 'hooks', 'lib', 'shared.mjs'), 'export {};\n');

  // 3 logical fleet commands:
  // - siso-lease-plane (standalone exec)
  // - siso-price + siso-price.mjs (paired wrapper + script -> counts as 1)
  // - ci-run (standalone exec)
  // Plus non-exec helper and a test file (neither should count)
  writeExec(join(dir, 'fleet', 'bin', 'siso-lease-plane'));
  writeExec(join(dir, 'fleet', 'bin', 'siso-price'));
  writeExec(join(dir, 'fleet', 'bin', 'siso-price.mjs'), '#!/usr/bin/env node\n');
  writeExec(join(dir, 'fleet', 'bin', 'ci-run'));
  writeFile(join(dir, 'fleet', 'bin', 'fleet.py'), 'x = 1\n');
  writeExec(join(dir, 'fleet', 'bin', 'can-move.test.sh'));

  // 1 Rust crate with Cargo.toml (plus a non-crate receipts folder)
  writeFile(join(dir, 'fleet', 'rust', 'siso-room-fast', 'Cargo.toml'), '[package]\nname = "siso-room-fast"\n');
  writeFile(join(dir, 'fleet', 'rust', 'notes', 'README.md'), '# Notes\n');

  // 3 frozen eval tasks, 0 completed -> UNPROVEN
  const evalDir = join(dir, 'work', 'evals');
  writeFile(
    join(evalDir, 'jobs.jsonl'),
    [
      '{"id":"job-01"}',
      '{"id":"job-02"}',
      '{"id":"job-03"}',
      '',
    ].join('\n'),
  );
  writeFile(join(evalDir, 'contract.json'), JSON.stringify({ status: 'not_run', jobs: 3 }));

  // Bedrock pin via wiring-gate + public-estate (or ECOSYSTEM.json when specified)
  const pinSha = 'a'.repeat(40);
  writeFile(join(dir, 'wiring-gate.config.json'), JSON.stringify({ pins: { latest: pinSha } }));
  writeFile(
    join(dir, 'fleet', 'bin', 'manifests', 'public-estate.json'),
    JSON.stringify({ latest: { bedrock: 'v9.1.0' }, releases: { [pinSha]: 'v9.1.0' } }),
  );
  const eco = {
    schema: 'siso.ecosystem/1',
    inspection: {
      receipts: { evals: { status: 'not_run', jobs_completed: 0, jobs_target: 3, score: null } },
      sources: [],
    },
  };
  if (ecoBedrockVersion) {
    eco.bedrock = { version: ecoBedrockVersion };
  }
  writeFile(join(dir, 'ECOSYSTEM.json'), JSON.stringify(eco));
  writeFile(join(dir, 'LICENSE'), 'MIT\n');

  // README with valid links, fenced fake link (must be ignored), and frontdoor-counts block
  const readme = [
    '# Fixture Agent OS',
    '',
    'See [License](LICENSE) and [Evals](work/evals/jobs.jsonl).',
    '',
    '```markdown',
    '[ignored-in-code-fence](does/not/exist.md)',
    '```',
    '',
    'Inline code `[ignored-inline](also/missing.md)` must not fail.',
    '',
    START_MARKER,
    'placeholder',
    END_MARKER,
    '',
  ].join('\n');
  writeFile(join(dir, 'README.md'), readme);

  return dir;
}

test('planted stale count fails --check and passes after --write', (t) => {
  const dir = makeFixture(t);

  // Initial placeholder fails --check
  const initial = checkFrontdoor({ root: dir });
  assert.equal(initial.ok, false);
  assert.equal(initial.staleCounts, true);

  // --write renders live counts and --check passes
  const written = writeFrontdoor({ root: dir });
  assert.equal(written.changed, true);
  assert.deepEqual(
    {
      hooks: written.counts.hooks,
      fleetCommands: written.counts.fleetCommands,
      rustCrates: written.counts.rustCrates,
      evalTasks: written.counts.evalTasks,
      evalStatus: written.counts.evalStatus,
      bedrockVersion: written.counts.bedrockVersion,
    },
    {
      hooks: 2,
      fleetCommands: 3,
      rustCrates: 1,
      evalTasks: 3,
      evalStatus: 'UNPROVEN',
      bedrockVersion: 'v9.1.0',
    },
  );

  const afterWrite = checkFrontdoor({ root: dir });
  assert.equal(afterWrite.ok, true, afterWrite.errors.join('; '));

  // Planted fault 1: mutate count text in README directly
  const readmePath = join(dir, 'README.md');
  const goodReadme = readFileSync(readmePath, 'utf8');
  writeFileSync(readmePath, goodReadme.replace('**2**', '**99**'), 'utf8');

  const tamperedRun = spawnSync(process.execPath, [SCRIPT_MJS, '--check', '--root', dir], { encoding: 'utf8' });
  assert.notEqual(tamperedRun.status, 0, 'planted stale count must fail --check');
  assert.match(tamperedRun.stderr, /stale frontdoor-counts block/);

  // Restore via --write, then mutate disk (add hook, command, crate, eval job, bump Bedrock pin)
  writeFileSync(readmePath, goodReadme, 'utf8');
  writeFile(join(dir, 'runtime', 'hooks', 'hooks', 'new-hook.mjs'), 'export {};\n');
  writeExec(join(dir, 'fleet', 'bin', 'siso-new-cmd'));
  writeFile(join(dir, 'fleet', 'rust', 'siso-extra-crate', 'Cargo.toml'), '[package]\nname = "siso-extra-crate"\n');
  writeFile(
    join(dir, 'work', 'evals', 'jobs.jsonl'),
    '{"id":"job-01"}\n{"id":"job-02"}\n{"id":"job-03"}\n{"id":"job-04"}\n',
  );
  const nextSha = 'b'.repeat(40);
  writeFile(join(dir, 'wiring-gate.config.json'), JSON.stringify({ pins: { latest: nextSha } }));
  writeFile(
    join(dir, 'fleet', 'bin', 'manifests', 'public-estate.json'),
    JSON.stringify({ latest: { bedrock: 'v9.2.0' }, releases: { [nextSha]: 'v9.2.0' } }),
  );

  // Disk drift must fail --check before --write
  const drifted = spawnSync(process.execPath, [SCRIPT_MJS, '--check', '--root', dir], { encoding: 'utf8' });
  assert.notEqual(drifted.status, 0, 'disk count change must fail --check');

  // --write updates README to exact new disk counts and --check passes
  const updated = spawnSync(process.execPath, [SCRIPT_MJS, '--write', '--root', dir, '--json'], { encoding: 'utf8' });
  assert.equal(updated.status, 0, updated.stderr);
  const payload = JSON.parse(updated.stdout);
  assert.equal(payload.counts.hooks, 3);
  assert.equal(payload.counts.fleetCommands, 4);
  assert.equal(payload.counts.rustCrates, 2);
  assert.equal(payload.counts.evalTasks, 4);
  assert.equal(payload.counts.bedrockVersion, 'v9.2.0');

  const verified = spawnSync(process.execPath, [SCRIPT_MJS, '--check', '--root', dir], { encoding: 'utf8' });
  assert.equal(verified.status, 0, verified.stderr);
});

test('planted dead relative links fail --check (markdown, fragment, and html)', (t) => {
  const dir = makeFixture(t);
  writeFrontdoor({ root: dir });
  const readmePath = join(dir, 'README.md');
  const clean = readFileSync(readmePath, 'utf8');

  // Planted broken Markdown relative link
  writeFileSync(readmePath, `${clean}\nSee [Ghost Doc](docs/ghost.md).\n`, 'utf8');
  const deadMd = spawnSync(process.execPath, [SCRIPT_MJS, '--check', '--root', dir], { encoding: 'utf8' });
  assert.notEqual(deadMd.status, 0, 'broken relative markdown link must fail --check');
  assert.match(deadMd.stderr, /docs\/ghost\.md/);

  // Planted broken relative link with fragment
  writeFileSync(readmePath, `${clean}\nSee [Missing Section](fleet/missing.md#overview).\n`, 'utf8');
  const deadFrag = spawnSync(process.execPath, [SCRIPT_MJS, '--check', '--root', dir], { encoding: 'utf8' });
  assert.notEqual(deadFrag.status, 0, 'broken link with fragment must fail --check');
  assert.match(deadFrag.stderr, /fleet\/missing\.md#overview/);

  // Planted broken HTML href relative link
  writeFileSync(readmePath, `${clean}\n<a href="missing-file.txt">Broken HTML</a>\n`, 'utf8');
  const deadHtml = spawnSync(process.execPath, [SCRIPT_MJS, '--check', '--root', dir], { encoding: 'utf8' });
  assert.notEqual(deadHtml.status, 0, 'broken HTML relative href must fail --check');
  assert.match(deadHtml.stderr, /missing-file\.txt/);

  // External links and pure same-page anchors do not fail
  writeFileSync(
    readmePath,
    `${clean}\nSee [External](https://example.com/docs) and [Top](#fixture-agent-os).\n`,
    'utf8',
  );
  const okExt = spawnSync(process.execPath, [SCRIPT_MJS, '--check', '--root', dir], { encoding: 'utf8' });
  assert.equal(okExt.status, 0, okExt.stderr);
});

test('symlink invocation runs CLI cleanly via symlink-safe entry-point guard', (t) => {
  const dir = makeFixture(t);
  writeFrontdoor({ root: dir });

  const linkDir = mkdtempSync(join(tmpdir(), 'siso-frontdoor-link-'));
  t.after(() => rmSync(linkDir, { recursive: true, force: true }));
  const symlinkPath = join(linkDir, 'siso-frontdoor-counts-link');
  symlinkSync(SCRIPT_MJS, symlinkPath);

  const run = spawnSync(symlinkPath, ['--check', '--root', dir, '--json'], { encoding: 'utf8' });
  assert.equal(run.status, 0, `symlink invocation failed: ${run.stderr}`);
  const parsed = JSON.parse(run.stdout);
  assert.equal(parsed.ok, true);
  assert.equal(parsed.counts.hooks, 2);
  assert.equal(parsed.counts.fleetCommands, 3);
});

test('explicit Bedrock version in ECOSYSTEM.json takes precedence and missing markers fail closed', (t) => {
  const dir = makeFixture(t, { ecoBedrockVersion: 'v4.0.0' });
  const counts = collectFrontdoorCounts(dir);
  assert.equal(counts.bedrockVersion, 'v4.0.0');
  assert.equal(counts.bedrockSource, 'ECOSYSTEM.json');

  // Remove markers and verify fail-closed behavior
  writeFileSync(join(dir, 'README.md'), '# No Markers\n', 'utf8');
  const res = checkFrontdoor({ root: dir });
  assert.equal(res.ok, false);
  assert.match(res.errors[0], /missing delimited count block/);
});

test('real repository passes wrapper --check and says that the finished run lost', () => {
  const run = spawnSync(WRAPPER, ['--check', '--root', REPO_ROOT, '--json'], { encoding: 'utf8' });
  assert.equal(run.status, 0, `real repo check failed:\n${run.stderr}\n${run.stdout}`);
  const parsed = JSON.parse(run.stdout);
  assert.equal(parsed.ok, true);
  assert.equal(parsed.counts.hooks, 26);
  assert.equal(parsed.counts.rustCrates, 2);
  assert.equal(parsed.counts.evalTasks, 40);
  assert.equal(parsed.counts.evalCompleted, 40);
  assert.equal(parsed.counts.evalStatus, 'DOES_NOT_BEAT_STOCK');
  assert.match(readFileSync(join(REPO_ROOT, 'README.md'), 'utf8'), /\(`DOES_NOT_BEAT_STOCK`: 40\/40 live runs\)/);
  assert.match(parsed.counts.bedrockVersion, /^v\d+\.\d+\.\d+$/);
  assert.ok(parsed.linksChecked >= 15, `expected >= 15 checked relative links, got ${parsed.linksChecked}`);
});

test('a finished eval run says who won, so a loss never reads as neutral', (t) => {
  const dir = mkdtempSync(join(tmpdir(), 'frontdoor-verdict-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const evalDir = join(dir, 'work', 'evals');
  writeFile(join(evalDir, 'jobs.jsonl'), '{"id":"job-01"}\n');
  const status = (completed, result) => {
    writeFile(join(evalDir, 'contract.json'), JSON.stringify({ status: 'measured', jobs_completed: completed, result }));
    return collectFrontdoorCounts(dir).evalStatus;
  };
  assert.equal(status(1, { verdict: 'DOES_NOT_BEAT_STOCK' }), 'DOES_NOT_BEAT_STOCK');
  assert.equal(status(1, { verdict: 'BEATS_STOCK' }), 'BEATS_STOCK');
  assert.equal(status(0, { verdict: 'BEATS_STOCK' }), 'UNPROVEN');
});
