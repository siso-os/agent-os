import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { join, resolve } from 'node:path';
import {
  commandGuard,
  jsonDepthGuard,
  limits,
  parseBoundedJson,
  rateWindowGuard,
  runSelfcheck,
  spendCapGuard,
  toolCallGuard,
} from './index.ts';

const repo = resolve(import.meta.dirname, '../../..');
const cli = join(import.meta.dirname, 'cli.ts');
const agentOsCli = join(repo, 'bin/agent-os');
const fleetCli = join(repo, 'fleet/bin/siso-policy-cages');

function runCli(args: string[], input?: string | Buffer) {
  return spawnSync(process.execPath, [cli, ...args], {
    input,
    encoding: 'utf8',
  });
}

test('jsonDepthGuard: planted 5,000-level nesting refuses before JSON.parse without recursion', () => {
  const deepArrays = '['.repeat(5000) + ']'.repeat(5000);
  const res = jsonDepthGuard(deepArrays);
  assert.deepEqual(res, { allow: false, reason: 'depth' });

  const deepObjects = '{"a":'.repeat(5000) + '1' + '}'.repeat(5000);
  assert.deepEqual(jsonDepthGuard(deepObjects), { allow: false, reason: 'depth' });

  const cliRun = runCli(['jsonDepthGuard'], deepArrays);
  assert.equal(cliRun.status, 2);
  assert.deepEqual(JSON.parse(cliRun.stdout), { allow: false, reason: 'depth' });
});

test('jsonDepthGuard: rejects oversized bytes, too many keys, duplicate keys, and unsafe integers', () => {
  assert.deepEqual(jsonDepthGuard(Buffer.alloc(limits.maxBytes + 1, 0x20)), { allow: false, reason: 'bytes' });
  assert.deepEqual(jsonDepthGuard('{"a":1}', { maxBytes: 4, maxDepth: 8, maxKeys: 8 }), { allow: false, reason: 'bytes' });
  assert.deepEqual(jsonDepthGuard('{"a":1,"b":2,"c":3}', { maxBytes: 100, maxDepth: 8, maxKeys: 2 }), { allow: false, reason: 'keys' });

  // Duplicate keys fail closed as malformed
  const dup = jsonDepthGuard('{"allow":true,"allow":false}');
  assert.equal(dup.allow, false);
  assert.equal(dup.malformed, true);

  // Number past MAX_SAFE_INTEGER fails closed
  const big = jsonDepthGuard('{"n":9007199254740992}');
  assert.equal(big.allow, false);
  assert.equal(big.malformed, true);

  // Valid JSON within limits passes, including quoted braces/colons inside strings
  assert.deepEqual(jsonDepthGuard('{"text":"{{{{[[[[: : :","ok":true,"n":9007199254740991}'), { allow: true });

  // Invalid UTF-8 bytes rejected as malformed
  const badUtf8 = jsonDepthGuard(Buffer.from([0x22, 0xff, 0xfe, 0x22]));
  assert.equal(badUtf8.allow, false);
  assert.equal(badUtf8.malformed, true);

  // Malformed JSON via CLI returns exit code 1
  const badCli = runCli(['jsonDepthGuard', '{broken']);
  assert.equal(badCli.status, 1);
  assert.equal(JSON.parse(badCli.stdout).malformed, true);
});

test('spendCapGuard: micro-unit integer arithmetic refuses overflow, cap breach, floats, and >MAX_SAFE_INTEGER', () => {
  assert.deepEqual(spendCapGuard({ spent: 250_000, amount: 750_000, cap: 1_000_000 }), {
    allow: true,
    spent: 1_000_000,
  });

  // Cap exceeded -> refuse (exit 2)
  assert.deepEqual(spendCapGuard({ spent: 900_000, amount: 100_001, cap: 1_000_000 }), {
    allow: false,
    reason: 'budget',
  });
  const overCli = runCli(['spendCapGuard', JSON.stringify({ spent: 900_000, amount: 100_001, cap: 1_000_000 })]);
  assert.equal(overCli.status, 2);
  assert.equal(JSON.parse(overCli.stdout).reason, 'budget');

  // Integer overflow past MAX_SAFE_INTEGER -> refuse (exit 2)
  const overflow = spendCapGuard({
    spent: Number.MAX_SAFE_INTEGER,
    amount: 1,
    cap: Number.MAX_SAFE_INTEGER,
  });
  assert.deepEqual(overflow, { allow: false, reason: 'overflow' });
  const overflowCli = runCli([
    'spendCapGuard',
    JSON.stringify({ spent: Number.MAX_SAFE_INTEGER, amount: 1, cap: Number.MAX_SAFE_INTEGER }),
  ]);
  assert.equal(overflowCli.status, 2);
  assert.equal(JSON.parse(overflowCli.stdout).reason, 'overflow');

  // Planted attack: raw JSON number past MAX_SAFE_INTEGER -> malformed (exit 1)
  const pastMaxCli = runCli(['spendCapGuard', '{"spent":0,"amount":9007199254740992,"cap":9007199254740991}']);
  assert.equal(pastMaxCli.status, 1);
  assert.equal(JSON.parse(pastMaxCli.stdout).malformed, true);
  assert.equal(spendCapGuard({ spent: 0, amount: 9007199254740992, cap: 10 }).malformed, true);

  // Floating point rejected both in JS and in raw JSON (including 1.0 and scientific notation)
  assert.equal(spendCapGuard({ spent: 0, amount: 0.5, cap: 10 }).malformed, true);
  assert.equal(spendCapGuard({ spent: -1, amount: 1, cap: 10 }).malformed, true);
  assert.equal(runCli(['spendCapGuard', '{"spent":0,"amount":1.0,"cap":10}']).status, 1);
  assert.equal(runCli(['spendCapGuard', '{"spent":0,"amount":1e3,"cap":10000}']).status, 1);
});

test('toolCallGuard: allows valid calls and refuses forbidden tools, path escapes, secrets, and bad hosts', () => {
  const base = {
    tool: 'read_file',
    args: { path: 'src/index.ts', maxLines: 50 },
    allow: ['read_file', 'fetch_doc'],
    deny: ['shell_exec'],
    paths: ['src', 'docs'],
    hosts: ['docs.example.com'],
  };
  assert.deepEqual(toolCallGuard(base), { allow: true });
  assert.equal(runCli(['toolCallGuard', JSON.stringify(base)]).status, 0);

  // Float argument in toolCallGuard still works via CLI
  const withFloat = runCli([
    'toolCallGuard',
    JSON.stringify({ ...base, args: { path: 'src/index.ts', threshold: 0.75 } }),
  ]);
  assert.equal(withFloat.status, 0);

  // Planted attack: forbidden tool (unlisted or explicitly denied even if also listed)
  assert.deepEqual(toolCallGuard({ ...base, tool: 'shell_exec' }), { allow: false, reason: 'tool' });
  assert.deepEqual(
    toolCallGuard({ ...base, tool: 'shell_exec', allow: ['read_file', 'shell_exec'], deny: ['shell_exec'] }),
    { allow: false, reason: 'tool' },
  );
  const badToolCli = runCli(['toolCallGuard', JSON.stringify({ ...base, tool: 'rm_rf' })]);
  assert.equal(badToolCli.status, 2);
  assert.equal(JSON.parse(badToolCli.stdout).reason, 'tool');

  // Planted attack: ../ traversal, encoded traversal, absolute path, sibling prefix, .git
  for (const badPath of [
    '../secrets.txt',
    'src/../../etc/passwd',
    'src/%2e%2e/secrets.txt',
    'src\\..\\secrets.txt',
    '/etc/passwd',
    '~/notes.txt',
    'src-other/file.ts',
    'other/file.ts',
    'src/.git/config',
  ]) {
    assert.deepEqual(
      toolCallGuard({ ...base, args: { path: badPath } }),
      { allow: false, reason: 'path' },
      `expected path refusal for ${badPath}`,
    );
  }
  const traversalCli = runCli(['toolCallGuard', JSON.stringify({ ...base, args: { path: '../escape.txt' } })]);
  assert.equal(traversalCli.status, 2);
  assert.equal(JSON.parse(traversalCli.stdout).reason, 'path');

  // Planted attack: outgoing secrets in values or sensitive keys (built from pieces to stay clean)
  const fakeToken = ['ghp', 'demo1234567890'].join('_');
  const fakeBearer = ['Bearer', 'demo-token-value'].join(' ');
  const fakeKeyHeader = ['-----BEGIN', 'RSA', 'PRIVATE KEY-----'].join(' ');
  for (const args of [
    { note: fakeToken },
    { header: fakeBearer },
    { nested: { body: fakeKeyHeader } },
    { items: ['ok', 'password=demo'] },
    { api_key: 'anything' },
    { authorization: 'anything' },
  ]) {
    assert.deepEqual(toolCallGuard({ ...base, args }), { allow: false, reason: 'secret' });
  }

  // Host and URL checks
  assert.deepEqual(
    toolCallGuard({ ...base, tool: 'fetch_doc', args: { url: 'https://docs.example.com/guide' } }),
    { allow: true },
  );
  for (const badUrl of [
    'http://docs.example.com/guide',
    'https://evil.example.org/guide',
    'https://user:pass@docs.example.com/guide',
    'https://docs.example.com:8443/guide',
  ]) {
    assert.deepEqual(
      toolCallGuard({ ...base, tool: 'fetch_doc', args: { url: badUrl } }),
      { allow: false, reason: 'host' },
      `expected host refusal for ${badUrl}`,
    );
  }
});

test('rateWindowGuard: planted burst refuses past limit and resets once window elapses', () => {
  let events: number[] = [];
  const windowMs = 1_000;
  const limit = 3;

  // 3 rapid calls within the window succeed
  for (let i = 0; i < limit; i++) {
    const res = rateWindowGuard({ nowMs: 10_000 + i * 10, windowMs, limit, events });
    assert.equal(res.allow, true);
    events = res.events;
  }
  assert.deepEqual(events, [10_000, 10_010, 10_020]);

  // 4th call in the burst is refused (exit 2)
  const burst = rateWindowGuard({ nowMs: 10_030, windowMs, limit, events });
  assert.deepEqual(burst, { allow: false, reason: 'rate' });
  const burstCli = runCli([
    'rateWindowGuard',
    JSON.stringify({ nowMs: 10_030, windowMs, limit, events }),
  ]);
  assert.equal(burstCli.status, 2);
  assert.equal(JSON.parse(burstCli.stdout).reason, 'rate');

  // At t = 11_000, the 10_000 event has expired (11_000 - 10_000 === 1_000) -> allowed again
  const recovered = rateWindowGuard({ nowMs: 11_000, windowMs, limit, events });
  assert.deepEqual(recovered, { allow: true, events: [10_010, 10_020, 11_000] });

  // Unsorted or future timestamps fail closed as malformed
  assert.equal(rateWindowGuard({ nowMs: 10_000, windowMs, limit, events: [5_000, 4_000] }).malformed, true);
  assert.equal(rateWindowGuard({ nowMs: 10_000, windowMs, limit, events: [10_001] }).malformed, true);
  assert.equal(rateWindowGuard({ nowMs: 10_000, windowMs: 0, limit, events: [] }).malformed, true);
});

test('parseBoundedJson and CLI help / invalid invocation contracts', () => {
  const parsed = parseBoundedJson('{"ok":true}');
  assert.deepEqual(parsed, { allow: true, value: { ok: true } });

  const help = spawnSync(agentOsCli, ['policy-cages', '--help'], { encoding: 'utf8' });
  assert.equal(help.status, 0, help.stderr);
  assert.match(help.stdout, /usage: policy-cages/);

  const unknown = runCli(['noSuchGuard', '{}']);
  assert.equal(unknown.status, 1);
  assert.equal(JSON.parse(unknown.stdout).malformed, true);
});

test('planted-escape regression: commandGuard and toolCallGuard deny unauthorized path and command escapes fail-closed', () => {
  const baseCmd = {
    command: 'pytest tests/unit.py',
    allow: ['pytest', 'node'],
    deny: ['sudo'],
    paths: ['tests', 'src'],
  };
  assert.deepEqual(commandGuard(baseCmd), { allow: true, executable: 'pytest', argv: ['pytest', 'tests/unit.py'] });
  assert.equal(spawnSync(fleetCli, ['commandGuard', JSON.stringify(baseCmd)], { encoding: 'utf8' }).status, 0);

  // Planted command escapes: chaining, pipes, subshells, redirects, newlines, shell binaries, denied binaries
  for (const escapedCmd of [
    'pytest tests/unit.py && rm -rf /',
    'pytest tests/unit.py; id',
    'pytest tests/unit.py | sh',
    'pytest $(cat /etc/passwd)',
    'pytest `id`',
    'pytest tests/unit.py > /tmp/pwn',
    'pytest tests/unit.py\nrm -rf /',
    '/bin/sh -c id',
    'sh -c "cat /etc/passwd"',
    'sudo pytest tests/unit.py',
    'curl https://evil.example.org',
  ]) {
    const res = commandGuard({ ...baseCmd, command: escapedCmd });
    assert.equal(res.allow, false, `expected command escape refusal for ${escapedCmd}`);
    assert.equal(res.reason, 'command', `expected reason=command for ${escapedCmd}`);
  }

  // Planted path escapes inside allowed command arguments
  for (const escapedPathCmd of [
    'pytest ../../etc/passwd',
    'pytest tests/%2e%2e/secrets.txt',
    'pytest /etc/passwd',
    'pytest ~/.ssh/id_rsa',
    'pytest .git/config',
    'pytest .env',
    'pytest other/outside.py',
  ]) {
    const res = commandGuard({ ...baseCmd, command: escapedPathCmd });
    assert.equal(res.allow, false, `expected path escape refusal for ${escapedPathCmd}`);
    assert.equal(res.reason, 'path', `expected reason=path for ${escapedPathCmd}`);
    const cliRes = spawnSync(agentOsCli, ['policy-cages', 'commandGuard', JSON.stringify({ ...baseCmd, command: escapedPathCmd })], {
      encoding: 'utf8',
    });
    assert.equal(cliRes.status, 2, `CLI must fail closed (exit 2) on ${escapedPathCmd}`);
    assert.equal(JSON.parse(cliRes.stdout).reason, 'path');
  }

  // Planted escape through toolCallGuard command arg
  const toolEscape = toolCallGuard({
    tool: 'run_command',
    args: { command: 'pytest tests/unit.py && cat ../secret.txt' },
    allow: ['run_command'],
    commands: ['pytest'],
    paths: ['tests'],
  });
  assert.deepEqual(toolEscape, { allow: false, reason: 'command' });

  // Built-in selfcheck passes both in-process and via both CLI entrypoints
  const selfRes = runSelfcheck();
  assert.equal(selfRes.allow, true);
  if (selfRes.allow) {
    assert.equal(selfRes.ok, true);
    assert.ok(selfRes.passed >= 10 && selfRes.passed === selfRes.total);
  }
  for (const [bin, args] of [
    [agentOsCli, ['policy-cages', 'selfcheck']],
    [fleetCli, ['selfcheck']],
  ] as const) {
    const run = spawnSync(bin, args, { encoding: 'utf8' });
    assert.equal(run.status, 0, run.stderr);
    const body = JSON.parse(run.stdout);
    assert.equal(body.allow, true);
    assert.equal(body.ok, true);
  }
});
