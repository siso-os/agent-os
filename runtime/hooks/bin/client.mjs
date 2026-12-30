import { copyFileSync, lstatSync, mkdirSync, readFileSync, readdirSync, rmSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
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

const payload = ['hooks/model-guard.mjs', 'hooks/lib/common.mjs', 'hooks/lib/overlay.mjs'];

// No shared files are overwritten. Only undo a complete, unchanged installation.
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

export function client(command, apply, source, root, settings, undo) {
  const files = new Map([['settings.json', Buffer.from(JSON.stringify(settings, null, 2) + '\n')]]);
  for (const file of payload) files.set(file, readFileSync(join(source, file)));
  for (const file of rules) files.set(file, readFileSync(join(source, '../..', file)));
  if (command === 'install') {
    console.log(`would create ${root} with Claude Code model guard, local Python rule, settings and dated backup. No existing files change.`);
    if (lstatSync(root, { throwIfNoEntry: false })) throw Error('client directory already exists');
    if (!apply) return console.log('Preview only. Add --apply to install.');
    mkdirSync(root, { mode: 0o700 });
    try {
      const backup = join(root, 'backup-' + new Date().toISOString().replaceAll(':', '-'));
      for (const dir of [root, backup]) {
        mkdirSync(join(dir, 'hooks/lib'), { recursive: true });
        for (const file of payload) copyFileSync(join(source, file), join(dir, file));
        copyRule(source, dir);
        writeFileSync(join(dir, 'settings.json'), files.get('settings.json'), { mode: 0o600 });
      }
      checkRule(source, root);
    } catch (error) {
      rmSync(root, { recursive: true });
      throw error;
    }
    console.log('Start: claude --settings "$HOME/.siso-client-hooks/settings.json"');
    console.log(`Undo: ${undo}`);
    return;
  }
  if (!lstatSync(root).isDirectory()) throw Error('expected a client directory');
  const backup = readdirSync(root).find(name => /^backup-\d{4}-/.test(name));
  if (!backup) throw Error('missing dated backup');
  for (const [name, bytes] of [...files]) files.set(join(backup, name), bytes);
  verifyTree(root, files);
  if (command === 'undo') {
    rmSync(root, { recursive: true });
    return console.log('Removed client hooks and their backup.');
  }
  checkRule(source, root);
  console.log('PASS client settings, hook, model rule and backup');
}
