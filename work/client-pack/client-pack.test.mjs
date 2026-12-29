import test from 'node:test';
import assert from 'node:assert/strict';
import { createHash, generateKeyPairSync, sign } from 'node:crypto';
import { execFileSync, spawnSync } from 'node:child_process';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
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
    'hooks/continual-learning.mjs',
    'hooks/verify-stop.mjs',
    'hooks/end-check.mjs',
    'hooks/safety-guard.mjs',
    'hooks/lib/common.mjs',
    'hooks/lib/privacy.mjs',
    'hooks/lib/outcome-receipt.mjs',
    'hooks/lib/verification.mjs',
    'policy-cages/guards.ts',
    'policy-cages/own-preset.json',
    'policy-cages/own-cage.mjs',
    'byok/byok-governor.mjs',
  ]) {
    assert.ok(entries.has(required), `missing bundled file: ${required}`);
  }
  assert.equal(entries.has('hooks/lead-memory.mjs'), false);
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
