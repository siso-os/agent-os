import test from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { appendFileSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { homedir, tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { countTranscriptItems, DEFAULT_MAX_ITEMS, LINES } from '../hooks/session-guard.mjs';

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
  assert.deepEqual(LINES, [280_000, 340_000]);
  assert.equal(DEFAULT_MAX_ITEMS, 2000);
  assert.equal(call(279_000), '');
  const first = call(281_000);
  assert.equal(first.hookEventName, 'PreToolUse');
  assert.equal(first.permissionDecision, undefined);
  assert.match(first.additionalContext, /AUTO-RELAY HANDOFF.*carries 281k tokens.*At the next natural break.*siso-chain relay-pack --goal/);
  assert.doesNotMatch(first.additionalContext, /Advice only/);
  assert.equal(call(310_000), '');
  const hard = call(345_000);
  assert.match(hard.additionalContext, /AUTO-RELAY REQUIRED.*Finish the step you are on.*siso-chain relay-pack --goal/);
  assert.equal(call(410_000), '');
  assert.equal(call(30_000), '');
  assert.match(call(280_000).additionalContext, /carries 280k/);
});

test('thread-item ceiling (<= 2000 items, env configurable) enforces AUTO-RELAY REQUIRED before bloat', (t) => {
  const call = chat(t);
  // 2000 items total is within ceiling
  assert.equal(call(20_000, { thread_items: 2000 }), '');
  // 2001 items breaches default 2000-item ceiling even at low token count
  const breached = call(20_000, { thread_items: 2001, env: { SISO_SESSION_GUARD_BIN: '/nonexistent' } });
  assert.equal(breached.hookEventName, 'PreToolUse');
  assert.match(breached.additionalContext, /AUTO-RELAY REQUIRED.*2001 items \(ceiling 2000\).*siso-chain relay-pack --goal/);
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
  assert.equal(call(360_000, { env: { SISO_SESSION_GUARD: '0' } }), '');
  assert.equal(call(360_000, { agent_id: 'a1' }), '');
  assert.equal(call(360_000, { transcript_path: '/nonexistent' }), '');
  assert.equal(call(360_000, { env: { SISO_SESSION_GUARD_BIN: '/nonexistent' } }), '');
  assert.equal(execFileSync(process.execPath, [HOOK], { input: '{broken', encoding: 'utf8' }), '');
});

test('a long transcript costs at most 64 KB a call, is caught up exactly, and is never over-counted', (t) => {
  const dir = mkdtempSync(join(tmpdir(), 'session-guard-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const [path, state] = [join(dir, 'chat.jsonl'), join(dir, 'state', 's.items.json')];
  const read = () => { try { return JSON.parse(readFileSync(state, 'utf8')).offset; } catch { return 0; } };
  const line = `${JSON.stringify({ type: 'tool', text: 'x'.repeat(1000) })}\n`;
  writeFileSync(path, line.repeat(1000));
  let calls = 0;
  for (let last = 0, before = 0; last < 1000; calls += 1) {
    last = countTranscriptItems(path, state);
    assert.ok(last <= 1000);
    assert.ok(read() - before <= 65_536 && read() > before);
    before = read();
  }
  assert.equal(calls, Math.ceil((line.length * 1000) / 65_536));
  const caughtUp = read();
  assert.equal(countTranscriptItems(path, state), 1000);
  assert.equal(read(), caughtUp);
  appendFileSync(path, `${line}{"half":`);
  assert.equal(countTranscriptItems(path, state), 1002);
  appendFileSync(path, '1}\n\n');
  assert.equal(countTranscriptItems(path, state), 1002);
  writeFileSync(path, line);   // rewritten shorter: start again
  assert.equal(countTranscriptItems(path, state), 1);
});
