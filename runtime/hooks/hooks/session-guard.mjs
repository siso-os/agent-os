#!/usr/bin/env node
// PreToolUse: enforces thread-item (<= 2000 items) and context-size (280k / 340k tokens, env-configurable) ceilings
// with an actionable auto-relay handoff directive instead of passive advice that lets threads bloat to 30,000+ items.
// Most calls cost two reads of the transcript, 64 KB each at most, however long it is. Fails open on missing/broken input; SISO_SESSION_GUARD=0 turns it off.
import { execFileSync } from 'node:child_process';
import { closeSync, openSync, readFileSync, readSync, realpathSync, statSync } from 'node:fs';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';
import { additionalContext, readPayload, safeId, stateRoot, writeJsonAtomic } from './lib/common.mjs';
import { readLatestUsage } from './token-budget.mjs';

export const DEFAULT_WARN_TOKENS = 280_000;
export const DEFAULT_HARD_TOKENS = 340_000;
export const DEFAULT_MAX_ITEMS = 2000;
const READ_BYTES = 65_536;
export const DEFAULT_RELAY_COMMAND = 'siso-chain relay-pack';
export const LINES = [DEFAULT_WARN_TOKENS, DEFAULT_HARD_TOKENS];   // HIGH_CTX and VERY_HIGH_CTX in tools/control_plane/session_guard.py

function positiveInt(raw, fallback) {
  const n = Number.parseInt(String(raw ?? ''), 10);
  return Number.isFinite(n) && n > 0 ? n : fallback;
}

export function resolveCeilings(env = process.env) {
  const warnTokens = positiveInt(env.SISO_SESSION_MAX_TOKENS, DEFAULT_WARN_TOKENS);
  const defaultHard = warnTokens === DEFAULT_WARN_TOKENS ? DEFAULT_HARD_TOKENS : Math.max(warnTokens + 1, Math.round(warnTokens * 1.2));
  const hardTokens = Math.max(warnTokens, positiveInt(env.SISO_SESSION_HARD_TOKENS, defaultHard));
  const maxItems = positiveInt(env.SISO_SESSION_MAX_ITEMS, DEFAULT_MAX_ITEMS);
  return { warnTokens, hardTokens, maxItems, lines: [warnTokens, hardTokens] };
}

/**
 * Lines in the transcript, reading at most 64 KB a call. The count and the byte it reached are kept in `stateFile`, so
 * each call reads only what was added. A transcript that is already long is caught up over the next calls: until then
 * the count is low, never high, and the token lines still guard the chat.
 */
export function countTranscriptItems(transcriptPath, stateFile) {
  if (!transcriptPath) return 0;
  let fd;
  try {
    const { size, ino } = statSync(transcriptPath);
    if (size === 0) return 0;
    let at = { ino, offset: 0, count: 0, open: false };
    try {
      const kept = JSON.parse(readFileSync(stateFile, 'utf8'));
      if (kept.ino === ino && kept.offset <= size && Number.isSafeInteger(kept.count)) at = kept;
    } catch { /* first look */ }
    const length = Math.min(size - at.offset, READ_BYTES);
    if (length > 0) {
      fd = openSync(transcriptPath, 'r');
      const chunk = Buffer.allocUnsafe(length);
      const read = readSync(fd, chunk, 0, length, at.offset);
      for (let i = 0; i < read; i += 1) {
        const b = chunk[i];
        if (b === 10) {
          if (at.open) at.count += 1;
          at.open = false;
        } else if (b !== 13 && b !== 32 && b !== 9) {
          at.open = true;
        }
      }
      at.offset += read;
      if (stateFile) writeJsonAtomic(stateFile, at);
    }
    return at.count + (at.open ? 1 : 0);
  } catch {
    return 0;
  } finally {
    if (fd !== undefined) closeSync(fd);
  }
}

function readThreadItemCount(input, stateFile) {
  const explicit = input?.thread_items ?? input?.item_count ?? input?.turn_items;
  if (Number.isFinite(Number(explicit)) && Number(explicit) >= 0) return Math.trunc(Number(explicit));
  return countTranscriptItems(input?.transcript_path, stateFile);
}

function askGuardBinary(used, items, env) {
  const explicitBin = env.SISO_SESSION_GUARD_BIN;
  const guard = explicitBin || join(homedir(), '.local/bin/siso-session-guard');
  try {
    const said = execFileSync(guard, ['decide', '--ctx', String(used), '--turns', String(items), '--json'],
      { encoding: 'utf8', timeout: 2000, stdio: ['ignore', 'pipe', 'ignore'] });
    return { ok: true, data: JSON.parse(said) };
  } catch (error) {
    if (error?.stdout) {
      try { return { ok: true, data: JSON.parse(error.stdout) }; } catch { /* fall through */ }
    }
    return { ok: false, explicitOverride: Boolean(explicitBin) };
  }
}

export function advise(input, env = process.env) {
  if (env.SISO_SESSION_GUARD === '0' || !input?.session_id || input.agent_id) return null;
  const hasExplicitItems = Number.isFinite(Number(input.thread_items ?? input.item_count ?? input.turn_items));
  if (!input.transcript_path && !hasExplicitItems) return null;

  const { warnTokens, hardTokens, maxItems, lines } = resolveCeilings(env);
  const used = input.transcript_path
    ? (readLatestUsage(input.transcript_path)?.used ?? 0)
    : Math.max(0, Number(input.context_tokens) || 0);
  const baseState = env.SISO_STATE_HOME || stateRoot();
  const file = join(baseState, 'session-guard', `${safeId(input.session_id)}.json`);
  const items = readThreadItemCount(input, file.replace(/\.json$/, '.items.json'));
  const tokenLevel = lines.filter((line) => used >= line).length;
  const itemBreached = items > maxItems;
  const level = itemBreached ? 2 : tokenLevel;

  let prev = { level: 0, itemBreached: false };
  try {
    const parsed = JSON.parse(readFileSync(file, 'utf8'));
    prev = { level: Number(parsed?.level) || 0, itemBreached: Boolean(parsed?.itemBreached) };
  } catch { /* nothing said yet */ }

  if (level === 0) {
    if (prev.level > 0 || prev.itemBreached) writeJsonAtomic(file, { level: 0, itemBreached: false });
    return null;
  }
  if (level < prev.level && !itemBreached) {   // compacted or cleared: the lines count again
    writeJsonAtomic(file, { level, itemBreached: false });
    return null;
  }
  if (level === prev.level && (!itemBreached || prev.itemBreached)) return null;

  writeJsonAtomic(file, { level, itemBreached });   // before asking, so a guard that is missing or slow is asked once

  const guardRes = askGuardBinary(used, items, env);
  const customTokenCeiling = warnTokens !== DEFAULT_WARN_TOKENS || hardTokens !== DEFAULT_HARD_TOKENS;
  let action;
  let command;
  if (guardRes.ok && guardRes.data) {
    const fallbackAction = level >= 2 ? 'relay_now' : 'defer_to_seam';
    if (itemBreached) {
      action = 'relay_now';
      command = guardRes.data.command || DEFAULT_RELAY_COMMAND;
    } else if (customTokenCeiling && !guardRes.data.command) {
      action = fallbackAction;
      command = DEFAULT_RELAY_COMMAND;
    } else {
      action = guardRes.data.action || fallbackAction;
      command = guardRes.data.command || null;
    }
  } else if (itemBreached) {
    action = 'relay_now';
    command = DEFAULT_RELAY_COMMAND;
  } else if (guardRes.explicitOverride) {
    return null;
  } else {
    action = level >= 2 ? 'relay_now' : 'defer_to_seam';
    command = DEFAULT_RELAY_COMMAND;
  }
  if (!command) return null;

  const tokK = Math.round(used / 1000);
  const warnK = Math.round(warnTokens / 1000);
  const hardK = Math.round(hardTokens / 1000);
  const metric = itemBreached && tokenLevel > 0
    ? `this thread reached ${items} items (ceiling ${maxItems}) and carries ${tokK}k tokens (ceiling ${warnK}k)`
    : itemBreached
      ? `this thread reached ${items} items (ceiling ${maxItems})`
      : `this chat carries ${tokK}k tokens, and every call reads them all again`;

  if (action === 'relay_now') {
    return `siso-session-guard [AUTO-RELAY REQUIRED]: ${metric}. Finish the step you are on, then immediately hand over to a fresh session with \`${command} --goal "<the goal>"\` — do not /compact or add more turns past the ${maxItems}-item / ${hardK}k-token ceiling.`;
  }
  return `siso-session-guard [AUTO-RELAY HANDOFF]: ${metric}. At the next natural break, pack state and hand over to a fresh session with \`${command} --goal "<the goal>"\` before hitting ${maxItems} items or ${hardK}k tokens.`;
}

const isEntry = process.argv[1] && import.meta.url === pathToFileURL(realpathSync(process.argv[1])).href;
if (isEntry) {
  try {
    const message = advise(await readPayload());
    if (message) additionalContext('PreToolUse', message);
  } catch { /* fail open: silence */ }
}
