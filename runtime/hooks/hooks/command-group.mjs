#!/usr/bin/env node
import { accessSync, closeSync, constants, fstatSync, lstatSync, openSync, realpathSync, readFileSync, writeSync } from 'node:fs';
import { dirname, isAbsolute, join, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';

// Bash skips BASH_ENV on a top-level socket. macOS sh also sets BASH_VERSION in POSIX mode.
const line = 'if [ -n "${BASH_VERSION:-}" ] && [ -z "${POSIXLY_CORRECT:-}" ]; then . "$HOME/.config/siso/agent-command-group.sh"; fi';
const owned = stat => !process.getuid || stat.uid === process.getuid();

export function install(env = process.env, platform = process.platform) {
  if (platform !== 'linux') return;
  try {
    const { HOME: home, BASH_ENV: script, CLAUDE_ENV_FILE: file } = env;
    if (!home || !isAbsolute(home) || !file || script !== join(home, '.config/siso/agent-command-group.sh')) return;
    const config = env.CLAUDE_CONFIG_DIR || join(home, '.claude');
    if (!isAbsolute(config) || resolve(config) !== config) return;
    const root = join(config, 'session-env');
    const [session, name, ...extra] = file.slice(root.length + 1).split('/');
    if (!file.startsWith(root + '/') || extra.length || !/^[\w-]+$/.test(session) ||
        !name || !/^[\w-][\w.-]*\.sh$/.test(name) || name.includes('..')) return;

    for (const dir of [join(home, '.config'), dirname(script), config, root, dirname(file)]) {
      const stat = lstatSync(dir);
      if (!stat.isDirectory() || !owned(stat)) return;
    }
    const source = lstatSync(script);
    if (!source.isFile() || !owned(source) || !(source.mode & 0o444)) return;
    accessSync(script, constants.R_OK);

    // Claude can supply a fresh path. Create exclusively, or verify the existing inode before appending.
    let prior;
    try {
      prior = lstatSync(file);
      if (!prior.isFile() || !owned(prior) || prior.nlink !== 1) return;
    } catch (error) {
      if (error.code !== 'ENOENT') return;
    }
    const create = prior ? 0 : constants.O_CREAT | constants.O_EXCL;
    const fd = openSync(file, constants.O_RDWR | constants.O_APPEND | constants.O_NOFOLLOW | create, 0o600);
    try {
      const stat = fstatSync(fd);
      if (!stat.isFile() || !owned(stat) || stat.nlink !== 1 ||
          (prior && (stat.dev !== prior.dev || stat.ino !== prior.ino))) return;
      const text = readFileSync(fd, 'utf8');
      if (!text.split('\n').includes(line)) writeSync(fd, (text && !text.endsWith('\n') ? '\n' : '') + line + '\n');
    } finally {
      closeSync(fd);
    }
  } catch {
    // Missing or inaccessible paths must never interrupt SessionStart.
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(realpathSync(process.argv[1])).href) install();
