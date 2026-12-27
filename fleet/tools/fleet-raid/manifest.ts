import { spawnSync } from 'node:child_process';
import { closeSync, existsSync, openSync, readSync, readdirSync } from 'node:fs';
import { join } from 'node:path';

const excluded = new Set(['.git', 'node_modules', 'target', '.out', 'dist']);
const source = /\.(?:rs|blood|rat|lean|[cm]?[jt]sx?|pyi?|go|java|c|cc|cpp|cxx|h|hpp|cs|swift|kt|rb|php|sh|bash|zsh|lua|zig|scala|sql|vue|svelte|css|html)$/i;
type Directory = { path: string, files: number, loc: number, typescript: number, python: number };
type Source = { path: string, bytes: number };
const byPath = (a: { path: string }, b: { path: string }) =>
  a.path < b.path ? -1 : a.path > b.path ? 1 : 0;

// Count physical lines, including an unterminated last line, without loading a giant file.
function measure(path: string, buffer: Buffer) {
  const fd = openSync(path, 'r');
  let bytes = 0, loc = 0, last = 10;
  try {
    for (let n; (n = readSync(fd, buffer)) > 0;) {
      bytes += n;
      for (let i = 0; i < n; i++) if (buffer[i] === 10) loc++;
      last = buffer[n - 1];
    }
  } finally {
    closeSync(fd);
  }
  return { bytes, loc: loc + Number(last !== 10) };
}

function recent(root: string) {
  if (!existsSync(join(root, '.git'))) return [];
  const log = spawnSync('git', ['log', '-15', '--no-decorate', '--no-show-signature', '--format=%H %s'],
    { cwd: root, encoding: 'utf8', timeout: 1500 });
  if (log.status !== 0) return [];
  return log.stdout.trimEnd().split('\n').filter(Boolean).map(line => [...line].slice(0, 160).join(''));
}

export function generateManifest(root: string, options: { git?: boolean, scratch?: boolean } = {}) {
  const dirs = new Map<string, Directory>();
  const footprint = { rust: 0, cargo: 0, blood: 0, rattle: 0, lean: 0, typescript: 0, python: 0 };
  const largest: Source[] = [];
  const scratch: string[] = [];
  const buffer = Buffer.allocUnsafe(64 * 1024);
  let files = 0, loc = 0, tests = 0;
  function walk(relative: string) {
    for (const item of readdirSync(join(root, relative), { withFileTypes: true })) {
      const name = item.name;
      if (excluded.has(name)) continue;
      const path = relative ? relative + '/' + name : name;
      if (item.isDirectory()) {
        walk(path);
        continue;
      }
      if (!item.isFile() || path === 'REPO-MANIFEST.json') continue;
      const top = relative ? relative.split('/', 1)[0] : '.';
      if (!dirs.has(top)) dirs.set(top, { path: top, files: 0, loc: 0, typescript: 0, python: 0 });
      const dir = dirs.get(top)!;
      files++;
      dir.files++;
      if (/\.test\..+/.test(name)) tests++;
      if (options.scratch && /(^|\/)\.?(scratch|research)([./_-]|$)/i.test(path)) scratch.push(path);
      if (name === 'Cargo.toml') footprint.cargo++;
      if (name.endsWith('.rs') || name === 'Cargo.toml') footprint.rust++;
      if (name.endsWith('.blood')) footprint.blood++;
      if (name.endsWith('.rat') || name.startsWith('formal')) footprint.rattle++;
      if (name.endsWith('.lean')) footprint.lean++;
      if (/\.[cm]?tsx?$/i.test(name)) { footprint.typescript++; dir.typescript++; }
      if (/\.pyi?$/i.test(name)) { footprint.python++; dir.python++; }
      if (!source.test(name) && !name.startsWith('formal')) continue;
      const size = measure(join(root, path), buffer);
      loc += size.loc;
      dir.loc += size.loc;
      const entry = { path, bytes: size.bytes };
      const index = largest.findIndex(f => f.bytes < entry.bytes ||
        (f.bytes === entry.bytes && byPath(entry, f) < 0));
      if (index >= 0) largest.splice(index, 0, entry);
      else if (largest.length < 25) largest.push(entry);
      if (largest.length > 25) largest.pop();
    }
  }
  walk('');
  const rank = (key: Exclude<keyof Directory, 'path'>) => [...dirs.values()]
    .filter(d => d[key]).sort((a, b) => b[key] - a[key] || byPath(a, b)).slice(0, 10);
  const hotspots = (key: 'typescript' | 'python') => rank(key).map(d => ({ path: d.path, files: d[key] }));
  const manifest = {
    files, loc, tests, footprint, byFiles: rank('files'), byLoc: rank('loc'),
    typescript: hotspots('typescript'), python: hotspots('python'), largest,
    recent: options.git ? recent(root) : undefined,
    scratch: options.scratch ? scratch.sort().slice(0, 25) : undefined,
    truncated: scratch.length > 25,
  };
  // Reserve the CLI newline. Drop whole records, never split a path or emit invalid JSON.
  for (const rows of [manifest.scratch, manifest.recent, manifest.python, manifest.typescript,
                      manifest.byLoc, manifest.byFiles, largest]) {
    while (rows?.length && Buffer.byteLength(JSON.stringify(manifest)) >= 15_000) {
      rows.pop();
      manifest.truncated = true;
    }
  }
  return manifest;
}
