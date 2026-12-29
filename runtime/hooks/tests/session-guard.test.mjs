import test from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { homedir, tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { DEFAULT_MAX_ITEMS, LINES } from '../hooks/session-guard.mjs';

const HERE = dirname(fileURLToPath(import.meta.url));
const HOOK = join(HERE, '..', 'hooks', 'session-guard.mjs');
const TOOLS = process.env.SISO_TOOLS_DIR || join(homedir(), '.local/bin');

function chat(t) {
  const dir = mkdtempSync(join(tmpdir(), 'session-guard-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const transcript_path = join(dir, 'chat.jsonl');
  return (used, { env = {}, extraLines = 0, ...input } = {}) => {
    const lines = [JSON.stringify({ type: 'assistant', message: { model: 'claude-opus-5-6', usage: { cache_read_input_tokens: used } } })];
    for (let i = 0; i < extraLines; i += 1) lines.push(JSON.stringify({ type: 'tool', seq: i }));
    writeFileSync(transcript_path, `${lines.join('\n')}\n`);
    const said = execFileSync(process.execPath, [HOOK], { encoding: 'utf8', input: JSON.stringify({ session_id: 's', transcript_path, ...input }),
      env: { ...process.env, SISO_STATE_HOME: dir, SISO_SESSION_GUARD: '', SISO_SESSION_GUARD_BIN: join(TOOLS, 'siso-session-guard'), ...env } });
    return said && JSON.parse(said).hookSpecificOutput;
  };
}

test('actionable auto-relay directive at each context line, and again after the chat was compacted', (t) => {
  const call = chat(t);
  assert.deepEqual(LINES, [100_000, 120_000]);
  assert.equal(DEFAULT_MAX_ITEMS, 500);
  assert.equal(call(99_000), '');
  const first = call(101_000);
  assert.equal(first.hookEventName, 'PreToolUse');
  assert.equal(first.permissionDecision, undefined);
  assert.match(first.additionalContext, /AUTO-RELAY HANDOFF.*carries 101k tokens.*At the next natural break.*siso-chain relay-pack --goal/);
  assert.doesNotMatch(first.additionalContext, /Advice only/);
  assert.equal(call(110_000), '');
  const hard = call(125_000);
  assert.match(hard.additionalContext, /AUTO-RELAY REQUIRED.*Finish the step you are on.*siso-chain relay-pack --goal/);
  assert.equal(call(190_000), '');
  assert.equal(call(30_000), '');
  assert.match(call(100_000).additionalContext, /carries 100k/);
});

test('thread-item ceiling (<= 500 items, env configurable) enforces AUTO-RELAY REQUIRED before bloat', (t) => {
  const call = chat(t);
  // 500 items total is within ceiling
  assert.equal(call(20_000, { extraLines: 499 }), '');
  // 501 items breaches default 500-item ceiling even at low token count
  const breached = call(20_000, { extraLines: 500, env: { SISO_SESSION_GUARD_BIN: '/nonexistent' } });
  assert.equal(breached.hookEventName, 'PreToolUse');
  assert.match(breached.additionalContext, /AUTO-RELAY REQUIRED.*501 items \(ceiling 500\).*siso-chain relay-pack --goal/);
  // Custom env ceilings work for both item count and token thresholds
  const custom = chat(t);
  assert.equal(custom(45_000, { env: { SISO_SESSION_MAX_TOKENS: '50000', SISO_SESSION_MAX_ITEMS: '10' } }), '');
  const customTok = custom(55_000, { env: { SISO_SESSION_MAX_TOKENS: '50000', SISO_SESSION_MAX_ITEMS: '10' } });
  assert.match(customTok.additionalContext, /AUTO-RELAY HANDOFF.*carries 55k tokens/);
  const customItems = custom(55_000, { thread_items: 11, env: { SISO_SESSION_MAX_TOKENS: '50000', SISO_SESSION_MAX_ITEMS: '10' } });
  assert.match(customItems.additionalContext, /AUTO-RELAY REQUIRED.*11 items \(ceiling 10\)/);
});

test('silent when switched off, in a helper, and when anything is missing or broken', (t) => {
  const call = chat(t);
  assert.equal(call(150_000, { env: { SISO_SESSION_GUARD: '0' } }), '');
  assert.equal(call(150_000, { agent_id: 'a1' }), '');
  assert.equal(call(150_000, { transcript_path: '/nonexistent' }), '');
  assert.equal(call(150_000, { env: { SISO_SESSION_GUARD_BIN: '/nonexistent' } }), '');
  assert.equal(execFileSync(process.execPath, [HOOK], { input: '{broken', encoding: 'utf8' }), '');
});

