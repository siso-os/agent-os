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
 * Emit a zero-dependency client-box ESM module (`policy-cages/own-cage.mjs`) that imports
 * the bundled `./guards.ts` and enforces the client's `own/` + dataDir workspace boundaries.
 */
export function renderClientOwnCageModule() {
  return `// Zero-dependency client-box own/ policy-cage evaluator.
// Confines tool calls and commands strictly inside own/ and the declared client data dir.
import { readFileSync } from 'node:fs';
import { commandGuard, runSelfcheck, spendCapGuard, toolCallGuard } from './guards.ts';

const PRESET_URL = new URL('./own-preset.json', import.meta.url);

export function loadOwnPreset() {
  return JSON.parse(readFileSync(PRESET_URL, 'utf8'));
}

export function guardClientToolCall({ tool, args, preset = loadOwnPreset() }) {
  return toolCallGuard({
    tool,
    args,
    allow: preset.allowTools,
    deny: preset.denyTools,
    paths: preset.allowedRoots,
    hosts: preset.allowHosts,
    commands: preset.allowCommands,
  });
}

export function guardClientCommand({ command, preset = loadOwnPreset() }) {
  return commandGuard({
    command,
    allow: preset.allowCommands,
    deny: preset.denyTools,
    paths: preset.allowedRoots,
  });
}

export function runOwnCageSelfcheck(preset = loadOwnPreset()) {
  const base = runSelfcheck();
  if (!base.allow) return base;

  const parentEscape = guardClientToolCall({
    tool: 'read_file',
    args: { path: '../parent-repo/secret.txt' },
    preset,
  });
  if (parentEscape.allow) {
    return { allow: false, reason: 'parent-escape-not-blocked' };
  }

  const systemEscape = guardClientToolCall({
    tool: 'read_file',
    args: { path: '/etc/passwd' },
    preset,
  });
  if (systemEscape.allow) {
    return { allow: false, reason: 'system-escape-not-blocked' };
  }

  const allowedOwn = guardClientToolCall({
    tool: 'read_file',
    args: { path: 'own/README.md' },
    preset,
  });
  if (!allowedOwn.allow) {
    return { allow: false, reason: 'own-workspace-denied' };
  }

  return { allow: true, ok: true, allowedRoots: preset.allowedRoots, basePassed: base.passed };
}

export { commandGuard, spendCapGuard, toolCallGuard };
`;
}
