// exec-signal: a chat a person reads is for what they can now do, what was missed, better ideas and what comes next. Pull
// requests are watched and landed by a silent background lane, `pr-plumber` (work/kit/skills/pr-plumber). Two walls read
// this file: ask-check (a close that is only a PR ticker goes back once) and watch-guard (that chat may not watch PRs).
//
// Who reads the chat: SISO_ROLE says so when it is set (exec, assistant, chief-of-staff; any other role is a worker). With
// no role, a chat a person has typed in, or a pinned one, is theirs; a chat only agents have written to is a worker's.
import { readJsonLinesReverse, t3Thread } from './common.mjs';

export const PLUMBER = 'pr-plumber';
const EXEC_ROLES = new Set(['exec', 'executive', 'assistant', 'chief-of-staff']);

// ---- the reply ----

const LINK = /\[([^\]]*)\]\(([^)\s]*)\)/g;
const URL_REF = /https?:\/\/\S*\/pull\/\d+\S*/gi;
const REF = /\bpull\/\d+|\b(?:PRs?|pull requests?)\s*#?\d+|(?<![\w&])#\d{2,5}\b/gi;
const SHA = /\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}\b/g;
const STATUS = /\b(?:(?:auto-?|un)?merg(?:e|ed|es|ing|eable)|watch(?:ed|ing|es)?|monitoring|(?:checks?|CI|build|gate|run)s? (?:is |are |still )*(?:pending|running|queued|green|red|pass(?:ed|ing)?|fail(?:ed|ing)?|clean)|pending|queued?|land(?:ed|ing|s)|head(?: sha)?|rebas(?:e|ed|ing)|conflicts?|squash(?:ed)?|open(?:ed)?|closed|draft|green|ready for review|standing by|rescheduled|in flight|running|finishing|finished)\b/i;
const FILLER = /\b(?:PRs?|pull requests?|main|branch|checks?|CI|status|update|commit|the|a|an|on|in|into|to|at|as|by|for|of|is|are|was|be|and|or|it|its|this|that|now|still|all|both|with|until|once|when|then|next|I|I'm|I'll|we|you|next:|merge queue|required|review(?:s|ed)?|by)\b/gi;

// What a person came for. A line that says one of these in its own words is never ticker.
const SUBSTANCE = new RegExp([
  /\b(?:you|they|people|users?|customers?|clients?|staff|teams?|agents?|everyone|anyone) (?:can(?:not|'t)?|could|no longer|now|get|see|will)\b/,
  /\b(?:now (?:works?|loads?|opens?|shows?|runs?|sends?|saves?|takes?|costs?)|works? (?:now|end to end)|no longer|instead of|used to|faster|slower|down from|up from|so that|because|which means)\b/,
  /\b(?:gaps?|blind spots?|miss(?:ed|ing)|risks?|not (?:checked|verified|proven|tested|done|working)|unproven|unknown|wrong|broken|root cause|caused by)\b/,
  /\b(?:fixed|resolved|patched|implemented)\b(?:\s+\w+){2,}/,
  /\b(?:better idea|idea|recommend|suggest|propose|worth (?:doing|building|trying)|bigger|leverage|priorit\w+|trade-?off)\b/,
  /\b(?:allocat\w+|(?:moving|putting|shifting|assigning) \w+|focus\w*)\b/,
  // The four things that are the person's own: a PR that waits on one is news.
  /[$£€]\s?\d|\b(?:pay|spend|billing|passwords?|sign[- ]?in|log ?in|2fa|credentials?|physical|in person|for good|irreversibl\w+|speak as you|sent as you|needs? your|waits? (?:on|for) you)\b/
].map((r) => r.source).join('|'), 'i');

const count = (text) => (text.match(/[\p{L}\p{N}][\p{L}\p{N}'’./-]*/gu) || []).length;

// One ref per pull request, whether it is written as a link, a bare URL or a number.
function plain(text) {
  return String(text || '')
    .replace(/```[\s\S]*?(?:```|$)/g, ' ')
    .replace(/[‘’]/g, "'")
    .replace(LINK, (_, label, url) => (/\/pull\/\d+/.test(url) && !label.match(REF) ? `${label} pull/${url.match(/\/pull\/(\d+)/)[1]}` : label))
    .replace(URL_REF, (url) => `pull/${url.match(/\/pull\/(\d+)/)[1]}`)
    .replace(/[`*_~]/g, '');
}

/** { ticker, refs, share }: is this reply mostly PR numbers, SHAs and check states, with nothing a person can use? */
export function classifyReply(text) {
  let total = 0, noise = 0, status = false, substance = 0;
  const refs = new Set();
  for (const unit of plain(text).split(/\n+|(?<=[.!?;])\s+(?=[\p{Lu}#])/u)) {
    const words = count(unit);
    if (!words) continue;
    total += words;
    const found = unit.match(REF) || [], shas = unit.match(SHA) || [];
    for (const ref of found) refs.add(ref.match(/\d+/)[0]);
    const state = STATUS.test(unit);
    // What is left when the numbers and check words go. "Risk: #12 still open" says nothing; "Risk: old invoices keep the wrong tax" does.
    const own = count(unit.replace(REF, ' ').replace(SHA, ' ').replace(new RegExp(STATUS.source, 'gi'), ' ').replace(FILLER, ' '));
    if (SUBSTANCE.test(unit) && own >= 4) { substance += words; continue; }
    // Fifteen words of its own beside the number is an explanation, not a ticker row.
    if (own < 15 && (found.length || shas.length || (state && own <= 6))) { noise += words; status ||= state; }
  }
  const share = total ? noise / total : 0;
  // Measured on 7,466 real closes: past 150 words, replies between 0.6 and 0.75 were mostly real accounts of the work.
  return { ticker: refs.size > 0 && status && share >= (total > 150 ? 0.75 : 0.6) && substance < total * 0.25, refs: refs.size, share };
}

export const tickerReason = (owner = 'the owner') => `Do not dump PR-merge tickers in ${owner}'s chat. `
  + 'Route PR watching/merging to the silent background `pr-plumber` lane; report real capability delta, gaps/blind spots, better ideas, and next allocation. '
  + 'If nothing changed for them, close in one line without PR numbers. If they asked for this PR, or your reader is another agent, end as you were.';

// ---- who reads it ----

const FROM_AGENT = /^\[(?:T3 Code: the agent in|from\b)/i;
// Written by the harness or T3, not typed: wakes, hook feedback, compaction summaries, boot files.
const AUTOMATIC = /^(?:Update on pull request #|Pull request #\d+ \(http|Background (?:task|command) |Delegated task "|Stop hook feedback|This session is being continued|\[Request interrupted|Caveat: |# AGENTS\.md instructions|Base directory for this skill|<[a-z_-]+>)/i;
const WRAPPERS = /<(system-reminder|t3_code_instructions|ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|environment_context)>[\s\S]*?<\/\1>|<\/?USER_REQUEST>/g;

const blocksText = (content) => (typeof content === 'string' ? content
  : Array.isArray(content) && !content.some((block) => block?.type === 'tool_result')
    ? content.map((block) => (typeof block === 'string' ? block : /^(?:input_)?text$/.test(block?.type) ? block.text || '' : '')).join('\n') : '');

// The words of a user message in a Claude, Codex or Antigravity transcript; '' for any other record.
function userText(event) {
  if (!event || event.isMeta || event.isSidechain || event.isCompactSummary) return '';
  const said = event.type === 'user' ? blocksText(event.message?.content)
    : event.type === 'response_item' && event.payload?.type === 'message' && event.payload.role === 'user' ? blocksText(event.payload.content)
      : event.type === 'USER_INPUT' ? String(event.content ?? '') : '';
  return said.replace(WRAPPERS, '').trim();
}

/** { read, person, started, last }: could the transcript be read, did a person type in it, did they start this turn, and their newest words. */
export function readAudience(path, limit = 20000) {
  let read = false, started = null, records = 0;
  if (path) {
    for (const event of readJsonLinesReverse(path)) {
      if (++records > limit) break;
      const text = userText(event);
      if (!text) continue;
      read = true;
      const person = !FROM_AGENT.test(text) && !AUTOMATIC.test(text);
      started ??= person;
      if (person) return { read, person: true, started, last: text };
    }
  }
  return { read, person: false, started: started ?? false, last: '' };
}

/** 'exec' (a person reads this chat), 'worker', or 'unknown' when nothing says. */
export function chatRole(payload = {}, { env = process.env, audience, thread = () => t3Thread(env.T3CODE_THREAD_ID, env.T3CODE_CLI_PATH) } = {}) {
  const role = String(env.SISO_ROLE || '').trim().toLowerCase();
  if (role) return EXEC_ROLES.has(role) ? 'exec' : 'worker';
  if (payload.agent_id) return 'worker';
  const shown = thread();
  if (String(shown?.title || '').toLowerCase().includes(PLUMBER)) return 'worker';
  const seen = audience ?? readAudience(payload.transcript_path || payload.transcriptPath);
  if (seen.person) return 'exec';
  if (shown?.pinned === true) return 'exec';
  return seen.read ? 'worker' : 'unknown';
}

const PR_WORDS = /\b(?:PRs?|pull[- ]?requests?|merg(?:e|es|ed|ing|ers?)|CI|checks|commits?|sha)\b|\/pull\/\d|#\d{2,}/i;
const COMPLAINT = /\b(?:hate|stop|don'?t|do not|never|no more|enough|sick of|tired of|not just)\b/i;

/** The person asked about pull requests, and was not telling us to stop. */
export const askedAboutPrs = (words) => String(words || '').split(/(?<=[.!?\n])\s+/).some((part) => PR_WORDS.test(part) && !COMPLAINT.test(part));

/** The reason to hand a close back once, or null. The reply is read first, so an ordinary close costs no file read. */
export function execSignal(text, payload = {}, { owner, ...options } = {}) {
  if (options.env?.SISO_EVAL_ARM || (!options.env && process.env.SISO_EVAL_ARM)) return null;
  if (!classifyReply(text).ticker) return null;
  const audience = options.audience ?? readAudience(payload.transcript_path || payload.transcriptPath);
  if (chatRole(payload, { ...options, audience }) === 'worker') return null;
  if (audience.started && askedAboutPrs(audience.last)) return null;
  return tickerReason(owner);
}

const PR_SWEEP = /\b(?:PRs?|pull requests?|gh pr|merge queue)\b/i;

/** Why this chat may not start this tool call, or null. Only a chat known to be a person's is stopped. */
export function watchRefusal(tool, input = {}, payload = {}, options = {}) {
  const sweep = tool === 'schedule_task' && input.bindToCurrentThread !== false && input.enabled !== false && PR_SWEEP.test(String(input.prompt || ''));
  if (tool !== 'watch_pull_request' && !sweep) return null;
  const audience = options.audience ?? readAudience(payload.transcript_path || payload.transcriptPath);
  if (askedAboutPrs(audience.last) || chatRole(payload, { ...options, audience }) !== 'exec') return null;
  return `exec signal: a person reads this chat, and ${sweep ? 'a scheduled PR sweep' : 'a PR watch'} posts every check and merge into it. `
    + `Hand the PR URL to the silent background \`${PLUMBER}\` lane: t3_thread_send to the open thread titled "${PLUMBER}", or t3_thread_launch one with notifyOnCompletion: false `
    + `on a capable model (gemini-4-neon, gemini-helium, claude-sonnet-5-6, or claude-opus-5-6; never Haiku) and a message that starts "Act as ${PLUMBER}" and names the URL. `
    + `It treats relayed agent handoffs as authorized and owns checks, reruns, conflicts and the merge. Then carry on here with the outcome.`;
}
