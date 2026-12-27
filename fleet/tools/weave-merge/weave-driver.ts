import { accessSync, constants, readFileSync, realpathSync, statSync, writeFileSync } from 'node:fs';
import { spawnSync } from 'node:child_process';
import { delimiter, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { parseArgs } from 'node:util';
import { mergeJson3Way } from './json-merge.ts';
import type { MergeJsonOptions } from './json-merge.ts';

export const DEFAULT_MIN_WEAVE_VERSION = '0.1.0';

const USAGE = `usage: weave-driver [options] <base:%O> <ours:%A> <theirs:%B> [path:%P]

Git custom merge driver for JSON files (merged by key via mergeJson3Way)
and optional handoff to an installed external \`weave-driver\` binary for code files.

Options:
  --sorted-list <name|/ptr>   Treat named string array as a sorted word set (repeatable)
  --keyed-array <path=k[+k2]> Merge object array by string identity key(s) (repeatable)
  --sort-keys                 Sort object keys lexicographically in merged JSON
  --min-weave-version <x.y.z> Minimum compatible external weave-driver version (default: ${DEFAULT_MIN_WEAVE_VERSION})
  -h, --help                  Show this help and exit 0

Exit codes:
  0  Clean merge written to <ours:%A>
  1  Conflict or parse error (for JSON conflicts, <ours:%A> is left untouched)
  2  Invalid invocation`;

export interface Semver {
  major: number;
  minor: number;
  patch: number;
}

export function parseSemver(text: string): Semver | null {
  const match = /\b(\d+)\.(\d+)\.(\d+)\b/.exec(text);
  if (!match) return null;
  return { major: Number(match[1]), minor: Number(match[2]), patch: Number(match[3]) };
}

export function isCompatibleWeaveVersion(found: Semver, min: Semver): boolean {
  if (found.major !== min.major) return false;
  if (found.minor !== min.minor) return found.minor > min.minor;
  return found.patch >= min.patch;
}

export interface JsonFormat {
  indent: string | undefined;
  trailingNewline: boolean;
}

export function detectJsonFormat(raw: string): JsonFormat {
  const trailingNewline = raw.endsWith('\n');
  const indentMatch = /\n([ \t]+)"/.exec(raw);
  if (indentMatch) return { indent: indentMatch[1], trailingNewline };
  if (raw.trim().includes('\n')) return { indent: '  ', trailingNewline };
  return { indent: undefined, trailingNewline };
}

export function formatJson(value: unknown, format: JsonFormat): string {
  const body = JSON.stringify(value, null, format.indent);
  return format.trailingNewline ? `${body}\n` : body;
}

function isExecutable(filePath: string): boolean {
  try {
    if (!statSync(filePath).isFile()) return false;
    accessSync(filePath, constants.X_OK);
    return true;
  } catch {
    return false;
  }
}

export function findExternalWeaveDriver(
  env: NodeJS.ProcessEnv = process.env,
  selfPath: string = fileURLToPath(import.meta.url),
): { path: string; version: Semver } | { path: null; reason: string } {
  const minRaw = env.WEAVE_DRIVER_MIN_VERSION ?? DEFAULT_MIN_WEAVE_VERSION;
  const minVer = parseSemver(minRaw);
  if (!minVer) return { path: null, reason: `invalid minimum version ${minRaw}` };

  const selfReal = (() => {
    try { return realpathSync(selfPath); } catch { return resolve(selfPath); }
  })();

  const searchPath = env.PATH ?? '';
  const seen = new Set<string>();
  for (const dir of searchPath.split(delimiter)) {
    if (!dir) continue;
    const candidate = join(dir, 'weave-driver');
    if (!isExecutable(candidate)) continue;
    let real: string;
    try { real = realpathSync(candidate); } catch { real = resolve(candidate); }
    if (real === selfReal || seen.has(real)) continue;
    seen.add(real);

    const probe = spawnSync(candidate, ['--version'], {
      encoding: 'utf8',
      timeout: 3000,
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    if (probe.error || probe.status !== 0) {
      return { path: null, reason: `weave-driver --version failed at ${candidate}` };
    }
    const found = parseSemver(`${probe.stdout ?? ''}\n${probe.stderr ?? ''}`);
    if (!found) {
      return { path: null, reason: `unparseable weave-driver version output` };
    }
    if (!isCompatibleWeaveVersion(found, minVer)) {
      return {
        path: null,
        reason: `incompatible weave-driver version ${found.major}.${found.minor}.${found.patch} (need ${minVer.major}.${minVer.minor}.${minVer.patch}+ in major ${minVer.major})`,
      };
    }
    return { path: candidate, version: found };
  }

  return { path: null, reason: 'weave-driver not installed on PATH' };
}

function parseKeyedArraySpec(raw: string): [string, string | string[]] {
  const eq = raw.indexOf('=');
  if (eq <= 0 || eq === raw.length - 1) {
    throw Error(`invalid --keyed-array spec ${raw!}; expected <path=field[+field2]>`);
  }
  const path = raw.slice(0, eq);
  const fields = raw.slice(eq + 1).split('+').filter(Boolean);
  if (fields.length === 0) throw Error(`invalid --keyed-array spec ${raw}`);
  return [path, fields.length === 1 ? fields[0] : fields];
}

function mergeJsonFiles(
  basePath: string,
  oursPath: string,
  theirsPath: string,
  opts: MergeJsonOptions,
  stderr: (line: string) => void,
): number {
  let baseRaw: string;
  let oursRaw: string;
  let theirsRaw: string;
  let base: unknown;
  let ours: unknown;
  let theirs: unknown;
  try {
    baseRaw = readFileSync(basePath, 'utf8');
    oursRaw = readFileSync(oursPath, 'utf8');
    theirsRaw = readFileSync(theirsPath, 'utf8');
    base = JSON.parse(baseRaw);
    ours = JSON.parse(oursRaw);
    theirs = JSON.parse(theirsRaw);
  } catch (err) {
    stderr(`weave-merge: invalid JSON input: ${err instanceof Error ? err.message : String(err)}`);
    return 1;
  }

  const result = mergeJson3Way(base, ours, theirs, opts);
  if (!result.ok) {
    for (const conflict of result.conflicts) {
      const place = conflict.pointer || '/';
      stderr(`weave-merge: conflict at ${place} (${conflict.reason})`);
    }
    return 1;
  }

  const formatted = formatJson(result.value, detectJsonFormat(oursRaw));
  writeFileSync(oursPath, formatted, 'utf8');
  return 0;
}

function fallbackToGit(
  basePath: string,
  oursPath: string,
  theirsPath: string,
  stderr: (line: string) => void,
): number {
  const run = spawnSync('git', ['merge-file', '-L', 'ours', '-L', 'base', '-L', 'theirs', oursPath, basePath, theirsPath], {
    encoding: 'utf8',
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  if (run.error) {
    stderr(`weave-merge: git merge-file unavailable: ${run.error.message}`);
    return 1;
  }
  if (run.stderr) stderr(run.stderr.trimEnd());
  return run.status === 0 ? 0 : 1;
}

export function runDriver(
  argv: string[],
  env: NodeJS.ProcessEnv = process.env,
  io: { stdout?: (line: string) => void; stderr?: (line: string) => void } = {},
): number {
  const stdout = io.stdout ?? (s => console.log(s));
  const stderr = io.stderr ?? (s => console.error(s));

  let parsed;
  try {
    parsed = parseArgs({
      args: argv,
      allowPositionals: true,
      options: {
        'sorted-list': { type: 'string', multiple: true },
        'keyed-array': { type: 'string', multiple: true },
        'sort-keys': { type: 'boolean' },
        'min-weave-version': { type: 'string' },
        help: { type: 'boolean', short: 'h' },
      },
    });
  } catch (err) {
    stderr(`weave-merge: ${err instanceof Error ? err.message : String(err)}`);
    return 2;
  }

  if (parsed.values.help) {
    stdout(USAGE);
    return 0;
  }

  const [basePath, oursPath, theirsPath, targetPath, ...extra] = parsed.positionals;
  if (!basePath || !oursPath || !theirsPath || extra.length > 0) {
    stderr(USAGE);
    return 2;
  }

  const sortedLists: string[] = [];
  if (env.WEAVE_MERGE_SORTED_LISTS) {
    for (const item of env.WEAVE_MERGE_SORTED_LISTS.split(',')) {
      const trimmed = item.trim();
      if (trimmed) sortedLists.push(trimmed);
    }
  }
  for (const item of parsed.values['sorted-list'] ?? []) {
    if (item.trim()) sortedLists.push(item.trim());
  }

  const keyedArrays: Record<string, string | readonly string[]> = {};
  try {
    if (env.WEAVE_MERGE_KEYED_ARRAYS) {
      for (const spec of env.WEAVE_MERGE_KEYED_ARRAYS.split(',')) {
        const trimmed = spec.trim();
        if (!trimmed) continue;
        const [k, v] = parseKeyedArraySpec(trimmed);
        keyedArrays[k] = v;
      }
    }
    for (const spec of parsed.values['keyed-array'] ?? []) {
      const [k, v] = parseKeyedArraySpec(spec);
      keyedArrays[k] = v;
    }
  } catch (err) {
    stderr(`weave-merge: ${err instanceof Error ? err.message : String(err)}`);
    return 2;
  }

  const isJson = targetPath
    ? targetPath.toLowerCase().endsWith('.json')
    : oursPath.toLowerCase().endsWith('.json');

  if (isJson) {
    const opts: MergeJsonOptions = {
      sortedLists: sortedLists.length > 0 ? sortedLists : undefined,
      keyedArrays: Object.keys(keyedArrays).length > 0 ? keyedArrays : undefined,
      sortKeys: parsed.values['sort-keys'] ?? false,
    };
    return mergeJsonFiles(basePath, oursPath, theirsPath, opts, stderr);
  }

  // Non-JSON code file: hand off to external `weave-driver` only if installed with a compatible version.
  const driverEnv: NodeJS.ProcessEnv = parsed.values['min-weave-version']
    ? { ...env, WEAVE_DRIVER_MIN_VERSION: parsed.values['min-weave-version'] }
    : env;
  const external = findExternalWeaveDriver(driverEnv);
  if (external.path) {
    const args = targetPath ? [basePath, oursPath, theirsPath, targetPath] : [basePath, oursPath, theirsPath];
    const run = spawnSync(external.path, args, { stdio: 'inherit' });
    if (!run.error && typeof run.status === 'number') return run.status === 0 ? 0 : 1;
    stderr(`weave-merge: external weave-driver failed to run; falling back to git merge-file`);
  } else {
    stderr(`weave-merge: ${external.reason}; leaving file to git merge-file`);
  }

  return fallbackToGit(basePath, oursPath, theirsPath, stderr);
}

const isMain = (() => {
  if (!process.argv[1]) return false;
  try {
    return realpathSync(process.argv[1]) === realpathSync(fileURLToPath(import.meta.url));
  } catch {
    return resolve(process.argv[1]) === resolve(fileURLToPath(import.meta.url));
  }
})();

if (isMain) {
  process.exitCode = runDriver(process.argv.slice(2));
}
