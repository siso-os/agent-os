#!/usr/bin/env node
// Ed25519-signed, leak-gated, zero-SISO-dependency client agent pack builder.
// Packages clean MIT baseline hooks, own/ policy-cages, and the 70% BYOK governor
// into a deterministic .tar.gz + siso.client-pack/1 manifest.
import { createHash, createPrivateKey, sign } from 'node:crypto';
import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { stripTypeScriptTypes } from 'node:module';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { parseArgs } from 'node:util';

import { BYOK_HARD_CAP_PCT, ISOLATION_MODE } from './byok-governor.mjs';
import { scanFileForLeaks, scanPackFiles } from './leak-scanner.mjs';
import { buildOwnPolicyCagePreset, renderClientOwnCageModule } from './policy-cage-preset.mjs';
import { assertSafeArchivePath, createDeterministicTarGz } from './tar-ustar.mjs';

export const PACK_SCHEMA = 'siso.client-pack/1';
export const PACK_ID = 'siso-client-agent-pack';
export const PACK_VERSION = '1.0.0';

const THIS_DIR = dirname(fileURLToPath(import.meta.url));
const DEFAULT_REPO_ROOT = resolve(THIS_DIR, '..', '..');
const HOUSE_SLUG_RE = /^[a-z0-9][a-z0-9-]{0,62}$/;

// Portable baseline hooks copied verbatim from runtime/hooks/hooks/.
// Fleet-only hooks and internal SISO skills/overlays are NEVER bundled, nor baseline hooks that only work on the lab's
// own machines (pending-stop routes PRs to a lab lane, continual-learning edits AGENTS.md on a timer).
export const VERBATIM_BASELINE_HOOKS = Object.freeze([
  'agent-state',
  'checkpoint',
  'context-guard',
  'skill-events',
  'verify-stop',
  'verification-state',
  'advisor',
  'read-dedupe',
  'session-cache-pin',
  'token-budget',
]);

// Clean shared hook helpers copied verbatim from runtime/hooks/hooks/lib/.
export const VERBATIM_HOOK_LIBS = Object.freeze([
  'outcome-receipt.mjs',
  'privacy.mjs',
  'verification.mjs',
]);

function sha256Hex(buffer) {
  return createHash('sha256').update(buffer).digest('hex');
}

function stableJson(value) {
  return `${JSON.stringify(value, null, 2)}\n`;
}

function renderClientCommonLib() {
  return `// Zero-SISO-dependency client-box hook utilities.
// Provides the portable baseline hook surface with zero internal overlays or fleet lookups.
import { execFileSync } from 'node:child_process';
import { closeSync, fstatSync, mkdirSync, openSync, readSync, renameSync, writeFileSync } from 'node:fs';
import { homedir } from 'node:os';
import { dirname, join } from 'node:path';

export function ownerName() {
  return process.env.CLIENT_OWNER_NAME || 'the owner';
}

export async function readPayload() {
  let raw = '';
  for await (const chunk of process.stdin) raw += chunk;
  if (!raw.trim()) return null;
  try {
    return JSON.parse(raw);
  } catch {
    return null;
  }
}

export function stateRoot() {
  return process.env.CLIENT_AGENT_STATE_HOME || process.env.SISO_STATE_HOME || join(homedir(), '.client-agent');
}

export function safeId(value) {
  return String(value || 'unknown').replace(/[^a-zA-Z0-9._-]/g, '_').slice(0, 120);
}

export function stripToolName(name) {
  return typeof name === 'string' ? name.replace(/^mcp__.+?__/, '').replace(/^mcp_[^_]+_[^_]+_/, '') : '';
}

export function writeJsonAtomic(path, value) {
  mkdirSync(dirname(path), { recursive: true });
  const temporary = \`\${path}.\${process.pid}.tmp\`;
  writeFileSync(temporary, \`\${JSON.stringify(value, null, 2)}\\n\`, { mode: 0o600 });
  renameSync(temporary, path);
}

export function readJsonLines(path, maxBytes = 131072) {
  let descriptor;
  try {
    descriptor = openSync(path, 'r');
    const size = fstatSync(descriptor).size;
    const length = Math.min(size, maxBytes);
    const buffer = Buffer.alloc(length);
    readSync(descriptor, buffer, 0, length, size - length);
    return buffer.toString('utf8').split('\\n').filter(Boolean).flatMap((line) => {
      try { return [JSON.parse(line)]; } catch { return []; }
    });
  } catch {
    return [];
  } finally {
    if (descriptor !== undefined) closeSync(descriptor);
  }
}

export function *readJsonLinesReverse(path, chunkBytes = 1048576, maxRecordBytes = 8388608) {
  let descriptor;
  try {
    descriptor = openSync(path, 'r');
    let position = fstatSync(descriptor).size;
    let carry = '';
    let discardingOversizedRecord = false;
    while (position > 0) {
      const length = Math.min(position, chunkBytes);
      position -= length;
      const buffer = Buffer.alloc(length);
      readSync(descriptor, buffer, 0, length, position);
      let text = buffer.toString('utf8');
      if (discardingOversizedRecord) {
        const boundary = text.lastIndexOf('\\n');
        if (boundary < 0) continue;
        text = text.slice(0, boundary);
        discardingOversizedRecord = false;
      }
      const lines = \`\${text}\${carry}\`.split('\\n');
      carry = lines.shift() || '';
      if (carry.length > maxRecordBytes) {
        carry = '';
        discardingOversizedRecord = true;
      }
      for (let index = lines.length - 1; index >= 0; index -= 1) {
        if (!lines[index]) continue;
        try { yield JSON.parse(lines[index]); } catch { /* skip malformed line */ }
      }
    }
    if (carry) {
      try { yield JSON.parse(carry); } catch { /* skip malformed first line */ }
    }
  } catch {
    return;
  } finally {
    if (descriptor !== undefined) closeSync(descriptor);
  }
}

export function additionalContext(hookEventName, message) {
  process.stdout.write(JSON.stringify({
    hookSpecificOutput: { hookEventName, additionalContext: message }
  }));
}

export function denyPreTool(reason, { antigravity = false } = {}) {
  process.stdout.write(JSON.stringify(antigravity ? { decision: 'deny', reason } : {
    hookSpecificOutput: {
      hookEventName: 'PreToolUse',
      permissionDecision: 'deny',
      permissionDecisionReason: reason
    }
  }));
}

export function lastAssistantText(input, tailBytes = 262144) {
  if (typeof input?.last_assistant_message === 'string') return input.last_assistant_message;
  if (!input?.transcript_path) return '';
  let text = '';
  for (const event of readJsonLines(input.transcript_path, tailBytes)) {
    const message = event?.message;
    if (event?.type !== 'assistant' || !Array.isArray(message?.content)) continue;
    for (const block of message.content) if (block?.type === 'text' && block.text) text = block.text;
  }
  return text;
}

export function startedByAgent(pid = Number(process.env.CLAUDE_PID) || process.ppid) {
  const look = (id) => {
    const [parent, ...name] = execFileSync('ps', ['-o', 'ppid=,comm=', '-p', String(id)],
      { encoding: 'utf8', timeout: 1000, stdio: ['ignore', 'pipe', 'ignore'] }).trim().split(/\\s+/);
    return { parent: Number(parent), claude: /claude/i.test(name.join(' ').split('/').pop()) };
  };
  try {
    const self = look(pid);
    if (!self.claude) return false;
    for (let at = self.parent, hops = 0; at > 1 && hops < 12; hops += 1) {
      const above = look(at);
      if (above.claude) return true;
      at = above.parent;
    }
  } catch {
    return false;
  }
  return false;
}

export function t3Thread() {
  return null;
}

export function teamMembers() {
  return [];
}
`;
}

function renderClientEndCheckHook() {
  return `#!/usr/bin/env node
// Client-box end-check stop hook (zero internal overlays or org hardcoding).
// Runs the local workspace's .agents/hooks/stop-verify.sh when code changed and records an outcome receipt.
import { spawnSync } from 'node:child_process';
import { existsSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import { recordOutcomeReceipt } from './lib/outcome-receipt.mjs';

const startedAt = Date.now();
const agy = process.argv.includes('--agy');
const CODE = /\\.(?:[cm]?[jt]sx?|py|json)$/i;
const budget = Number(process.env.CLIENT_STOP_VERIFY_TIMEOUT_MS) || 240_000;

const git = (cwd, ...args) => {
  const r = spawnSync('git', ['-C', cwd, ...args], { encoding: 'utf8', timeout: 10_000, maxBuffer: 16 * 1024 * 1024 });
  return r.status === 0 ? r.stdout : '';
};

let evaluatedRepo = '';
let evaluatedCwd = '';
let ranRepoCheck = false;

function problem(payload) {
  if (payload.stop_hook_active || payload.continuationActive || payload.executionNum > 0) return '';
  if (agy && (payload.fullyIdle === false || !['NO_TOOL_CALL', undefined].includes(payload.terminationReason))) return '';
  const cwd = payload.cwd || payload.workspacePaths?.[0];
  if (!cwd) return '';
  evaluatedCwd = cwd;
  const root = git(cwd, 'rev-parse', '--show-toplevel').trim();
  if (!root) return '';
  evaluatedCwd = root;
  evaluatedRepo = git(root, 'remote', 'get-url', 'origin').trim();
  const script = join(root, '.agents/hooks/stop-verify.sh');
  if (!existsSync(script)) return '';
  const changed = git(root, 'status', '--porcelain', '-z', '--untracked-files=all').split('\\0');
  if (!changed.some((path) => CODE.test(path))) return '';
  ranRepoCheck = true;
  const r = spawnSync('sh', [script], {
    cwd: root,
    encoding: 'utf8',
    timeout: budget + 10_000,
    maxBuffer: 16 * 1024 * 1024,
    input: JSON.stringify({ hook_event_name: 'Stop', stop_hook_active: false, cwd: root }),
    env: { ...process.env, CLAUDE_PROJECT_DIR: root, CLIENT_STOP_VERIFY_TIMEOUT_MS: String(budget) },
  });
  return r.status === 2 ? r.stderr.trim() : '';
}

let reason = '';
let parsedPayload = null;
try {
  parsedPayload = JSON.parse(readFileSync(0, 'utf8')) ?? {};
  reason = problem(parsedPayload);
} catch {
  // Fail open on unreadable stdin payload.
}

if (reason) {
  recordOutcomeReceipt({
    hook: 'end-check',
    repo: evaluatedRepo,
    cwd: evaluatedCwd || parsedPayload?.cwd || parsedPayload?.workspacePaths?.[0],
    verdict: 'block',
    reason,
    durationMs: Date.now() - startedAt,
  });
  process.stdout.write(JSON.stringify({ decision: agy ? 'continue' : 'block', reason }));
} else if (parsedPayload && (ranRepoCheck || evaluatedCwd)) {
  recordOutcomeReceipt({
    hook: 'end-check',
    repo: evaluatedRepo,
    cwd: evaluatedCwd || parsedPayload?.cwd || parsedPayload?.workspacePaths?.[0],
    verdict: 'pass',
    reason: ranRepoCheck ? 'verified' : 'no_code_changes',
    durationMs: Date.now() - startedAt,
  });
}
`;
}

function renderClientSafetyGuardHook() {
  return `#!/usr/bin/env node
// Client-box pre-tool safety guard (zero internal fleet dependencies).
// Blocks destructive broad shell/Git commands, outbound privacy leaks, and own/ cage escapes for Claude, Codex,
// Antigravity, Gemini and MCP-wrapped tools. A payload it cannot read or judge is denied.
import { denyPreTool, readPayload } from './lib/common.mjs';
import { findPrivacyLeaks } from './lib/privacy.mjs';
import { guardClientPayload } from '../policy-cages/own-cage.mjs';

const DESTRUCTIVE_RE = /\\b(?:rm\\s+-rf\\s+\\/(?:\\s|$|\\*)|git\\s+push\\s+.*(?:--force|-f\\b)|git\\s+reset\\s+--hard|mkfs\\.|dd\\s+if=)/i;
const OUTBOUND_RE = /\\b(?:git\\s+commit|gh\\s+(?:pr|issue)\\s+(?:create|comment|edit))\\b/i;

function refusal(payload) {
  const verdict = guardClientPayload({ payload });
  for (const command of verdict.commands) {
    if (DESTRUCTIVE_RE.test(command)) return 'Client safety guard: destructive broad-target shell or force-push command denied.';
    const leaks = OUTBOUND_RE.test(command) ? findPrivacyLeaks(command, { allowPlaceholders: false }) : [];
    if (leaks.length > 0) return \`Client safety guard: outbound command contains private data (\${leaks.join(', ')}).\`;
  }
  return verdict.allow ? '' : \`Client own/ policy-cage denied \${verdict.tool || 'this call'}: \${verdict.reason}. Work inside own/ or the data folder.\`;
}

const payload = await readPayload();
let reason;
try {
  reason = refusal(payload);
} catch {
  reason = 'Client own/ policy-cage could not judge this call, so it is denied.';
}
if (reason) denyPreTool(reason, { antigravity: Boolean(payload?.toolCall) });
`;
}

// Event wiring per host, in the same shape as runtime/hooks/hooks.manifest.json profiles.
function clientEvents(house) {
  const gates = [
    { hook: 'safety-guard', timeout: 10 },
    { hook: 'byok-governor', args: ['--hook', '--house', house], timeout: 5 },
  ];
  const shell = 'Bash|Edit|Write|MultiEdit|apply_patch|exec|exec_command|functions\\.exec';
  const lifecycle = {
    SessionStart: [{ hook: 'agent-state', args: ['idle'] }],
    UserPromptSubmit: [{ hook: 'agent-state', args: ['working'] }],
    PreToolUse: [...gates, { hook: 'context-guard', timeout: 10 }],
    PostToolUse: [{ hook: 'verification-state', matcher: shell, timeout: 10 }],
    PreCompact: [{ hook: 'checkpoint', timeout: 10 }],
  };
  return {
    claude: {
      target: '.claude/settings.json',
      events: {
        ...lifecycle,
        PostToolUse: [...lifecycle.PostToolUse, { hook: 'skill-events', matcher: 'Skill', async: true }],
        Stop: [{ hook: 'verify-stop', timeout: 10 }, { hook: 'end-check', timeout: 300 }, { hook: 'agent-state', args: ['idle'], async: true }],
        SessionEnd: [{ hook: 'agent-state', args: ['released'], async: true }],
      },
    },
    codex: {
      target: '.codex/hooks.json',
      events: {
        ...lifecycle,
        Stop: [{ hook: 'verify-stop', timeout: 10 }, { hook: 'end-check', timeout: 300 }, { hook: 'agent-state', args: ['idle'] }],
      },
    },
    antigravity: {
      target: '.gemini/config/hooks.json',
      format: 'antigravity',
      events: { PreToolUse: gates, Stop: [{ hook: 'end-check', args: ['--agy'], timeout: 300 }] },
    },
  };
}

function buildClientHooksManifest(house) {
  const files = new Map([...VERBATIM_BASELINE_HOOKS, 'safety-guard', 'end-check'].map((id) => [id, `hooks/${id}.mjs`]));
  files.set('byok-governor', 'byok/byok-governor.mjs');
  const profile = clientEvents(house);
  const wired = new Set(Object.values(profile).flatMap((host) => Object.values(host.events).flat().map((row) => row.hook)));
  const ids = [...files.keys()].sort();

  return {
    schema: 'siso.client-hooks/1',
    profile: 'client-baseline',
    house,
    sisoRuntimeDeps: 0,
    runtime: { command: 'node', minimum_version: 20 },
    hooks: ids.map((id) => ({ id, file: files.get(id) })),
    profiles: { 'client-baseline': profile },
    opt_in: ids.filter((id) => !wired.has(id)),
  };
}

function loadExtraDenyTerms(filePath) {
  if (!filePath) return [];
  const raw = readFileSync(filePath, 'utf8');
  return raw
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter((line) => line && !line.startsWith('#'));
}

/**
 * Build a deterministic, leak-gated, optionally Ed25519-signed client agent pack.
 * Throws fail-closed if ANY leak, missing baseline hook, or non-zero runtime dependency is found.
 */
export function buildClientPack({
  repoRoot = DEFAULT_REPO_ROOT,
  outPath,
  manifestOutPath = null,
  sigOutPath = null,
  house = 'example-client',
  dataDir = 'data',
  allowedHosts = [],
  privateKeyPem = null,
  privateKeyPath = null,
  extraFiles = [],
  extraDenyTerms = [],
} = {}) {
  if (typeof house !== 'string' || !HOUSE_SLUG_RE.test(house)) {
    throw new Error(`invalid --house slug (expected lowercase [a-z0-9-]): ${house}`);
  }

  const root = resolve(repoRoot);
  const hooksRoot = join(root, 'runtime', 'hooks');
  const hooksManifestPath = join(hooksRoot, 'hooks.manifest.json');
  if (!existsSync(hooksManifestPath)) {
    throw new Error(`missing hooks.manifest.json at ${hooksManifestPath}`);
  }

  const upstreamManifest = JSON.parse(readFileSync(hooksManifestPath, 'utf8'));
  const upstreamById = new Map(
    (upstreamManifest.hooks || []).map((row) => [row.id, row]),
  );

  const staged = new Map();

  // 1. Bundle clean MIT baseline hooks from runtime/hooks/.
  for (const id of VERBATIM_BASELINE_HOOKS) {
    const entry = upstreamById.get(id);
    if (!entry || entry.profile !== 'baseline') {
      throw new Error(`expected baseline hook '${id}' in runtime/hooks/hooks.manifest.json`);
    }
    const sourcePath = join(hooksRoot, entry.file);
    staged.set(`hooks/${id}.mjs`, { data: readFileSync(sourcePath), mode: 0o755 });
  }

  // Client-isolated hook libs + end-check + safety-guard (zero internal overlays / fleet refs).
  staged.set('hooks/lib/common.mjs', { data: Buffer.from(renderClientCommonLib(), 'utf8'), mode: 0o644 });
  staged.set('hooks/end-check.mjs', { data: Buffer.from(renderClientEndCheckHook(), 'utf8'), mode: 0o755 });
  staged.set('hooks/safety-guard.mjs', { data: Buffer.from(renderClientSafetyGuardHook(), 'utf8'), mode: 0o755 });

  for (const libFile of VERBATIM_HOOK_LIBS) {
    const sourcePath = join(hooksRoot, 'hooks', 'lib', libFile);
    staged.set(`hooks/lib/${libFile}`, { data: readFileSync(sourcePath), mode: 0o644 });
  }

  staged.set('hooks/hooks.client.json', {
    data: Buffer.from(stableJson(buildClientHooksManifest(house)), 'utf8'),
    mode: 0o644,
  });

  // 2. Bundle own/ policy-cage preset + zero-dep guards from fleet/tools/policy-cages/. The source is TypeScript, which
  // Node 20 cannot load, so its types are erased here and the pack carries plain JavaScript only.
  const guardsPath = join(root, 'fleet', 'tools', 'policy-cages', 'guards.ts');
  if (!existsSync(guardsPath)) {
    throw new Error(`missing policy-cages guards.ts at ${guardsPath}`);
  }
  const ownPreset = buildOwnPolicyCagePreset({ house, dataDir, allowedHosts });
  const guardsJs = stripTypeScriptTypes(readFileSync(guardsPath, 'utf8')).replace(/[ \t]+$/gm, '');
  staged.set('policy-cages/guards.mjs', { data: Buffer.from(guardsJs, 'utf8'), mode: 0o644 });
  staged.set('policy-cages/client-cage.mjs', { data: readFileSync(join(THIS_DIR, 'client-cage.mjs')), mode: 0o644 });
  staged.set('policy-cages/own-preset.json', { data: Buffer.from(stableJson(ownPreset), 'utf8'), mode: 0o644 });
  staged.set('policy-cages/own-cage.mjs', { data: Buffer.from(renderClientOwnCageModule(), 'utf8'), mode: 0o644 });

  // 3. Bundle pure 70% BYOK utilization & cap governor.
  const governorPath = join(THIS_DIR, 'byok-governor.mjs');
  staged.set('byok/byok-governor.mjs', { data: readFileSync(governorPath), mode: 0o755 });

  // 4. Bundle MIT LICENSE.
  const licensePath = join(root, 'LICENSE');
  staged.set('LICENSE', { data: readFileSync(licensePath), mode: 0o644 });

  // Optional caller-supplied staged files (also subject to fail-closed leak & dep gates).
  for (const extra of extraFiles) {
    const safePath = assertSafeArchivePath(extra.archivePath);
    if (safePath === 'manifest.json' || safePath === 'manifest.sig') {
      throw new Error(`cannot override reserved pack file: ${safePath}`);
    }
    const buf = extra.content !== undefined ? Buffer.from(extra.content) : readFileSync(extra.diskPath);
    staged.set(safePath, { data: buf, mode: extra.mode ?? 0o644 });
  }

  // 5. FAIL-CLOSED LEAK GATE + ZERO-SISO-RUNTIME-DEP AUDIT BEFORE EMITTING ANYTHING.
  const stagedBuffers = new Map(
    [...staged.entries()].map(([k, v]) => [k, v.data]),
  );
  const scan = scanPackFiles(stagedBuffers, { extraDenyTerms });
  if (!scan.ok) {
    const err = new Error(
      `client-pack leak gate refused build: ${scan.leakCount} leak(s), ${scan.sisoRuntimeDeps} runtime dep violation(s)`,
    );
    err.code = 'LEAK_GATE_REFUSED';
    err.scan = scan;
    throw err;
  }

  // 6. Build deterministic siso.client-pack/1 manifest with SHA-256 of every bundled file.
  const sortedPaths = [...staged.keys()].sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
  const filesIndex = {};
  for (const rel of sortedPaths) {
    const data = staged.get(rel).data;
    filesIndex[rel] = {
      sha256: sha256Hex(data),
      bytes: data.length,
    };
  }

  const keyPem = privateKeyPem ?? (privateKeyPath ? readFileSync(privateKeyPath, 'utf8') : null);
  const signed = Boolean(keyPem);

  const manifest = {
    schema: PACK_SCHEMA,
    packId: PACK_ID,
    version: PACK_VERSION,
    license: 'MIT',
    house,
    isolationMode: ISOLATION_MODE,
    sisoRuntimeDeps: 0,
    byok: {
      capPct: BYOK_HARD_CAP_PCT,
      isolationMode: ISOLATION_MODE,
      sharedPoolFailover: false,
    },
    policyCage: {
      preset: ownPreset.preset,
      allowedRoots: ownPreset.allowedRoots,
    },
    components: {
      hooks: sortedPaths.filter((p) => p.startsWith('hooks/') && p.endsWith('.mjs') && !p.startsWith('hooks/lib/')),
      hookLibs: sortedPaths.filter((p) => p.startsWith('hooks/lib/')),
      policyCages: sortedPaths.filter((p) => p.startsWith('policy-cages/')),
      governor: 'byok/byok-governor.mjs',
    },
    files: filesIndex,
    signature: {
      algorithm: 'ed25519',
      detachedFile: signed ? 'manifest.sig' : null,
      signed,
    },
  };

  const manifestBytes = Buffer.from(stableJson(manifest), 'utf8');
  const manifestLeaks = scanFileForLeaks('manifest.json', manifestBytes, { extraDenyTerms });
  if (manifestLeaks.length > 0) {
    const err = new Error(`client-pack leak gate refused manifest.json: ${manifestLeaks.length} leak(s)`);
    err.code = 'LEAK_GATE_REFUSED';
    err.scan = { ok: false, leakCount: manifestLeaks.length, sisoRuntimeDeps: 0, leaks: manifestLeaks, runtimeDepViolations: [] };
    throw err;
  }

  const archiveEntries = new Map(staged);
  archiveEntries.set('manifest.json', { data: manifestBytes, mode: 0o644 });

  let signatureBase64 = null;
  if (signed) {
    const privateKey = createPrivateKey(keyPem);
    if (privateKey.asymmetricKeyType !== 'ed25519') {
      throw new Error(`expected Ed25519 private key, got ${privateKey.asymmetricKeyType || 'unknown'}`);
    }
    const sigBytes = sign(null, manifestBytes, privateKey);
    signatureBase64 = sigBytes.toString('base64');
    archiveEntries.set('manifest.sig', { data: Buffer.from(`${signatureBase64}\n`, 'utf8'), mode: 0o644 });
  }

  const tarballBytes = createDeterministicTarGz(archiveEntries);
  const tarballSha256 = sha256Hex(tarballBytes);

  if (outPath) {
    mkdirSync(dirname(resolve(outPath)), { recursive: true });
    writeFileSync(outPath, tarballBytes);
  }
  if (manifestOutPath) {
    mkdirSync(dirname(resolve(manifestOutPath)), { recursive: true });
    writeFileSync(manifestOutPath, manifestBytes);
  }
  if (sigOutPath && signatureBase64) {
    mkdirSync(dirname(resolve(sigOutPath)), { recursive: true });
    writeFileSync(sigOutPath, `${signatureBase64}\n`, 'utf8');
  }

  return {
    ok: true,
    schema: PACK_SCHEMA,
    house,
    outPath: outPath ? resolve(outPath) : null,
    tarballSha256,
    tarballBytes: tarballBytes.length,
    fileCount: sortedPaths.length,
    sisoRuntimeDeps: 0,
    leakCount: 0,
    signed,
    manifest,
    manifestBytes,
    signatureBase64,
    tarballBuffer: tarballBytes,
  };
}

const USAGE = `usage: build-client-pack.mjs --out <pack.tar.gz> [options]

Options:
  --out <path>              Output deterministic .tar.gz path (required)
  --house <slug>            Client house slug (default: example-client)
  --data-dir <relpath>      Relative client data dir allowed in own/ cage (default: data)
  --private-key <pem>       Ed25519 private key PEM for detached manifest.sig
  --manifest-out <path>     Optional standalone manifest.json output path
  --sig-out <path>          Optional standalone manifest.sig output path
  --repo-root <dir>         Agent OS repository root (default: auto-detected)
  --extra-file <arc=disk>   Stage an extra file before running the leak gate (repeatable)
  --extra-deny-file <path>  Optional newline-delimited extra deny list
  --json                    Print machine-readable JSON output
  -h, --help                Show this help text
`;

export function main(argv = process.argv.slice(2)) {
  let values;
  try {
    ({ values } = parseArgs({
      args: argv,
      options: {
        out: { type: 'string' },
        house: { type: 'string', default: 'example-client' },
        'data-dir': { type: 'string', default: 'data' },
        'private-key': { type: 'string' },
        'manifest-out': { type: 'string' },
        'sig-out': { type: 'string' },
        'repo-root': { type: 'string' },
        'extra-file': { type: 'string', multiple: true, default: [] },
        'extra-deny-file': { type: 'string' },
        json: { type: 'boolean', default: false },
        help: { type: 'boolean', short: 'h', default: false },
      },
      allowPositionals: false,
    }));
  } catch (err) {
    process.stderr.write(`build-client-pack: ${err.message}\n${USAGE}`);
    return 2;
  }

  if (values.help) {
    process.stdout.write(USAGE);
    return 0;
  }
  if (!values.out) {
    process.stderr.write(`build-client-pack: --out is required\n${USAGE}`);
    return 2;
  }

  const extraFiles = [];
  for (const spec of values['extra-file']) {
    const eq = spec.indexOf('=');
    if (eq <= 0 || eq === spec.length - 1) {
      process.stderr.write(`build-client-pack: invalid --extra-file (expected archivePath=diskPath): ${spec}\n`);
      return 2;
    }
    extraFiles.push({ archivePath: spec.slice(0, eq), diskPath: spec.slice(eq + 1) });
  }

  try {
    const extraDenyTerms = loadExtraDenyTerms(values['extra-deny-file']);
    const result = buildClientPack({
      repoRoot: values['repo-root'] || DEFAULT_REPO_ROOT,
      outPath: values.out,
      manifestOutPath: values['manifest-out'] || null,
      sigOutPath: values['sig-out'] || null,
      house: values.house,
      dataDir: values['data-dir'],
      privateKeyPath: values['private-key'] || null,
      extraFiles,
      extraDenyTerms,
    });

    const summary = {
      ok: result.ok,
      schema: result.schema,
      house: result.house,
      outPath: result.outPath,
      tarballSha256: result.tarballSha256,
      tarballBytes: result.tarballBytes,
      fileCount: result.fileCount,
      sisoRuntimeDeps: result.sisoRuntimeDeps,
      leakCount: result.leakCount,
      signed: result.signed,
    };

    if (values.json) {
      process.stdout.write(`${JSON.stringify(summary, null, 2)}\n`);
    } else {
      process.stdout.write(
        `client-pack: BUILT ${summary.outPath} (house=${summary.house}, files=${summary.fileCount}, ` +
        `signed=${summary.signed}, sisoRuntimeDeps=0, leaks=0, sha256=${summary.tarballSha256.slice(0, 16)}...)\n`,
      );
    }
    return 0;
  } catch (err) {
    if (values.json) {
      process.stdout.write(`${JSON.stringify({
        ok: false,
        code: err.code || 'BUILD_FAILED',
        error: err.message,
        scan: err.scan || null,
      }, null, 2)}\n`);
    } else {
      process.stderr.write(`build-client-pack: FAIL: ${err.message}\n`);
      if (err.scan) {
        for (const f of [...err.scan.leaks, ...err.scan.runtimeDepViolations]) {
          process.stderr.write(`  [${f.rule}] ${f.path}:${f.line} ${f.message}\n`);
        }
      }
    }
    return 1;
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  process.exitCode = main();
}
