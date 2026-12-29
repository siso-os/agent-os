#!/usr/bin/env node
// Stop: a turn that says it fixed a real fault, in a session that left no guard behind, is sent back once with the two
// ways to leave one: a test or SCARS.json row here, or `siso-scar capture`. It asks for a check and never for prose.
// Once a session at most. Most turns end at the first text test, before any file or git is read. Whenever it cannot tell,
// it is silent. SISO_SCAR_DISTILL=0 turns it off.
import { spawnSync } from 'node:child_process';
import { existsSync, mkdirSync, realpathSync, statSync, writeFileSync } from 'node:fs';
import { homedir } from 'node:os';
import { dirname, join } from 'node:path';
import { pathToFileURL } from 'node:url';
import { lastAssistantText, readJsonLines, readPayload, safeId, startedByAgent, stateRoot } from './lib/common.mjs';
import { recordOutcomeReceipt } from './lib/outcome-receipt.mjs';

export const REASON = 'Edge-case fix detected with no permanent infrastructure guard. Either (1) add a planted-bug `SCARS.json` row / regression test here, '
  + 'or (2) run `siso-scar capture --class <slug> --owner <repo> --symptom "<one line>" --repro "<cmd>"` (agent-os `bin/siso-scar`) so it compiles into a '
  + 'permanent check — never leave an edge case as chat-only prose. If this was not a fault, end the turn: this is asked once a session.';

const FIXED = /\b(?:fixed(?![- ](?:width|height|size|price|cost|rate|fee|position|set|number|schedule|term|point|header|footer|bar|seed|in (?:v|version|release)\b))|resolved|patched|repaired|mitigated|hot-?fixed|plugged|recovered|restored|stopped|eliminated|closed)\b/i;
const FAULT = /\b(?:bugs?|edge[- ]cases?|crash(?:es|ed|ing)?(?! course)|(?:memory |token |secret |data |credential |key |fd |the |a )leak(?:s|ed|ing|age)?|leaked|OOM(?:s|ed|-killed)?|out[- ]of[- ]memory|bypass(?:es|ed)?|outages?|incidents?|race condition|deadlock(?:s|ed)?|regressions?|data loss|corrupt(?:s|ed|ion)|segfaults?|infinite loop|root[- ]cause)\b/i;
// Not a fix this turn made: undone, planned, asked, somebody else's, or a count of nothing.
const NOT_NOW = /\b(?:not|never|no|none|without|cannot|can't|isn't|wasn't|hasn't|haven't|didn't|will|would|should|could|might|may|if|once|until|unless|plan|planned|proposed?|recommend(?:ed)?|todo|already|previously|yesterday|earlier|last (?:week|month|night|year)|upstream|was (?:fixed|resolved|patched|closed) (?:in|by)|(?:were|was|been) (?:fixed|resolved|patched|closed) by)\b|\?\s*$/i;
const CAUSE = /\b(?:because|caused by|came from|due to|where|which)\b/i;
const GUARDED = /\bSCARS\.json\b|\bsiso-scar capture\b|\btest_\w+\.py\b|[\w-]\.(?:test|spec)\.\w+\b|\b(?:add(?:ed|s)?|wrote|new|with|extended|updated|covers?|covered by|pinned by|includ(?:es|ing))\b[^.\n]{0,60}\b(?:tests?|guard|check)\b/i;
const TEST_FILE = /(?:^|\/)(?:SCARS\.json|test_[^/]+\.py|[^/]+\.(?:test|spec)\.[^/]+|[^/]+_test\.[^/]+)$|(?:^|\/)(?:tests?|__tests__)\//;

const sentences = (text) => text.replace(/```[\s\S]*?(?:```|$)/g, ' ').replace(/^\s*>.*$/gm, ' ').split(/(?<=[.!?])\s+|\n+/);

/** Does this reply say that a real fault was fixed in it, with no guard named? */
export function claimsUnguardedFix(text) {
  if (typeof text !== 'string' || !FIXED.test(text) || !FAULT.test(text)) return false;
  const parts = sentences(text);
  if (parts.some((part) => GUARDED.test(part) && !/\b(?:no|not|without|didn't|haven't)\b/i.test(part))) return false;
  return parts.some((part) => {
    // "because the cache had no limit", or what follows "Bug fixed:", tells the cause. It is not a fix that was not made.
    let said = part.split(CAUSE)[0];
    if (FIXED.test(said.split(':')[0])) said = said.split(':')[0];
    return FAULT.test(part) && FIXED.test(said) && !NOT_NOW.test(said);
  });
}

function git(cwd, args) {
  return spawnSync('git', ['--no-optional-locks', '-C', cwd, ...args], { encoding: 'utf8', timeout: Number(process.env.SISO_SCAR_DISTILL_GIT_MS) || 500, maxBuffer: 8 * 1024 * 1024 });
}

/** true: this session touched a guard. false: it did not, or this is no checkout. null: git could not say in time. */
export function touchedGuard(cwd, transcriptPath) {
  if (!cwd || !existsSync(cwd)) return false;
  const status = git(cwd, ['status', '--porcelain', '-z', '--untracked-files=all', '--no-renames']);
  if (status.status !== 0) return /not a git repository/i.test(status.stderr || '') ? false : null;
  if (status.stdout.split('\0').some((row) => !row.slice(0, 2).includes('D') && TEST_FILE.test(row.slice(3)))) return true;
  // Commits since this chat began, not since some hour: a fresh main always has somebody's tests in it.
  let since = 0;
  try { since = Math.floor(statSync(transcriptPath).birthtimeMs / 1000); } catch { /* no transcript */ }
  const range = since > 0 ? [`--since=${since}`, '-50'] : ['-1'];
  const log = git(cwd, ['log', ...range, '--format=', '--name-only', '--diff-filter=d', '-z']);
  if (log.status !== 0) return log.error || log.signal ? null : false;   // no commit yet is an answer
  return log.stdout.split('\0').some((name) => TEST_FILE.test(name.trim()));
}

export function captured(sessionId, env = process.env) {
  const file = env.SISO_EDGE_CASES_FILE || join(homedir(), '.local/state/siso/edge-cases.jsonl');
  const hourAgo = Date.now() - 3_600_000;
  // A host that gives its shell no session id leaves it out: a capture from the last hour then counts.
  return readJsonLines(file).some((row) => (row.session_id ? row.session_id === sessionId : Date.parse(row.captured_at) > hourAgo));
}

export function check(payload, env = process.env) {
  if (env.SISO_SCAR_DISTILL === '0' || env.SISO_EVAL_ARM || !payload?.session_id || payload.stop_hook_active || payload.agent_id) return null;
  if (!claimsUnguardedFix(lastAssistantText(payload))) return null;
  const state = join(stateRoot(), 'scar-distill', `${safeId(payload.session_id)}.json`);
  if (existsSync(state) || startedByAgent() || captured(payload.session_id, env)) return null;
  if (touchedGuard(payload.cwd, payload.transcript_path) !== false) return null;
  // Claimed before it is said, and only by one: if this cannot be written the turn ends, so it can never loop.
  mkdirSync(dirname(state), { recursive: true });
  writeFileSync(state, `${JSON.stringify({ asked_at: new Date().toISOString() })}\n`, { flag: 'wx', mode: 0o600 });
  return { decision: 'block', reason: REASON };
}

if (process.argv[1] && import.meta.url === pathToFileURL(realpathSync(process.argv[1])).href) {
  const startedAt = Date.now();
  try {
    const payload = await readPayload();
    const answer = check(payload);
    if (answer) {
      process.stdout.write(JSON.stringify(answer));
      recordOutcomeReceipt({ hook: 'scar-distill', cwd: payload.cwd, verdict: 'block', reason: 'unguarded_edge_case_fix', durationMs: Date.now() - startedAt });
    }
  } catch { /* A turn always ends when this check cannot read it. */ }
}
