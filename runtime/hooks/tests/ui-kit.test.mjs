import test from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const HOOK = join(dirname(fileURLToPath(import.meta.url)), '..', 'hooks', 'ui-kit.mjs');

function chat(t) {
  const dir = mkdtempSync(join(tmpdir(), 'ui-kit-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  mkdirSync(join(dir, 'kit/chat'), { recursive: true }); mkdirSync(join(dir, 'kit/assets'));
  writeFileSync(join(dir, 'kit/chat/chat.css'), '@layer siso {\n  h1 { margin: 0; }\n  td { border-top: 1px solid; }\n}\n');
  writeFileSync(join(dir, 'kit/chat/chat.js'), 'let look = 1;');
  writeFileSync(join(dir, 'kit/assets/siso-lion.svg'), '<svg viewBox="0 0 1 1" width="632" height="643"><g fill="#ffffff"/></svg>');
  const call = (tool_name, tool_input, { env = {}, ...rest } = {}) => {
    const said = execFileSync(process.execPath, [HOOK], { encoding: 'utf8', input: JSON.stringify({ session_id: 's', tool_name, tool_input, ...rest }),
      env: { ...process.env, SISO_OVERLAY: fileURLToPath(new URL('./fixtures/overlay', import.meta.url)), SISO_STATE_HOME: dir, SISO_UI_KIT: '', SISO_UI_KIT_DIR: join(dir, 'kit'), ...env } });
    return said ? JSON.parse(said).hookSpecificOutput : null;
  };
  const agy = (name, args) => JSON.parse(execFileSync(process.execPath, [HOOK, '--agy'], { encoding: 'utf8', input: JSON.stringify({ conversationId: 'conv-1', cwd: dir, toolCall: { name, args } }),
    env: { ...process.env, SISO_OVERLAY: fileURLToPath(new URL('./fixtures/overlay', import.meta.url)), SISO_STATE_HOME: dir, SISO_UI_KIT: '', SISO_UI_KIT_DIR: join(dir, 'kit'), TMPDIR: dir } }));
  return { dir, call, agy, render: (html, more) => call('mcp__t3-code__html_render', { title: 't', height: 300, html }, more) };
}

test('a bare page gets the look under its own rules, the lion once, and keeps its other arguments', (t) => {
  const { render } = chat(t);
  const said = render('<!doctype html><html><head><style>h1{color:red}</style></head><body><h1>Hi</h1></body></html>');
  const { html, title, height } = said.updatedInput;
  assert.equal(said.permissionDecision, 'allow');
  assert.deepEqual([title, height], ['t', 300]);
  assert.ok(html.indexOf('@layer siso') < html.indexOf('h1{color:red}'));
  assert.equal(html.match(/class="s-lion"/g).length, 1);
  assert.ok(html.indexOf('s-lion') < html.indexOf('</body>'));
  assert.ok(html.includes('fill="currentColor"'));
});

test('the command is named once a chat, not on every page', (t) => {
  const { render } = chat(t);
  assert.match(render('<p>one</p>').additionalContext, /siso uihub chat/);
  assert.equal(render('<p>two</p>').additionalContext, undefined);
  assert.match(render('<p>two</p>', { session_id: 'other' }).additionalContext, /siso uihub chat/);
});

test('a page given by path is dressed in a copy, and the file is left as it was', (t) => {
  const { dir, call } = chat(t);
  const path = join(dir, 'page.html');
  writeFileSync(path, '<h1>Hi</h1>');
  const { updatedInput } = call('mcp__t3-code__html_preview', { path, width: 390 });
  assert.notEqual(updatedInput.path, path);
  assert.equal(updatedInput.width, 390);
  assert.equal(updatedInput.html, undefined);
  assert.match(readFileSync(updatedInput.path, 'utf8'), /@layer siso[\s\S]*<h1>Hi<\/h1>/);
  assert.equal(readFileSync(path, 'utf8'), '<h1>Hi</h1>');
  assert.equal(call('mcp__t3-code__html_render', { path: updatedInput.path, title: 't', height: 1 }), null, 'dressed once, not twice');
});

test('a page with a look of its own is left alone', (t) => {
  const { render } = chat(t);
  for (const html of ['<html lang="en" data-siso-chat><p>x', '<html data-siso-off><p>x', '<link href="siso.css"><p>x', '<style>body{margin:0;background:#fff}</style><p>x', '<style>\nhtml, body { background-color: navy }</style>', '<style>:root{--bg:#fff}body{background:var(--bg)}</style><p>x'])
    assert.equal(render(html), null, html);
  assert.ok(render('<style>body{background:var(--background)}</style><p>x'), 'the colour of the chat is not a look of its own');
  assert.ok(render('<style>body{background:transparent}.card{background:#fff}</style><p>x'), 'a card is not a floor');
});

test('a page that draws its own table keeps only its own lines', (t) => {
  const { render } = chat(t);
  assert.doesNotMatch(render('<style>td{padding:0}</style><table></table>').updatedInput.html, /td \{ border-top/);
  assert.match(render('<table></table>').updatedInput.html, /td \{ border-top/);
});

test('the first new screen of a chat is told what to start from; tests, old files and other houses are not', (t) => {
  const { dir, call } = chat(t);
  const write = (file_path, more) => call('Write', { file_path, content: 'x' }, more)?.additionalContext;
  assert.equal(write('/work/site/app.ts'), undefined);
  assert.equal(write('/work/site/tests/page.html'), undefined);
  writeFileSync(join(dir, 'old.tsx'), '');
  assert.equal(write(join(dir, 'old.tsx')), undefined);
  assert.equal(write('/work/worktrees/other-house-app/page.tsx'), undefined);
  assert.match(write('/work/acme-web/page.tsx', { session_id: 'h' }), /screens\/packages\/ui/);
  assert.match(write('/work/site/index.html'), /siso uihub start/);
  assert.equal(write('/work/site/about.html'), undefined);
});

test('Gemini and Codex are dressed too, in the shape each one sends', (t) => {   // 27 Dec 2026: Gemini drew 169 of 295 pages in two weeks, Codex 37
  const { dir, call, agy } = chat(t);
  assert.match(call('mcp__t3_code__html_render', { html: '<p>x</p>', title: 't', height: 1 }).updatedInput.html, /@layer siso/);
  const wrapped = agy('call_mcp_tool', { ServerName: 't3-code', ToolName: 'html_render', Arguments: { html: '<p>x</p>', title: 't', height: 1 } });
  assert.equal(wrapped.decision, 'allow');
  assert.deepEqual(Object.keys(wrapped.overwrite), ['Arguments']);
  assert.equal(wrapped.overwrite.Arguments.title, 't');
  assert.match(wrapped.overwrite.Arguments.html, /@layer siso/);
  const twice = agy('call_mcp_tool', { ServerName: 't3-code', ToolName: 'tool_call', Arguments: { name: 'html_render', arguments: { html: '<p>x</p>', height: 1 } } });
  assert.equal(twice.overwrite.Arguments.name, 'html_render');
  assert.match(twice.overwrite.Arguments.arguments.html, /@layer siso/);
  assert.deepEqual(agy('call_mcp_tool', { ServerName: 't3-code', ToolName: 'orchestrator_capabilities', Arguments: {} }), {});
  assert.deepEqual(agy('write_file', { Path: join(dir, 'a.tsx'), Content: 'x' }), {});
  assert.match(readFileSync(join(dir, 'siso-diet-agy-conv-1.txt'), 'utf8'), /siso uihub chat[\s\S]*A new screen/, 'both notes wait for the next turn');
  assert.match(call('apply_patch', { command: `*** Begin Patch\n*** Add File: ${join(dir, 'b.tsx')}\n+x\n*** End Patch` }).additionalContext, /siso uihub start/);
});

test('no kit, a missing page, a page too long, or the switch: silence', (t) => {
  const { render, call } = chat(t);
  assert.equal(render('<p>x</p>', { env: { SISO_UI_KIT_DIR: '/nowhere' } }), null);
  assert.equal(render('<p>x</p>', { env: { SISO_UI_KIT: '0' } }), null);
  assert.equal(render('<p>x</p>', { cwd: '/work/OtherHouse' }), null);
  assert.equal(render('x'.repeat(512_000)), null);
  assert.equal(call('mcp__t3-code__html_render', { path: '/nowhere.html', title: 't', height: 1 }), null);
  assert.equal(call('Bash', { command: 'ls' }), null);
});
