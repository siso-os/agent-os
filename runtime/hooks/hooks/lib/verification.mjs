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

export function isCodeMutationPayload(payload) {
  const input = payload?.tool_input || payload?.toolInput || payload?.input || payload?.arguments;
  const path = typeof input === 'object' && input ? String(input.file_path || input.path || input.notebook_path || '') : '';
  if (!path) return true;
  if (path.startsWith('/tmp/') || path.startsWith('/var/tmp/')) return false;
  return !NON_CODE_PATH.test(path);
}

export function isMutationCommand(command) {
  const raw = String(command || '');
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
  return /\b(tests?|unittest|pytest|vitest|jest|mocha|ava|build|lint|oxlint|eslint|biome|ruff|flake8|mypy|pyright|typecheck|tsc|tsgo|doctor|verify|smoke|check(?::[\w-]+)?|clippy|vet|check-repo|validate)\b|--check\b|\bsh\s+-n\b/i.test(String(command || ''));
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
