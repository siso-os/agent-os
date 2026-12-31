// exec-signal: a chat a person reads never closes on a pull request ticker and never watches pull requests itself.
// The tickers below keep the shape of real closes, with the repos, numbers and names made up.
import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { spawnSync } from 'node:child_process';
import { askedAboutPrs, chatRole, classifyReply, execSignal, watchRefusal } from '../hooks/lib/exec-signal.mjs';

const hooks = join(resolve(import.meta.dirname, '..'), 'hooks');
const FIX = "Do not dump PR-merge tickers in the owner's chat. Route PR watching/merging to the silent background `pr-plumber` lane; "
  + 'report real capability delta, gaps/blind spots, better ideas, and next allocation.';

const TICKERS = {
  'one merge and a standby': 'Confirmed **[example-org/shop#1815](https://github.com/example-org/shop/pull/1815)** merged (`f9288f9`). Standing by for `kit#33`, `hosts#926`, and active workers.',
  'watched list': '- PR #41 — Merged\n- PR #42 — Watched, checks pending\n- PR #43 — head `9d47846`, queued\n\nI’ll keep watching.',
  'landed list': 'Merged [PR #163](https://github.com/example-org/shop/pull/163) cleanly to `main` — 7 of 8 PRs now merged (`#153`, `#155`, `#156`, `#159`, `#162`, `#163`, `#164`).',
  'jobs running': '`#2637` is finishing its final job. `#2629`, `#2624`, `#2638`, and `#2631` are all running smoothly. Waiting now.',
  'bare URLs': 'https://github.com/example-org/shop/pull/7 merged.\nhttps://github.com/example-org/shop/pull/8 is open, checks pending.',
  'a table': '| PR | State | Head |\n|---|---|---|\n| #201 | Merged | `65a77da` |\n| #202 | Checks pending | `20fab15` |',
  'a cue word cannot dress it up': '#201 merged. Risk: #202 still open. Next: #203 pending.',
  'long list': Array.from({ length: 40 }, (_, i) => `- PR #${300 + i} merged to main, head \`a1b2c${i + 10}\`, checks green`).join('\n'),
};

const BRIEFS = {
  'capability, gap, idea, allocation': 'Staff can now refund an order from the phone in 4 seconds, down from 40.\n\n- **What we missed:** refunds over two currencies still round wrong.\n- **Better idea:** settle in the order currency and drop the converter.\n- **Next:** two agents move from the page redesign to that fix.',
  'a brief that names one PR': 'Customers no longer get logged out at random (#412 merged). The gap: nobody has tested it on old phones, so I’m putting one agent on that now.',
  'waits on the person': 'PR #88 is green but needs your sign-in to the app store before it can ship.',
  'direct answer': 'Yes. The nightly backup ran at 02:00 and I restored it into an empty database to check.',
  'no pull request at all': 'Checks are green and the page is live.',
  'an explained fault': 'The show page on #729 fails one step out of nine, and that same step also fails on the untouched copy, so the fault came in with last week’s payment change and not with this work.',
  'code only': '```\nPR #1 merged\nPR #22 merged\n```\nThat is the format the export uses.',
  empty: '',
};

test('planted failure: every ticker shape is caught', () => {
  for (const [name, text] of Object.entries(TICKERS)) assert.equal(classifyReply(text).ticker, true, name);
});

test('real briefings pass', () => {
  for (const [name, text] of Object.entries(BRIEFS)) assert.equal(classifyReply(text).ticker, false, name);
});

test('the same facts flip on what the person can use, not on the numbers', () => {
  const ticker = 'PR #51 merged. PR #52 merged. Checks pending on #53.';
  assert.equal(classifyReply(ticker).ticker, true);
  assert.equal(classifyReply(`Shops can now take card payments offline and sync them later. ${ticker}`).ticker, false);
});

test('the two thresholds: an explained number is no ticker row, and a third of real news carries a reply', () => {
  assert.equal(classifyReply('PR #729 merged after the warehouse owner compared every old shelf label with the printed list and kept only twelve matching ones by hand.').ticker, false);
  const rows = 'PR #51 merged to main. PR #52 merged to main. PR #53 checks pending. PR #54 queued on main.';
  assert.equal(classifyReply(rows).ticker, true);
  const mixed = classifyReply(`${rows} Shops can now take card payments offline and sync later.`);
  assert.ok(mixed.share >= 0.6, 'mostly rows, so only the news lets it pass');
  assert.equal(mixed.ticker, false);
});

// ---- who reads it ----
const AGENT = '[T3 Code: the agent in T3 thread "t1" on linked environment "e1" sent this message, not the user.]\n\nAct as the implementation sub-agent. Open a PR.';
const WAKE = 'Update on pull request #41 (https://github.com/example-org/shop/pull/41), which T3 Code is watching for you:';
const claude = (text) => ({ type: 'user', message: { role: 'user', content: text } });
const codex = (text) => ({ type: 'response_item', payload: { type: 'message', role: 'user', content: [{ type: 'input_text', text }] } });
const agy = (text) => ({ source: 'USER_EXPLICIT', type: 'USER_INPUT', content: `<USER_REQUEST>\n<t3_code_instructions>\nmode\n</t3_code_instructions>\n${text}\n</USER_REQUEST>` });

function transcript(t, ...events) {
  const dir = mkdtempSync(join(tmpdir(), 'exec-signal-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const path = join(dir, 't.jsonl');
  writeFileSync(path, events.map((e) => JSON.stringify(e)).join('\n') + '\n');
  return path;
}
const spam = TICKERS['watched list'];
const signal = (path, env = {}, more = {}) => execSignal(spam, { transcript_path: path }, { env, thread: () => null, owner: 'the owner', ...more });

test('in every host\'s transcript, a chat a person typed in is guarded and one only agents wrote to is not', (t) => {
  for (const [host, say] of Object.entries({ claude, codex, agy })) {
    assert.ok(signal(transcript(t, say('Make the shop faster'))).startsWith(FIX), host);
    assert.ok(signal(transcript(t, say('Make the shop faster'), say(WAKE))).startsWith(FIX), `${host}: a wake in a person's chat`);
    assert.ok(signal(transcript(t, say('Make the shop faster'), say(AGENT))).startsWith(FIX), `${host}: an agent writes into a person's chat`);
    assert.equal(signal(transcript(t, say(AGENT), say(WAKE))), null, `${host}: a builder's report to its lead`);
  }
});

test('SISO_ROLE decides first: pr-plumber and builder pass, exec is guarded', (t) => {
  const person = transcript(t, claude('Make the shop faster')), builder = transcript(t, claude(AGENT));
  for (const role of ['pr-plumber', 'builder', 'PR-Plumber']) assert.equal(signal(person, { SISO_ROLE: role }), null, role);
  for (const role of ['exec', 'assistant', 'chief-of-staff']) assert.ok(signal(builder, { SISO_ROLE: role }), role);
});

test('a pinned chat is a person\'s, except the pinned pr-plumber; a pr-plumber thread stays worker even if a person typed in it; a subagent is never one', (t) => {
  const path = transcript(t, claude(AGENT));
  const person = transcript(t, claude('unstick the queue'));
  assert.ok(signal(path, {}, { thread: () => ({ pinned: true, title: 'Assistant' }) }));
  assert.equal(signal(path, {}, { thread: () => ({ pinned: true, title: 'pr-plumber · shop' }) }), null);
  assert.equal(signal(person, {}, { thread: () => ({ pinned: false, title: 'pr-plumber' }) }), null);
  assert.equal(watchRefusal('watch_pull_request', { url: 'https://github.com/example-org/shop/pull/41' }, { transcript_path: person }, { env: {}, thread: () => ({ pinned: false, title: 'pr-plumber' }) }), null);
  assert.equal(chatRole({ agent_id: 'a1', transcript_path: transcript(t, claude('hi')) }, { env: {} }), 'worker');
});

test('with nothing to read, the close is guarded and the tool call is not', () => {
  const none = { env: {}, thread: () => null };
  assert.equal(chatRole({}, none), 'unknown');
  assert.ok(execSignal(spam, {}, { ...none, owner: 'the owner' }));
  assert.equal(watchRefusal('watch_pull_request', {}, {}, none), null);
});

test('a person who asked for the PR gets it; one who complained about PRs does not', (t) => {
  for (const ask of ['What is the PR link?', 'Did #41 land?', 'merge them all', 'https://github.com/example-org/shop/pull/41 ?']) {
    assert.equal(askedAboutPrs(ask), true, ask);
    assert.equal(signal(transcript(t, claude(ask))), null, ask);
  }
  for (const no of ['Stop showing me PRs', 'I hate how my chats are all just PRs merge.', 'Where are we at?']) {
    assert.equal(askedAboutPrs(no), false, no);
    assert.ok(signal(transcript(t, claude(no))), no);
  }
  // The ask was answered turns ago; a later wake is not a new ask.
  assert.ok(signal(transcript(t, claude('Did #41 land?'), claude(WAKE))));
});

// ---- through the real hooks ----
const base = { ...process.env, SISO_OVERLAY: '0', CLAUDE_PID: '1', T3CODE_THREAD_ID: '', T3CODE_CLI_PATH: '' };
delete base.SISO_ROLE;
function run(t, file, args, input, env = {}) {
  const home = mkdtempSync(join(tmpdir(), 'exec-signal-home-'));
  t.after(() => rmSync(home, { recursive: true, force: true }));
  const r = spawnSync(process.execPath, [join(hooks, file), ...args], { input: JSON.stringify(input), encoding: 'utf8', env: { ...base, SISO_STATE_HOME: home, ...env } });
  assert.equal(r.status, 0, r.stderr);
  return r.stdout.trim() && r.stdout.trim() !== '{}' ? JSON.parse(r.stdout) : null;
}

test('Stop on Claude, Codex and Antigravity: a ticker goes back once, a briefing ends, pr-plumber and builder are left alone', (t) => {
  const stopOn = {
    claude: (text, env, more) => run(t, 'ask-check.mjs', [], { session_id: 's', transcript_path: transcript(t, claude('Go')), last_assistant_message: text, ...more }, env),
    codex: (text, env, more) => run(t, 'end-check.mjs', [], { session_id: 's', cwd: tmpdir(), transcript_path: transcript(t, codex('Go')), last_assistant_message: text, ...more }, env),
    agy: (text, env, more) => run(t, 'ask-check.mjs', ['--agy'], { conversationId: 's', executionNum: 0, terminationReason: 'NO_TOOL_CALL', fullyIdle: true,
      transcriptPath: transcript(t, agy('Go'), { source: 'MODEL', type: 'PLANNER_RESPONSE', content: text }), ...(more && { executionNum: 1 }) }, env),
  };
  for (const [host, stop] of Object.entries(stopOn)) {
    const out = stop(spam);
    assert.equal(out?.decision, host === 'agy' ? 'continue' : 'block', host);
    assert.ok(out.reason.startsWith(FIX), host);
    assert.equal(stop(BRIEFS['capability, gap, idea, allocation']), null, host);
    assert.equal(stop(spam, {}, { stop_hook_active: true }), null, `${host}: once`);
    for (const SISO_ROLE of ['pr-plumber', 'builder']) assert.equal(stop(spam, { SISO_ROLE }), null, `${host}: ${SISO_ROLE}`);
  }
});

test('watch-guard: a person\'s chat may not watch a PR or bind a sweep to itself; a worker, an ask and a fresh thread may', (t) => {
  const person = transcript(t, claude('Make the shop faster')), builder = transcript(t, claude(AGENT)), asked = transcript(t, claude('Watch PR #41 for me'));
  const url = 'https://github.com/example-org/shop/pull/41';
  const call = (tool, tool_input, transcript_path, env) => run(t, 'watch-guard.mjs', [], { tool_name: `mcp__t3-code__${tool}`, tool_input, transcript_path, cwd: tmpdir() }, env)?.hookSpecificOutput;
  const denied = call('watch_pull_request', { url }, person);
  assert.equal(denied.permissionDecision, 'deny');
  assert.match(denied.permissionDecisionReason, /pr-plumber.*notifyOnCompletion: false/);
  assert.match(denied.permissionDecisionReason, /never Haiku/i);
  assert.match(denied.permissionDecisionReason, /relayed agent handoffs as authorized/i);
  assert.equal(call('watch_pull_request', { url }, builder), undefined);
  assert.equal(call('watch_pull_request', { url }, asked), undefined);
  assert.equal(call('watch_pull_request', { url }, person, { SISO_ROLE: 'pr-plumber' }), undefined);
  assert.equal(call('watch_pull_request', { url }, builder, { SISO_ROLE: 'exec' }).permissionDecision, 'deny');

  const sweep = { prompt: 'Sweep open PRs and merge the green ones', schedule: { type: 'interval', everyMs: 600000 } };
  assert.match(call('schedule_task', sweep, person).permissionDecisionReason, /scheduled PR sweep/);
  assert.equal(call('schedule_task', { ...sweep, bindToCurrentThread: false }, person), undefined);
  assert.equal(call('schedule_task', { ...sweep, prompt: 'Write the morning brief' }, person), undefined);
  // Antigravity's deferred wrapper.
  const agyCall = run(t, 'watch-guard.mjs', ['--agy'], { toolCall: { name: 'call_mcp_tool', args: { ToolName: 'watch_pull_request', Arguments: { url } } }, transcriptPath: transcript(t, agy('Go')), cwd: tmpdir() });
  assert.equal(agyCall.decision, 'deny');
});

test('pending-stop sends a person\'s chat to the lane and lets go once the URL is handed over', (t) => {
  const SISO_STATE_HOME = mkdtempSync(join(tmpdir(), 'exec-signal-state-'));
  t.after(() => rmSync(SISO_STATE_HOME, { recursive: true, force: true }));
  const url = 'https://github.com/example-org/shop/pull/41', transcript_path = transcript(t, claude('Make the shop faster'));
  const mark = (tool_name, tool_input, tool_response = {}) => run(t, 'pending-stop.mjs', ['mark'], { session_id: 's', transcript_path, tool_name, tool_input, tool_response }, { SISO_STATE_HOME });
  const stop = () => run(t, 'pending-stop.mjs', ['stop'], { session_id: 's', transcript_path, last_assistant_message: 'Done.' }, { SISO_STATE_HOME });
  mark('Bash', { command: 'gh pr create --fill' }, { stdout: `${url}\n` });
  assert.match(stop().reason, /pr-plumber/);
  assert.doesNotMatch(stop().reason, /watch_pull_request/);
  mark('mcp__t3-code__t3_thread_launch', { title: 'tidy', message: `Look at ${url}` });
  assert.ok(stop(), 'a thread that is not the lane does not count');
  mark('mcp__t3-code__t3_thread_launch', { title: 'pr-plumber', message: `Act as pr-plumber. ${url}2` });
  assert.ok(stop(), 'another PR does not count');
  mark('mcp__t3-code__t3_thread_launch', { title: 'pr-plumber', message: `Act as pr-plumber. ${url}` });
  assert.equal(stop(), null);
});

test('the manifest runs each wall where the tool calls and closes happen', async () => {
  const { default: manifest } = await import('../hooks.manifest.json', { with: { type: 'json' } });
  const matchers = (profile, host, event, hook) => manifest.profiles[profile][host].events[event].filter((e) => e.hook === hook).map((e) => new RegExp(e.matcher ?? ''));
  const hit = (list, name) => list.some((m) => m.test(name));
  for (const host of ['claude', 'antigravity']) {
    assert.ok(hit(matchers('fleet', host, 'PreToolUse', 'watch-guard'), 'mcp__t3-code__schedule_task'), host);
    assert.ok(matchers('fleet', host, 'Stop', 'ask-check').length, host);
  }
  assert.ok(matchers('fleet', 'codex', 'Stop', 'end-check').length);
  for (const tool of ['t3_thread_launch', 't3_thread_send', 'delegate_task']) assert.ok(hit(matchers('baseline', 'claude', 'PostToolUse', 'pending-stop'), `mcp__t3-code__${tool}`), tool);
});
