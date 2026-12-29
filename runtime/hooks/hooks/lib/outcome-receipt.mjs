// Shared zero-secret, zero-prompt outcome receipt writer for runtime hooks.
// Appends one sanitized `siso.outcome-receipt/1` JSONL row per hook verdict to
// $SISO_OUTCOMES_DIR/receipts.jsonl (or $SISO_STATE_HOME/outcomes/receipts.jsonl /
// $XDG_STATE_HOME/siso/outcomes/receipts.jsonl). Always fails open if unwritable.
import { appendFileSync, mkdirSync } from 'node:fs';
import { homedir } from 'node:os';
import { basename, dirname, join } from 'node:path';
import { redactPrivacy } from './privacy.mjs';

export const SCHEMA = 'siso.outcome-receipt/1';
const VALID_VERDICTS = new Set(['pass', 'block', 'deny']);
const MAX_REASON_LEN = 200;

const SECRET_RULES = [
  [/-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)/g, '[REDACTED]'],
  [/\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{25,}|sk-(?:ant-|proj-|live-)?[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{16,}|AIza[0-9A-Za-z_-]{30,}|glpat-[A-Za-z0-9_-]{16,})\b/g, '[REDACTED]'],
  [/\beyJ[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{12,}\b/g, '[REDACTED]'],
  [/\b(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}/gi, 'Bearer [REDACTED]'],
  [/\b((?:api[_-]?key|secret|token|passw(?:or)?d|private[_-]?key|auth)[\w-]*\s*[:=]\s*)(?:["'])?([^\s"',;]{4,})(?:["'])?/gi, '$1[REDACTED]'],
  [/:\/\/([^/\s:@]+):([^/\s@]+)@/g, '://$1:[REDACTED]@'],
];

export function redactSecrets(value) {
  if (typeof value !== 'string' || !value) return '';
  let out = redactPrivacy(value);
  for (const [pattern, replacement] of SECRET_RULES) {
    out = out.replace(pattern, replacement);
  }
  return out;
}

export function sanitizeHookName(hook) {
  const clean = String(hook || 'unknown').trim().toLowerCase().replace(/[^a-z0-9._-]/g, '-').slice(0, 64);
  return clean || 'unknown';
}

export function sanitizeRepo(repoHint, cwd) {
  const raw = String(repoHint || '').trim();
  if (raw) {
    const remote = /(?:github\.com[:/]|git@[^:]+:)([\w.-]+\/[\w.-]+?)(?:\.git)?$/i.exec(raw);
    if (remote) return remote[1].toLowerCase().slice(0, 120);
    if (/^[\w.-]+\/[\w.-]+$/.test(raw)) return raw.toLowerCase().slice(0, 120);
    const cleaned = basename(raw.replace(/\/+$/, '')).replace(/[^A-Za-z0-9._-]/g, '_').slice(0, 80);
    if (cleaned && cleaned !== '.' && cleaned !== '..') return cleaned;
  }
  if (typeof cwd === 'string' && cwd.trim()) {
    const cleaned = basename(cwd.trim().replace(/\/+$/, '')).replace(/[^A-Za-z0-9._-]/g, '_').slice(0, 80);
    if (cleaned && cleaned !== '.' && cleaned !== '..') return cleaned;
  }
  return 'unknown';
}

export function sanitizeReason(reason) {
  if (typeof reason !== 'string' || !reason.trim()) return '';
  const collapsed = redactSecrets(reason).replace(/[\r\n\t]+/g, ' ').replace(/\s{2,}/g, ' ').trim();
  return collapsed.slice(0, MAX_REASON_LEN);
}

export function resolveOutcomesPath(env = process.env) {
  if (String(env.SISO_OUTCOMES_DISABLE || '').trim() === '1') return null;
  const explicit = String(env.SISO_OUTCOMES_DIR || '').trim();
  if (explicit) return join(explicit, 'receipts.jsonl');
  const stateHome = String(env.SISO_STATE_HOME || '').trim();
  if (stateHome) return join(stateHome, 'outcomes', 'receipts.jsonl');
  const xdg = String(env.XDG_STATE_HOME || '').trim();
  if (xdg) return join(xdg, 'siso', 'outcomes', 'receipts.jsonl');
  return join(homedir(), '.local', 'state', 'siso', 'outcomes', 'receipts.jsonl');
}

export function buildOutcomeReceipt({ hook, repo, cwd, verdict, reason = '', durationMs = 0, ts } = {}) {
  const normalizedVerdict = VALID_VERDICTS.has(verdict) ? verdict : 'block';
  const duration = Number.isFinite(Number(durationMs)) ? Math.max(0, Math.round(Number(durationMs))) : 0;
  return {
    schema: SCHEMA,
    ts: typeof ts === 'string' && ts ? ts : new Date().toISOString(),
    hook: sanitizeHookName(hook),
    repo: sanitizeRepo(repo, cwd),
    verdict: normalizedVerdict,
    reason: sanitizeReason(reason),
    duration_ms: duration,
  };
}

export function recordOutcomeReceipt(fields, env = process.env) {
  const target = resolveOutcomesPath(env);
  if (!target) return null;
  const row = buildOutcomeReceipt(fields);
  try {
    mkdirSync(dirname(target), { recursive: true });
    appendFileSync(target, `${JSON.stringify(row)}\n`, { mode: 0o600 });
    return row;
  } catch {
    return null;
  }
}
