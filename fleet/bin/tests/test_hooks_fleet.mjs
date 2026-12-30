// Fleet integration tests for canonical runtime/hooks against fleet/tools/control_plane/route.py and fleet/proofs/merge-core.
import test from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { cpSync, mkdtempSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { mark, verdict } from '../../../runtime/hooks/hooks/lib/merge-verdict.mjs';

const HERE = dirname(fileURLToPath(import.meta.url));
const FLEET_ROOT = resolve(HERE, '..', '..');
const HOOKS_ROOT = resolve(FLEET_ROOT, '..', 'runtime', 'hooks');

const FLEET = {
  claudeAgent: ['claude-opus-5-5', 'claude-sonnet-5-5', 'claude-fable-5-2', 'claude-haiku-5-5', 'claude-minimax-m3[1m]', 'claude-gpt-5-6-sol-low[1m]', 'claude-gpt-5-6-sol-max[1m]', 'claude-gpt-5-6-terra-high', 'claude-gpt-5-6-luna-medium'],
  claudeTwo: ['claude-opus-5-5', 'claude-sonnet-5-5', 'claude-fable-5-2', 'claude-haiku-5-5'],
  sisoHubClaude: ['claude-opus-5-5', 'claude-sonnet-5-5', 'claude-fable-5-2', 'claude-haiku-5-5'],
  claudeThree: ['claude-opus-5-5', 'claude-sonnet-5-5', 'claude-fable-5-2', 'claude-haiku-5-5'],
  codex: ['gpt-6.3-astra', 'gpt-6.2-sol', 'gpt-6.2-astra', 'gpt-6.1-terra', 'gpt-6.1-sol', 'gpt-6-astra', 'gpt-6-luna'],
  sisoHubCodex: ['gpt-6.2-sol', 'gpt-6.2-astra', 'gpt-6.1-terra', 'gpt-6.1-sol', 'gpt-6-astra', 'gpt-6-luna'],
  antigravity: ['gemini-4-neon', 'gemini-4-carbon', 'gemini-4-hydrogen', 'gemini-pro-orchestrator-neon', 'claude-opus-5-5', 'claude-sonnet-5-5'],
};

function runModelGuard(payload) {
  return spawnSync(process.execPath, [join(HOOKS_ROOT, 'hooks', 'model-guard.mjs')], {
    input: JSON.stringify(payload),
    encoding: 'utf8',
    env: {
      ...process.env,
      SISO_MODEL_RULE_TOOLS: join(FLEET_ROOT, 'tools'),
      T3CODE_THREAD_ID: '',
      ANTIGRAVITY_CONVERSATION_ID: '',
      T3CODE_HOME: join(tmpdir(), 'no-t3-here'),
    },
  });
}

test('model-guard in an installed kit, with no other copy of the rule on the machine, refuses Sol and passes Sonnet 5.6', () => {
  const kit = mkdtempSync(join(tmpdir(), 'guard-kit-')), HOME = mkdtempSync(join(tmpdir(), 'guard-home-'));
  cpSync(join(HOOKS_ROOT, 'hooks'), join(kit, 'hooks', 'hooks'), { recursive: true });
  cpSync(join(FLEET_ROOT, 'tools'), join(kit, 'fleet', 'tools'), { recursive: true });
  const ask = (model) => spawnSync(process.execPath, [join(kit, 'hooks', 'hooks', 'model-guard.mjs')], { encoding: 'utf8',
    input: JSON.stringify({ tool_name: 'mcp__t3-code__delegate_task', tool_input: { task: 'x', target: { model } } }),
    env: { PATH: process.env.PATH, HOME, TMPDIR: tmpdir(), SISO_OVERLAY: '0' } }).stdout;
  assert.match(ask('gpt-6.2-sol'), /"deny".*Sol is not used, any version/);
  assert.equal(ask('claude-sonnet-5-6'), '');
});

test('model-guard enforces fleet/tools/control_plane/route.py on every fleet model id', () => {
  const OLD = /(^|[-.])sol([-.[]|$)|gpt-6\.2-astra|gpt-6-astra|terra|minimax|claude-gpt/;
  for (const [provider, models] of Object.entries(FLEET)) {
    for (const model of models) {
      const payload = { tool_name: 'mcp__t3-code__delegate_task', tool_input: { task: 'x', target: { providerInstanceId: provider, model } } };
      const res = runModelGuard(payload);
      assert.equal(res.status, 0, `${provider} ${model}: ${res.stderr}`);
      assert.equal(res.stdout.includes('"permissionDecision":"deny"'), OLD.test(model), `${provider} ${model}`);
    }
  }
  for (const alias of ['haiku', 'sonnet', 'opus']) {
    assert.equal(runModelGuard({ tool_name: 'Agent', tool_input: { subagent_type: 'general-purpose', model: alias } }).stdout, '', alias);
  }
});

test('merge-verdict matches the Rattle-proved binary digest and binary on Linux x64', () => {
  const PROVED = 'feca319fb7f35a389b4cb629308c0146eb4a48ab193c4927f7f420dc984c1483';
  const KEPT = join(FLEET_ROOT, 'proofs', 'merge-core', 'merge-linux-x64');
  const WORDS = ['go', 'failed', 'queue', 'wait'];
  const STATES = [undefined, 'in_progress', 'success', 'skipped', 'neutral', 'cancelled', 'a new word'];
  const REQUIRED = [undefined, [], ['a'], ['d'], ['a', 'b'], [['a', 'b']], ['a', ['b', 'c']], [['a', 'd'], 'c'], ['a', 'b', 'c']];
  const asked = STATES.flatMap((a) => STATES.flatMap((b) => STATES.flatMap((c) => {
    const checks = new Map([['a', a], ['b', b], ['c', c]].filter(([, state]) => state));
    return REQUIRED.flatMap((required) => [false, true].map((mayQueue) => ({ checks, required, mayQueue })));
  })));
  const said = asked.map(({ checks, required, mayQueue }) => WORDS.indexOf(verdict(checks, required, () => mayQueue).word));
  if (process.platform === 'linux' && process.arch === 'x64') {
    const bytes = ({ checks, required, mayQueue }) => {
      const all = [...checks.values()].map(mark);
      const needs = (required ?? [...checks.keys()]).map((need) => [need].flat());
      const answers = needs.flatMap((names, k) => names.map(() => k));
      const marks = needs.flat().map((name) => mark(checks.get(name)));
      return [all.length, ...all, answers.length, ...answers, ...marks, needs.length, required ? 1 : 0, mayQueue ? 1 : 0];
    };
    const { status, stdout } = spawnSync(KEPT, { input: Buffer.from(asked.flatMap(bytes)), timeout: 20_000 });
    assert.equal(status, 0);
    assert.deepEqual([...stdout].map((w) => WORDS[w]), said.map((w) => WORDS[w]));
  }
  assert.equal(createHash('sha256').update(Buffer.from(said)).digest('hex'), PROVED);
});
