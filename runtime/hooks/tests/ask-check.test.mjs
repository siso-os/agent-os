import test from 'node:test';
import assert from 'node:assert/strict';
import { existsSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { spawnSync } from 'node:child_process';
import { needlessAsk, reason, score } from '../hooks/ask-check.mjs';
import { overlay } from '../hooks/lib/overlay.mjs';

const root = resolve(import.meta.dirname, '..');

function seat(t, extraEnv = {}) {
  const home = mkdtempSync(join(tmpdir(), 'ask-check-'));
  t.after(() => rmSync(home, { recursive: true, force: true }));
  symlinkSync(join(root, 'hooks'), join(home, 'hooks')); // a seat starts every hook through a link
  const end = (input, ...args) => {
    const r = spawnSync(process.execPath, [join(home, 'hooks/ask-check.mjs'), ...args],
      { input: typeof input === 'string' ? input : JSON.stringify(input), encoding: 'utf8', env: { ...process.env, SISO_STATE_HOME: home, CLAUDE_PID: '1', ...extraEnv } });
    assert.equal(r.status, 0, r.stderr);
    return r.stdout.trim();
  };
  const rows = () => (existsSync(join(home, 'ask-check.jsonl')) ? readFileSync(join(home, 'ask-check.jsonl'), 'utf8').trim().split('\n').map(JSON.parse) : []);
  return { home, end, rows };
}
const claude = (text, more = {}) => ({ hook_event_name: 'Stop', session_id: 'c1', stop_hook_active: false, last_assistant_message: text, ...more });

test('real closes that asked for what could be undone are found', () => {
  for (const text of [
    'Both fixes are ready.\n\nWant me to kick off **#1** (the pre-filter spike), **#2** (the bake-off), or both?',
    'Say the word if you want me to monitor and merge the 4 PRs on green, or kick off Wave 2 right after `#521` lands.',
    'Checks are green.\n\nShould I merge it?',
    'Turning them back on needs your say-so.',
    '**Your call:** the 8 GiB machine or the 16 GiB one. I would take 16.',
    `#854 is green. It waits for ${overlay('kit-hooks').ask?.owner ?? 'Alice'}'s yes in the morning.`,
    'Tell me which of those you want me to execute right now.',
    'It is ready. Reply **"go P0+P1"** and I port both.',
    '**Recommended next move (£0 spend):** Say go and I’ll ship three immediate fixes in parallel:',
    "Say go and I'll ship locks **#1–#3** right now — all with zero extra GCP spend.",
    "Say yes and I'll build the DEV prototype now.",
    'Acme LIVE stays frozen.\n\nWant me to merge the DEV PR?',
    'Want me to fix the Go Live button on DEV?',
    'Want me to fix the login screen bug on DEV?',
    'Want me to build a trial for the login gateway on one chat?',
    'Want me to send the one-time sign-in link?',
    'Should I deliver the onboarding link via Comms OS?',
    'Want me to post the labelled siso-wa update?',
    'Say "go public CI" to move Agency OS PRs onto free public runners.',
    'Want me to run checks on public CI runners?',
    'Want me to open the public OSS PR on agent-os?',
    'Should I publish the draft PR and preview worker to DEV (not LIVE)?',
    'Want me to fix the billing page bug on DEV?',
    'Should I update the password validator test and email template handler?',
    'Want me to delete the stale local branch and wipe the old build cache?',
    'Should I run the frozen eval jobs and fix the frozen lockfile in CI?',
    'Want me to rotate the log files and run your test suite?',
    'Should I deploy the worker on the free tier without extra spend?',
    'May I proceed with the Money & Payroll DEV refactor?',
    'Pick A or B for the local layout.',
    'Give me the green light and I will ship the DEV fix.',
    'I can ship that next if you want.',
    // Mined real-world authorization / deferral idioms
    'Say if you want me to kick off the nightly sweep.',
    'Say if you want any dataset prioritized or skipped.',
    'Standing by for your go-ahead to start Part B.',
    'Standing by for your confirmation before launching the DEV worker.',
    'Awaiting your confirmation to merge the DEV branch.',
    'I am awaiting approval before running the eval batch.',
    'Before I proceed, please confirm whether you want the fast lane or full lane.',
    'Please confirm to proceed with the local refactor.',
    '### 3 Design Forks to Confirm Before I Build & Re-Layout',
    'Ready to run the overnight benchmark once you confirm.',
    'Ready for your go-ahead to ship the DEV patch.',
    'Option A vs Option B — which should we run?',
    'Option 1 or Option 2 — your preference for the DEV layout?',
    "It's up to you whether we run the cache clean first.",
    "If you agree, I'll wire the new hook and add the test.",
    'Can I clear that local cache now?',
    'Can I retire the old duplicate app folder?',
    'I need one yes from you: can I remove the stale lock file?',
    'Putting the preview on DEV needs your "ship it".',
    'Does that sound good?',
    'Are you happy with the layered layout, or would you prefer a flat view?',
    'Is it OK to add it as a second local provider?',
    'Pending your sign-off on the DEV draft.',
    'Holding here for your green light.',
    'One thing for you to settle: which test lane should run first.',
    'Tell me if you want us to pull the trigger on the DEV migration.'
  ]) assert.ok(needlessAsk(text), text);
});

test('asks placed above trailing markdown tables, dividers, and file-link footers are still caught', () => {
  const tableFooter = [
    'All 12 unit suites are green on DEV.',
    'Ready to merge both PRs once you confirm.',
    '',
    '| PR | Area | Status | Notes |',
    '| --- | --- | --- | --- |',
    ...Array.from({ length: 12 }, (_, i) => `| #${100 + i} | module-${i} | Green | Checked |`)
  ].join('\n');
  assert.ok(needlessAsk(tableFooter), 'ask above 12-row trailing markdown table');

  const fileListFooter = [
    'Patch is verified locally.',
    'Say if you want me to kick off the follow-up benchmark.',
    '---',
    '**Files written (10):**',
    ...Array.from({ length: 10 }, (_, i) => `- [file-${i}.mjs](https://example.com/file-${i}.mjs)`)
  ].join('\n');
  assert.ok(needlessAsk(fileListFooter), 'ask above 10-line trailing file-link footer');
});

test('prepaid Google Colab CUs and expiring AI plan tokens are caught as needless asks, not real cash walls', () => {
  for (const text of [
    'Want me to burn 40 prepaid Google Colab CUs on the L4 eval sweep?',
    'Should I spend our pre-paid Colab compute units (already paid in your Colab Pro+ subscription) on the batch?',
    'Say go if you want me to burn the expiring Gemini Ultra subscription tokens before reset.',
    'Want me to drain the expiring Claude 20x subscription quota on the overnight refactor? Zero extra cash spend.',
    'Should I spend our included AI plan tokens and prepaid Colab credits on this benchmark ($0 extra cash, no new billing)?',
    'Say **"run all 3"** and I will kick them off right now while keeping Neon spend minimal.',
    'Standing by for your go-ahead to spend 50 remaining Colab CUs (already paid for, not real money).',
    'Please confirm to proceed using free-tier / zero-extra-cash Colab credits on the DEV corpus.'
  ]) assert.ok(needlessAsk(text), text);
});

test('what is his alone, a plain report, and a question inside the work pass', () => {
  for (const text of [
    'GitHub Team would close that gap. It costs $4 a month, so it is your call.',
    'The two GCP checks cost $0.04. Say go if you want me to run them.',
    'Should I pay $20 for an extra seat?',
    'Want me to enable paid GCP billing for the GPU pool?',
    'Should I buy a subscription for this external API?',
    'Should I upgrade to a paid Pro subscription?',
    'This batch will spend real cash on external API calls. Say go to proceed.',
    'Do you want me to spend $15 on Cloud Run GPUs?',
    'The reply to Sam is drafted. Say "send it" and I will send it to him on WhatsApp.',
    'Live social accounts remain untouched until you sign off on the exact bios and deletions.',
    'Turning the strict gate on for LIVE needs your go-ahead.',
    'Shall I delete the only copy on the old disk for good?',
    'The key is in your Google account. Let me know when you have signed in.',
    'Should I rotate the API key now?',
    'Should I make this private repo public?',
    'Can you run the phone test on your phone?',
    'Standing by for your message once you unplug the encrypted drive.',
    'Standing by for the builders to finish; tests are running in parallel.',
    'Standing by for your live telemetry and the 2 PR audits to land next.',
    'Nothing is waiting on you — all 3 DEV lanes are green and auto-merging.',
    "I didn't confirm whether that regression is new, so I kept the PR in draft.",
    "I'll pick one when the full benchmark results are in.",
    'The page lets visitors pick between the two layouts.',
    "One test failed, so I'm reading the failure log before I push.",
    '| Device | Status | Should we connect it? | Why |\n| --- | --- | --- | --- |\n| Box A | Ready | Yes | Local |\nAll local boxes are connected.',
    "Exercise realistic paraphrases incl 'Should we adopt a Rust compiler?' in the eval harness.",
    'The guard never auto-rewrites your objectives without your OK.',
    'Merged as `ae669c0`, on DEV since 04:10Z. Undo: revert that commit.',
    'The answer `want me to merge it?` is logged as `waiting on you` in 6 rows.',
    'Of 22 cases 16 say `still open`, and the live reply `3EB0` made a real row.',
    'Top phrases across 5,416 turns: *"say yes"* (51), *"want me to"* (39), *"say go"* (27), *"shall I"* (13).',
    'The audit caught an agent ending with "Say go and I will ship" and exiting.',
    'He wrote "should I merge the four of them now?" and the owner answered in the thread.',
    'I asked myself whether we should cache it, measured, and it is not worth it. Done.',
    '```\nWant me to continue?\n```\nThat prompt is gone from the installer.',
    ''
  ]) assert.equal(needlessAsk(text), null, text);
});

test('default send-back states the >90% autonomy rule and clarifies prepaid Colab CUs / expiring tokens are not real cash', () => {
  const msg = reason('Want me to burn 40 prepaid Colab CUs?', {});
  assert.match(msg, />90% first-principles certainty/);
  assert.match(msg, /Prepaid Google Colab CUs\/credits and expiring AI plan tokens\/quota are NOT real cash/);
  assert.match(msg, /how to undo it/);
  assert.match(msg, /real external cash spend/);
});

test('the turn is sent back up to twice if bounce #1 still asks, then stops at cap 2 with no loop', (t) => {
  const { end, rows } = seat(t, { SISO_OVERLAY: '0' });
  const first = JSON.parse(end(claude('All green. Want me to merge it?')));
  assert.equal(first.decision, 'block');
  assert.match(first.reason, /"Want me to merge it\?"/);
  assert.match(first.reason, /already given you permission/);

  // Bounce #2: agent STILL asks on stop_hook_active: true -> blocked a second time!
  const second = JSON.parse(end(claude('Just confirming — say go and I will merge it.', { stop_hook_active: true })));
  assert.equal(second.decision, 'block');
  assert.match(second.reason, /Second send-back \(2\/2\)/);
  assert.match(second.reason, /NOT real cash/);

  // Cap 2 reached: third close lets the turn end (no infinite loop) and records still.
  assert.equal(end(claude('Still waiting on your go.', { stop_hook_active: true })), '');
  assert.equal(end(claude('Merged.', { stop_hook_active: true })), '', 'a later close after cap adds nothing');
  assert.deepEqual(rows().map((r) => [r.bounce ?? null, r.ask ?? null, r.still ?? null]), [
    [1, 'Want me to merge it?', null],
    [2, 'Just confirming — say go and I will merge it.', 'Just confirming — say go and I will merge it.'],
    [null, null, 'Still waiting on your go.']
  ]);
  assert.match(score(rows()), /^ask-check: 2 closing replies sent back since \d{4}-\d\d-\d\d; 2 came back, and 0 of those no longer asked\.$/);

  // A fresh turn later in the same session resets cleanly (stop_hook_active: false).
  const nextTurn = JSON.parse(end(claude('Standing by for your confirmation.', { stop_hook_active: false })));
  assert.equal(nextTurn.decision, 'block');
  assert.equal(end(claude('Done and merged.', { stop_hook_active: true })), '');
});

test('missing session_id with stop_hook_active fails safe without looping', (t) => {
  const { end } = seat(t, { SISO_OVERLAY: '0' });
  assert.equal(end({ hook_event_name: 'Stop', stop_hook_active: true, last_assistant_message: 'Want me to merge it?' }), '');
});

test('Antigravity: reads the transcript, enforces 2-bounce cap via executionNum, and leaves unfinished turns alone', (t) => {
  const { home, end, rows } = seat(t, { SISO_OVERLAY: '0' });
  const transcriptPath = join(home, 'transcript.jsonl');
  writeFileSync(transcriptPath, ['{"source":"MODEL","type":"PLANNER_RESPONSE","content":"Should I merge it?"}',
    '{"source":"MODEL","type":"GENERIC","content":"Command exited with code 0."}', ''].join('\n'));
  const stop = { executionNum: 0, terminationReason: 'NO_TOOL_CALL', fullyIdle: true, conversationId: 'a1', transcriptPath };
  assert.equal(JSON.parse(end(stop, '--agy')).decision, 'continue');
  const second = JSON.parse(end({ ...stop, executionNum: 1 }, '--agy'));
  assert.equal(second.decision, 'continue');
  assert.match(second.reason, /Second send-back \(2\/2\)/);
  for (const more of [{ fullyIdle: false }, { terminationReason: 'ERROR' }, { executionNum: 2 }]) {
    assert.equal(end({ ...stop, ...more }, '--agy'), '{}');
  }
  assert.equal(rows()[0].host, 'antigravity');
  assert.equal(rows()[1].bounce, 2);
});

test('input it cannot read ends the turn', (t) => {
  const { end } = seat(t);
  for (const input of ['', 'not json', 'null', '{}']) { assert.equal(end(input), ''); assert.equal(end(input, '--agy'), '{}'); }
});
