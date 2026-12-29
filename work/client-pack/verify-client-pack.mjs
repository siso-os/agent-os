#!/usr/bin/env node
// Fail-closed verifier for siso-client-agent-pack (.tar.gz or extracted directory).
// Validates siso.client-pack/1 schema, sisoRuntimeDeps === 0, SHA-256 of every file,
// Ed25519 detached signature, own/ policy-cage bounds, and runs the leak scanner independently.
import { createHash, createPublicKey, verify } from 'node:crypto';
import { existsSync, lstatSync, readdirSync, readFileSync, statSync } from 'node:fs';
import { join, posix as pathPosix, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import { parseArgs } from 'node:util';

import { BYOK_HARD_CAP_PCT, ISOLATION_MODE } from './byok-governor.mjs';
import { scanFileForLeaks, scanPackFiles } from './leak-scanner.mjs';
import { assertSafeArchivePath, extractTarGzToMap } from './tar-ustar.mjs';

export const EXPECTED_SCHEMA = 'siso.client-pack/1';
const SHA256_HEX_RE = /^[0-9a-f]{64}$/;
const HOUSE_SLUG_RE = /^[a-z0-9][a-z0-9-]{0,62}$/;
const SAFE_ROOT_RE = /^[a-z0-9][a-z0-9._-]{0,62}(?:\/[a-z0-9][a-z0-9._-]{0,62})*$/i;

function sha256Hex(buffer) {
  return createHash('sha256').update(buffer).digest('hex');
}

function loadDirectoryToMap(dirPath) {
  const root = resolve(dirPath);
  const files = new Map();

  function walk(current, prefix) {
    const entries = readdirSync(current).sort();
    for (const name of entries) {
      const full = join(current, name);
      const st = lstatSync(full);
      const rel = prefix ? `${prefix}/${name}` : name;
      if (st.isSymbolicLink()) {
        throw new Error(`forbidden symlink inside extracted client pack: ${rel}`);
      }
      if (st.isDirectory()) {
        walk(full, rel);
      } else if (st.isFile()) {
        assertSafeArchivePath(rel);
        files.set(rel, readFileSync(full));
      } else {
        throw new Error(`forbidden non-regular file inside extracted client pack: ${rel}`);
      }
    }
  }

  walk(root, '');
  return files;
}

function loadExtraDenyTerms(filePath) {
  if (!filePath) return [];
  const raw = readFileSync(filePath, 'utf8');
  return raw
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter((line) => line && !line.startsWith('#'));
}

function failResult(errors, partial = {}) {
  return {
    verdict: 'FAIL',
    ok: false,
    schema: partial.schema ?? null,
    house: partial.house ?? null,
    sisoRuntimeDeps: partial.sisoRuntimeDeps ?? null,
    leakCount: partial.leakCount ?? 0,
    fileCount: partial.fileCount ?? 0,
    signatureVerified: false,
    errors,
    leaks: partial.leaks ?? [],
    runtimeDepViolations: partial.runtimeDepViolations ?? [],
  };
}

/**
 * Verify a siso-client-agent-pack (.tar.gz path, Buffer, or extracted directory) fail-closed.
 */
export function verifyClientPack({
  packPath = null,
  tarballBuffer = null,
  publicKeyPem = null,
  publicKeyPath = null,
  signaturePath = null,
  allowUnsigned = false,
  expectedHouse = null,
  extraDenyTerms = [],
} = {}) {
  const errors = [];

  // 1. Load archive or extracted directory fail-closed.
  let allFiles;
  try {
    if (tarballBuffer) {
      allFiles = extractTarGzToMap(tarballBuffer);
    } else if (packPath) {
      if (!existsSync(packPath)) {
        return failResult([`pack path not found: ${packPath}`]);
      }
      const st = statSync(packPath);
      if (st.isDirectory()) {
        allFiles = loadDirectoryToMap(packPath);
      } else if (st.isFile()) {
        allFiles = extractTarGzToMap(readFileSync(packPath));
      } else {
        return failResult([`unsupported pack path type: ${packPath}`]);
      }
    } else {
      return failResult(['verifyClientPack requires packPath or tarballBuffer']);
    }
  } catch (err) {
    return failResult([`archive load failed: ${err.message}`]);
  }

  // 2. Parse and validate siso.client-pack/1 manifest.
  const manifestBytes = allFiles.get('manifest.json');
  if (!manifestBytes) {
    return failResult(['missing manifest.json in client pack']);
  }

  let manifest;
  try {
    manifest = JSON.parse(manifestBytes.toString('utf8'));
  } catch (err) {
    return failResult([`invalid manifest.json JSON: ${err.message}`]);
  }

  if (!manifest || typeof manifest !== 'object' || Array.isArray(manifest)) {
    return failResult(['manifest.json must be a JSON object']);
  }

  if (manifest.schema !== EXPECTED_SCHEMA) {
    errors.push(`invalid schema: expected '${EXPECTED_SCHEMA}', got '${String(manifest.schema)}'`);
  }
  if (manifest.license !== 'MIT') {
    errors.push(`invalid license: expected 'MIT', got '${String(manifest.license)}'`);
  }
  if (typeof manifest.house !== 'string' || !HOUSE_SLUG_RE.test(manifest.house)) {
    errors.push(`invalid house slug in manifest: '${String(manifest.house)}'`);
  }
  if (expectedHouse && manifest.house !== expectedHouse) {
    errors.push(`house mismatch: expected '${expectedHouse}', got '${String(manifest.house)}'`);
  }
  if (manifest.isolationMode !== ISOLATION_MODE) {
    errors.push(`invalid isolationMode: expected '${ISOLATION_MODE}', got '${String(manifest.isolationMode)}'`);
  }
  if (manifest.sisoRuntimeDeps !== 0) {
    errors.push(`nonzero sisoRuntimeDeps in manifest: ${String(manifest.sisoRuntimeDeps)}`);
  }

  // Validate BYOK ceiling metadata.
  const byok = manifest.byok;
  if (!byok || typeof byok !== 'object') {
    errors.push('missing manifest.byok configuration');
  } else {
    if (typeof byok.capPct !== 'number' || !Number.isFinite(byok.capPct) || byok.capPct <= 0 || byok.capPct > BYOK_HARD_CAP_PCT) {
      errors.push(`invalid manifest.byok.capPct: ${String(byok.capPct)} (must be in (0, ${BYOK_HARD_CAP_PCT}])`);
    }
    if (byok.isolationMode !== ISOLATION_MODE) {
      errors.push(`invalid manifest.byok.isolationMode: ${String(byok.isolationMode)}`);
    }
    if (byok.sharedPoolFailover !== false) {
      errors.push('manifest.byok.sharedPoolFailover must be false');
    }
  }

  // Validate policy-cage metadata.
  const cage = manifest.policyCage;
  if (!cage || typeof cage !== 'object' || !Array.isArray(cage.allowedRoots) || !cage.allowedRoots.includes('own')) {
    errors.push('manifest.policyCage.allowedRoots must include "own"');
  } else {
    for (const root of cage.allowedRoots) {
      if (typeof root !== 'string' || !SAFE_ROOT_RE.test(root) || root.includes('..')) {
        errors.push(`unsafe policyCage allowedRoot: ${String(root)}`);
      }
    }
  }

  // 3. Verify 1-to-1 file set and SHA-256 of every bundled file.
  const contentFiles = new Map();
  for (const [rel, data] of allFiles.entries()) {
    if (rel === 'manifest.json' || rel === 'manifest.sig') continue;
    contentFiles.set(rel, data);
  }

  const declaredFiles = manifest.files && typeof manifest.files === 'object' && !Array.isArray(manifest.files)
    ? manifest.files
    : null;
  if (!declaredFiles || Object.keys(declaredFiles).length === 0) {
    errors.push('manifest.files must be a non-empty object');
  } else {
    const declaredKeys = new Set(Object.keys(declaredFiles));
    for (const rel of declaredKeys) {
      if (rel === 'manifest.json' || rel === 'manifest.sig') {
        errors.push(`manifest.files must not list reserved metadata file: ${rel}`);
        continue;
      }
      const meta = declaredFiles[rel];
      if (!meta || typeof meta !== 'object' || !SHA256_HEX_RE.test(String(meta.sha256 || ''))) {
        errors.push(`invalid sha256 entry in manifest.files for ${rel}`);
        continue;
      }
      const actual = contentFiles.get(rel);
      if (!actual) {
        errors.push(`missing file declared in manifest: ${rel}`);
        continue;
      }
      if (typeof meta.bytes === 'number' && actual.length !== meta.bytes) {
        errors.push(`byte-length mismatch for ${rel}: expected ${meta.bytes}, got ${actual.length}`);
      }
      const actualHash = sha256Hex(actual);
      if (actualHash !== meta.sha256) {
        errors.push(`sha256-mismatch for ${rel}`);
      }
    }

    for (const rel of contentFiles.keys()) {
      if (!declaredKeys.has(rel)) {
        errors.push(`unexpected unlisted file in pack: ${rel}`);
      }
    }
  }

  // Validate bundled own-preset.json matches manifest bounds.
  const presetBytes = contentFiles.get('policy-cages/own-preset.json');
  if (!presetBytes) {
    errors.push('missing required policy-cages/own-preset.json');
  } else {
    try {
      const preset = JSON.parse(presetBytes.toString('utf8'));
      if (preset.isolationMode !== ISOLATION_MODE || !Array.isArray(preset.allowedRoots) || !preset.allowedRoots.includes('own')) {
        errors.push('invalid policy-cages/own-preset.json bounds');
      }
    } catch {
      errors.push('malformed policy-cages/own-preset.json');
    }
  }

  if (!contentFiles.has('byok/byok-governor.mjs')) {
    errors.push('missing required byok/byok-governor.mjs');
  }

  // 4. Fail-closed Ed25519 signature verification.
  let signatureVerified = false;
  const pubPem = publicKeyPem ?? (publicKeyPath ? readFileSync(publicKeyPath, 'utf8') : null);
  const sigBufRaw = signaturePath
    ? (existsSync(signaturePath) ? readFileSync(signaturePath) : null)
    : allFiles.get('manifest.sig') ?? null;

  if (pubPem) {
    if (!sigBufRaw) {
      errors.push('signature-missing: --public-key provided but manifest.sig is absent');
    } else {
      try {
        const publicKey = createPublicKey(pubPem);
        if (publicKey.asymmetricKeyType !== 'ed25519') {
          errors.push(`signature-invalid: expected Ed25519 public key, got ${publicKey.asymmetricKeyType || 'unknown'}`);
        } else {
          const b64 = sigBufRaw.toString('utf8').trim();
          const sigBytes = Buffer.from(b64, 'base64');
          if (sigBytes.length !== 64 || sigBytes.toString('base64') !== b64) {
            errors.push('signature-invalid: malformed Ed25519 signature encoding');
          } else {
            const ok = verify(null, manifestBytes, publicKey, sigBytes);
            if (!ok) {
              errors.push('signature-invalid: Ed25519 signature verification failed');
            } else {
              signatureVerified = true;
            }
          }
        }
      } catch (err) {
        errors.push(`signature-invalid: ${err.message}`);
      }
    }
  } else if (manifest.signature?.signed === true) {
    errors.push('public-key-required: pack is signed; pass --public-key to verify Ed25519 signature');
  } else if (!allowUnsigned) {
    errors.push('unsigned-pack-refused: pack is unsigned (pass --public-key for signed packs or --allow-unsigned explicitly)');
  }

  // 5. Independent leak scan & zero-SISO-runtime-dependency audit on EVERY file + manifest.json.
  const scan = scanPackFiles(contentFiles, { extraDenyTerms });
  const manifestLeaks = scanFileForLeaks('manifest.json', manifestBytes, { extraDenyTerms });
  const allLeaks = [...scan.leaks, ...manifestLeaks];
  const allDepViolations = scan.runtimeDepViolations;

  if (allLeaks.length > 0) {
    for (const leak of allLeaks) {
      errors.push(`leak-detected [${leak.rule}] ${leak.path}:${leak.line} (${leak.message})`);
    }
  }
  if (allDepViolations.length > 0) {
    for (const dep of allDepViolations) {
      errors.push(`runtime-dep-violation [${dep.rule}] ${dep.path}:${dep.line} (${dep.message})`);
    }
  }

  // Also ensure no normalized path escapes pack root.
  for (const rel of allFiles.keys()) {
    const norm = pathPosix.normalize(rel);
    if (norm !== rel || norm.startsWith('..') || norm.startsWith('/')) {
      errors.push(`unsafe normalized archive path: ${rel}`);
    }
  }

  const ok = errors.length === 0;
  return {
    verdict: ok ? 'PASS' : 'FAIL',
    ok,
    schema: manifest.schema ?? null,
    house: manifest.house ?? null,
    sisoRuntimeDeps: manifest.sisoRuntimeDeps === 0 && allDepViolations.length === 0 ? 0 : allDepViolations.length + (manifest.sisoRuntimeDeps === 0 ? 0 : 1),
    leakCount: allLeaks.length,
    fileCount: contentFiles.size,
    signatureVerified,
    errors,
    leaks: allLeaks,
    runtimeDepViolations: allDepViolations,
  };
}

const USAGE = `usage: verify-client-pack.mjs --pack <pack.tar.gz|dir> [options]

Options:
  --pack <path>             Path to .tar.gz archive or extracted pack directory (required)
  --public-key <pem>        Ed25519 public key PEM to verify manifest.sig fail-closed
  --signature <path>        Optional external manifest.sig path (defaults to archive manifest.sig)
  --expected-house <slug>   Require manifest.house to match this exact slug
  --allow-unsigned          Explicitly allow verifying an unsigned pack (default: refuse)
  --extra-deny-file <path>  Optional newline-delimited extra deny list
  --json                    Print machine-readable JSON verdict
  -h, --help                Show this help text
`;

export function main(argv = process.argv.slice(2)) {
  let values;
  let positionals;
  try {
    ({ values, positionals } = parseArgs({
      args: argv,
      options: {
        pack: { type: 'string' },
        'public-key': { type: 'string' },
        signature: { type: 'string' },
        'expected-house': { type: 'string' },
        'allow-unsigned': { type: 'boolean', default: false },
        'extra-deny-file': { type: 'string' },
        json: { type: 'boolean', default: false },
        help: { type: 'boolean', short: 'h', default: false },
      },
      allowPositionals: true,
    }));
  } catch (err) {
    process.stderr.write(`verify-client-pack: ${err.message}\n${USAGE}`);
    return 2;
  }

  if (values.help) {
    process.stdout.write(USAGE);
    return 0;
  }

  const packPath = values.pack || positionals[0];
  if (!packPath) {
    process.stderr.write(`verify-client-pack: --pack is required\n${USAGE}`);
    return 2;
  }

  let extraDenyTerms = [];
  try {
    extraDenyTerms = loadExtraDenyTerms(values['extra-deny-file']);
  } catch (err) {
    process.stderr.write(`verify-client-pack: cannot read --extra-deny-file: ${err.message}\n`);
    return 2;
  }

  const result = verifyClientPack({
    packPath,
    publicKeyPath: values['public-key'] || null,
    signaturePath: values.signature || null,
    allowUnsigned: values['allow-unsigned'],
    expectedHouse: values['expected-house'] || null,
    extraDenyTerms,
  });

  if (values.json) {
    process.stdout.write(`${JSON.stringify(result, null, 2)}\n`);
  } else if (result.ok) {
    process.stdout.write(
      `client-pack: PASS (schema=${result.schema}, house=${result.house}, files=${result.fileCount}, ` +
      `signed=${result.signatureVerified}, sisoRuntimeDeps=${result.sisoRuntimeDeps}, leaks=${result.leakCount})\n`,
    );
  } else {
    process.stderr.write(`client-pack: FAIL (${result.errors.length} error(s))\n`);
    for (const err of result.errors) {
      process.stderr.write(`  - ${err}\n`);
    }
  }

  return result.ok ? 0 : 1;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  process.exitCode = main();
}
