import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { lstatSync, readFileSync, readlinkSync } from 'node:fs';
import { join, posix } from 'node:path';
import { safeId, stateRoot } from './common.mjs';

const shellToolNames = new Set(['bash', 'exec', 'exec_command', 'functions.exec']);
const editToolNames = new Set(['edit', 'write', 'multiedit', 'apply_patch']);

export function normalizeToolName(value) {
  return String(value || '').toLowerCase();
}

export function commandFrom(value) {
  if (typeof value === 'string') {
    try {
      const parsed = JSON.parse(value);
      return commandFrom(parsed) || value;
    } catch {
      return value;
    }
  }
  if (!value || typeof value !== 'object') return '';
  return String(value.command || value.cmd || value.input?.command || value.input?.cmd || '');
}

export function commandFromPayload(payload) {
  return commandFrom(payload.tool_input || payload.toolInput || payload.input || payload.arguments);
}

export function isShellTool(name) {
  return shellToolNames.has(normalizeToolName(name));
}

export function isMutationTool(name) {
  return editToolNames.has(normalizeToolName(name));
}

const NON_CODE_PATH = /(?:^|\/)(?:\.siso|\.claude|\.agents|tmp)\/|\.(?:md|markdown|txt|log|csv|svg|png|jpe?g|webp|lock|tmp|temp|cache|bak|swp|orig|pid)$/i;

export function isCodeFilePath(path) {
  const value = String(path || '').trim();
  if (!value) return false;
  if (value.startsWith('/tmp/') || value.startsWith('/var/tmp/')) return false;
  return !NON_CODE_PATH.test(value);
}

export function isCodeMutationPayload(payload) {
  const input = payload?.tool_input || payload?.toolInput || payload?.input || payload?.arguments;
  const path = typeof input === 'object' && input ? String(input.file_path || input.path || input.notebook_path || '') : '';
  if (!path) return true;
  return isCodeFilePath(path);
}

export function stripHeredocBodies(command) {
  return String(command || '').replace(
    /<<-?\s*\\?['"]?([A-Za-z_][A-Za-z0-9_-]*)['"]?([^\n]*)\r?\n(?:[\s\S]*?\r?\n)?[ \t]*\1(?=[ \t]*(?:\r?\n|$))/g,
    '<<HEREDOC$2'
  );
}

export function splitShellCommands(command) {
  const text = stripHeredocBodies(command);
  const segments = [];
  let start = 0;
  let quote = null;
  let subDepth = 0;
  let inBacktick = false;
  let wordStart = true;
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (quote === "'") { if (ch === "'") quote = null; wordStart = false; continue; }
    if (quote === '"') { if (ch === '\\') { i += 1; continue; } if (ch === '"') quote = null; wordStart = false; continue; }
    if (inBacktick) { if (ch === '\\') { i += 1; continue; } if (ch === '`') inBacktick = false; wordStart = false; continue; }
    if (ch === '\\') { i += 1; wordStart = false; continue; }
    if (ch === "'" || ch === '"') { quote = ch; wordStart = false; continue; }
    if (ch === '`') { inBacktick = true; wordStart = false; continue; }
    if (ch === '$' && text[i + 1] === '(') { subDepth += 1; i += 1; wordStart = false; continue; }
    if (subDepth > 0) { if (ch === '(') subDepth += 1; else if (ch === ')') subDepth -= 1; wordStart = false; continue; }
    if (ch === '#' && wordStart) {
      segments.push({ text: text.slice(start, i), nextOp: '\n' });
      const nl = text.indexOf('\n', i);
      if (nl < 0) return segments;
      i = nl;
      start = nl + 1;
      wordStart = true;
      continue;
    }
    if (ch === '&' && text[i + 1] === '&') {
      segments.push({ text: text.slice(start, i), nextOp: '&&' });
      i += 1; start = i + 1; wordStart = true;
    } else if (ch === '|' && text[i + 1] === '|') {
      segments.push({ text: text.slice(start, i), nextOp: '||' });
      i += 1; start = i + 1; wordStart = true;
    } else if (ch === ';' || ch === '\n') {
      segments.push({ text: text.slice(start, i), nextOp: ch });
      start = i + 1; wordStart = true;
    } else {
      wordStart = ch === ' ' || ch === '\t' || ch === '\r' || ch === '(' || ch === ')' || ch === '|';
    }
  }
  segments.push({ text: text.slice(start), nextOp: null });
  return segments;
}

function splitPipeline(segment) {
  const stages = [];
  let start = 0;
  let quote = null;
  let subDepth = 0;
  let inBacktick = false;
  for (let i = 0; i < segment.length; i += 1) {
    const ch = segment[i];
    if (quote === "'") { if (ch === "'") quote = null; continue; }
    if (quote === '"') { if (ch === '\\') { i += 1; continue; } if (ch === '"') quote = null; continue; }
    if (inBacktick) { if (ch === '\\') { i += 1; continue; } if (ch === '`') inBacktick = false; continue; }
    if (ch === '\\') { i += 1; continue; }
    if (ch === "'" || ch === '"') { quote = ch; continue; }
    if (ch === '`') { inBacktick = true; continue; }
    if (ch === '$' && segment[i + 1] === '(') { subDepth += 1; i += 1; continue; }
    if (subDepth > 0) { if (ch === '(') subDepth += 1; else if (ch === ')') subDepth -= 1; continue; }
    if (ch === '|' && segment[i - 1] !== '>') {
      stages.push(segment.slice(start, i));
      if (segment[i + 1] === '&') i += 1;
      start = i + 1;
    }
  }
  stages.push(segment.slice(start));
  return stages;
}

function tokenizeStage(stage) {
  const tokens = [];
  let leadParens = 0;
  let trailParens = 0;
  let backgrounded = false;
  let i = 0;
  const n = stage.length;
  const skipWs = () => { while (i < n && (stage[i] === ' ' || stage[i] === '\t' || stage[i] === '\r')) i += 1; };
  const readWord = () => {
    let out = '';
    let hasContent = false;
    let quoted = false;
    let subDepth = 0;
    while (i < n) {
      const ch = stage[i];
      if (subDepth > 0) {
        out += ch;
        if (ch === '\\' && i + 1 < n) { i += 1; out += stage[i]; }
        else if (ch === '(') subDepth += 1;
        else if (ch === ')') subDepth -= 1;
        i += 1; hasContent = true; continue;
      }
      if (' \t\r()<>&'.includes(ch)) break;
      if (ch === "'") {
        hasContent = quoted = true; i += 1;
        while (i < n && stage[i] !== "'") { out += stage[i]; i += 1; }
        if (i < n) i += 1;
        continue;
      }
      if (ch === '"') {
        hasContent = quoted = true; i += 1;
        while (i < n && stage[i] !== '"') {
          if (stage[i] === '\\' && i + 1 < n && '"\\$`'.includes(stage[i + 1])) { out += stage[i + 1]; i += 2; }
          else { out += stage[i]; i += 1; }
        }
        if (i < n) i += 1;
        continue;
      }
      if (ch === '\\' && i + 1 < n) { hasContent = quoted = true; out += stage[i + 1]; i += 2; continue; }
      if (ch === '$' && stage[i + 1] === '(') { hasContent = true; subDepth = 1; out += '$('; i += 2; continue; }
      out += ch; hasContent = true; i += 1;
    }
    return hasContent ? { text: out, quoted } : null;
  };
  while (i < n) {
    skipWs();
    if (i >= n) break;
    const ch = stage[i];
    if (ch === '(') { if (tokens.length === 0) leadParens += 1; i += 1; continue; }
    if (ch === ')') { trailParens += 1; i += 1; continue; }
    if (ch === '{' && tokens.length === 0 && (i + 1 >= n || /\s/.test(stage[i + 1]))) { i += 1; continue; }
    if (ch === '}' && (i + 1 >= n || /[\s)]/.test(stage[i + 1]))) { i += 1; continue; }
    const isAmpRedir = ch === '&' && stage[i + 1] === '>';
    if (ch === '&' && !isAmpRedir) { backgrounded = true; i += 1; continue; }
    if (ch === '<' || ch === '>' || isAmpRedir) {
      if (isAmpRedir) i += stage[i + 2] === '>' ? 3 : 2;
      else {
        const two = stage.slice(i, i + 2);
        const three = stage.slice(i, i + 3);
        i += (three === '<<<' || three === '<<-') ? 3 : ['<<', '>>', '>|', '>&', '<&', '<>'].includes(two) ? 2 : 1;
      }
      skipWs();
      readWord();
      continue;
    }
    const word = readWord();
    if (!word) { i += 1; continue; }
    if (!word.quoted && /^\d+$/.test(word.text) && (stage[i] === '<' || stage[i] === '>')) continue;
    tokens.push(word.text);
  }
  return { tokens, leadParens, trailParens, backgrounded };
}

function isTempPath(rawPath, inTempDir = false) {
  const value = String(rawPath || '').trim();
  if (!value) return false;
  if (/^\$(?:\{)?(?:TMPDIR|TMP|TEMP)(?:[:}\/-]|$)/.test(value)) return true;
  if (value.startsWith('/')) {
    const norm = posix.normalize(value);
    for (const prefix of ['/tmp', '/private/tmp', '/var/tmp', '/private/var/tmp', '/dev/shm']) {
      if (norm === prefix || norm.startsWith(`${prefix}/`)) return true;
    }
    const envTmp = typeof process.env.TMPDIR === 'string' && process.env.TMPDIR.trim()
      ? posix.normalize(process.env.TMPDIR.trim()).replace(/\/+$/, '') : '';
    if (envTmp && envTmp !== '/' && (norm === envTmp || norm.startsWith(`${envTmp}/`))) return true;
    return false;
  }
  return inTempDir && !value.startsWith('~');
}

const SYSTEM_BIN_PATH = /^\/(?:usr\/)?s?bin\//;
const ENV_ASSIGN_RE = /^[A-Za-z_][A-Za-z0-9_]*=/;
const SHELL_NAMES = new Set(['sh', 'bash', 'zsh', 'dash', 'ksh', 'ash']);
const NODE_RUNTIMES = new Set(['node', 'nodejs', 'tsx', 'ts-node', 'jiti']);
const STANDALONE_VERIFIERS = new Set([
  'pytest', 'py.test', 'vitest', 'jest', 'mocha', 'ava', 'uvu', 'tap', 'rspec', 'bats', 'tox', 'nox',
  'phpunit', 'pest', 'ctest', 'gotestsum', 'nosetests', 'behave', 'karma', 'jasmine', 'k6', 'newman',
  'hurl', 'cargo-nextest', 'prove', 'tsc', 'tsgo', 'vue-tsc', 'svelte-check', 'mypy', 'pyright',
  'basedpyright', 'pyre', 'pytype', 'ty', 'flow', 'phpstan', 'psalm', 'eslint', 'oxlint', 'stylelint',
  'markdownlint', 'markdownlint-cli2', 'cspell', 'knip', 'publint', 'attw', 'depcheck', 'flake8',
  'pylint', 'bandit', 'vulture', 'pyflakes', 'pycodestyle', 'pydocstyle', 'golangci-lint', 'staticcheck',
  'revive', 'govulncheck', 'gosec', 'shellcheck', 'actionlint', 'hadolint', 'yamllint', 'jsonlint',
  'sqlfluff', 'rubocop', 'standardrb', 'brakeman', 'credo', 'ktlint', 'detekt', 'cppcheck', 'clang-tidy',
  'semgrep', 'gitleaks', 'tflint', 'checkov', 'kubeconform', 'theme-check', 'htmlhint'
]);
const BUNDLERS = new Set(['webpack', 'esbuild', 'rollup', 'rspack', 'tsup', 'tsdown', 'unbuild', 'parcel']);
const PYTHON_CHECK_MODULES = new Set([
  'unittest', 'pytest', 'py_compile', 'compileall', 'mypy', 'pyright', 'basedpyright', 'ruff',
  'flake8', 'pylint', 'bandit', 'doctest', 'tox', 'nox', 'behave', 'nose', 'nose2', 'vulture',
  'pyflakes', 'pycodestyle', 'pydocstyle', 'build', 'hypothesis'
]);
const CHECK_TASK_WORDS = new Set([
  'test', 'tests', 'unittest', 'spec', 'specs', 'e2e', 'check', 'checks', 'verify', 'verification',
  'validate', 'validation', 'lint', 'typecheck', 'tsc', 'tsgo', 'build', 'compile', 'doctor',
  'smoke', 'ci', 'parity', 'gate', 'audit', 'vet', 'clippy', 'pytest', 'vitest', 'jest', 'eslint',
  'oxlint', 'biome', 'mypy', 'pyright', 'ruff'
]);
const NON_VERIFY_TASK_PREFIXES = new Set([
  'dev', 'start', 'serve', 'watch', 'clean', 'install', 'uninstall', 'gen', 'generate', 'codegen',
  'migrate', 'seed', 'deploy', 'publish', 'release', 'init', 'setup', 'open', 'preview'
]);
const CHECK_SUBCOMMANDS = new Set([
  'test', 'tests', 'check', 'checks', 'verify', 'doctor', 'lint', 'typecheck', 'validate',
  'smoke', 'audit', 'speed-audit', 'ci'
]);
const CHECK_SCRIPT_STEM = /^(?:(?:run|stop|pre|post|ci|repo|full|fast|quick|all|self|smoke|unit|e2e|integration|local|dev|hook|hooks|fleet|site|code|type)[-_])?(?:tests?|unittest|specs?|checks?|verify|verification|validate|validation|lint(?:er)?|typecheck|type[-_]?check|doctor|smoke|ci|parity|audit|gate|build)(?:[-_][\w.-]+)?$/i;
const CHECK_TEST_FILE = /(?:\.(?:test|spec)|(?:^|_)test(?:_|$)|_test)\.[A-Za-z0-9]+$/i;
const TEST_DIR_SEGMENT = /(?:^|\/)(?:tests?|__tests__|specs?|e2e)\//i;
const COMMON_VALUED_FLAGS = new Set([
  '-c', '--config', '-p', '--project', '-k', '-m', '-o', '--out', '--output', '--outDir', '--out-dir',
  '--basetemp', '--junitxml', '--junit-xml', '--target-dir', '--cache-dir', '--cache-location',
  '--tsBuildInfoFile', '--test-name-pattern', '--test-reporter', '--test-reporter-destination',
  '--test-concurrency', '--test-shard', '--test-timeout', '--reporter', '--format', '-f', '--filter',
  '-t', '--timeout', '-j', '--jobs', '--max-workers', '--workers', '--shard', '--grep', '-g',
  '--log-file', '--output-file', '--report-dir', '--coverage-directory', '--root-dir', '--rootDir',
  '-r', '--require', '--import', '--env-file', '-C', '--dir', '--cwd', '--manifest-path'
]);
const EMPTY_SET = new Set();
const WRAPPER_SPECS = {
  builtin: { valued: EMPTY_SET }, nohup: { valued: EMPTY_SET }, setsid: { valued: EMPTY_SET },
  caffeinate: { valued: EMPTY_SET }, unbuffer: { valued: EMPTY_SET },
  exec: { valued: new Set(['-a']) },
  env: { valued: new Set(['-u', '-C', '-S']), envAssigns: true },
  sudo: { valued: new Set(['-u', '-g', '-C', '-h', '-p', '-r', '-t', '-D', '-R', '-T']), envAssigns: true },
  doas: { valued: new Set(['-u', '-C']), envAssigns: true },
  timeout: { valued: new Set(['-s', '--signal', '-k', '--kill-after']), skipPos: 1 },
  gtimeout: { valued: new Set(['-s', '--signal', '-k', '--kill-after']), skipPos: 1 },
  nice: { valued: new Set(['-n']) }, ionice: { valued: new Set(['-c', '-n']) },
  stdbuf: { valued: new Set(['-i', '-o', '-e']) },
  'xvfb-run': { valued: new Set(['-e', '-f', '-n', '-s', '-w']) }
};
const RUN_WRAPPERS = new Set(['poetry', 'pipenv', 'pdm', 'hatch', 'rye', 'pipx']);
const UV_RUN_VALUED = new Set(['--with', '--with-editable', '--with-requirements', '-p', '--python', '--directory', '--project', '--group', '--extra', '--env-file', '-C']);
const SIMPLE_SUBCOMMANDS = {
  playwright: { subs: ['test'], checkTempTarget: true },
  cypress: { subs: ['run', 'verify'] },
  vite: { subs: ['build', 'lint', 'check', 'typegen'], valued: ['-c', '--config'] },
  next: { subs: ['build', 'lint', 'check', 'typegen'], valued: ['-c', '--config'] },
  nuxt: { subs: ['build', 'lint', 'check', 'typegen'], valued: ['-c', '--config'] },
  astro: { subs: ['build', 'lint', 'check', 'typegen'], valued: ['-c', '--config'] },
  'svelte-kit': { subs: ['check'] },
  go: { subs: ['test', 'vet', 'build', 'vulncheck'], checkTempTarget: true },
  dotnet: { subs: ['test', 'build'], flagSub: ['format', '--verify-no-changes'] },
  swift: { subs: ['test', 'build'] },
  zig: { subs: ['test', 'build'] },
  mix: { subs: ['test', 'compile', 'credo', 'dialyzer'], flagSub: ['format', '--check-formatted'] },
  gleam: { subs: ['test', 'check', 'build'], flagSub: ['format', '--check'] },
  bazel: { subs: ['test', 'build', 'check', 'lint'] },
  buck2: { subs: ['test', 'build', 'check', 'lint'] },
  pants: { subs: ['test', 'build', 'check', 'lint'] },
  meson: { subs: ['test', 'compile'] },
  dune: { subs: ['runtest', 'test', 'build'] },
  cabal: { subs: ['test', 'build', 'check'] },
  stack: { subs: ['test', 'build', 'check'] },
  dprint: { subs: ['check'] },
  terraform: { subs: ['validate', 'test'], flagSub: ['fmt', '-check'] },
  tofu: { subs: ['validate', 'test'], flagSub: ['fmt', '-check'] },
  helm: { subs: ['lint', 'test'] },
  siso: { subs: [...CHECK_SUBCOMMANDS], valued: ['--root', '--cwd', '--profile'] },
  'siso-hooks': { subs: [...CHECK_SUBCOMMANDS], valued: ['--root', '--cwd', '--profile'] },
  'siso-seats': { subs: [...CHECK_SUBCOMMANDS], valued: ['--root', '--cwd', '--profile'] }
};
const CHECK_ONLY_FORMATTERS = {
  rustfmt: { req: ['--check'], forbid: [], checkTemp: true },
  gofmt: { req: ['-l', '-d'], forbid: ['-w'] },
  prettier: { req: ['--check', '-c', '--list-different', '-l'], forbid: ['--write', '-w'] },
  black: { req: ['--check', '--check-only', '--diff'], forbid: [] },
  isort: { req: ['--check', '--check-only', '--diff'], forbid: [] },
  shfmt: { req: ['-d', '--diff', '-l'], forbid: ['-w'] }
};

function isCheckTaskName(name) {
  const value = String(name || '').trim().toLowerCase();
  if (!value || value.startsWith('-')) return false;
  const parts = value.split(/[:_.-]+/).filter(Boolean);
  if (parts.length === 0 || NON_VERIFY_TASK_PREFIXES.has(parts[0]) || parts.includes('watch')) return false;
  return parts.some((p) => CHECK_TASK_WORDS.has(p));
}

// A house whose test runner has a name of its own (`lane.sh`) says so in SISO_CHECK_SCRIPTS, file names with a comma between
// them; else every "done" after its real, passing tests is sent back.
function isHouseCheckScript(base) {
  return String(process.env.SISO_CHECK_SCRIPTS || '').split(',').some((name) => name.trim() !== '' && name.trim() === base);
}

function isRepoCheckScript(scriptPath) {
  const value = String(scriptPath || '').trim();
  if (!value || SYSTEM_BIN_PATH.test(value)) return false;
  const base = posix.basename(value);
  if (isHouseCheckScript(base)) return true;
  if (CHECK_TEST_FILE.test(base) || TEST_DIR_SEGMENT.test(value)) return true;
  return CHECK_SCRIPT_STEM.test(base.replace(/\.[^.]+$/, ''));
}

function hasHelpOrVersionFlag(args) {
  for (const a of args) {
    if (a === '--') break;
    if (a === '--help' || a === '-h' || a === '--version' || a === '-V') return true;
  }
  return false;
}

function extractPositionalArgs(args, valuedFlags = COMMON_VALUED_FLAGS) {
  const out = [];
  let afterDoubleDash = false;
  for (let i = 0; i < args.length; i += 1) {
    const a = args[i];
    if (afterDoubleDash) { out.push(a); continue; }
    if (a === '--') { afterDoubleDash = true; continue; }
    if (a.startsWith('-')) { if (!a.includes('=') && valuedFlags.has(a)) i += 1; continue; }
    out.push(a);
  }
  return out;
}

function hasTempTarget(args, inTempDir, valuedFlags = COMMON_VALUED_FLAGS) {
  const positional = extractPositionalArgs(args, valuedFlags);
  return positional.some((arg) => isTempPath(arg, inTempDir)) || (positional.length === 0 && inTempDir);
}

function isRepoCheckInvocation(script, scriptArgs) {
  if (!script || script === '-' || SYSTEM_BIN_PATH.test(script) || hasHelpOrVersionFlag(scriptArgs)) return false;
  if (isRepoCheckScript(script)) return true;
  for (const a of scriptArgs) {
    if (a === '--') break;
    if (/^--(?:check(?:-[\w-]+)?|verify|validate|lint|doctor|test)$/i.test(a)) return true;
  }
  const firstPos = scriptArgs.find((a) => !a.startsWith('-'));
  return Boolean(firstPos && CHECK_SUBCOMMANDS.has(firstPos.toLowerCase()));
}

function skipFlagsAndFindSub(args, valuedFlags = EMPTY_SET) {
  for (let i = 0; i < args.length; i += 1) {
    const a = args[i];
    if (a === '--') return { sub: args[i + 1] ?? null, rest: args.slice(i + 2) };
    if (a.startsWith('-')) { if (!a.includes('=') && valuedFlags.has(a)) i += 1; continue; }
    return { sub: a, rest: args.slice(i + 1) };
  }
  return { sub: null, rest: [] };
}

function stripLeadingKeywordsAndEnv(tokens) {
  let idx = 0;
  while (idx < tokens.length && (['then', 'do', 'else', 'time'].includes(tokens[idx]) || ENV_ASSIGN_RE.test(tokens[idx]))) idx += 1;
  return tokens.slice(idx);
}

function unwrapWrappers(rawTokens, ctx) {
  let tokens = stripLeadingKeywordsAndEnv(rawTokens);
  for (let step = 0; step < 8 && tokens.length > 0; step += 1) {
    const base = posix.basename(tokens[0]).toLowerCase();
    const args = tokens.slice(1);
    const spec = WRAPPER_SPECS[base];
    if (spec) {
      let i = 0;
      while (i < args.length) {
        const a = args[i];
        if (a === '--') { i += 1; break; }
        if (a.startsWith('-')) { i += (!a.includes('=') && spec.valued.has(a)) ? 2 : 1; continue; }
        if (spec.envAssigns && ENV_ASSIGN_RE.test(a)) { i += 1; continue; }
        break;
      }
      if (spec.skipPos && i < args.length) i += spec.skipPos;
      tokens = stripLeadingKeywordsAndEnv(args.slice(i));
      continue;
    }
    if (base === 'command') {
      let i = 0;
      while (i < args.length && args[i].startsWith('-')) {
        if (args[i] === '--') { i += 1; break; }
        if (/^-[a-zA-Z]*[vV]/.test(args[i])) return [];
        i += 1;
      }
      tokens = stripLeadingKeywordsAndEnv(args.slice(i));
      continue;
    }
    if (base === 'quiet-pass' || base === 'box-run' || base === 'heavy' || base === 'dotenv' || base === 'dotenvx') {
      const dd = args.indexOf('--');
      if (dd >= 0) { tokens = stripLeadingKeywordsAndEnv(args.slice(dd + 1)); continue; }
      const { sub, rest } = skipFlagsAndFindSub(args, new Set(['--label', '--host', '--cwd', '--env-file', '-f']));
      if (base === 'dotenvx' && sub === 'run') {
        const dd2 = rest.indexOf('--');
        tokens = stripLeadingKeywordsAndEnv(dd2 >= 0 ? rest.slice(dd2 + 1) : rest);
        continue;
      }
      tokens = sub ? stripLeadingKeywordsAndEnv([sub, ...rest]) : [];
      continue;
    }
    if (base === 'siso-spill') {
      if (args[0] !== 'run') return [];
      const runArgs = args.slice(1);
      let unwrapped = null;
      for (let i = 0; i < runArgs.length; i += 1) {
        if (runArgs[i] === '--sh' && runArgs[i + 1]) return [{ __nestedScript: runArgs[i + 1], pipefail: false }];
        if (runArgs[i].startsWith('--sh=')) return [{ __nestedScript: runArgs[i].slice(5), pipefail: false }];
        if (runArgs[i] === '--') { unwrapped = stripLeadingKeywordsAndEnv(runArgs.slice(i + 1)); break; }
      }
      if (!unwrapped) return [];
      tokens = unwrapped;
      continue;
    }
    if (base === 'npx' || base === 'pnpx' || base === 'bunx') {
      const valued = new Set(['-p', '--package', '--prefix', '--userconfig', '--cache']);
      let i = 0;
      while (i < args.length && args[i].startsWith('-')) {
        const a = args[i];
        if (a === '--') { i += 1; break; }
        if (a === '-c' || a === '--call') return args[i + 1] ? [{ __nestedScript: args[i + 1], pipefail: ctx.pipefail }] : [];
        i += (!a.includes('=') && valued.has(a)) ? 2 : 1;
      }
      tokens = stripLeadingKeywordsAndEnv(args.slice(i));
      continue;
    }
    if ((base === 'uv' || RUN_WRAPPERS.has(base)) && args[0] === 'run') {
      const { sub, rest } = skipFlagsAndFindSub(args.slice(1), base === 'uv' ? UV_RUN_VALUED : EMPTY_SET);
      tokens = sub ? stripLeadingKeywordsAndEnv([sub, ...rest]) : [];
      continue;
    }
    if (base === 'bundle' && args[0] === 'exec') { tokens = stripLeadingKeywordsAndEnv(args.slice(1)); continue; }
    break;
  }
  return tokens;
}

function isVerificationStage(rawTokens, ctx) {
  if (!rawTokens || rawTokens.length === 0) return false;
  const unwrapped = unwrapWrappers(rawTokens, ctx);
  if (unwrapped.length === 0) return false;
  if (typeof unwrapped[0] === 'object' && unwrapped[0].__nestedScript) {
    if (ctx.depth >= 3) return null;
    const nested = ctx.checkMutations ? analyzeShellCommand : analyzeVerificationSegments;
    const res = nested(unwrapped[0].__nestedScript, { pipefail: unwrapped[0].pipefail, inTempDir: ctx.inTempDir, depth: ctx.depth + 1 });
    return res.verifiedAtEnd ? 'direct' : (res.pipedVerificationAtEnd ? 'piped' : null);
  }
  const [execToken, ...args] = unwrapped;
  if (!execToken || isTempPath(execToken, ctx.inTempDir)) return null;
  const base = posix.basename(execToken).replace(/\.(?:exe|cmd|bat)$/i, '').toLowerCase();
  const asDirect = (ok) => (ok ? 'direct' : null);

  if (STANDALONE_VERIFIERS.has(base)) return asDirect(!hasHelpOrVersionFlag(args) && !hasTempTarget(args, ctx.inTempDir));
  if (BUNDLERS.has(base)) return asDirect(!hasHelpOrVersionFlag(args) && !args.some((a) => a === '--watch' || a === '-w' || a === 'serve'));

  const fmtSpec = CHECK_ONLY_FORMATTERS[base];
  if (fmtSpec) {
    return asDirect(!hasHelpOrVersionFlag(args)
      && args.some((a) => fmtSpec.req.includes(a))
      && !args.some((a) => fmtSpec.forbid.includes(a))
      && (!fmtSpec.checkTemp || !hasTempTarget(args, ctx.inTempDir)));
  }

  const simpleSpec = SIMPLE_SUBCOMMANDS[base];
  if (simpleSpec) {
    if (hasHelpOrVersionFlag(args)) return null;
    const { sub, rest } = skipFlagsAndFindSub(args, simpleSpec.valued ? new Set(simpleSpec.valued) : EMPTY_SET);
    const s = (sub || '').toLowerCase();
    if (simpleSpec.subs.includes(s)) return asDirect(!simpleSpec.checkTempTarget || !hasTempTarget(rest, ctx.inTempDir));
    return asDirect(Boolean(simpleSpec.flagSub && s === simpleSpec.flagSub[0] && rest.includes(simpleSpec.flagSub[1])));
  }

  if (NODE_RUNTIMES.has(base)) {
    const valued = new Set([
      '-r', '--require', '--import', '--loader', '--experimental-loader', '-C', '--conditions',
      '--env-file', '--env-file-if-exists', '--test-name-pattern', '--test-reporter',
      '--test-reporter-destination', '--test-concurrency', '--test-shard', '--test-timeout',
      '--max-old-space-size', '--tsconfig'
    ]);
    let hasTest = false;
    let hasSyntaxCheck = false;
    let runTask = null;
    let script = null;
    let scriptArgs = [];
    for (let i = 0; i < args.length; i += 1) {
      const a = args[i];
      if (a === '--') { script = args[i + 1] ?? null; scriptArgs = args.slice(i + 2); break; }
      if (['-e', '--eval', '-p', '--print', '-h', '--help', '-v', '--version'].includes(a)) return null;
      if (a === '--test') { hasTest = true; continue; }
      if (a === '-c' || a === '--check') { hasSyntaxCheck = true; continue; }
      if (a === '--run') { runTask = args[i + 1] ?? ''; i += 1; continue; }
      if (a.startsWith('--run=')) { runTask = a.slice(6); continue; }
      if (a.startsWith('-')) { if (!a.includes('=') && valued.has(a)) i += 1; continue; }
      script = a; scriptArgs = args.slice(i + 1); break;
    }
    if (runTask !== null) return asDirect(isCheckTaskName(runTask));
    if (hasTest) return asDirect(!hasTempTarget(script ? [script, ...scriptArgs] : [], ctx.inTempDir, valued));
    if (hasSyntaxCheck) return asDirect(Boolean(script && script !== '-' && !isTempPath(script, ctx.inTempDir)));
    return asDirect(Boolean(script && script !== '-' && !isTempPath(script, ctx.inTempDir) && isRepoCheckInvocation(script, scriptArgs)));
  }

  if (/^(?:python(?:\d+(?:\.\d+)*)?|pypy\d*|py)$/.test(base)) {
    const valued = new Set(['-W', '-X', '--check-hash-based-pycs']);
    let mod = null;
    let modArgs = [];
    let script = null;
    let scriptArgs = [];
    for (let i = 0; i < args.length; i += 1) {
      const a = args[i];
      if (a === '--') { script = args[i + 1] ?? null; scriptArgs = args.slice(i + 2); break; }
      if (['-c', '-', '-h', '--help', '-V', '--version'].includes(a)) return null;
      if (a === '-m') { mod = args[i + 1] ?? ''; modArgs = args.slice(i + 2); break; }
      if (a.startsWith('-m') && a.length > 2) { mod = a.slice(2); modArgs = args.slice(i + 1); break; }
      if (a.startsWith('-')) { if (!a.includes('=') && valued.has(a)) i += 1; continue; }
      script = a; scriptArgs = args.slice(i + 1); break;
    }
    if (mod !== null) {
      const m = mod.toLowerCase();
      if (hasHelpOrVersionFlag(modArgs)) return null;
      if (PYTHON_CHECK_MODULES.has(m)) return asDirect(!hasTempTarget(modArgs, ctx.inTempDir));
      if (m === 'black' || m === 'isort') {
        return asDirect(modArgs.some((a) => ['--check', '--check-only', '--diff'].includes(a)) && !hasTempTarget(modArgs, ctx.inTempDir));
      }
      if (m === 'pip') return asDirect(skipFlagsAndFindSub(modArgs, new Set(['-v', '-q'])).sub === 'check');
      if (m === 'coverage') {
        const { sub, rest } = skipFlagsAndFindSub(modArgs, new Set(['--rcfile', '--data-file']));
        return sub === 'run' ? isVerificationStage(['python3', ...rest], ctx) : null;
      }
      return null;
    }
    return asDirect(Boolean(script && script !== '-' && !isTempPath(script, ctx.inTempDir) && isRepoCheckInvocation(script, scriptArgs)));
  }

  if (SHELL_NAMES.has(base)) {
    let syntaxCheck = false;
    let shellPipefail = ctx.pipefail;
    let cScript = null;
    let script = null;
    let scriptArgs = [];
    for (let i = 0; i < args.length; i += 1) {
      const a = args[i];
      if (a === '--') { script = args[i + 1] ?? null; scriptArgs = args.slice(i + 2); break; }
      if (/^-[a-zA-Z]*o$/.test(a)) { if (args[i + 1] === 'pipefail') shellPipefail = true; i += 1; continue; }
      if (/^\+[a-zA-Z]*o$/.test(a)) { if (args[i + 1] === 'pipefail') shellPipefail = false; i += 1; continue; }
      if (a === '--rcfile' || a === '--init-file') { i += 1; continue; }
      if (a === '--help' || a === '--version') return null;
      if (a.startsWith('--')) continue;
      if (a.startsWith('-') && a.length > 1) {
        if (a.slice(1).includes('c')) { cScript = args[i + 1] ?? ''; break; }
        if (a.slice(1).includes('n')) syntaxCheck = true;
        continue;
      }
      script = a; scriptArgs = args.slice(i + 1); break;
    }
    if (cScript !== null) {
      if (!cScript || ctx.depth >= 3) return null;
      const nested = ctx.checkMutations ? analyzeShellCommand : analyzeVerificationSegments;
      const res = nested(cScript, { pipefail: shellPipefail, inTempDir: ctx.inTempDir, depth: ctx.depth + 1 });
      return res.verifiedAtEnd ? 'direct' : (res.pipedVerificationAtEnd ? 'piped' : null);
    }
    if (syntaxCheck) return asDirect(Boolean(script && script !== '-' && !isTempPath(script, ctx.inTempDir)));
    return asDirect(Boolean(script && script !== '-' && !isTempPath(script, ctx.inTempDir) && isRepoCheckInvocation(script, scriptArgs)));
  }

  if (base === 'npm' || base === 'pnpm' || base === 'yarn') {
    if (hasHelpOrVersionFlag(args)) return null;
    const valued = base === 'npm'
      ? new Set(['--prefix', '-C', '--workspace', '-w', '--loglevel', '--registry', '--cache', '--userconfig'])
      : base === 'pnpm'
        ? new Set(['-C', '--dir', '--filter', '-F', '--filter-prod', '--workspace-concurrency', '--reporter', '--loglevel'])
        : new Set(['--cwd', '--mode', '--cache-folder', '--modules-folder']);
    let { sub, rest } = skipFlagsAndFindSub(args, valued);
    if (base === 'yarn' && sub === 'workspace' && rest.length >= 2) {
      ({ sub, rest } = skipFlagsAndFindSub(rest.slice(1), valued));
    }
    if (!sub) return null;
    const s = sub.toLowerCase();
    if (['test', 't', 'tst', 'audit', 'doctor'].includes(s) && (base === 'npm' || s !== 'tst')) return 'direct';
    if (s === 'run' || (base === 'npm' && s === 'run-script')) {
      return asDirect(isCheckTaskName(skipFlagsAndFindSub(rest, valued).sub));
    }
    if (s === 'exec' || (base === 'npm' && s === 'x') || (base !== 'npm' && s === 'dlx')) {
      const dd = rest.indexOf('--');
      return isVerificationStage(dd >= 0 ? rest.slice(dd + 1) : rest, ctx);
    }
    return asDirect(base !== 'npm' && isCheckTaskName(s));
  }

  if (base === 'bun') {
    if (hasHelpOrVersionFlag(args)) return null;
    const { sub, rest } = skipFlagsAndFindSub(args, new Set(['--cwd', '-c', '--config', '--env-file']));
    if (!sub) return null;
    const s = sub.toLowerCase();
    if (s === 'test') return asDirect(!hasTempTarget(rest, ctx.inTempDir));
    if (s === 'build') return 'direct';
    if (s === 'x') return isVerificationStage(rest, ctx);
    if (s === 'run') {
      const { sub: target, rest: targetArgs } = skipFlagsAndFindSub(rest, new Set(['--cwd', '--filter']));
      if (!target || isTempPath(target, ctx.inTempDir)) return null;
      return asDirect((target.includes('/') || /\.[cm]?[jt]sx?$/i.test(target))
        ? isRepoCheckInvocation(target, targetArgs) : isCheckTaskName(target));
    }
    return asDirect(!isTempPath(sub, ctx.inTempDir) && (sub.includes('/') || /\.[cm]?[jt]sx?$/i.test(sub)) && isRepoCheckInvocation(sub, rest));
  }

  if (base === 'deno') {
    if (hasHelpOrVersionFlag(args)) return null;
    const { sub, rest } = skipFlagsAndFindSub(args, new Set(['--config', '-c']));
    const s = (sub || '').toLowerCase();
    if (['test', 'check', 'lint', 'compile', 'bench'].includes(s)) return asDirect(!hasTempTarget(rest, ctx.inTempDir));
    if (s === 'fmt') return asDirect(rest.includes('--check'));
    if (s === 'task') return asDirect(isCheckTaskName(skipFlagsAndFindSub(rest, new Set(['--cwd'])).sub));
    if (s === 'run') {
      const { sub: script, rest: scriptArgs } = skipFlagsAndFindSub(rest, new Set(['--config', '-c', '--import-map', '--env-file']));
      return asDirect(Boolean(script && !isTempPath(script, ctx.inTempDir) && isRepoCheckInvocation(script, scriptArgs)));
    }
    return null;
  }

  if (base === 'cargo') {
    if (hasHelpOrVersionFlag(args)) return null;
    const filtered = args[0]?.startsWith('+') ? args.slice(1) : args;
    const { sub, rest } = skipFlagsAndFindSub(filtered, new Set(['--manifest-path', '--target-dir', '--color', '--config', '-Z', '-C']));
    const s = (sub || '').toLowerCase();
    if (['test', 't', 'nextest', 'check', 'c', 'clippy', 'build', 'b', 'doc', 'audit', 'deny', 'udeps', 'hack', 'machete', 'miri', 'bench', 'verify-project'].includes(s)) return 'direct';
    return asDirect(s === 'fmt' && rest.includes('--check'));
  }

  if (base === 'biome' || base === 'ruff') {
    if (hasHelpOrVersionFlag(args)) return null;
    const { sub, rest } = skipFlagsAndFindSub(args, new Set(['--config', '--config-path']));
    if (sub === 'check' || (base === 'biome' && (sub === 'lint' || sub === 'ci'))) return asDirect(!hasTempTarget(rest, ctx.inTempDir));
    if (sub === 'format') {
      return asDirect((base === 'biome' ? !rest.includes('--write') : rest.some((a) => a === '--check' || a === '--diff'))
        && !hasTempTarget(rest, ctx.inTempDir));
    }
    return null;
  }

  if (['make', 'gmake', 'just', 'task', 'gradle', 'gradlew', 'mvn', 'mvnw'].includes(base)) {
    if (hasHelpOrVersionFlag(args)) return null;
    const targets = extractPositionalArgs(args, new Set(['-C', '-f', '-j', '-I', '-o', '-W', '-p', '-P', '-D', '--directory', '--file', '--justfile', '--taskfile', '--project-dir', '--build-file']))
      .filter((t) => !ENV_ASSIGN_RE.test(t));
    return asDirect(targets.some((t) => isCheckTaskName(t.split(':').at(-1))));
  }

  if (base === 'mise') {
    if (hasHelpOrVersionFlag(args)) return null;
    const { sub, rest } = skipFlagsAndFindSub(args, new Set(['-C', '--cd']));
    if (sub === 'run' || sub === 'r') return asDirect(isCheckTaskName(rest[0]));
    if (sub === 'exec' || sub === 'x') { const dd = rest.indexOf('--'); return dd >= 0 ? isVerificationStage(rest.slice(dd + 1), ctx) : null; }
    return null;
  }

  if (base === 'turbo' || base === 'moon') {
    if (hasHelpOrVersionFlag(args)) return null;
    const { sub, rest } = skipFlagsAndFindSub(args, new Set(['--cwd', '--filter', '-F']));
    if (sub === 'run') return asDirect(rest.some((t) => !t.startsWith('-') && isCheckTaskName(t)));
    return asDirect(Boolean(sub && isCheckTaskName(sub)));
  }

  if (base === 'nx') {
    if (hasHelpOrVersionFlag(args)) return null;
    const { sub, rest } = skipFlagsAndFindSub(args);
    if (!sub) return null;
    if (sub === 'affected' || sub === 'run-many') {
      const idx = rest.findIndex((a) => a === '-t' || a === '--target' || a === '--targets');
      const target = idx >= 0 ? rest[idx + 1] : rest.find((a) => a.startsWith('--target='))?.slice(9);
      return asDirect(Boolean(target && target.split(',').some((t) => isCheckTaskName(t))));
    }
    return asDirect(isCheckTaskName(sub === 'run' ? rest[0]?.split(':').at(-1) : sub));
  }

  if (base === 'cmake') return asDirect(!hasHelpOrVersionFlag(args) && args.includes('--build'));
  if (base === 'ninja') return asDirect(!hasHelpOrVersionFlag(args) && !args.includes('-t'));

  if (base === 'ruby' || base === 'perl' || base === 'php') {
    const inlineFlag = base === 'php' ? '-r' : '-e';
    const syntaxFlag = base === 'php' ? '-l' : '-c';
    const valued = base === 'php' ? new Set(['-c', '-d']) : new Set(['-I', '-r', '-C']);
    if (hasHelpOrVersionFlag(args) || args.includes(inlineFlag)) return null;
    if (args.includes(syntaxFlag)) {
      const target = extractPositionalArgs(args, valued)[0];
      return asDirect(Boolean(target && !isTempPath(target, ctx.inTempDir)));
    }
    const { sub: script, rest: scriptArgs } = skipFlagsAndFindSub(args, valued);
    return asDirect(Boolean(script && !isTempPath(script, ctx.inTempDir) && isRepoCheckInvocation(script, scriptArgs)));
  }

  // Category 3: Direct execution of a repo-local check script (e.g. `bin/check`, `./scripts/verify.sh`).
  if (execToken.includes('/')) return asDirect(isRepoCheckInvocation(execToken, args));

  return null;
}

function updatePipefailFromStage(tokens, currentPipefail) {
  let idx = 0;
  while (idx < tokens.length && (tokens[idx] === 'builtin' || ENV_ASSIGN_RE.test(tokens[idx]))) idx += 1;
  if (tokens[idx] !== 'set') return currentPipefail;
  let pipefail = currentPipefail;
  for (let i = idx + 1; i < tokens.length; i += 1) {
    const a = tokens[i];
    if (a === '--') break;
    if (/^-[a-zA-Z]*o$/.test(a) && tokens[i + 1] === 'pipefail') { pipefail = true; i += 1; }
    else if (/^\+[a-zA-Z]*o$/.test(a) && tokens[i + 1] === 'pipefail') { pipefail = false; i += 1; }
  }
  return pipefail;
}

function updateTempDirFromStage(tokens, currentInTempDir) {
  let idx = 0;
  while (idx < tokens.length && (tokens[idx] === 'builtin' || ENV_ASSIGN_RE.test(tokens[idx]))) idx += 1;
  if (tokens[idx] !== 'cd' && tokens[idx] !== 'pushd') return currentInTempDir;
  let dir = null;
  for (let i = idx + 1; i < tokens.length; i += 1) {
    const a = tokens[i];
    if (a === '--') { dir = tokens[i + 1] ?? null; break; }
    if (a.startsWith('-') && a !== '-') continue;
    dir = a; break;
  }
  if (!dir) return false;
  if (isTempPath(dir, false)) return true;
  if (dir.startsWith('/') || dir.startsWith('~') || dir === '-') return false;
  return currentInTempDir;
}

function evaluateSegmentVerification(segmentText, state, depth, checkMutations = false) {
  const parsed = splitPipeline(segmentText).map((s) => tokenizeStage(s));
  const leadParens = parsed[0]?.leadParens ?? 0;
  const trailParens = parsed.at(-1)?.trailParens ?? 0;
  for (let p = 0; p < leadParens; p += 1) state.stack.push({ pipefail: state.pipefail, inTempDir: state.inTempDir });
  let kind = null;
  if (parsed.length === 1) {
    const st = parsed[0];
    state.pipefail = updatePipefailFromStage(st.tokens, state.pipefail);
    state.inTempDir = updateTempDirFromStage(st.tokens, state.inTempDir);
    if (!st.backgrounded) {
      kind = isVerificationStage(st.tokens, { pipefail: state.pipefail, inTempDir: state.inTempDir, depth, checkMutations });
    }
  } else {
    for (let idx = 0; idx < parsed.length; idx += 1) {
      const st = parsed[idx];
      if (st.backgrounded) continue;
      const stageKind = isVerificationStage(st.tokens, { pipefail: state.pipefail, inTempDir: state.inTempDir, depth, checkMutations });
      if (!stageKind) continue;
      // A verification command piped into another command masks its failing exit code unless `pipefail` is active,
      // in which case we still record `'piped'` so callers can accept it when output proves a pass summary.
      if (stageKind === 'direct' && (idx === parsed.length - 1 || state.pipefail)) {
        kind = 'direct';
        break;
      }
      kind = 'piped';
    }
  }
  for (let p = 0; p < trailParens && state.stack.length > 0; p += 1) {
    const prev = state.stack.pop();
    state.pipefail = prev.pipefail;
    state.inTempDir = prev.inTempDir;
  }
  return kind;
}

const ANSI_ESCAPE_RE = /\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)/g;
const PASSING_TEST_LINE_RE = /^(?:\s*[✔✓]\s|\s*ok\s+\d+\s+-\s|\s*test\s+\S+\s+\.\.\.\s+ok\s*$|\s*---\s*PASS:\s|.*\.\.\.\s+ok\s*$|.*::\S+\s+PASSED(?:\s+\[\s*\d+%\])?\s*$)/;
const HARD_FAILURE_PATTERNS = [
  /^\s*not ok\s+\d+\b/m,
  /^\s*[✖✘✗×]\s+\S/m,
  /^\s*(?:[#ℹ]\s*)?(?:fail|cancelled)\s+[1-9]\d*\s*$/im,
  /^\s*FAILED\b/m,
  /^\s*FAIL\s+\S/m,
  /\b---\s*FAIL:/,
  /\btest result:\s*FAILED\b/i,
  /\.\.\.\s*FAIL(?:ED)?\s*$/m,
  /\bFAILED\s*\(/,
  /^\s*Ran\s+0\s+tests?\b/im,
  /^\s*[#ℹ]\s*tests\s+0\s*$/im,
  /\bno tests ran\b|\bcollected 0 items\b/i,
  /^\s*(?:Command exited with code|Exit(?:ed)?(?:\s+with)?(?:\s+code)?)\s*[:=]?\s*[1-9]\d*\b/im,
  /\bELIFECYCLE\b|\bnpm ERR!\b|\bERR_PNPM_RECURSIVE_RUN_FIRST_FAIL\b/,
  /\berror\[E\d+\]:/,
  /\berror TS\d+:/
];
const NON_PASS_LINE_FAILURE_PATTERNS = [
  /\bfail\s+[1-9]\d*\b/i,
  /\b(?:[1-9]\d*\s+(?:failed|failing|failures?)|fail(?:ed|ures?)?\s*[:=]\s*[1-9]\d*)\b/i,
  /\b(?:[1-9]\d*\s+errors?|errors?\s*[:=]\s*[1-9]\d*)\b/i,
  /\b[1-9]\d*\s+problems?\b/i,
  /\bAssertionError\b|\bERR_TEST_FAILURE\b|\bTraceback \(most recent call last\):|\b(?:SyntaxError|TypeError|ReferenceError|ImportError|ModuleNotFoundError):/,
  /\b(?:command not found|No such file or directory|Permission denied|not recognized as an internal or external command)\b/i,
  /:\s*not found\s*$/im
];
const PASS_SUMMARY_PATTERNS = [
  /^\s*[#ℹ]\s*fail\s+0\s*$/im,
  /\bfail\s+0\b/i,
  /^\s*OK(?:\s*\([^)\n]*\))?\s*$/m,
  /^\s*PASS(?:\b|$)/m,
  /^\s*ok\s+\S+\s+(?:\d+(?:\.\d+)?m?s|\(cached\))/m,
  /^\s*[\w.-]+:\s*(?:OK|PASS)\b/m,
  /\b(?:0\s+problems?|no\s+problems?|0\s+errors?)\b/i,
  /\b[1-9]\d*\s+(?:passed|passing)\b/i,
  /^\s*[1-9]\d*\s+pass\s*$/m,
  /\b([1-9]\d*)\/\1\s+(?:[\w-]+\s+)?passed\b/i,
  /\b[1-9]\d*\s+(?:tests?|examples?|assertions?|checks?|specs?)\s+passed\b/i,
  /\b[1-9]\d*\s+(?:tests?|examples?),\s*0\s+failures?\b/i,
  /\btest result:\s*ok\.\s*\d+\s+passed;\s*0\s+failed\b/i,
  /\ball\s+(?:\d+\s+)?(?:checks?|tests?|gates?|suites?)\s+passed\b/i,
  /\bSuccess:\s*no issues found\b/i,
  /\bChecked\s+[1-9]\d*\s+files?\b/i,
  /^\s*Finished\s+[`'"\w-]+\s+(?:profile|\(.*\)|target)/m,
  /\bbuilt in\s+\d/i,
  /\b(?:build|compiled)\s+(?:succeeded|successfully|success)\b/i
];

export function responseText(response) {
  if (response === undefined || response === null) return '';
  if (typeof response === 'string') {
    const trimmed = response.trim();
    if (trimmed.startsWith('{') && trimmed.endsWith('}')) {
      try {
        const parsed = JSON.parse(trimmed);
        if (parsed && typeof parsed === 'object') {
          const inner = responseText(parsed);
          if (inner) return inner;
        }
      } catch { /* plain text */ }
    }
    return response;
  }
  if (Array.isArray(response)) {
    return response
      .map((item) => {
        if (typeof item === 'string') return item;
        if (item && typeof item === 'object') {
          if (typeof item.text === 'string') return item.text;
          return responseText(item.content ?? item.output ?? item.stdout);
        }
        return '';
      })
      .filter(Boolean)
      .join('\n');
  }
  if (typeof response === 'object') {
    const parts = [];
    if (typeof response.stdout === 'string' && response.stdout) parts.push(response.stdout);
    if (typeof response.stderr === 'string' && response.stderr) parts.push(response.stderr);
    if (response.output !== undefined) { const t = responseText(response.output); if (t) parts.push(t); }
    if (response.content !== undefined) { const t = responseText(response.content); if (t) parts.push(t); }
    if (typeof response.text === 'string' && response.text) parts.push(response.text);
    if (parts.length > 0) return parts.join('\n');
  }
  return '';
}

/** True when the output holds a failure count above zero or a crash (ignoring individual passing test-title lines). */
export function showsFailure(output) {
  const clean = responseText(output).replace(ANSI_ESCAPE_RE, '').trim();
  if (!clean) return false;
  if (HARD_FAILURE_PATTERNS.some((re) => re.test(clean))) return true;
  const rest = clean
    .split(/\r?\n/)
    .filter((line) => !PASSING_TEST_LINE_RE.test(line))
    .join('\n');
  return NON_PASS_LINE_FAILURE_PATTERNS.some((re) => re.test(rest));
}

/**
 * Returns true ONLY when piped command output shows an unambiguous passing check/test summary
 * and zero failure/error counts or crash/missing-tool diagnostics.
 */
export function hasVerifiedPassOutput(output) {
  const clean = responseText(output).replace(ANSI_ESCAPE_RE, '').trim();
  if (!clean || showsFailure(clean)) return false;
  const nonPassText = clean
    .split(/\r?\n/)
    .filter((line) => !PASSING_TEST_LINE_RE.test(line))
    .join('\n');
  if (!nonPassText.trim()) return false;
  return PASS_SUMMARY_PATTERNS.some((re) => re.test(nonPassText));
}

function isMaskedFallback(segments, at, nextOp) {
  if (nextOp !== '||') return false;
  for (let j = at + 1; j < segments.length; j += 1) {
    const t = segments[j].text.trim();
    if (t) return /^(?:true|:)$/.test(t);
  }
  return false;
}

// True when every file this one command writes is under the temp folder, by path or through a variable set from a plain mktemp.
function writesOnlyTemp(text, tempVars = EMPTY_SET) {
  if (splitPipeline(text).length > 1) return false;
  const words = text.trim().match(/"(?:\\.|[^"\\])*"|'[^']*'|[^\s"']+/g) || [];
  if (words.length === 0) return false;
  const isTemp = (word) => {
    const w = String(word || '').replace(/^["']|["']$/g, '');
    if (w.split('/').includes('..')) return false;
    if (/^\/(?:private\/)?(?:var\/)?tmp\/.|^\/dev\/shm\/./.test(w)) return true;
    const v = w.match(/^\$\{?(\w+)\}?(?:\/|$)/);
    return Boolean(v && tempVars.has(v[1]));
  };
  const bare = text.replace(/'[^']*'|"(?:\\.|[^"\\])*"/g, (q) => (/^"[^\s"]*"$/.test(q) ? q.slice(1, -1) : 'Q'));
  const redirects = [...bare.matchAll(/(?:^|[^0-9&>=-])>{1,2}\s*(?!&)(\S+)/g)].map((m) => m[1]).filter((t) => t !== '/dev/null');
  if (!redirects.every(isTemp)) return false;
  const files = words.slice(1).filter((w) => !w.startsWith('-'));
  switch (words[0]) {
    case 'mkdir': case 'touch': case 'rm': case 'mv': case 'truncate': return files.length > 0 && files.every(isTemp);
    case 'cp':
      if (words.some((w) => w === '-t' || w.startsWith('--target-directory'))) return false;
      return files.length > 1 && isTemp(files.at(-1));
    case 'sed': return files.length > 1 && files.slice(1).every(isTemp);
    case 'echo': case 'printf': case 'cat': return redirects.length > 0;
    default: return false;
  }
}

function analyzeVerificationSegments(command, opts = {}) {
  const segments = splitShellCommands(command);
  const state = { pipefail: Boolean(opts.pipefail), inTempDir: Boolean(opts.inTempDir), stack: [] };
  const depth = opts.depth ?? 0;
  let sawVerification = false;
  let verifiedAtEnd = false;
  let pipedVerificationAtEnd = false;
  let sawPiped = false;
  for (const [at, { text, nextOp }] of segments.entries()) {
    if (!text.trim()) continue;
    const segVer = evaluateSegmentVerification(text, state, depth, false);
    const masked = isMaskedFallback(segments, at, nextOp);
    if (segVer && (nextOp !== '||' || masked)) {
      sawVerification = true;
      if (segVer === 'direct' && !masked) {
        verifiedAtEnd = true;
        pipedVerificationAtEnd = false;
      } else {
        verifiedAtEnd = false;
        pipedVerificationAtEnd = true;
        sawPiped = true;
      }
    }
  }
  const verifiedByOutput = pipedVerificationAtEnd && opts.output !== undefined && hasVerifiedPassOutput(opts.output);
  return {
    sawVerification,
    verifiedAtEnd: (verifiedAtEnd && !(sawPiped && opts.output !== undefined && showsFailure(opts.output))) || verifiedByOutput,
    pipedVerificationAtEnd
  };
}

export function isMutationCommand(command) {
  const raw = stripHeredocBodies(command);
  // Strip quoted strings, harmless fd/devnull redirects, and arrows (`->`, `=>`) before looking for shell redirects.
  const stripped = raw
    .replace(/'[^']*'|"(?:\\.|[^"\\])*"/g, '""')
    .replace(/(?:[0-9&]?>{1,2}|&>)\s*\/dev\/null\b/g, '')
    .replace(/\b[0-9]+>&[0-9]+\b/g, '')
    .replace(/[=-]>/g, '  ');
  // Purely redirecting output to /tmp/ or piping a verification command into tee /tmp/... is not a repo code mutation.
  const hasFileRedirect = /(?:^|[^<>0-9-])>{1,2}\s*(?!&)(?!\/tmp\/|\/var\/tmp\/|\/dev\/null\b)\S/.test(stripped);
  const hasCmdMutation = /(?:^|[;&|]\s*)(?:(?:sudo|env|command|timeout\s+\S+)\s+)*(?:sed\s+(?:[^\n;&|]*\s)?-i\b|perl\s+(?:[^\n;&|]*\s)?-pi\b|(?:cp|mv)\b|(?:rm|touch|mkdir|install|truncate|patch)\b(?!\s+(?:-[a-zA-Z]+\s+)*\/(?:tmp|var\/tmp)\/)|git\s+(?:apply|checkout|reset|restore|clean)\b|npm\s+(?:install|uninstall|update)\b)/i.test(stripped);
  const hasNonTmpTee = /(?:^|[;&|]\s*)tee\b(?!\s+(?:-a\s+)*\/(?:tmp|var\/tmp)\/)/i.test(stripped);
  const rawMut = hasFileRedirect || hasCmdMutation || (hasNonTmpTee && !isVerificationCommand(raw));
  return rawMut && !writesOnlyTemp(raw);
}

export function isVerificationCommand(command, output) {
  const res = analyzeVerificationSegments(command, output !== undefined ? { output } : {});
  return res.verifiedAtEnd;
}

/**
 * Analyze a (possibly compound) shell command in execution order so `edit && npm test`
 * recognizes the post-edit verification pass while `npm test && edit` stays unverified.
 */
export function analyzeShellCommand(command, opts = {}) {
  const segments = splitShellCommands(command);
  const state = { pipefail: Boolean(opts.pipefail), inTempDir: Boolean(opts.inTempDir), stack: [] };
  const depth = opts.depth ?? 0;
  let sawMutation = false;
  const tempVars = new Set();
  let sawVerification = false;
  let verifiedAtEnd = false;
  let pipedVerificationAtEnd = false;
  let sawPiped = false;
  for (const [at, { text, nextOp }] of segments.entries()) {
    if (!text.trim()) continue;
    const made = text.trim().match(/^(?:(?:local|export)\s+)?(\w+)=["']?\$\(mktemp(?:\s+(?:-d|-q|-u|-t\s+[\w.-]+|\/(?:var\/)?tmp\/[\w.X-]+))*\s*\)["']?$/);
    if (made) tempVars.add(made[1]);
    else for (const m of text.matchAll(/(?:^|\s)(\w+)=/g)) tempVars.delete(m[1]);
    // `cp /tmp/new.py app.py` writes the repo: what counts is where a copy goes, not where it comes from.
    const segMut = (isMutationCommand(text) || /^(?:cp|mv)\s/.test(text.trim())) && !writesOnlyTemp(text, tempVars);
    const segVer = evaluateSegmentVerification(text, state, depth, true);
    if (segMut) {
      sawMutation = true;
      verifiedAtEnd = false;
      pipedVerificationAtEnd = false;
    }
    // `check || true` / `check || :` hides the exit code just as a pipe does, so there too only the output can prove it.
    const masked = isMaskedFallback(segments, at, nextOp);
    if (segVer && !segMut && (nextOp !== '||' || masked)) {
      sawVerification = true;
      if (segVer === 'direct' && !masked) {
        verifiedAtEnd = true;
        pipedVerificationAtEnd = false;
      } else {
        verifiedAtEnd = false;
        pipedVerificationAtEnd = true;
        sawPiped = true;
      }
    }
  }
  const verifiedByOutput = pipedVerificationAtEnd && opts.output !== undefined && hasVerifiedPassOutput(opts.output);
  return {
    sawMutation,
    sawVerification,
    // A later check that passes does not cover a piped/masked one whose output shows failures.
    verifiedAtEnd: (verifiedAtEnd && !(sawPiped && opts.output !== undefined && showsFailure(opts.output))) || verifiedByOutput,
    pipedVerificationAtEnd
  };
}

function gitHeadAndRoot(cwd) {
  try {
    const lines = execFileSync('git', ['-C', cwd, 'rev-parse', '--show-toplevel', 'HEAD'], {
      encoding: 'utf8', timeout: 3000, stdio: ['ignore', 'pipe', 'ignore']
    }).trim().split(/\r?\n/);
    if (lines.length >= 2 && lines[0] && lines[1]) return { root: lines[0], head: lines[1] };
  } catch { /* unborn HEAD or not a git repo */ }
  try {
    const root = execFileSync('git', ['-C', cwd, 'rev-parse', '--show-toplevel'], {
      encoding: 'utf8', timeout: 3000, stdio: ['ignore', 'pipe', 'ignore']
    }).trim();
    return root ? { root, head: null } : null;
  } catch {
    return null;
  }
}

/**
 * Inspect working-tree/index code changes in `cwd` (both tracked changes and untracked non-ignored code files).
 * When `baseHead` is supplied (the `HEAD` SHA recorded at the last passing verification), compares the current
 * working tree directly against `baseHead` so:
 * - Committing already-verified code produces the EXACT same fingerprint (allows Stop).
 * - Editing code and committing WITHOUT re-testing produces a CHANGED fingerprint (blocks Stop).
 * - Temp-file-only shell commands outside the repo leave the fingerprint unchanged (allows Stop).
 * Returns `{ head, files, fingerprint }` inside a git repo, or `null` when `cwd` is unset or not a git repo.
 */
export function gitDirtyCodeState(cwd, baseHead = null) {
  if (typeof cwd !== 'string' || !cwd.trim()) return null;
  const info = gitHeadAndRoot(cwd);
  if (!info) return null;
  const { root, head } = info;
  try {
    const fileSet = new Set();
    if (!baseHead || baseHead === head) {
      const out = execFileSync('git', ['-C', root, 'status', '--porcelain=v1', '--untracked-files=all', '-z'], {
        encoding: 'utf8',
        timeout: 3000,
        stdio: ['ignore', 'pipe', 'ignore']
      });
      const tokens = out.split('\0');
      for (let i = 0; i < tokens.length; i += 1) {
        const token = tokens[i];
        if (!token || token.length < 4) continue;
        const status = token.slice(0, 2);
        const file = token.slice(3);
        if (status === '!!') continue;
        if (isCodeFilePath(file)) fileSet.add(file);
        if (status.includes('R') || status.includes('C')) {
          const orig = tokens[i + 1];
          i += 1;
          if (orig && isCodeFilePath(orig)) fileSet.add(orig);
        }
      }
    } else {
      let diffOut = '';
      try {
        diffOut = execFileSync('git', ['-C', root, 'diff', '--name-only', '--no-renames', '-z', baseHead], {
          encoding: 'utf8',
          timeout: 3000,
          stdio: ['ignore', 'pipe', 'ignore']
        });
      } catch {
        return { head, files: ['<head-changed>'], fingerprint: `${head || 'unborn'}:rebased` };
      }
      for (const file of diffOut.split('\0')) {
        if (file && isCodeFilePath(file)) fileSet.add(file);
      }
      const untrackedOut = execFileSync('git', ['-C', root, 'ls-files', '--others', '--exclude-standard', '-z'], {
        encoding: 'utf8',
        timeout: 3000,
        stdio: ['ignore', 'pipe', 'ignore']
      });
      for (const file of untrackedOut.split('\0')) {
        if (file && isCodeFilePath(file)) fileSet.add(file);
      }
    }
    const files = [...fileSet].sort((a, b) => a.localeCompare(b));
    if (files.length === 0) return { head, files: [], fingerprint: 'clean' };
    const hash = createHash('sha256');
    for (const file of files) {
      hash.update(file).update('\0');
      const full = join(root, file);
      try {
        const st = lstatSync(full);
        if (st.isSymbolicLink()) {
          hash.update('LINK:').update(readlinkSync(full));
        } else if (st.isFile()) {
          if (st.size <= 4 * 1024 * 1024) hash.update('FILE:').update(readFileSync(full));
          else hash.update(`BIG:${st.size}:${st.mtimeMs}`);
        } else {
          hash.update('OTHER');
        }
      } catch {
        hash.update('<DELETED>');
      }
      hash.update('\0');
    }
    return { head, files, fingerprint: hash.digest('hex').slice(0, 16) };
  } catch {
    return null;
  }
}

export function responseSucceeded(response) {
  if (response === undefined || response === null) return false;
  if (typeof response === 'object') {
    if (response.is_error === true || response.error || response.interrupted === true) return false;
    for (const key of ['exit_code', 'exitCode', 'status']) {
      if (typeof response[key] === 'number') return response[key] === 0;
    }
    // Claude Code PostToolUse Bash returns { stdout, stderr, interrupted } without a numeric exit code:
    // avoid rejecting passing tests whose stdout mentions "HTTP status 200" or "exit code 2" in fixtures.
    if (typeof response.stdout === 'string' || typeof response.stderr === 'string') {
      const combined = `${response.stdout || ''}\n${response.stderr || ''}`;
      if (/(?:^|\n)\s*(?:Command exited with code|Exit code)\s*[:=]?\s*[1-9]\d*\b/i.test(combined)) return false;
      return true;
    }
  }
  const text = typeof response === 'string' ? response : JSON.stringify(response);
  if (/(?:^|\n)\s*(?:Command exited with code|Exit(?:ed)?(?:\s+with)?(?:\s+code)?)\s*[:=]?\s*[1-9]\d*\b/i.test(text)) return false;
  if (/\b(?:is_error|failed)\s*[:=]\s*true\b/i.test(text)) return false;
  return true;
}

export function verificationStatePath(payload) {
  return join(stateRoot(), 'verification', `${safeId(payload.session_id || payload.sessionId)}.json`);
}
