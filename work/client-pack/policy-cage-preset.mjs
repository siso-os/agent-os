// Generates the self-contained `own/` policy-cage preset and client-box guard wrapper
// backed by fleet/tools/policy-cages/guards.ts.
// Confines client-box agents strictly inside `own/` + declared client data dir and
// blocks parent-repo, `.git`, absolute-path, and system escapes fail-closed.

const HOUSE_SLUG_RE = /^[a-z0-9][a-z0-9-]{0,62}$/;
const SAFE_ROOT_RE = /^[a-z0-9][a-z0-9._-]{0,62}(?:\/[a-z0-9][a-z0-9._-]{0,62})*$/i;

export const DEFAULT_CLIENT_TOOLS = Object.freeze([
  'read_file',
  'write_file',
  'edit_file',
  'list_dir',
  'search_files',
  'run_command',
  'fetch_url',
]);

export const DEFAULT_CLIENT_DENY_TOOLS = Object.freeze([
  'sudo',
  'ssh',
  'scp',
  'curl_internal',
  'mount',
]);

export const DEFAULT_CLIENT_COMMANDS = Object.freeze([
  'node',
  'npm',
  'npx',
  'git',
  'python3',
]);

export function buildOwnPolicyCagePreset({
  house = 'example-client',
  dataDir = 'data',
  allowedHosts = [],
} = {}) {
  if (typeof house !== 'string' || !HOUSE_SLUG_RE.test(house)) {
    throw new Error(`invalid house slug for own/ policy-cage preset: ${house}`);
  }
  if (typeof dataDir !== 'string' || !SAFE_ROOT_RE.test(dataDir) || dataDir.includes('..')) {
    throw new Error(`invalid relative dataDir for own/ policy-cage preset: ${dataDir}`);
  }
  const roots = dataDir === 'own' ? ['own'] : ['own', dataDir];
  return {
    schema: 'siso.policy-cage-preset/1',
    preset: 'own-workspace-confined',
    house,
    isolationMode: 'ISOLATED_HOUSE',
    allowedRoots: roots,
    blockedTargets: ['..', '.git', '.env', '/', '~'],
    allowTools: [...DEFAULT_CLIENT_TOOLS],
    denyTools: [...DEFAULT_CLIENT_DENY_TOOLS],
    allowCommands: [...DEFAULT_CLIENT_COMMANDS],
    allowHosts: [...allowedHosts],
    failClosed: true,
  };
}

/**
 * Emit the client-box ESM module (`policy-cages/own-cage.mjs`). It joins the bundled plain-JavaScript
 * `./guards.mjs` to the tool normalizer in `./client-cage.mjs` and the pack's own preset.
 */
export function renderClientOwnCageModule() {
  return `// Zero-dependency client-box own/ policy-cage evaluator.
// Confines tool calls and commands strictly inside own/ and the declared client data dir.
import { readFileSync } from 'node:fs';
import { createClientCage } from './client-cage.mjs';
import { commandGuard, runSelfcheck, spendCapGuard, toolCallGuard } from './guards.mjs';

const PRESET_URL = new URL('./own-preset.json', import.meta.url);
const cage = createClientCage({ toolCallGuard, commandGuard });

export function loadOwnPreset() {
  return JSON.parse(readFileSync(PRESET_URL, 'utf8'));
}

export function guardClientToolCall({ tool, args, root, cwd, preset = loadOwnPreset() }) {
  return cage.guardToolCall({ tool, args, root, cwd, preset });
}

export function guardClientCommand({ command, root, cwd, preset = loadOwnPreset() }) {
  return cage.guardCommand({ command, root, cwd, preset });
}

export function guardClientPayload({ payload, env, preset = loadOwnPreset() }) {
  return cage.guardPayload({ payload, env, preset });
}

export function runOwnCageSelfcheck(preset = loadOwnPreset()) {
  const base = runSelfcheck();
  if (!base.allow) return base;
  const probes = [
    ['parent-escape-not-blocked', false, 'read_file', { path: '../parent-repo/secret.txt' }],
    ['system-escape-not-blocked', false, 'read_file', { path: '/etc/passwd' }],
    ['claude-escape-not-blocked', false, 'Read', { file_path: '../parent-repo/secret.txt' }],
    ['shell-escape-not-blocked', false, 'Bash', { command: 'git -C ../parent-repo log' }],
    ['unknown-tool-not-blocked', false, 'some_new_tool', { path: 'own/README.md' }],
    ['own-workspace-denied', true, 'read_file', { path: 'own/README.md' }],
  ];
  for (const [reason, expected, tool, args] of probes) {
    if (guardClientToolCall({ tool, args, preset }).allow !== expected) return { allow: false, reason };
  }
  return { allow: true, ok: true, allowedRoots: preset.allowedRoots, basePassed: base.passed };
}

export { commandGuard, spendCapGuard, toolCallGuard };
`;
}
