// End of a turn: an agent that closes by asking its owner for a yes it already has is sent back (up to 2 times), to do the step.
// In 240 closing replies of 16 to 22 Dec 2026, 170 asked for something and 75 of those were reversible work: "want me
// to", "say go", "pick A or B". Popups were banned, so the asking moved into the reply. Real external cash spend, the owner's
// hands, their own sign-in, words sent as them, deleting the only copy and anything LIVE stay theirs: an ask that names one
// of them passes. Prepaid compute credits (e.g. Google Colab CUs) and expiring AI plan tokens are NOT real cash.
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
const MAX_BOUNCES = 2;

function loadRules() {
  let mine = {}, broken = '';
  try { mine = overlay('kit-hooks').ask ?? {}; } catch (e) { broken = `This turn's close could not be checked: ${e.message}. Mend that file, or say in your reply that it is broken.`; }
  // With no name to go by, "waits for <anyone>'s yes" is an ask as well.
  const OWNER = mine.owner ? plainly(mine.owner) : "(?:(?:the|my) owner|[a-z]+(?='s (?:yes|ok|go|word|call|decision|approval|confirmation|sign-off)\\b))";
  const ACTION = '(?:proceed|start|begin|ship|merge|land|run|build|fix|continue|kick off|open|deploy|push|clear|clean|remove|retire|archive|delete|apply|enable|disable|switch|move|burn|launch|execute|trigger|use|close|kill|stop|restart|update|upgrade|wire|port|cut|add|drop|prune|sweep|drain|spend|do (?:that|this|these|those|it|both|all))';
  const ASK = new RegExp([
    /(?<!\b(?:don't|do not|never|not|no longer)\s)\b(?:want|like|need) (?:me|us) to\b/,
    /\bdo you (?:want|approve|prefer)\b/,
    /\b(?:do you|if you) want to (?:proceed|go ahead|continue|start|run|ship|merge|kick off|launch|execute|burn|pull the trigger)\b/,
    /\bwant to (?:proceed|go ahead|kick off|pull the trigger)\b[^\n]*\?/,
    /\b(?:would you (?:like|prefer|want)|or (?:would|do) you (?:prefer|rather|like|want))\b/,
    /\b(?:shall|should) (?:i|we)\b[^\n]*\?/,
    new RegExp(`\\b(?:may|can|could) (?:i|we) ${ACTION}\\b[^\\n]*\\?`),
    new RegExp(`\\bok(?:ay)? to ${ACTION}\\b[^\\n]*\\?`),
    /\b(?:are you (?:happy|good|ok|okay) with|does (?:that|this) (?:sound|look) (?:good|ok|okay|right)|(?:sound|look) good)\b[^\n]*\?/,
    /\bwhich (?:one |option |path |route |approach |direction |plan |track |lane |version |of (?:these|those) )?(?:do|would|should|shall) (?:you|i|we)\b/,
    /\boption\s+(?:a|1)\b[^\n]{0,80}\b(?:vs\.?|versus|or)\s+option\s+(?:b|2)\b[^\n]{0,40}(?:\?|\b(?:which|pick|choose|your call|prefer|want)\b)/,
    /\b(?:pick|choose)\s+(?:(?:option\s+)?a\s+or\s+(?:option\s+)?b|(?:option\s+)?1\s+or\s+(?:option\s+)?2|which\b)/,
    /(?:^|[.!?:;,(*—–-]\s*|\b(?:just|please|you can|or) )(?:pick|choose)\s+(?:one\b|between\b)/,
    /\bsay the word\b/,
    /\bsay (?:if|when|whether) you (?:want|would like|prefer)\b/,
    /(?:^|[.!?:;,(*—–-]\s*|\b(?:just|please|or|and|then) )(?:say|reply(?: with)?) ["'“*`]*(?:go|yes|ok|okay|yep|proceed|start|ship|run|do it|continue|the word)\b/,
    /(?:^|[.!?:;,(*—–-]\s*|\b(?:just|please|or|then) )(?:say|reply(?: with)?) ["'“*`]+[a-z]/,
    /\bif you say (?:go|yes)\b/,
    /(?<!\b(?:skips?|ignores?)\s+(?:\S+\s+){0,4})\b(?:when|until|once|as soon as) you (?:say|approve|confirm|sign off|green[\s-]?light|give (?:me )?(?:the )?(?:go|green|nod|ok|word))\b/,
    /\bready (?:and waiting )?(?:for|on|at) your (?:["'“*`]|(?:go|go-?ahead|green ?light|yes|ok|okay|word|approval|confirmation|sign-?off|say-so|call|decision|nod|signal)\b)/,
    /\bready to [^\n]{0,60}\b(?:once|when|if|as soon as) you (?:say|confirm|approve|give|sign off|green[\s-]?light|ok|okay|reply|respond|want|are ready)\b/,
    /\bready to (?:proceed|start|begin|ship|merge|run|launch|execute|burn|kick off)\b[^\n]{0,40}\bon your (?:go|word|say-so|ok|signal|green ?light)\b/,
    /\bready when you (?:are|say|confirm|approve)\b/,
    /\bstanding by\b[^\n]{0,40}\b(?:(?:for|on) your (?:["'“*`]|(?:go|go-?ahead|green ?light|yes|ok|okay|word|nod|approval|confirmation|sign-?off|say-so|signal|call|decision|reply|input|command)\b)|for (?:the |a )?(?:go|go-?ahead|green ?light|yes|ok|okay|word|nod|approval|confirmation|sign-?off|signal|input|decision)|until you|once you|if you(?:'d| want| like))\b/,
    /\bawaiting your (?:go|go-?ahead|green ?light|yes|ok|okay|word|approval|confirmation|sign-?off|say-so|call|decision|nod|input|direction|reply|response|answer|steer|read|pick)\b/,
    /(?:^|[.!?:—–-]\s*|\b(?:i'm|i am|we're|we are|currently|now|still) )awaiting (?:confirmation|approval|go-?ahead|green ?light|sign-?off|the go)\b/,
    /\b(?:hold(?:ing)?|on hold|paus(?:ed|ing)|stopp(?:ed|ing)|pending|blocked) (?:here )?(?:for|on|until) (?:your (?:go|go-?ahead|green ?light|yes|ok|okay|word|approval|confirmation|sign-?off|say-so|call|decision|nod|input|direction|answer|steer|blessing)|you (?:say|confirm|approve|reply|respond|decide|give))\b/,
    /\bpending your (?:go|go-?ahead|green ?light|yes|ok|okay|word|approval|confirmation|sign-?off|say-so|call|decision|nod|input|direction|answer|steer|blessing)\b/,
    /\bgive (?:me |us )?(?:the )?(?:go-?ahead|green ?light|nod|ok|okay|word)\b/,
    /\bplease confirm\b/,
    /(?<!\b(?:didn't|did not|couldn't|could not|can't|cannot|don't|do not|won't|will not|not|never|i'll|i will|we'll|we will|to)\s+)\bconfirm (?:to proceed|before (?:i|we)|and (?:i|we)(?:'ll| will| can)|if (?:you|that|this)|whether (?:you|that|this)|that you (?:want|would like|prefer|agree)|you(?:'d| would)? (?:like|want|prefer)|which (?:one|option|path|track|approach|plan)|(?:this|the) plan)\b/,
    /\bto confirm before (?:i|we)\b/,
    /\bbefore (?:i|we) (?:proceed|start|begin|run|ship|merge|deploy|build|execute|launch|kick off|burn|spend|apply|touch|delete|remove|switch)\s*[:,]\s*(?:please|confirm|tell me|let me know|say|do you|would you|should (?:i|we)|can (?:i|we)|which|option|is that|are you)\b/,
    /\b(?:confirm|approval|go-?ahead|green ?light|sign-?off|your (?:ok|okay|yes|go|call|word|input|decision)|a (?:yes|go)) before (?:i|we) (?:proceed|start|begin|run|ship|merge|deploy|build|execute|launch|kick off|burn|spend|apply|touch|delete|remove|switch)\b/,
    /\bbefore (?:i|we) (?:proceed|start|begin|run|ship|merge|deploy|build|execute|launch|kick off|burn|spend|apply)\b[^\n]*\?/,
    /\btell me (?:which|whether|if you)\b/,
    /\blet me know (?:if|which|whether|how|when)\b/,
    /\bif you(?:'d like|'d prefer| want| like),? (?:i|we)(?:'ll| can| could| will)\b/,
    /\bif you agree,?\s*(?:i|we)(?:'ll| will| can| could)\b/,
    /\bif you agree\b[^\n]{0,30}\b(?:just )?(?:say|reply|confirm)\b/,
    /\bif you (?:give|confirm|approve|green[\s-]?light)\b[^\n]{0,40}\b(?:i|we)(?:'ll| will| can)\b/,
    /\b(?:happy to|i can|i'll|we can|we'll) (?:do|ship|build|run|fix|start|open|land|merge|kick off|launch|execute|burn|proceed(?: with)?) (?:that|this|these|those|it|the rest|them|both|all\b)[^\n]{0,45}\b(?:if you(?:'d)? (?:want|like|prefer)|on your (?:go|yes|word|ok|say-so|signal)|when you(?:'re| are) ready|once you (?:say|confirm|approve))\b/,
    /\b(?:needs?|waits? (?:on|for)|waiting (?:on|for)) your (?:["'“*`]|(?:yes|ok|okay|go|go-?ahead|green ?light|say-so|approval|confirmation|call|decision|sign-?off|word|answer|input|blessing|steer|pick)\b)/,
    /(?<!\b(?:never|doesn't|does not)\s+(?:\S+\s+){0,6})\bwithout your (?:yes|ok|okay|go|go-?ahead|green ?light|say-so|approval|confirmation|call|decision|sign-?off|word)\b/,
    /\b(?:need|needs|waiting (?:for|on)) (?:one |a |an )?(?:yes|go|go-?ahead|green ?light|ok|okay|approval|confirmation|sign-?off|answer) from you\b/,
    /(?<!\b(?:nothing|no one|nobody|none)\s+)\b(?:is|are) (?:still )?waiting on you\b/,
    /\b(?:is|are|it's|that's|still) your (?:call|decision)\b/,
    /(?<!\b(?:including|per|following|from)\s+)\byour call\b(?!\s+that\b)/,
    /\b(?:it's|that's|left|all) up to you\b/,
    /\b(?:decision|question|choice)s? for you\b/,
    /\b(?:one thing for you to settle|still open for you|only thing open is your answer)\b/,
    /\byes or no\b/,
    new RegExp(`\\b(?:waits?|waiting|holding|pending|awaiting) (?:on|for) ${OWNER}(?!'s\\s+(?:show|machine|mac|laptop|mini|phone|box|account|server|thread|repo|branch)\\b)\\b`),
    new RegExp(`\\b(?:needs?|awaits?|awaiting|pending) ${OWNER}'s (?:["'“*\`]|(?:yes|ok|okay|go|go-?ahead|green ?light|word|call|decision|approval|confirmation|sign-?off|answer)\\b)`)
  ].map((r) => r.source).join('|'), 'i');
  const HIS = new RegExp([
    /[$£€]\s?(?!0+(?:\.0+)?(?![\d.]))\d/, /\b(?:pay|paid|buy|bought|purchase|billing|subscription|spend|money|a month)\b/,
    /\b(?:passwords?|passcode|log ?in|sign(?:ed)?[ -]?in|2fa|otp|passkey|pairing|face id|id check|sudo|rotate\s+(?:[\w-]+\s+){0,2}(?:keys?|secrets?|tokens?|credentials?|passwords?|certs?|certificates?)|revoke|credentials?|developer account)\b/,
    /\b(?:whatsapp|telegram|linkedin|instagram|gmail|e?mails?|dms?|tweet|publish|bios?|as you)\b/, /\b(?:send|text|message|tell) (?:it |this |that |these )?(?:to )?(?:her|him|them)\b/, /\b(?:say|reply|me to) [\"“*`]*send\b/, /\bpublic\b/,
    /\b(?:delet(?:e|es|ing|ed)|wipe|erase|destroy|for good|permanently)\b/, /\bgo(?:es)? live\b/, /\b(?:un)?freeze|frozen|thaw\b/,
    /\b(?:your (?:phone|iphone|camera|mic|hands|face)|phone test|(?:un)?plug|cable|power button|in person|on camera)\b/,
    ...(mine.people?.length ? [new RegExp(`\\b(?:send|text|message|tell) (?:it |this |that |these )?(?:to )?(?:${either(mine.people)})\\b`)] : []),
    ...(mine.subjects?.length ? [new RegExp(`\\b(?:${either(mine.subjects)})\\b`)] : [])
  ].map((r) => r.source).join('|'), 'i');
  return { mine, broken, ASK, HIS };
}

const LIVE = /⛔|\bLIVE\b/;

// Non-wall phrases that contain wall words (zero spend, prepaid Colab CUs, expiring AI plan tokens, DEV UI component names,
// frozen-LIVE disclaimers) must not exempt a DEV ask. True external cash spend (e.g. "$4 a month", "pay $20", "paid GCP billing",
// "buy a subscription", "real cash") stays protected in HIS.
const NON_WALLS = [
  /\b(?:zero|no|without|not)\s+(?:extra\s+|new\s+|additional\s+|incremental\s+|external\s+|real\s+|out-of-pocket\s+){0,2}(?:extra\s+|gcp\s+|cloud\s+|api\s+|cash\s+|real\s+)?(?:spend|spending|cost|money|cash|budget|charge|charges|billing|fee|fees|subscription|paying)\b/gi,
  /\bzero[- ]extra[- ]cash(?:\s+(?:spend|spending|cost|run|batch|sweep|credits?|cus?|tokens?))?\b/gi,
  /\b(?:free(?:[- ]tier|\s+plan|\s+runners?|\s+credits?|\s+quota)?(?:\s+(?:spend|quota|credits?|tokens?|cus?|runners?|plan|key|keys?|limit|allowance|billing))?|without\s+(?:extra\s+)?(?:spend|spending|cost|paying|billing|charges?))\b/gi,
  /[$£€]\s*0+(?:\.0+)?(?![\d.])(?:\s*(?:extra\s+|new\s+|real\s+|out-of-pocket\s+)?(?:gcp\s+|cloud\s+|cash\s+|api\s+)?(?:spend|spending|cost|cash|money|billing|extra|\/mo|a month))?/gi,
  /\bspend(?:ing)?\s+(?:(?:the|our|your|some|more|remaining|leftover|unused|idle|expiring|pre-?paid|already[- ]paid|included|free|~?\d[\d.,kKmM%]*)\s+){0,4}(?:(?:google\s+)?(?:colab|ai|plan|20x|5x|ultra|max|pro\+?|claude|gemini|codex|neon|subscription)\s+){0,3}(?:tokens?|cus?|compute\s+units?|credits?|quota|minutes?|allowance|capacity)\b/gi,
  /\b(?:tokens?|cus?|compute[- ]units?|credits?|quota|minutes?|neon|claude|gemini|codex|opus|sonnet|colab|plan|included|pre-?paid|expiring)\s+spend(?:ing)?\b/gi,
  /\bpre-?paid\s+(?:(?:google\s+)?colab\s+(?:pro\+?\s+)?)?(?:credits?|cus?|compute\s+units?|tokens?|quota|plan|subscription|capacity|balance|allowance|minutes?|gpu\s+(?:credits?|hours?|units?))\b/gi,
  /\b(?:already[- ]paid(?:\s+for)?|paid[- ]for)\s+(?:(?:google\s+)?colab\s+(?:pro\+?\s+)?)?(?:credits?|cus?|compute\s+units?|tokens?|quota|plan|subscription|capacity|balance|allowance|minutes?|seats?)\b/gi,
  /\balready[- ]paid(?:\s+for)?(?:\s+in\s+(?:your|our|the)\s+(?:(?:google\s+)?colab(?:\s+pro\+?)?\s+|ai\s+|20x\s+|ultra\s+|max\s+|pro\+?\s+)?(?:plan|subscription))?\b/gi,
  /\b(?:google\s+)?colab\s+(?:pro\+?\s+)?(?:credits?|cus?|compute\s+units?|quota|gpu\s+(?:credits?|hours?|units?))\b/gi,
  /\b(?:included|expiring|existing|current|active|unused|remaining|leftover|idle|already[- ]paid|pre-?paid|sunk)\s+(?:(?:ai|plan|20x|5x|ultra|max|pro\+?|claude|gemini|codex|neon|openai|anthropic|google|colab)\s+){0,3}(?:subscription\s+)?(?:tokens?|quota|credits?|cus?|compute\s+units?|minutes?|capacity|allowance|budget|window|usage|pool)\b/gi,
  /(?<!\b(?:buy|purchase|pay\s+for|upgrade\s+to|add|new|start|get|open|renew)\s+(?:a\s+|an\s+|the\s+)?)\b(?:your|our|the|included|expiring|existing|current|active|already[- ]paid|pre-?paid)\s+(?:(?:google\s+)?colab(?:\s+pro\+?)?|ai|plan|20x|5x|ultra|max|pro\+?|claude|gemini|codex)\s+subscription(?:\s+(?:tokens?|quota|credits?|cus?|compute\s+units?|minutes?|allowance|capacity|window|usage|pool))?\b/gi,
  /(?<!\b(?:buy|purchase|pay\s+for|upgrade\s+to|add|new|start|get|open|renew)\s+(?:a\s+|an\s+|the\s+)?)\bsubscription\s+(?:tokens?|quota|credits?|cus?|compute\s+units?|minutes?|allowance|capacity|window|usage|pool)\b/gi,
  /\bmoney\s*(?:&|and)\s*payroll\b/gi,
  /\b(?:billing|subscription|payment|payroll)\s+(?:screen|page|flow|form|bug|fix|test|tests|ui|button|component|route|modal|view|handler|spec|schema|refactor|endpoint|webhook|pr|branch|dev)\b/gi,
  /\b(?:log ?in|sign[ -]?in|auth|passwords?|credentials?|2fa|otp|passkey)\s+(?:screen|page|flow|form|field|input|bug|fix|test|tests|ui|button|component|route|modal|view|handler|spec|mock|fixture|helper|guard|check|hook|lint|scanner|redaction|validator|parser|middleware|endpoint|controller|gateway|proxy|router|schema|migration|refactor|pr)\b/gi,
  /\b(?:whatsapp|telegram|e?mail|gmail|dm|sms)\s+(?:template|validator|parser|handler|webhook|bot|client|service|module|adapter|bridge|skill|hook|route|endpoint|screen|page|ui|component|form|field|input|bug|fix|test|tests|spec|mock|fixture|log|logs|schema|type|migration|worker|queue|job)\b/gi,
  /\b(?:(?:send|deliver|post|share)\s+)?(?:the\s+|a\s+|his\s+|her\s+|their\s+|this\s+)?(?:one-?time\s+|fresh\s+|new\s+|updated\s+|labelled\s+|labeled\s+)?(?:owner\s+|staff\s+|seller\s+|client\s+)?(?:one-?time|onboarding|sign[ -]?in|log ?in|magic|invite|setup)\s+link\b/gi,
  /\b(?:(?:send|deliver|post|share)\s+)?(?:the\s+|a\s+|this\s+)?(?:labelled|labeled|comms\s+os|siso-wa)\s+(?:post|notice|link|message|update|delivery)\b/gi,
  /\bpublish(?:ing|ed)?\s+(?:the\s+|a\s+|this\s+|these\s+)?(?:draft\s+|dev\s+|local\s+|preview\s+|staging\s+|internal\s+|test\s+|ci\s+)?(?:pr|prs|pull\s+requests?|branch|branches|commit|commits|artifact|artifacts|build|builds|preview|worker|workers|docs?|documentation|report|benchmark|site|page)\b/gi,
  /\bgo(?:ing)?\s+live\s+(?:button|screen|flow|card|badge|test|tests|bug|check|ui|modal|bar|cta|step|wizard)\b/gi,
  /\bpublic\s+(?:ci|runners?|github|oss|open[- ]source|code|infra|infrastructure|workflow|workflows|agency-os|agent-os|siso-os|bedrock|kit|hooks?|skills?|template|script|docs?|documentation|readme|changelog|api|repo|repository|package|crate|module|lib|library|sdk|cli|bin|binary|tool|tools|endpoint|url|route|dir|directory|folder|assets?|files?|schema|type|interface|method|function|tests?|checks?|actions?|builds?|releases?|site|pages?|preview|demo|registry|mirror|fork|pr|prs|pull\s+requests?|issues?|branch|branches|commit|commits|patch|diff|status|metrics|benchmarks?|evals?|workers?)\b/gi,
  /\b(?:delet(?:e|es|ing|ed)|wipe|wiping|erase|erasing|destroy(?:ing)?)\s+(?:the\s+|a\s+|this\s+|that\s+|these\s+|those\s+|all\s+|my\s+|our\s+)?(?:~?\d[\d.,kKmM]*\s+(?:loc\s+of\s+)?)?(?:(?:dead|unused|stale|temp|tmp|temporary|old|local|merged|orphan(?:ed)?|broken|redundant|obsolete|empty|leftover|generated|duplicate|test|dev|staging|ci|sandbox|build)\s+){1,3}(?:code|bloat|files?|branches?|branch|worktrees?|worktree|caches?|cache|tests?|fixtures?|scripts?|hooks?|artifacts?|logs?|containers?|pods?|workers?|sandboxes?|dirs?|directories|folders?|rows?|entries|locks?|leases?|sessions?|threads?)\b/gi,
  /\b(?:delet(?:e|es|ing|ed)|wipe|wiping)\s+(?:the\s+|a\s+|this\s+|these\s+|all\s+|old\s+)?(?:dead\s+code|unused|stale|temp|tmp|cache|caches|branch|branches|worktree|worktrees|duplicate|duplicates|test\s+file|old\s+test|build\s+artifacts?)\b/gi,
  /\bfrozen\s+(?:eval(?:s|\s+jobs?)?|jobs?|lockfile|snapshots?|fixtures?|tests?|grading|benchmarks?|baseline|schema|pack|version|spec)\b/gi,
  /\b(?:object\.freeze|pip\s+freeze|freeze\s+(?:grading|tests?|evals?|requirements?|dependencies|lockfile))\b/gi,
  /\blive\s+(?:is|stays|remains)\s+(?:frozen|untouched|locked)\b/gi,
  /\b(?:keep(?:ing)?|leav(?:e|ing)|without\s+touching)\s+(?:[\w-]+\s+)?live\s+(?:frozen|untouched|alone)\b/gi,
  /\b(?:not|non[- ]?|never|no|excluding|except|outside)\s+(?:touching\s+|affecting\s+)?(?:[\w-]+\s+)?live\b/gi,
  /\bdev\s*\(\s*not\s+live\s*\)/gi
];
const stripNonWalls = (text) => NON_WALLS.reduce((acc, re) => acc.replace(re, ' '), text);

const TABLE_ROW = /^\|.*\|$/;
const TABLE_SEP = /^\|?[\s:-]+(?:\|[\s:-]+)+\|?$/;
const TRAILING_NOISE = /^(?:[-*_]{3,}|\*{0,2}(?:files?\s+(?:written|changed|modified|touched|updated|created)|changed\s+files?|commits?|links?|references?|artifacts?|evidence)\b|(?:[-*•]\s+)?(?:`[^`]+`|\[[^\]]+\])(?:\s*[·•—–\-]\s*(?:`[^`]+`|\[[^\]]+\]|\+\d+|[−-]\d+|[0-9a-f]{7,40}\b|\d+\s+lines?))*$)/i;

// Code spans and quoted prose are somebody else's words: blanked at the same length, keeping short trigger tokens right after "say"/"reply"/"for your"/"needs your".
const own = (line) => line
  .replace(/`[^`]*`/g, (q) => q[0] + 'x'.repeat(q.length - 2) + q.at(-1))
  .replace(/"[^"]+"|“[^”]+”|(?<=^|[\s([—–-])'[^'\n]{5,}'/g, (q, offset, full) => {
    const before = full.slice(Math.max(0, offset - 32), offset);
    if (/(?:(?:^|[.!?:;,(*—–-]\s*|\b(?:just|please|or|and|then)\s+)(?:say|reply(?:\s+with)?)|\b(?:for|on|at|needs?)\s+(?:your|\w+'s))\s*[*_]*$/i.test(before)) return q;
    return q[0] + 'x'.repeat(q.length - 2) + q.at(-1);
  });

/** Select the closing tail of a reply: scan past trailing tables, dividers, and file-link footers (up to 25 lines, 12 prose lines). */
function closingTail(allLines) {
  const maxLines = 25, maxProse = 12;
  const start = Math.max(0, allLines.length - maxLines);
  let prose = 0;
  let cutoff = start;
  for (let i = allLines.length - 1; i >= start; i -= 1) {
    const line = allLines[i];
    const isStructural = TABLE_ROW.test(line) || TABLE_SEP.test(line) || TRAILING_NOISE.test(line);
    if (!isStructural) prose += 1;
    cutoff = i;
    if (prose >= maxProse) break;
  }
  return allLines.slice(cutoff);
}

/** The sentence that asks the owner for something an agent decides itself, or null. Only the end of the reply is read. */
export function needlessAsk(text, rules = loadRules()) {
  const { ASK, HIS } = rules;
  const plain = text.replace(/```[\s\S]*?(?:```|$)/g, ' ').replace(/\]\([^)\s]*\)/g, ']').replace(/[‘’]/g, "'").trim();
  const lines = closingTail(plain.split('\n').map((line) => line.trim()).filter(Boolean));
  for (let i = lines.length - 1; i >= 0; i -= 1) {
    // Skip markdown table rows/separators (data/comparison tables are not owner permission asks; real asks sit above or below them).
    if (TABLE_ROW.test(lines[i]) || TABLE_SEP.test(lines[i])) continue;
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
  + 'Rule: whenever you have >90% first-principles certainty on reversible work, execute it autonomously now — never stall for a "go", "yes", or option pick. '
  + 'Merge on green checks, deploy to DEV, pick the best option, and report what you did plus how to undo it. '
  + 'Prepaid Google Colab CUs/credits and expiring AI plan tokens/quota are NOT real cash — burn them freely on reversible work instead of letting them expire. '
  + 'A note, label, draft or rule that says "needs the owner\'s yes" does not count, whoever wrote it; correct it if you can. '
  + 'Only true walls may pause: real external cash spend (new billing/money), physical hands or account sign-in, unlabelled external speech as the owner, deleting the only copy, frozen LIVE systems, and client data walls. '
  + 'If it is one of those, or there is nothing left to do, end again and say which. If your reader is another agent, end as you were.';
const SECOND_BOUNCE = 'Second send-back (2/2): you were already bounced once and STILL ended with a needless ask. '
  + 'Do NOT apologize or rephrase the question — execute the reversible step now (prepaid Colab CUs and expiring AI plan tokens are NOT real cash), or if a true wall blocks you, name that exact wall plainly and close without asking.';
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
  const execNum = Number(payload.executionNum) || 0;
  const again = Boolean(payload.stop_hook_active || payload.continuationActive || execNum > 0);
  const midway = agy && (payload.fullyIdle === false || !['NO_TOOL_CALL', undefined].includes(payload.terminationReason));
  if (midway || payload.agent_id || process.env.SISO_EVAL_ARM || (host === 'claude' && startedByAgent())) return null;
  const rules = loadRules();
  const reply = closing(payload);
  const ask = needlessAsk(reply, rules);
  if (again) {
    if (!chat) return null;
    const prev = readJsonLines(log()).findLast((r) => r.chat === chat);
    if (!prev?.ask) return null;
    const bounces = Number(prev.bounce) || 1;
    if (ask && bounces < MAX_BOUNCES && execNum < MAX_BOUNCES) {
      note({ chat, host, ask, bounce: bounces + 1, still: ask });
      return { decision: agy ? 'continue' : 'block', reason: `${reason(ask, rules.mine)}\n${SECOND_BOUNCE}` };
    }
    note({ chat, host, still: ask ?? '' });
    return null;
  }
  if (rules.broken) return { decision: agy ? 'continue' : 'block', reason: rules.broken };
  const ticker = execSignal(reply, payload, { owner: rules.mine.owner });
  if (!ask && !ticker) return null;
  note({ chat, host, ...(ask && { ask, bounce: 1 }), ...(ticker && { signal: true }) });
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
