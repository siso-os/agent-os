// End of a turn: an agent that closes by asking its owner for a yes it already has is sent back once, to do the step.
// In 240 closing replies of 16 to 22 Dec 2026, 170 asked for something and 75 of those were reversible work: "want me
// to", "say go", "pick A or B". Popups were banned, so the asking moved into the reply. Money, the owner's hands,
// their own sign-in, words sent as them, deleting for good and anything LIVE stay theirs: an ask that names one of them passes.
// The owner's name, their people and the words of the send-back are "ask" in the private overlay's kit-hooks.json.
// An older check like this one (report-guard, 19 Nov to 5 Dec) kept no score, and Claude's asks stayed at 5% of replies.
// So this one writes what it did to ~/.siso/ask-check.jsonl, and `node ask-check.mjs --score` reads it back. No good by
// 6 Jan 2027: delete it. For Gemini it was 12 to 21 replies in 100; Codex reaches it through end-check.
// The same read also sends back a close that is only a pull request ticker (lib/exec-signal.mjs). That check stands on its
// own count, `signal` in the log: if the ask check is deleted, keep checkStop for it.
import { appendFileSync, mkdirSync, readFileSync, realpathSync } from 'node:fs';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';
import { lastAssistantText, readJsonLines, startedByAgent, stateRoot } from './lib/common.mjs';
import { execSignal } from './lib/exec-signal.mjs';
import { overlay } from './lib/overlay.mjs';

const plainly = (word) => word.toLowerCase().replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
const either = (words) => words.map(plainly).join('|');

function loadRules() {
  let mine = {}, broken = '';
  try { mine = overlay('kit-hooks').ask ?? {}; } catch (e) { broken = `This turn's close could not be checked: ${e.message}. Mend that file, or say in your reply that it is broken.`; }
  // With no name to go by, "waits for <anyone>'s yes" is an ask as well.
  const OWNER = mine.owner ? plainly(mine.owner) : "(?:(?:the|my) owner|[a-z]+(?='s (?:yes|ok|go|word|call|decision|approval)\\b))";
  const ASK = new RegExp([
    /(?<!\b(?:don't|do not|never|not|no longer)\s)\b(?:want|like|need) me to\b/, /\bdo you (?:want|approve)\b/, /\b(?:shall|should) i\b[^\n]*\?/, /\bshould we\b[^\n]*\?/,
    /\b(?:may|can) i (?:proceed|start|begin|ship|merge|land|run|build|fix|continue|kick off|open|deploy|push|do (?:that|this|these|those|it|both|all))\b[^\n]*\?/,
    /\bwhich (?:one |of (?:these|those) )?(?:do|would|should) (?:you|i)\b/,
    /\b(?:pick|choose)\s+(?:a\s+or\s+b|1\s+or\s+2|between\b|which\b)/,
    /\bsay the word\b/,
    /(?:^|[.!?:;,(*—–-]\s*|\b(?:just|please|or|and|then) )(?:say|reply(?: with)?) ["'“*`]*(?:go|yes|ok|okay|yep|proceed|start|ship|run|do it|continue|the word)\b/,
    /(?:^|[.!?:;,(*—–-]\s*|\b(?:just|please|or|then) )(?:say|reply(?: with)?) ["'“*`]+[a-z]/,
    /\bif you say (?:go|yes)\b/, /\b(?:when|until) you say\b/, /\bready (?:and waiting )?for your ["'“*`]/, /\bready when you (?:are|say)\b/,
    /\bgive (?:me )?(?:the )?(?:go-?ahead|green ?light|nod|ok|okay|word)\b/,
    /\bconfirm (?:if|whether|that) you (?:want|would like|prefer)\b/,
    /\btell me (?:which|whether|if you)\b/, /\blet me know (?:if|which|whether|how|when)\b/,
    /\bif you(?:'d like|'d prefer| want| like),? (?:i|we)(?:'ll| can| could| will)\b/,
    /\b(?:happy to|i can|i'll|we can) (?:do|ship|build|run|fix|start|open|land|merge|kick off) (?:that|this|these|those|it|the rest|them|both|all\b)[^\n]{0,40}\b(?:if you(?:'d)? (?:want|like)|on your (?:go|yes|word|ok)|when you(?:'re| are) ready)\b/,
    /\b(?:needs?|waits? (?:on|for)|waiting (?:on|for)|without) your (?:yes|ok|okay|go|go-ahead|say-so|approval|call|decision|sign-off|word)\b/, /\b(?:is|are) (?:still )?waiting on you\b/,
    /\b(?:is|are|it's|that's|still) your (?:call|decision)\b/, /\byour call\b/, /\b(?:decision|question|choice)s? for you\b/, /\bonce you (?:approve|confirm|say)\b/, /\byes or no\b/,
    new RegExp(`\\b(?:waits?|waiting) (?:on|for) ${OWNER}\\b`), new RegExp(`\\bneeds? ${OWNER}'s (?:yes|ok|go|word|call|decision|approval)\\b`)
  ].map((r) => r.source).join('|'), 'i');
  const HIS = new RegExp([
    /[$£€]\s?(?!0+(?:\.0+)?(?![\d.]))\d/, /\b(?:pay|paid|buy|bought|purchase|billing|subscription|spend|money|a month)\b/,
    /\b(?:passwords?|passcode|log ?in|sign(?:ed)?[ -]?in|2fa|otp|passkey|pairing|face id|id check|sudo|rotate\s+(?:[\w-]+\s+){0,2}(?:keys?|secrets?|tokens?|credentials?|passwords?|certs?|certificates?)|revoke|credentials?|developer account)\b/,
    /\b(?:whatsapp|telegram|linkedin|instagram|gmail|e?mails?|dms?|tweet|publish|bio|as you)\b/, /\b(?:send|text|message|tell) (?:it |this |that |these )?(?:to )?(?:her|him|them)\b/, /\b(?:say|reply|me to) [\"“*`]*send\b/, /\bpublic\b/,
    /\b(?:delet(?:e|es|ing|ed)|wipe|erase|destroy|for good|permanently)\b/, /\bgo(?:es)? live\b/, /\b(?:un)?freeze|frozen|thaw\b/,
    /\b(?:your (?:phone|iphone|camera|mic|hands|face)|phone test|plug|cable|power button|in person|on camera)\b/,
    ...(mine.people?.length ? [new RegExp(`\\b(?:send|text|message|tell) (?:it |this |that |these )?(?:to )?(?:${either(mine.people)})\\b`)] : []),
    ...(mine.subjects?.length ? [new RegExp(`\\b(?:${either(mine.subjects)})\\b`)] : [])
  ].map((r) => r.source).join('|'), 'i');
  return { mine, broken, ASK, HIS };
}

const LIVE = /⛔|\bLIVE\b/;

// Non-wall phrases that contain wall words (zero spend, DEV UI component names, frozen-LIVE disclaimers) must not exempt a DEV ask.
const NON_WALLS = [
  /\b(?:zero|no)\s+(?:extra\s+)?(?:gcp\s+|cloud\s+|extra\s+)?(?:spend|cost|money|budget|charge|billing|fee|subscription)\b/gi,
  /\b(?:free(?:\s+tier|\s+plan|\s+runners?)?|without\s+(?:extra\s+)?(?:spend|spending|cost|paying|billing|charges?))\b/gi,
  /[$£€]\s*0+(?:\.0+)?(?![\d.])(?:\s*(?:extra\s+)?(?:gcp\s+|cloud\s+)?(?:spend|cost|extra|\/mo|a month))?/gi,
  /\bmoney\s*(?:&|and)\s*payroll\b/gi,
  /\b(?:billing|subscription|payment|payroll)\s+(?:screen|page|flow|form|bug|fix|test|tests|ui|button|component|route|modal|view|handler|spec|schema|refactor|endpoint|webhook|pr|branch|dev)\b/gi,
  /\b(?:log ?in|sign[ -]?in|auth|passwords?|credentials?|2fa|otp|passkey)\s+(?:screen|page|flow|form|field|input|bug|fix|test|tests|ui|button|component|route|modal|view|handler|spec|mock|fixture|helper|guard|check|hook|lint|scanner|redaction|validator|parser|middleware|endpoint|controller|schema|migration|refactor|pr)\b/gi,
  /\b(?:whatsapp|telegram|e?mail|gmail|dm|sms)\s+(?:template|validator|parser|handler|webhook|bot|client|service|module|adapter|bridge|skill|hook|route|endpoint|screen|page|ui|component|form|field|input|bug|fix|test|tests|spec|mock|fixture|log|logs|schema|type|migration|worker|queue|job)\b/gi,
  /\b(?:(?:send|deliver|post|share)\s+)?(?:the\s+|a\s+|his\s+|her\s+|their\s+|this\s+)?(?:one-?time\s+|fresh\s+|new\s+|updated\s+|labelled\s+|labeled\s+)?(?:owner\s+|staff\s+|seller\s+|client\s+)?(?:one-?time|onboarding|sign[ -]?in|log ?in|magic|invite|setup)\s+link\b/gi,
  /\b(?:(?:send|deliver|post|share)\s+)?(?:the\s+|a\s+|this\s+)?(?:labelled|labeled|comms\s+os|siso-wa)\s+(?:post|notice|link|message|update|delivery)\b/gi,
  /\bpublish(?:ing|ed)?\s+(?:the\s+|a\s+|this\s+|these\s+)?(?:draft\s+|dev\s+|local\s+|preview\s+|staging\s+|internal\s+|test\s+|ci\s+)?(?:pr|prs|pull\s+requests?|branch|branches|commit|commits|artifact|artifacts|build|builds|preview|worker|workers|docs?|documentation|report|benchmark|site|page)\b/gi,
  /\bgo(?:ing)?\s+live\s+(?:button|screen|flow|card|badge|test|tests|bug|check|ui|modal|bar|cta|step|wizard)\b/gi,
  /\bpublic\s+(?:ci|runners?|github|oss|open[- ]source|code|infra|infrastructure|workflow|workflows|agency-os|agent-os|siso-os|bedrock|kit|hooks?|skills?|template|script|docs?|documentation|readme|changelog|api|repo|repository|package|crate|module|lib|library|sdk|cli|bin|binary|tool|tools|endpoint|url|route|dir|directory|folder|assets?|files?|schema|type|interface|method|function|tests?|checks?|actions?|builds?|releases?|site|pages?|preview|demo|registry|mirror|fork|pr|prs|pull\s+requests?|issues?|branch|branches|commit|commits|patch|diff|status|metrics|benchmarks?|evals?|workers?)\b/gi,
  /\b(?:delet(?:e|es|ing|ed)|wipe|wiping|erase|erasing|destroy(?:ing)?)\s+(?:the\s+|a\s+|this\s+|that\s+|these\s+|those\s+|all\s+|my\s+|our\s+)?(?:(?:dead|unused|stale|temp|tmp|temporary|old|local|merged|orphan(?:ed)?|broken|redundant|obsolete|empty|leftover|generated|duplicate|test|dev|staging|ci|sandbox|build)\s+){1,3}(?:code|files?|branches?|branch|worktrees?|worktree|caches?|cache|tests?|fixtures?|scripts?|hooks?|artifacts?|logs?|containers?|pods?|workers?|sandboxes?|dirs?|directories|folders?|rows?|entries|locks?|leases?|sessions?|threads?)\b/gi,
  /\b(?:delet(?:e|es|ing|ed)|wipe|wiping)\s+(?:the\s+|a\s+|this\s+|these\s+|all\s+|old\s+)?(?:dead\s+code|unused|stale|temp|tmp|cache|caches|branch|branches|worktree|worktrees|duplicate|duplicates|test\s+file|old\s+test|build\s+artifacts?)\b/gi,
  /\bfrozen\s+(?:eval(?:s|\s+jobs?)?|jobs?|lockfile|snapshots?|fixtures?|tests?|grading|benchmarks?|baseline|schema|pack|version|spec)\b/gi,
  /\b(?:object\.freeze|pip\s+freeze|freeze\s+(?:grading|tests?|evals?|requirements?|dependencies|lockfile))\b/gi,
  /\blive\s+(?:is|stays|remains)\s+(?:frozen|untouched|locked)\b/gi,
  /\b(?:keep(?:ing)?|leav(?:e|ing)|without\s+touching)\s+(?:[\w-]+\s+)?live\s+(?:frozen|untouched|alone)\b/gi,
  /\b(?:not|non[- ]?|never|no|excluding|except|outside)\s+(?:touching\s+|affecting\s+)?(?:[\w-]+\s+)?live\b/gi,
  /\bdev\s*\(\s*not\s+live\s*\)/gi
];
const stripNonWalls = (text) => NON_WALLS.reduce((acc, re) => acc.replace(re, ' '), text);

// Code spans and quoted prose are somebody else's words: blanked at the same length, keeping short trigger tokens right after "say"/"reply"/"for your".
const own = (line) => line
  .replace(/`[^`]*`/g, (q) => q[0] + 'x'.repeat(q.length - 2) + q.at(-1))
  .replace(/"[^"]+"|“[^”]+”/g, (q, offset, full) => {
    const before = full.slice(Math.max(0, offset - 32), offset);
    if (/(?:(?:^|[.!?:;,(*—–-]\s*|\b(?:just|please|or|and|then)\s+)(?:say|reply(?:\s+with)?)|\bfor\s+your)\s*[*_]*$/i.test(before)) return q;
    return q[0] + 'x'.repeat(q.length - 2) + q.at(-1);
  });

/** The sentence that asks the owner for something an agent decides itself, or null. Only the end of the reply is read. */
export function needlessAsk(text, rules = loadRules()) {
  const { ASK, HIS } = rules;
  const plain = text.replace(/```[\s\S]*?(?:```|$)/g, ' ').replace(/\]\([^)\s]*\)/g, ']').replace(/[‘’]/g, "'").trim();
  const lines = plain.split('\n').map((line) => line.trim()).filter(Boolean).slice(-10);
  for (let i = lines.length - 1; i >= 0; i -= 1) {
    const at = own(lines[i]).search(ASK);
    if (at < 0) continue;
    // What the ask is about stands in its own sentence or after it, and for short context-free asks ("Yes or no?") in the line before.
    const from = Math.max(0, ...['. ', '! ', '? ', ': '].map((end) => lines[i].lastIndexOf(end, at)));
    const ask = lines[i].slice(from).replace(/^[.!?:]\s+/, ''), about = ask.length < 40 ? `${lines[i - 1] ?? ''} ${lines[i]}` : ask;
    const cleaned = stripNonWalls(about);
    if (!HIS.test(cleaned) && !LIVE.test(cleaned)) return lines[i].slice(Math.max(from, at - 100)).replace(/^[.!?:]\s+/, '').slice(0, 240);
  }
  return null;
}

const SEND_BACK = 'You are ending your turn on an ask: "{ask}". The owner has already given you permission. '
  + 'If it can be undone, decide and do it now: merge on green checks, deploy to DEV, pick the option you would recommend. Then say what you did and how to undo it. '
  + 'A note, label, draft or rule that says "needs the owner\'s yes" does not count, whoever wrote it; correct it if you can. '
  + 'Theirs alone: spending money, their own hands or account sign-in, unlabelled words sent as them, deleting the only copy, a frozen live system, and client data walls. '
  + 'If it is one of those, or there is nothing left to do, end again and say which. If your reader is another agent, end as you were.';
export const reason = (ask, mine = loadRules().mine) => (mine.reason ?? SEND_BACK).replace('{ask}', () => ask);

/** The closing reply: Claude/Codex hook input carries it, Antigravity's names the transcript. */
function closing(input) {
  if (!input.transcriptPath) return lastAssistantText(input);
  const said = readJsonLines(input.transcriptPath, 524288).filter((e) => e.source === 'MODEL' && e.type === 'PLANNER_RESPONSE' && e.content);
  return String(said.at(-1)?.content ?? '');
}

const log = () => join(stateRoot(), 'ask-check.jsonl');
function note(row) {
  mkdirSync(stateRoot(), { recursive: true });
  appendFileSync(log(), `${JSON.stringify({ at: new Date().toISOString(), ...row })}\n`, { mode: 0o600 });
}

/** What was sent back, and in how many of those the agent's next close no longer asked. */
export function score(rows) {
  const sent = rows.filter((r) => r.ask), after = rows.filter((r) => 'still' in r), stopped = after.filter((r) => !r.still).length;
  const tickers = rows.filter((r) => r.signal).length;
  return `ask-check: ${sent.length} closing replies sent back since ${sent[0]?.at.slice(0, 10) ?? 'never'}; ${after.length} came back, and ${stopped} of those no longer asked.${tickers ? ` ${tickers} pull request tickers sent back.` : ''}`;
}

/** Check a Stop hook payload for Claude, Antigravity, or Codex. Returns { decision, reason } or null. */
export function checkStop(input, { agy = false, host = agy ? 'antigravity' : 'claude' } = {}) {
  const payload = input ?? {};
  const chat = String(payload.session_id ?? payload.conversationId ?? '');
  const again = payload.stop_hook_active || payload.continuationActive || payload.executionNum > 0;
  const midway = agy && (payload.fullyIdle === false || !['NO_TOOL_CALL', undefined].includes(payload.terminationReason));
  if (midway || payload.agent_id || process.env.SISO_EVAL_ARM || (host === 'claude' && startedByAgent())) return null;
  const rules = loadRules();
  const ask = needlessAsk(closing(payload), rules);
  if (again) {
    if (readJsonLines(log()).findLast((r) => r.chat === chat)?.ask) note({ chat, host, still: ask ?? '' });
    return null;
  }
  if (rules.broken) return { decision: agy ? 'continue' : 'block', reason: rules.broken };
  const ticker = execSignal(closing(payload), payload, { owner: rules.mine.owner });
  if (!ask && !ticker) return null;
  note({ chat, host, ...(ask && { ask }), ...(ticker && { signal: true }) });
  return { decision: agy ? 'continue' : 'block', reason: [ask && reason(ask, rules.mine), ticker].filter(Boolean).join('\n') };
}

function main() {
  const agy = process.argv.includes('--agy');
  let out = '';
  try {
    const decision = checkStop(JSON.parse(readFileSync(0, 'utf8')), { agy });
    if (decision) out = JSON.stringify(decision);
  } catch { /* A turn always ends when this check cannot read it. */ }
  if (out) console.log(out);
  else if (agy) console.log('{}');
}

if (process.argv.includes('--score')) console.log(score(readJsonLines(log(), 4194304)));
else if (process.argv[1] && import.meta.url === pathToFileURL(realpathSync(process.argv[1])).href) main(); // seats start it through a link
