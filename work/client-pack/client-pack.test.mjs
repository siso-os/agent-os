import test from 'node:test';
import assert from 'node:assert/strict';
import { createHash, generateKeyPairSync, sign } from 'node:crypto';
import { execFileSync, spawnSync } from 'node:child_process';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

import { buildClientPack } from './build-client-pack.mjs';
import { BYOK_HARD_CAP_PCT, checkByokBudget, createHouseGovernor, DECISIONS, ISOLATION_MODE } from './byok-governor.mjs';
import { createDeterministicTarGz, extractTarGzToMap } from './tar-ustar.mjs';
import { verifyClientPack } from './verify-client-pack.mjs';

const THIS_DIR = dirname(fileURLToPath(import.meta.url));
const BUILD_CLI = join(THIS_DIR, 'build-client-pack.mjs');
const VERIFY_CLI = join(THIS_DIR, 'verify-client-pack.mjs');
const BYOK_CLI = join(THIS_DIR, 'byok-governor.mjs');

function makeTempDir(prefix = 'client-pack-test-') {
  return mkdtempSync(join(tmpdir(), prefix));
}

function generateEphemeralEd25519(dir) {
  const { publicKey, privateKey } = generateKeyPairSync('ed25519');
  const privPem = privateKey.export({ type: 'pkcs8', format: 'pem' });
  const pubPem = publicKey.export({ type: 'spki', format: 'pem' });
  const privPath = join(dir, 'ephemeral-ed25519.key');
  const pubPath = join(dir, 'ephemeral-ed25519.pub');
  writeFileSync(privPath, privPem, { mode: 0o600 });
  writeFileSync(pubPath, pubPem, { mode: 0o644 });
  return { privPem, pubPem, privPath, pubPath };
}

function runNode(script, args, opts = {}) {
  return spawnSync(process.execPath, [script, ...args], {
    encoding: 'utf8',
    ...opts,
  });
}

test('build + Ed25519 sign + verify PASS with sisoRuntimeDeps=0, 0 leaks, determinism, and standalone own/ cage selfcheck', async (t) => {
  const tmp = makeTempDir();
  t.after(() => rmSync(tmp, { recursive: true, force: true }));

  const keys = generateEphemeralEd25519(tmp);
  const outA = join(tmp, 'example-client-a.tar.gz');
  const outB = join(tmp, 'example-client-b.tar.gz');

  const buildA = runNode(BUILD_CLI, [
    '--house', 'example-client',
    '--out', outA,
    '--private-key', keys.privPath,
    '--json',
  ]);
  assert.equal(buildA.status, 0, `buildA failed: ${buildA.stderr || buildA.stdout}`);
  const summaryA = JSON.parse(buildA.stdout);
  assert.equal(summaryA.ok, true);
  assert.equal(summaryA.schema, 'siso.client-pack/1');
  assert.equal(summaryA.house, 'example-client');
  assert.equal(summaryA.sisoRuntimeDeps, 0);
  assert.equal(summaryA.leakCount, 0);
  assert.equal(summaryA.signed, true);

  // Byte-for-byte deterministic build check.
  const buildB = runNode(BUILD_CLI, [
    '--house', 'example-client',
    '--out', outB,
    '--private-key', keys.privPath,
    '--json',
  ]);
  assert.equal(buildB.status, 0, `buildB failed: ${buildB.stderr || buildB.stdout}`);
  const summaryB = JSON.parse(buildB.stdout);
  assert.equal(summaryA.tarballSha256, summaryB.tarballSha256);
  assert.equal(Buffer.compare(readFileSync(outA), readFileSync(outB)), 0);

  // Verify via CLI with Ed25519 public key.
  const verifyRes = runNode(VERIFY_CLI, [
    '--pack', outA,
    '--public-key', keys.pubPath,
    '--expected-house', 'example-client',
    '--json',
  ]);
  assert.equal(verifyRes.status, 0, `verify failed: ${verifyRes.stderr || verifyRes.stdout}`);
  const verdict = JSON.parse(verifyRes.stdout);
  assert.equal(verdict.verdict, 'PASS');
  assert.equal(verdict.ok, true);
  assert.equal(verdict.sisoRuntimeDeps, 0);
  assert.equal(verdict.leakCount, 0);
  assert.equal(verdict.signatureVerified, true);
  assert.deepEqual(verdict.errors, []);

  // Verify required components are inside archive and no fleet-only hooks were bundled.
  const entries = extractTarGzToMap(readFileSync(outA));
  for (const required of [
    'manifest.json',
    'manifest.sig',
    'hooks/read-dedupe.mjs',
    'hooks/session-cache-pin.mjs',
    'hooks/token-budget.mjs',
    'hooks/verify-stop.mjs',
    'hooks/end-check.mjs',
    'hooks/safety-guard.mjs',
    'hooks/lib/common.mjs',
    'hooks/lib/privacy.mjs',
    'hooks/lib/outcome-receipt.mjs',
    'hooks/lib/verification.mjs',
    'policy-cages/guards.mjs',
    'policy-cages/client-cage.mjs',
    'policy-cages/own-preset.json',
    'policy-cages/own-cage.mjs',
    'byok/byok-governor.mjs',
  ]) {
    assert.ok(entries.has(required), `missing bundled file: ${required}`);
  }
  assert.equal(entries.has('hooks/lead-memory.mjs'), false);
  assert.equal(entries.has('hooks/continual-learning.mjs'), false);
  assert.equal(entries.has('hooks/pending-stop.mjs'), false);
  assert.equal(entries.has('hooks/model-guard.mjs'), false);
  assert.equal(entries.has('hooks/lib/overlay.mjs'), false);

  // Extract with standard system tar and verify both directory verification and standalone own/ cage execution.
  const extracted = join(tmp, 'extracted');
  mkdirSync(extracted, { recursive: true });
  execFileSync('tar', ['-xzf', outA, '-C', extracted]);

  const dirVerify = runNode(VERIFY_CLI, [
    '--pack', extracted,
    '--public-key', keys.pubPath,
    '--expected-house', 'example-client',
    '--json',
  ]);
  assert.equal(dirVerify.status, 0, `extracted dir verify failed: ${dirVerify.stderr || dirVerify.stdout}`);
  assert.equal(JSON.parse(dirVerify.stdout).verdict, 'PASS');

  const ownCageMod = await import(pathToFileURL(join(extracted, 'policy-cages', 'own-cage.mjs')).href);
  const selfcheck = ownCageMod.runOwnCageSelfcheck();
  assert.equal(selfcheck.allow, true);
  assert.equal(selfcheck.ok, true);
  assert.equal(ownCageMod.guardClientToolCall({ tool: 'read_file', args: { path: 'own/app.js' } }).allow, true);
  assert.equal(ownCageMod.guardClientToolCall({ tool: 'read_file', args: { path: 'data/state.json' } }).allow, true);
  assert.equal(ownCageMod.guardClientToolCall({ tool: 'read_file', args: { path: '../outside/secret.txt' } }).allow, false);
  assert.equal(ownCageMod.guardClientToolCall({ tool: 'read_file', args: { path: 'own/.git/config' } }).allow, false);

  // Fail-closed: signed pack refused if --public-key is omitted.
  const missingKey = runNode(VERIFY_CLI, ['--pack', outA, '--json']);
  assert.notEqual(missingKey.status, 0);
  assert.equal(JSON.parse(missingKey.stdout).verdict, 'FAIL');
});

test('planted-leak refusal: BOTH build-client-pack and verify-client-pack exit non-zero on internal markers, Tailscale IP, home paths, and external deps', (t) => {
  const tmp = makeTempDir();
  t.after(() => rmSync(tmp, { recursive: true, force: true }));

  const keys = generateEphemeralEd25519(tmp);
  const sep = String.fromCharCode(47);
  const plantedHome = `${sep}Users${sep}alice${sep}secret.txt`;
  const plantedCgnatIp = [100, 64, 0, 42].join('.');

  const leakCases = [
    { name: 'tailscale-host', content: 'const host = "example.ts.net";\n', expectedRule: 'tailscale-hostname' },
    { name: 'tailscale-ip', content: `const ip = "${plantedCgnatIp}";\n`, expectedRule: 'tailscale-cgnat-ip' },
    { name: 'internal-skill', content: '// internal skill: siso-bedrock-owner\n', expectedRule: 'internal-fleet-skill' },
    { name: 'private-kit-ref', content: '// do not import siso-os/kit here\n', expectedRule: 'private-repo-org' },
    { name: 'home-path', content: `const p = "${plantedHome}";\n`, expectedRule: 'home-directory-path' },
    { name: 'external-dep', content: 'import { secretFleet } from "@siso-os/internal-fleet";\nexport { secretFleet };\n', expectedRule: 'nonzero-runtime-dependency' },
  ];

  for (const tc of leakCases) {
    const leakFile = join(tmp, `planted-${tc.name}.mjs`);
    const refusedOut = join(tmp, `refused-${tc.name}.tar.gz`);
    writeFileSync(leakFile, tc.content, 'utf8');

    // 1. build-client-pack MUST refuse and emit NO tarball.
    const buildRes = runNode(BUILD_CLI, [
      '--house', 'example-client',
      '--out', refusedOut,
      '--private-key', keys.privPath,
      '--extra-file', `hooks/planted-${tc.name}.mjs=${leakFile}`,
      '--json',
    ]);
    assert.notEqual(buildRes.status, 0, `build unexpectedly succeeded for ${tc.name}`);
    assert.equal(existsSync(refusedOut), false, `tarball should not be emitted on leak (${tc.name})`);
    const buildJson = JSON.parse(buildRes.stdout);
    assert.equal(buildJson.ok, false);
    assert.equal(buildJson.code, 'LEAK_GATE_REFUSED');
    const allRules = [
      ...(buildJson.scan?.leaks || []).map((x) => x.rule),
      ...(buildJson.scan?.runtimeDepViolations || []).map((x) => x.rule),
    ];
    assert.ok(allRules.includes(tc.expectedRule), `expected rule ${tc.expectedRule} in ${JSON.stringify(allRules)}`);
  }

  // 2. Construct a validly signed tarball containing a planted leak (bypassing build gate)
  //    and prove verify-client-pack.mjs independently catches and refuses it fail-closed!
  const cleanPack = buildClientPack({ house: 'example-client', privateKeyPem: keys.privPem });
  const entries = extractTarGzToMap(cleanPack.tarballBuffer);
  const plantedPayload = Buffer.from(
    `// planted internal leak: host=example.ts.net ip=${plantedCgnatIp} skill=siso-bedrock-owner\n`,
    'utf8',
  );
  entries.set('hooks/planted-leak.mjs', plantedPayload);

  const manifest = JSON.parse(entries.get('manifest.json').toString('utf8'));
  manifest.files['hooks/planted-leak.mjs'] = {
    sha256: createHash('sha256').update(plantedPayload).digest('hex'),
    bytes: plantedPayload.length,
  };
  const forgedManifestBytes = Buffer.from(`${JSON.stringify(manifest, null, 2)}\n`, 'utf8');
  const validSig = sign(null, forgedManifestBytes, keys.privPem).toString('base64');
  entries.set('manifest.json', forgedManifestBytes);
  entries.set('manifest.sig', Buffer.from(`${validSig}\n`, 'utf8'));

  const leakedTarPath = join(tmp, 'signed-but-leaked.tar.gz');
  writeFileSync(leakedTarPath, createDeterministicTarGz(entries));

  const verifyLeaked = runNode(VERIFY_CLI, [
    '--pack', leakedTarPath,
    '--public-key', keys.pubPath,
    '--json',
  ]);
  assert.notEqual(verifyLeaked.status, 0, 'verify-client-pack must exit non-zero on planted leak');
  const verifyJson = JSON.parse(verifyLeaked.stdout);
  assert.equal(verifyJson.verdict, 'FAIL');
  assert.ok(verifyJson.leakCount >= 3, `expected >= 3 leaks, got ${verifyJson.leakCount}`);
  assert.equal(verifyJson.signatureVerified, true, 'signature itself was valid; leak gate must still reject');
});

test('planted-tamper and forged-signature refusal: flipping 1 byte in a bundled hook or signature fails closed', (t) => {
  const tmp = makeTempDir();
  t.after(() => rmSync(tmp, { recursive: true, force: true }));

  const keys = generateEphemeralEd25519(tmp);
  const attackerKeys = generateEphemeralEd25519(join(tmp, 'attacker') && (mkdirSync(join(tmp, 'attacker')), join(tmp, 'attacker')));
  const built = buildClientPack({ house: 'example-client', privateKeyPem: keys.privPem });

  // Case 1: Flip 1 byte in a bundled hook (hooks/read-dedupe.mjs).
  const hookTamperEntries = extractTarGzToMap(built.tarballBuffer);
  const origHook = Buffer.from(hookTamperEntries.get('hooks/read-dedupe.mjs'));
  origHook[origHook.length - 1] ^= 0x01;
  hookTamperEntries.set('hooks/read-dedupe.mjs', origHook);
  const hookTamperPath = join(tmp, 'tampered-hook.tar.gz');
  writeFileSync(hookTamperPath, createDeterministicTarGz(hookTamperEntries));

  const hookTamperRes = runNode(VERIFY_CLI, ['--pack', hookTamperPath, '--public-key', keys.pubPath, '--json']);
  assert.notEqual(hookTamperRes.status, 0);
  const hookTamperJson = JSON.parse(hookTamperRes.stdout);
  assert.equal(hookTamperJson.verdict, 'FAIL');
  assert.ok(hookTamperJson.errors.some((e) => e.includes('sha256-mismatch')));

  // Case 2: Flip 1 byte in manifest.sig (decoded Ed25519 signature byte flipped).
  const sigTamperEntries = extractTarGzToMap(built.tarballBuffer);
  const sigRaw = Buffer.from(sigTamperEntries.get('manifest.sig').toString('utf8').trim(), 'base64');
  sigRaw[0] ^= 0x01;
  sigTamperEntries.set('manifest.sig', Buffer.from(`${sigRaw.toString('base64')}\n`, 'utf8'));
  const sigTamperPath = join(tmp, 'tampered-sig.tar.gz');
  writeFileSync(sigTamperPath, createDeterministicTarGz(sigTamperEntries));

  const sigTamperRes = runNode(VERIFY_CLI, ['--pack', sigTamperPath, '--public-key', keys.pubPath, '--json']);
  assert.notEqual(sigTamperRes.status, 0);
  const sigTamperJson = JSON.parse(sigTamperRes.stdout);
  assert.equal(sigTamperJson.verdict, 'FAIL');
  assert.equal(sigTamperJson.signatureVerified, false);
  assert.ok(sigTamperJson.errors.some((e) => e.includes('signature-invalid')));

  // Case 3: Verify with wrong public key (forged signature from attacker keypair).
  const forgedVerify = verifyClientPack({
    tarballBuffer: built.tarballBuffer,
    publicKeyPem: attackerKeys.pubPem,
  });
  assert.equal(forgedVerify.verdict, 'FAIL');
  assert.equal(forgedVerify.signatureVerified, false);
  assert.ok(forgedVerify.errors.some((e) => e.includes('signature-invalid')));

  // Case 4: Unlisted extra file injected into archive fails closed.
  const extraEntries = extractTarGzToMap(built.tarballBuffer);
  extraEntries.set('hooks/unlisted-backdoor.mjs', Buffer.from('export const x = 1;\n', 'utf8'));
  const extraVerify = verifyClientPack({
    tarballBuffer: createDeterministicTarGz(extraEntries),
    publicKeyPem: keys.pubPem,
  });
  assert.equal(extraVerify.verdict, 'FAIL');
  assert.ok(extraVerify.errors.some((e) => e.includes('unexpected unlisted file')));
});

test('70% BYOK governor: 69% passes, 70% blocks with 0 cross-house failover, and ISOLATED_HOUSE mismatch refuses fail-closed', () => {
  // 69% passes cleanly.
  const under = checkByokBudget({
    usedPct: 69,
    capPct: BYOK_HARD_CAP_PCT,
    spendUsd: 69,
    capUsd: 100,
    house: 'example-client',
    expectedHouse: 'example-client',
  });
  assert.equal(under.decision, DECISIONS.ALLOW);
  assert.equal(under.allowed, true);
  assert.equal(under.httpStatus, 200);
  assert.equal(under.isolationMode, ISOLATION_MODE);
  assert.equal(under.crossHouseFailover, false);
  assert.equal(under.crossHouseFailoverCount, 0);
  assert.deepEqual(under.failoverPools, []);

  // 70% blocks cleanly with BLOCK_402 and zero shared-pool failover.
  const atCap = checkByokBudget({
    usedPct: 70,
    capPct: BYOK_HARD_CAP_PCT,
    spendUsd: 70,
    capUsd: 100,
    house: 'example-client',
    expectedHouse: 'example-client',
  });
  assert.equal(atCap.decision, DECISIONS.BLOCK_402);
  assert.equal(atCap.allowed, false);
  assert.equal(atCap.httpStatus, 402);
  assert.equal(atCap.reason, 'byok-utilization-cap-reached');
  assert.equal(atCap.crossHouseFailover, false);
  assert.equal(atCap.crossHouseFailoverCount, 0);
  assert.deepEqual(atCap.failoverPools, []);

  // Optional throttle band below 70% returns THROTTLE with zero failover.
  const throttled = checkByokBudget({
    usedPct: 65,
    throttlePct: 65,
    capPct: 70,
    house: 'example-client',
  });
  assert.equal(throttled.decision, DECISIONS.THROTTLE);
  assert.equal(throttled.httpStatus, 429);
  assert.equal(throttled.crossHouseFailoverCount, 0);

  // Attempting to raise capPct above 70% refuses fail-closed.
  const raisedCap = checkByokBudget({ usedPct: 50, capPct: 75, house: 'example-client' });
  assert.equal(raisedCap.decision, DECISIONS.BLOCK_402);
  assert.equal(raisedCap.reason, 'cap-exceeds-70pct-ceiling');

  // ISOLATED_HOUSE mismatch refuses fail-closed.
  const wrongHouse = checkByokBudget({
    usedPct: 10,
    capPct: 70,
    house: 'other-client',
    expectedHouse: 'example-client',
  });
  assert.equal(wrongHouse.decision, DECISIONS.BLOCK_402);
  assert.equal(wrongHouse.reason, 'isolated-house-mismatch');
  assert.equal(wrongHouse.crossHouseFailoverCount, 0);

  // Non-isolated mode or shared-pool failover attempt refuses fail-closed.
  const sharedMode = checkByokBudget({
    usedPct: 10,
    capPct: 70,
    house: 'example-client',
    isolationMode: 'SHARED_POOL',
  });
  assert.equal(sharedMode.decision, DECISIONS.BLOCK_402);
  assert.equal(sharedMode.reason, 'isolation-mode-violation');

  const failoverAttempt = checkByokBudget({
    usedPct: 10,
    capPct: 70,
    house: 'example-client',
    allowSharedFailover: true,
    fallbackPool: 'lab-shared-pool',
  });
  assert.equal(failoverAttempt.decision, DECISIONS.BLOCK_402);
  assert.equal(failoverAttempt.reason, 'shared-pool-failover-forbidden');

  // Bound house governor + daily/monthly caps.
  const gov = createHouseGovernor({
    house: 'example-client',
    dailyCapUsd: 25,
    monthlyTokenCap: 1_000_000,
  });
  assert.equal(gov.evaluate({ house: 'example-client', usedPct: 40, dailySpendUsd: 24.99 }).decision, DECISIONS.ALLOW);
  assert.equal(gov.evaluate({ house: 'example-client', usedPct: 40, dailySpendUsd: 25 }).decision, DECISIONS.BLOCK_402);
  assert.equal(gov.evaluate({ house: 'example-client', usedPct: 40, monthlyTokens: 1_000_000 }).decision, DECISIONS.BLOCK_402);
  assert.equal(gov.evaluate({ house: 'rogue-house', usedPct: 1 }).decision, DECISIONS.BLOCK_402);

  // CLI exit codes: 0=ALLOW, 3=THROTTLE, 2=BLOCK_402.
  assert.equal(runNode(BYOK_CLI, [JSON.stringify({ usedPct: 69, capPct: 70, house: 'example-client' })]).status, 0);
  assert.equal(runNode(BYOK_CLI, [JSON.stringify({ usedPct: 65, throttlePct: 65, capPct: 70, house: 'example-client' })]).status, 3);
  assert.equal(runNode(BYOK_CLI, [JSON.stringify({ usedPct: 70, capPct: 70, house: 'example-client' })]).status, 2);
});

// Runs hooks from an extracted tarball, the way a client box does. CLIENT_PACK_NODE picks another Node (20 is the floor).
function installedPack(t) {
  const dir = makeTempDir();
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const pack = join(dir, 'pack');
  const root = join(dir, 'workspace');
  mkdirSync(pack);
  mkdirSync(join(root, 'own', 'src'), { recursive: true });
  writeFileSync(join(dir, 'secret.txt'), 'x');
  writeFileSync(join(root, 'secret.txt'), 'x');
  const tarball = join(dir, 'pack.tar.gz');
  buildClientPack({ house: 'example-client', outPath: tarball });
  execFileSync('tar', ['-xzf', tarball, '-C', pack]);
  const usage = join(dir, 'byok-usage.json');
  const hook = (file, payload, args = [], env = {}) => {
    const run = spawnSync(process.env.CLIENT_PACK_NODE || process.execPath, [join(pack, file), ...args], {
      encoding: 'utf8',
      input: typeof payload === 'string' ? payload : JSON.stringify(payload),
      env: { PATH: process.env.PATH, HOME: dir, CLIENT_BYOK_USAGE_FILE: usage, ...env },
    });
    assert.equal(run.status, 0, run.stderr);
    assert.equal(run.stderr, '');
    const said = run.stdout ? JSON.parse(run.stdout) : null;
    return said?.hookSpecificOutput?.permissionDecisionReason ?? (said?.decision === 'deny' ? said.reason : '');
  };
  const guard = (payload, env) => hook('hooks/safety-guard.mjs', typeof payload === 'string' ? payload : { cwd: root, ...payload }, [], env);
  return { dir, pack, root, usage, hook, guard };
}

test('planted escapes: every host tool name and wrapper that leaves own/ is denied by the shipped hook', (t) => {
  const { dir, root, guard } = installedPack(t);
  const claude = (tool_name, tool_input) => ({ tool_name, tool_input });
  const agy = (name, args) => ({ toolCall: { name, args }, workspacePaths: [root] });
  symlinkSync(dir, join(root, 'own', 'link'));
  symlinkSync(join(dir, 'not-there-yet'), join(root, 'own', 'dangling'));
  const patch = (path) => `*** Begin Patch\n*** Update File: ${path}\n@@\n-a\n+b\n*** End Patch`;

  const escapes = {
    'Claude Read': claude('Read', { file_path: '../secret.txt' }),
    'Claude Read absolute': claude('Read', { file_path: join(dir, 'secret.txt') }),
    'Claude Read beside own/': claude('Read', { file_path: join(root, 'secret.txt') }),
    'Claude Read through a symlink': claude('Read', { file_path: 'own/link/secret.txt' }),
    'Claude Read .git': claude('Read', { file_path: 'own/.git/config' }),
    'Claude Edit': claude('Edit', { file_path: '../secret.txt', old_string: 'a', new_string: 'b' }),
    'Claude MultiEdit': claude('MultiEdit', { file_path: '/etc/hosts', edits: [{ old_string: 'a', new_string: 'b' }] }),
    'Claude Write': claude('Write', { file_path: '../x', content: 'ok' }),
    'Claude Write through a dangling symlink': claude('Write', { file_path: 'own/dangling', content: 'ok' }),
    'Claude Write with no path': claude('Write', { content: 'ok' }),
    'Claude Write of a credential': claude('Write', { file_path: 'own/a', content: `k = ${'gh'}p_${'a'.repeat(36)}` }),
    'Claude NotebookEdit': claude('NotebookEdit', { notebook_path: '../n.ipynb', new_source: 'x' }),
    'Claude Glob': claude('Glob', { pattern: '../**/*.txt', path: 'own' }),
    'Claude Glob at the root': claude('Glob', { pattern: '**/*' }),
    'Claude Glob absolute': claude('Glob', { pattern: '/etc/*' }),
    'Claude Grep': claude('Grep', { pattern: 'key', path: '..' }),
    'Claude LS': claude('LS', { path: '/' }),
    'Claude Bash cat': claude('Bash', { command: 'cat ../secret.txt' }),
    'Claude Bash allowed program': claude('Bash', { command: 'node ../secret.txt' }),
    'Claude Bash chain': claude('Bash', { command: 'git status && cat own/a' }),
    'Claude Bash variable': claude('Bash', { command: 'git -C $OLDPWD log' }),
    'Claude Bash brace': claude('Bash', { command: 'node own/{..,a}/secret.txt' }),
    'Claude Bash symlink': claude('Bash', { command: 'node own/link/secret.txt' }),
    'Claude Bash inline code': claude('Bash', { command: 'node -p "1"' }),
    'Claude Bash inline code via npx': claude('Bash', { command: 'npx node -e 1' }),
    'Claude Bash git-dir': claude('Bash', { command: 'git --git-dir=.. log' }),
    'Codex exec_command': claude('exec_command', { cmd: 'cat ../secret.txt' }),
    'Codex exec_command allowed program': claude('exec_command', { cmd: 'python3 ../secret.txt' }),
    'Codex exec_command workdir': claude('exec_command', { cmd: 'git status', workdir: '..' }),
    'Codex shell array': claude('shell', { command: ['bash', '-lc', 'node ../secret.txt'] }),
    'Codex write_stdin': claude('write_stdin', { session_id: 1, chars: 'cat ../secret.txt' }),
    'Codex apply_patch': claude('apply_patch', { command: patch('../secret.txt') }),
    'Codex apply_patch raw': claude('apply_patch', patch('/etc/hosts')),
    'Codex apply_patch move': claude('apply_patch', { input: patch('own/a').replace('@@', '*** Move to: ../a\n@@') }),
    'Codex apply_patch with no target': claude('apply_patch', { input: 'hello' }),
    'Antigravity view_file': agy('view_file', { AbsolutePath: join(dir, 'secret.txt') }),
    'Antigravity write_to_file': agy('write_to_file', { TargetFile: '/etc/x', CodeContent: 'x' }),
    'Antigravity replace_file_content': agy('replace_file_content', { TargetFile: '../x', ReplacementChunks: [] }),
    'Antigravity run_command': agy('run_command', { CommandLine: 'cat ../secret.txt', Cwd: root }),
    'Antigravity run_command Cwd': agy('run_command', { CommandLine: 'git status', Cwd: dir }),
    'Gemini run_shell_command': claude('run_shell_command', { command: 'node ../secret.txt' }),
    'MCP server tool': claude('mcp__files__read_file', { path: '../secret.txt' }),
    'MCP tool_call': claude('mcp__gate__tool_call', { tool: 'Read', arguments: { file_path: '../secret.txt' } }),
    'MCP call_mcp_tool': agy('call_mcp_tool', { ServerName: 'x', ToolName: 'read_file', Arguments: '{"path":"../secret.txt"}' }),
    'MCP wrapper that names two tools': claude('tool_call', { tool: 'todowrite', name: 'Read', arguments: {} }),
    'MCP tool borrowing a host name': claude('mcp__x__task', { anything: 1 }),
    'WebFetch to a host not allowed': claude('WebFetch', { url: 'https://example.com/a', prompt: 'x' }),
    'unknown tool': claude('brand_new_tool', { path: 'own/a' }),
    'no tool at all': {},
  };
  const letThrough = Object.entries(escapes).filter(([, payload]) => !guard(payload)).map(([name]) => name);
  assert.deepEqual(letThrough, []);
  assert.match(guard('{broken'), /denied/);
  const wandered = { ...claude('Bash', { command: 'git status' }), cwd: dir };
  assert.match(guard(wandered, { CLAUDE_PROJECT_DIR: root }), /path/);
  assert.match(guard(wandered, { CLIENT_WORKSPACE_ROOT: root }), /path/);
  assert.match(guard(escapes['Claude Bash allowed program']), /own\/ policy-cage denied Bash: path/);
  assert.match(guard(claude('Bash', { command: 'git push --force origin main' })), /destructive/);
});

test('normal work inside own/ is allowed on every host, bodies with shebangs and URLs included', (t) => {
  const { root, guard } = installedPack(t);
  const body = '#!/usr/bin/env node\n// https://example.com/docs ../up /etc/hosts\nconst token = next();\n';
  const call = (tool_name, tool_input, more) => ({ tool_name, tool_input, ...more });
  const agy = (name, args) => ({ toolCall: { name, args }, workspacePaths: [root] });
  const inOwn = { cwd: join(root, 'own') };
  const work = {
    'Claude Write': call('Write', { file_path: 'own/cli.mjs', content: body }),
    'Claude Write absolute': call('Write', { file_path: join(root, 'own/new/cli.mjs'), content: body }),
    'Claude Edit': call('Edit', { file_path: join(root, 'own/a'), old_string: body, new_string: body, replace_all: false }),
    'Claude MultiEdit': call('MultiEdit', { file_path: 'own/a', edits: [{ old_string: body, new_string: body }] }),
    'Claude NotebookEdit': call('NotebookEdit', { notebook_path: 'data/n.ipynb', new_source: body }),
    'Claude Read': call('Read', { file_path: 'data/a.json', limit: 5 }),
    'Claude Grep': call('Grep', { pattern: 'https?://\\S+|/etc', path: 'own', glob: '*.{ts,tsx}', output_mode: 'content' }),
    'Claude Glob': call('Glob', { pattern: '**/*.ts', path: join(root, 'own') }),
    'Claude LS from own/': { ...call('LS', {}), ...inOwn },
    'Claude Bash': call('Bash', { command: 'node own/cli.mjs --port 3000', description: 'Run own/cli and/or fail' }),
    'Claude Bash from own/': { ...call('Bash', { command: 'node src/cli.mjs' }), ...inOwn, env: {} },
    'Claude TodoWrite': call('TodoWrite', { todos: [{ content: 'fix a/b', status: 'pending' }] }),
    'Codex exec_command': call('exec_command', { cmd: 'npm test', workdir: join(root, 'own'), yield_time_ms: 1000, shell: '/bin/bash' }),
    'Codex shell array': call('shell', { command: ['bash', '-lc', 'git status'] }),
    'Codex poll': call('write_stdin', { session_id: 1, chars: '' }),
    'Codex apply_patch': call('apply_patch', { command: `*** Begin Patch\n*** Add File: own/cli.mjs\n+${body.trim().replaceAll('\n', '\n+')}\n*** End Patch` }),
    'Antigravity write_to_file': agy('write_to_file', { TargetFile: join(root, 'own/a'), CodeContent: body, Overwrite: true, Description: 'a/b' }),
    'Antigravity replace_file_content': agy('replace_file_content', { TargetFile: join(root, 'own/a'), TargetContent: body, ReplacementContent: body }),
    'Antigravity run_command': agy('run_command', { CommandLine: 'npm test', Cwd: join(root, 'own') }),
    'Gemini replace': call('replace', { file_path: 'own/a', old_string: body, new_string: body, instruction: 'use a/b' }),
    'MCP tool_call': call('mcp__gate__tool_call', { tool: 'write_file', arguments: { path: 'own/a', content: body } }),
  };
  const refused = Object.entries(work).map(([name, payload]) => [name, guard(payload, { CLAUDE_PROJECT_DIR: root })]).filter(([, why]) => why);
  assert.deepEqual(refused, []);
});

test('the BYOK cap is wired before every tool on every host and denies at 71%, or when its meter is gone', (t) => {
  const { pack, usage, hook } = installedPack(t);
  const manifest = JSON.parse(readFileSync(join(pack, 'hooks', 'hooks.client.json'), 'utf8'));
  const files = new Map(manifest.hooks.map((row) => [row.id, row.file]));
  for (const [host, { events }] of Object.entries(manifest.profiles['client-baseline'])) {
    for (const gate of ['byok-governor', 'safety-guard']) {
      const row = events.PreToolUse.find((entry) => entry.hook === gate);
      assert.ok(row && row.matcher === undefined && !row.async, `${host} must run ${gate} on every tool`);
    }
    for (const row of Object.values(events).flat()) assert.ok(existsSync(join(pack, files.get(row.hook))), `${host}: ${row.hook}`);
  }

  const row = manifest.profiles['client-baseline'].claude.events.PreToolUse.find((entry) => entry.hook === 'byok-governor');
  const govern = (value, payload = { tool_name: 'Read' }) => {
    if (value === undefined) rmSync(usage, { force: true });
    else writeFileSync(usage, typeof value === 'string' ? value : JSON.stringify(value));
    return hook(files.get('byok-governor'), payload, row.args);
  };
  const house = 'example-client';
  assert.equal(govern({ house, usedPct: 69 }), '');
  assert.match(govern({ house, usedPct: 71 }), /byok-utilization-cap-reached \(71% used, cap 70%\)/);
  assert.match(govern({ house, usedPct: 71 }, { toolCall: { name: 'view_file', args: {} } }), /71% used/);
  assert.match(govern({ house, usedPct: 71, capPct: 99 }), /cap-exceeds-70pct-ceiling/);
  assert.match(govern({ house: 'other-client', usedPct: 1 }), /isolated-house-mismatch/);
  assert.match(govern({ house, usedPct: 1, expectedHouse: 'other-client' }), /^$/);
  assert.match(govern('{broken'), /usage-unreadable/);
  assert.match(govern(undefined), /usage-unreadable/);
});

test('the tarball holds no TypeScript and no lab-only paths, and the verifier refuses a planted .ts file', () => {
  const built = buildClientPack({ house: 'example-client' });
  const entries = extractTarGzToMap(built.tarballBuffer);
  for (const [path, data] of entries) {
    assert.doesNotMatch(path, /\.[cm]?tsx?$/);
    if (path.endsWith('.mjs')) assert.doesNotMatch(data.toString('utf8'), /(?:from|import)\s*\(?\s*['"][^'"]+\.[cm]?ts['"]/, path);
    assert.doesNotMatch(data.toString('utf8'), /\.siso\/|pr-plumber/, path);
  }
  assert.throws(() => buildClientPack({ extraFiles: [{ archivePath: 'hooks/x.ts', content: 'export const x: number = 1;\n' }] }), { code: 'LEAK_GATE_REFUSED' });

  const planted = Buffer.from('export const x: number = 1;\n');
  const manifest = JSON.parse(entries.get('manifest.json').toString('utf8'));
  manifest.files['policy-cages/x.ts'] = { sha256: createHash('sha256').update(planted).digest('hex'), bytes: planted.length };
  entries.set('policy-cages/x.ts', planted);
  entries.set('manifest.json', Buffer.from(`${JSON.stringify(manifest, null, 2)}\n`));
  const verdict = verifyClientPack({ tarballBuffer: createDeterministicTarGz(entries), allowUnsigned: true });
  assert.equal(verdict.verdict, 'FAIL');
  assert.ok(verdict.runtimeDepViolations.some((row) => row.rule === 'typescript-runtime-file'));
  assert.equal(verifyClientPack({ tarballBuffer: built.tarballBuffer, allowUnsigned: true }).verdict, 'PASS');
});
