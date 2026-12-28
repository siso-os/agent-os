#!/usr/bin/env node
// PreToolUse (Claude, Codex, and Antigravity with --agy): what an agent draws wears the SISO look, whether it remembered the kit or not.
// html_render and html_preview: a page that brings no look of its own gets the kit's chat look laid under it (a CSS layer, so the page's
// own rules win), our colours in place of T3's stock ones, and the lion at its foot. The first bare page of a chat also gets one line naming the command that draws the whole page.
// The first new screen file of a chat gets one line naming what to start from. It never denies, and anything missing or broken says
// nothing. The look lives in siso's packages/ui/kit/chat, not here. SISO_UI_KIT=0 turns it off.
import { createHash } from 'node:crypto';
import { appendFileSync, existsSync, mkdirSync, readFileSync, realpathSync, writeFileSync } from 'node:fs';
import { homedir, tmpdir } from 'node:os';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';
import { readPayload, safeId, stateRoot, stripToolName, writeJsonAtomic } from './lib/common.mjs';
import { overlay } from './lib/overlay.mjs';

const MOST = 512_000;   // T3 refuses a longer page
const DRESSED = /<html[^>]*data-siso-(?:chat|off)|data-siso-look|siso\.css|siso-landing\.css|uihub:\s*siso:/;
const OWN_FLOOR = /(?:^|[\s},;>])(?:html|body|:root)[^{}]*\{[^}]*background(?:-color)?\s*:\s*(?!var\(|transparent|none|inherit|unset|initial)/i;
const NAMED_FLOOR = /(?:^|[\s},;>])(?:html|body|:root)[^{}]*\{[^}]*background(?:-color)?\s*:\s*var\((--[\w-]+)/gi;   // background: var(--bg), where the page itself says what --bg is
const TABLES = /(?:^|[\s},;>])(?:table|td|th)\b[^{}<>]*\{/i;

export function kit(env = process.env) {
  const roots = env.SISO_UI_KIT_DIR ? [env.SISO_UI_KIT_DIR] : ['live', 'main'].map((one) => join(homedir(), 'SISO_Workspace/_data/worktrees/siso', one, 'packages/ui/kit'));
  const root = roots.find((one) => existsSync(join(one, 'chat/chat.css')));
  if (!root) return null;
  const read = (name) => readFileSync(join(root, name), 'utf8');
  return { css: read('chat/chat.css'), js: read('chat/chat.js'),
    lion: read('assets/siso-lion.svg').replace('fill="#ffffff"', 'fill="currentColor"').replace(/<svg ([^>]*?) width="\d+" height="\d+">/, '<svg class="s-lion" role="img" $1>') };
}

/** The page with the look under it, or null when it already has one. */
export function dress(html, { css, js, lion }) {
  const own = [...html.matchAll(/<style[^>]*>([\s\S]*?)<\/style>/gi)].map((m) => m[1]).join('\n');
  if (DRESSED.test(html) || OWN_FLOOR.test(own) || [...own.matchAll(NAMED_FLOOR)].some(([, name]) => new RegExp(`${name}\\s*:`).test(own))) return null;
  // A page that draws its own table keeps its own lines: ours under them would make two.
  const under = `<style data-siso-look>${TABLES.test(own) ? css.replace(/^ {2}(?:table|th|td) \{.*\}\n/gm, '') : css}</style>`;
  const foot = `${/siso[-_ ]?lion/i.test(html) ? '' : `<footer class="s-sign">${lion}SISO</footer>`}<script>${js}</script>`;
  const at = /<head[^>]*>/i.exec(html) ?? /<html[^>]*>/i.exec(html) ?? /<!doctype[^>]*>/i.exec(html);
  const cut = at ? at.index + at[0].length : 0;
  const page = html.slice(0, cut) + under + html.slice(cut);
  const end = page.search(/<\/body>(?![\s\S]*<\/body>)/i);
  const done = end < 0 ? page + foot : page.slice(0, end) + foot + page.slice(end);
  return done.length > MOST ? null : done;
}

function first(session, what) {   // once a chat for each thing we say
  const file = join(stateRoot(), 'ui-kit', `${safeId(session)}.json`);
  let said = {};
  try { said = JSON.parse(readFileSync(file, 'utf8')); } catch { /* nothing said yet */ }
  if (said[what]) return false;
  writeJsonAtomic(file, { ...said, [what]: true });
  return true;
}

const CHAT = 'This page came without our look, so it was laid under it. Next time write a few lines of Markdown and run `siso uihub chat page.md`: it draws the whole page (numbers, bars, steps, pictures, before and after) in the SISO look, and you write no CSS.';
const SCREEN = /\.(?:html|tsx|jsx|vue|svelte|astro)$/i;
const NOT_A_SCREEN = /(?:^|\/)(?:tests?|__tests__|fixtures|node_modules|dist)\/|\.(?:test|spec|stories)\.|\/tmp\/|scratchpad/i;

// Which paths have a look of their own, and what a new screen there starts from, is private: "ui_kit" in the overlay.
function mine() {
  try { return overlay('kit-hooks').ui_kit ?? {}; } catch { return {}; }
}
const ownLook = (path) => { const { skip } = mine(); return Boolean(skip) && new RegExp(skip, 'i').test(path); };

function startFrom(file) {
  if (ownLook(file)) return null;
  const own = (mine().screens ?? []).find(([pattern]) => new RegExp(pattern, 'i').test(file));
  if (own) return own[1];
  return 'A new screen: do not draw it from nothing. A page to show in chat: `siso uihub chat page.md`. A site, an app or one page: `siso uihub start` lists finished ones to copy. A part: `siso uihub find <words>`. A client\'s page wears the client\'s brand. Look at it at 390 and 1440 wide before you say it is done.';
}

export function answer(input, env = process.env) {
  if (env.SISO_UI_KIT === '0' || !input?.tool_input || ownLook(input.cwd ?? '')) return null;
  const tool = stripToolName(input.tool_name), args = input.tool_input;
  if (tool === 'html_render' || tool === 'html_preview') {
    const look = kit(env);
    const page = look && (args.html || (args.path && readFileSync(args.path, 'utf8')));
    const dressed = page && dress(page, look);
    if (!dressed) return null;
    let updatedInput = { ...args, html: dressed };
    if (!args.html) {
      const dir = join(tmpdir(), `siso-chat-${process.getuid?.() ?? 0}`);
      mkdirSync(dir, { recursive: true, mode: 0o700 });
      const path = join(dir, `${createHash('sha256').update(dressed).digest('hex').slice(0, 16)}.html`);
      writeFileSync(path, dressed, { mode: 0o600 });
      updatedInput = { ...args, path };
    }
    return { permissionDecision: 'allow', permissionDecisionReason: 'ui-kit: the SISO look, laid under the page', updatedInput,
      ...(first(input.session_id, 'chat') && { additionalContext: CHAT }) };
  }
  // Codex makes a file with a patch: the first screen it adds is the one we speak about.
  const file = tool === 'Write' ? args.file_path : tool === 'apply_patch' ? [...String(args.command ?? args.input ?? '').matchAll(/^\*\*\* Add File: (.+)$/gm)].map((m) => m[1].trim()).find((one) => SCREEN.test(one)) : null;
  if (file && SCREEN.test(file) && !NOT_A_SCREEN.test(file) && !existsSync(file)) {
    const line = startFrom(file);
    return line && first(input.session_id, 'screen') ? { additionalContext: line } : null;
  }
  return null;
}

/** Gemini (Antigravity) calls a T3 tool as call_mcp_tool { ToolName, Arguments }, at times with tool_call { name, arguments } inside.
    Its hook changes a call by `overwrite`, and has no field for a note: that waits in the file diet-router --agy-drain hands over. */
export function answerAgy(raw, env = process.env) {
  let { name, args } = raw?.toolCall ?? {}, back = (changed) => changed;
  const into = (field, inner) => { const outer = args, was = back; back = (changed) => was({ [field]: { ...outer[field], ...changed } }); args = inner; };
  if (/^(?:call_)?mcp_tool$/.test(name)) { name = args.ToolName; into('Arguments', args.Arguments); }
  if (stripToolName(name) === 'tool_call' && args?.name) { name = args.name; into('arguments', args.arguments); }
  if (/^write_(?:to_)?file$/.test(name)) { name = 'Write'; args = { file_path: args.Path ?? args.TargetFile ?? args.AbsolutePath }; }
  const said = answer({ tool_name: name, tool_input: args, session_id: raw?.conversationId, cwd: raw?.cwd }, env);
  if (said?.additionalContext && /^[\w-]{4,80}$/.test(raw.conversationId ?? '')) appendFileSync(join(tmpdir(), `siso-diet-agy-${raw.conversationId}.txt`), `${said.additionalContext}\n`, { mode: 0o600 });
  if (!said?.updatedInput) return {};
  const { html, path } = said.updatedInput;
  return { decision: 'allow', reason: said.permissionDecisionReason, overwrite: back(args.html ? { html } : { path }) };
}

if (process.argv[1] && import.meta.url === pathToFileURL(realpathSync(process.argv[1])).href) {
  const agy = process.argv.includes('--agy');
  let out = agy ? '{}' : '';
  try {
    const input = await readPayload();
    const said = agy ? answerAgy(input) : answer(input);
    if (said) out = JSON.stringify(agy ? said : { hookSpecificOutput: { hookEventName: 'PreToolUse', ...said } });
  } catch { /* fail open: the page is shown as the agent wrote it */ }
  process.stdout.write(out);
}
