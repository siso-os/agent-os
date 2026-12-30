import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { join } from 'node:path';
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

const NON_CODE_PATH = /(?:^|\/)(?:\.siso|\.claude|\.agents|tmp)\/|\.(?:md|markdown|txt|log|csv|svg|png|jpe?g|webp|lock)$/i;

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
    /<<-?\s*['"]?([A-Za-z_][A-Za-z0-9_-]*)['"]?([^\n]*)\r?\n(?:[\s\S]*?\r?\n)?[ \t]*\1(?=[ \t]*(?:\r?\n|$))/g,
    '<<HEREDOC$2'
  );
}

export function splitShellCommands(command) {
  const text = stripHeredocBodies(command);
  const segments = [];
  let start = 0;
  let quote = null;
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (quote === "'") {
      if (ch === "'") quote = null;
      continue;
    }
    if (quote === '"') {
      if (ch === '\\') { i += 1; continue; }
      if (ch === '"') quote = null;
      continue;
    }
    if (ch === '\\') { i += 1; continue; }
    if (ch === "'" || ch === '"') { quote = ch; continue; }
    if (ch === '&' && text[i + 1] === '&') {
      segments.push({ text: text.slice(start, i), nextOp: '&&' });
      i += 1;
      start = i + 1;
    } else if (ch === '|' && text[i + 1] === '|') {
      segments.push({ text: text.slice(start, i), nextOp: '||' });
      i += 1;
      start = i + 1;
    } else if (ch === ';' || ch === '\n') {
      segments.push({ text: text.slice(start, i), nextOp: ch });
      start = i + 1;
    }
  }
  segments.push({ text: text.slice(start), nextOp: null });
  return segments;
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
  const hasCmdMutation = /(?:^|[;&|]\s*)(?:(?:sudo|env|command|timeout\s+\S+)\s+)*(?:sed\s+(?:[^\n;&|]*\s)?-i\b|perl\s+(?:[^\n;&|]*\s)?-pi\b|(?:cp|mv|rm|touch|mkdir|install|truncate|patch)\b(?!\s+(?:-[a-zA-Z]+\s+)*\/(?:tmp|var\/tmp)\/)|git\s+(?:apply|checkout|reset|restore|clean)\b|npm\s+(?:install|uninstall|update)\b)/i.test(stripped);
  const hasNonTmpTee = /(?:^|[;&|]\s*)tee\b(?!\s+(?:-a\s+)*\/(?:tmp|var\/tmp)\/)/i.test(stripped);
  return hasFileRedirect || hasCmdMutation || (hasNonTmpTee && !isVerificationCommand(raw));
}

export function isVerificationCommand(command) {
  const raw = stripHeredocBodies(command);
  return /\b(tests?|unittest|pytest|vitest|jest|mocha|ava|rspec|bats|tox|nox|phpunit|build|lint|oxlint|eslint|biome|ruff|flake8|pylint|mypy|pyright|typecheck|tsc|tsgo|doctor|verify|smoke|check(?::[\w-]+)?|clippy|vet|check-repo|validate|py_compile|compileall|shellcheck|actionlint)\b|--check\b|\bsh\s+-n\b/i.test(raw);
}

/**
 * Analyze a (possibly compound) shell command in execution order so `edit && npm test`
 * recognizes the post-edit verification pass while `npm test && edit` stays unverified.
 */
export function analyzeShellCommand(command) {
  const segments = splitShellCommands(command);
  let sawMutation = false;
  let sawVerification = false;
  let verifiedAtEnd = false;
  for (const { text, nextOp } of segments) {
    if (!text.trim()) continue;
    const segMut = isMutationCommand(text);
    const segVer = isVerificationCommand(text);
    if (segMut) {
      sawMutation = true;
      verifiedAtEnd = false;
    }
    if (segVer && !segMut && nextOp !== '||') {
      sawVerification = true;
      verifiedAtEnd = true;
    }
  }
  return { sawMutation, sawVerification, verifiedAtEnd };
}

/**
 * Inspect tracked working-tree/index code changes in `cwd` (when `cwd` is an explicit git directory).
 * Ignores untracked temp/cache artifacts (`??`) and non-code files (`.md`, `.log`, `.claude/`, etc.).
 * Returns `{ files, fingerprint }` inside a git repo, or `null` when `cwd` is unset or not a git repo.
 */
export function gitDirtyCodeState(cwd) {
  if (typeof cwd !== 'string' || !cwd.trim()) return null;
  try {
    const out = execFileSync('git', ['-C', cwd, 'status', '--porcelain=v1', '--untracked-files=no', '-z'], {
      encoding: 'utf8',
      timeout: 3000,
      stdio: ['ignore', 'pipe', 'ignore']
    });
    const tokens = out.split('\0');
    const entries = [];
    for (let i = 0; i < tokens.length; i += 1) {
      const token = tokens[i];
      if (!token || token.length < 4) continue;
      const status = token.slice(0, 2);
      const file = token.slice(3);
      if (status.includes('R') || status.includes('C')) i += 1;
      if (status === '??' || status === '!!') continue;
      if (!isCodeFilePath(file)) continue;
      entries.push({ status, file });
    }
    if (entries.length === 0) return { files: [], fingerprint: 'clean' };
    entries.sort((a, b) => a.file.localeCompare(b.file));
    const files = entries.map((e) => e.file);
    let diffText = '';
    try {
      diffText = execFileSync('git', ['-C', cwd, 'diff', 'HEAD', '--', ...files], {
        encoding: 'utf8',
        timeout: 3000,
        maxBuffer: 16 * 1024 * 1024,
        stdio: ['ignore', 'pipe', 'ignore']
      });
    } catch {
      diffText = entries.map((e) => `${e.status}:${e.file}`).join('\n');
    }
    const fingerprint = createHash('sha256')
      .update(entries.map((e) => `${e.status}:${e.file}`).join('\n'))
      .update('\0')
      .update(diffText)
      .digest('hex')
      .slice(0, 16);
    return { files, fingerprint };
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
