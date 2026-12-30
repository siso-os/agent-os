import { isDeepStrictEqual } from 'node:util';
import { createHash, randomUUID } from 'node:crypto';
import { copyFileSync, realpathSync, renameSync, rmdirSync, lstatSync, mkdirSync, readFileSync, readdirSync, rmSync, writeFileSync } from 'node:fs';
import { join, dirname, resolve } from 'node:path';
import { spawnSync } from 'node:child_process';

const plane = 'fleet/tools/control_plane';
const rules = ['__init__.py', 'overlay.py', 'route.py'].map(name => join(plane, name));

export function copyRule(source, root) {
  mkdirSync(join(root, plane), { recursive: true });
  for (const file of rules) copyFileSync(join(source, '../..', file), join(root, file));
}

export function checkRule(source, root) {
  for (const file of rules) {
    if (!readFileSync(join(source, '../..', file)).equals(readFileSync(join(root, file)))) {
      throw Error(`installed model rule differs from release: ${file}`);
    }
  }
  const python = process.env.SISO_MODEL_GUARD_PYTHON || 'python3';
  const probe = spawnSync(python, ['-I', '-B', '-c',
    'import sys; sys.path.insert(0, sys.argv[1]); from control_plane.route import launch_refusal; launch_refusal("probe")',
    process.env.SISO_MODEL_RULE_TOOLS || join(root, 'fleet/tools')], { timeout: 4000 });
  if (probe.status !== 0) throw Error('cannot load control_plane/route.py with Python 3');
}

const payload = ['model-guard', 'safety-guard', 'verify-stop', 'lib/common', 'lib/overlay', 'lib/verification',
  'lib/outcome-receipt', 'lib/privacy', 'lib/safety', 'lib/shell-normalize'].map(name => `hooks/${name}.mjs`);

// Only remove the private payload after accounting for every file under it.
function verifyTree(dir, files, prefix = '') {
  const names = new Set([...files.keys()].filter(f => f.startsWith(prefix)).map(f => f.slice(prefix.length).split('/')[0]));
  if (!lstatSync(dir).isDirectory() || readdirSync(dir).length !== names.size) throw Error(`unexpected contents: ${dir}`);
  for (const name of names) {
    const path = join(dir, name);
    const bytes = files.get(prefix + name);
    if (!bytes) verifyTree(path, files, prefix + name + '/');
    else if (!lstatSync(path).isFile() || !readFileSync(path).equals(bytes)) throw Error(`changed file: ${path}`);
  }
}

function read(path) {
  const stat = lstatSync(path, { throwIfNoEntry: false });
  if (!stat) return null;
  if (!stat.isFile()) throw Error(`expected a regular file: ${path}`);
  return readFileSync(path);
}

function parse(bytes) {
  const data = bytes === null ? {} : JSON.parse(bytes);
  for (const value of [data, data?.hooks]) {
    if (value !== undefined && (!value || typeof value !== 'object' || Array.isArray(value))) throw Error('invalid settings object');
  }
  return data;
}

const digest = bytes => bytes && createHash('sha256').update(bytes).digest('hex');
const encode = data => Buffer.from(JSON.stringify(data, null, 2) + '\n');

function merged(original, groups) {
  const config = parse(original);
  config.hooks ??= {};
  for (const [event, additions] of Object.entries(groups)) {
    const list = config.hooks[event] ??= [];
    if (!Array.isArray(list) || additions.some(g => list.some(other => isDeepStrictEqual(other, g)))) {
      throw Error(`invalid or already wired ${event}`);
    }
    list.push(...additions);
  }
  return encode(config);
}

function plan(home, dirs, settings) {
  const targets = new Map();
  function add(host, directory) {
    const dir = resolve(directory);
    const create = !lstatSync(dir, { throwIfNoEntry: false });
    const parent = create ? dir : realpathSync(dir);
    const file = join(parent, host === 'claude' ? 'settings.json' : 'hooks.json');
    if (targets.has(file)) return;
    const original = read(file);
    const next = merged(original, settings[host]);
    console.log(`would ${original ? 'back up and update' : 'create'} ${file} (shell safety, model selection, completion check)`);
    targets.set(file, { host, file, create, original, next });
  }
  add('claude', join(home, '.claude'));
  if (process.env.CLAUDE_CONFIG_DIR) add('claude', process.env.CLAUDE_CONFIG_DIR);
  for (const dir of dirs || []) add('claude', dir);
  add('codex', process.env.CODEX_HOME || join(home, '.codex'));
  return [...targets.values()];
}

function replace(file, expected, next) {
  if (!isDeepStrictEqual(read(file), expected)) throw Error(`settings changed during operation: ${file}`);
  if (next === null) return rmSync(file);
  const tmp = file + '.' + randomUUID();
  try {
    writeFileSync(tmp, next, { flag: 'wx', mode: 0o600 });
    renameSync(tmp, file);
  } finally {
    rmSync(tmp, { force: true });
  }
}

function restore({ file, create, original, next }) {
  replace(file, next, original);
  if (create && !readdirSync(dirname(file)).length) rmdirSync(dirname(file));
}

function removeGroups(current, original, groups, doctor) {
  const config = parse(current);
  const before = parse(original);
  for (const [event, additions] of Object.entries(groups)) {
    const list = config.hooks?.[event] ?? [];
    if (!Array.isArray(list)) throw Error(`unexpected ${event} settings`);
    for (const group of additions) {
      const matches = list.filter(item => isDeepStrictEqual(item, group));
      if (doctor && matches.length !== 1) throw Error(`missing or duplicate client hook for ${event}`);
      if (matches.length) list.splice(list.indexOf(matches[0]), 1);
      else if (!doctor) {
        // An owner can append a command to our group after installation.
        for (const entry of list) {
          if (!Array.isArray(entry?.hooks)) continue;
          const index = entry.hooks.findIndex(hook => hook.command === group.hooks[0].command);
          if (index === -1) continue;
          entry.hooks.splice(index, 1);
          if (!entry.hooks.length) list.splice(list.indexOf(entry), 1);
          break;
        }
      }
    }
    if (!list.length && config.hooks && !(event in (before.hooks || {}))) delete config.hooks[event];
  }
  if (!before.hooks && config.hooks && !Object.keys(config.hooks).length) delete config.hooks;
  return isDeepStrictEqual(config, before) ? original : encode(config);
}

export function client(command, options, source, root, settings, undo) {
  const files = new Map();
  for (const file of payload) files.set(file, readFileSync(join(source, file)));
  for (const file of rules) files.set(file, readFileSync(join(source, '../..', file)));
  if (command === 'install') {
    if (lstatSync(root, { throwIfNoEntry: false })) throw Error('client directory already exists');
    const targets = plan(dirname(root), options.dirs, settings);
    console.log(`would create ${root} with the portable guards and dated backups`);
    if (!options.apply) return console.log('Preview only. Add --apply to install.');
    mkdirSync(root, { mode: 0o700 });
    const written = [];
    try {
      const backup = join(root, 'backup-' + new Date().toISOString().replaceAll(':', '-'));
      mkdirSync(backup);
      for (const [file, bytes] of files) {
        mkdirSync(dirname(join(root, file)), { recursive: true });
        writeFileSync(join(root, file), bytes);
      }
      checkRule(source, root);
      const receipt = targets.map(({ host, file, create, original }, i) => {
        if (original) writeFileSync(join(backup, i + '.json'), original, { mode: 0o600 });
        return { host, file, create, hash: digest(original) };
      });
      writeFileSync(join(backup, 'targets.json'), encode(receipt), { mode: 0o600 });
      for (const target of targets) {
        if (target.create) mkdirSync(dirname(target.file), { mode: 0o700 });
        replace(target.file, target.original, target.next);
        written.push(target);
      }
    } catch (error) {
      for (const target of written.reverse()) restore(target);
      rmSync(root, { recursive: true });
      throw error;
    }
    console.log(`Undo: ${undo}`);
    return;
  }
  if (!lstatSync(root).isDirectory()) throw Error('expected a client directory');
  const backup = readdirSync(root).find(name => /^backup-\d{4}-/.test(name));
  if (!backup || !lstatSync(join(root, backup)).isDirectory()) throw Error('missing dated backup');
  const receipt = join(backup, 'targets.json');
  files.set(receipt, read(join(root, receipt)));
  const targets = JSON.parse(files.get(receipt)).map(({ host, file, create, hash }, i) => {
    const saved = join(backup, i + '.json');
    const original = hash ? read(join(root, saved)) : null;
    if (digest(original) !== hash) throw Error('missing or altered settings backup');
    if (original) files.set(saved, original);
    const current = read(file);
    const cleaned = current === null && command === 'undo' ? null
      : removeGroups(current, original, settings[host], command === 'doctor');
    return { file, create, next: current, original: cleaned };
  });
  verifyTree(root, files);
  if (command === 'undo') {
    for (const target of targets) {
      if (!isDeepStrictEqual(target.next, target.original)) restore(target);
    }
    rmSync(root, { recursive: true });
    return console.log('Removed client hooks and their backup.');
  }
  checkRule(source, root);
  console.log(`PASS ${targets.length} host configurations, guards, model rule and backups`);
}
