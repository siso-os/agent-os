// Canonical tool normalizer + fail-closed own/ cage for client boxes. Zero dependencies, Node 20+.
//
// Every host names the same act differently: Claude `Read`, Codex `exec_command`, Antigravity
// `toolCall.name = view_file`, Gemini `read_file`, and MCP wraps any of them. Each call is reduced here to one
// canonical tool with workspace-relative paths, then judged by the bundled policy-cage guards.
// A tool, wrapper or payload this file does not understand is denied, never waved through.
//
// This is a policy check on tool calls, not an OS sandbox: a program the agent is allowed to run can still open
// any file its user can. Run the agent as a user that cannot read what it must not see.
import { lstatSync, realpathSync } from 'node:fs';
import { basename, dirname, isAbsolute, join, relative, resolve, sep } from 'node:path';

const canonical = (tool, names) => names.map((name) => [name, tool]);

export const CANONICAL_TOOLS = new Map([
  ...canonical('read_file', ['read', 'read_file', 'read_many_files', 'notebookread', 'view_file', 'view_file_outline', 'view_code_item', 'view_image']),
  ...canonical('write_file', ['write', 'write_file', 'write_to_file', 'create_file']),
  ...canonical('edit_file', ['edit', 'multiedit', 'notebookedit', 'edit_file', 'replace', 'replace_file_content', 'multi_replace_file_content', 'apply_patch']),
  ...canonical('list_dir', ['ls', 'list_dir', 'list_directory']),
  ...canonical('search_files', ['glob', 'grep', 'search_files', 'grep_search', 'search_file_content', 'find_by_name']),
  ...canonical('run_command', ['bash', 'shell', 'shell_command', 'local_shell', 'exec', 'functions.exec', 'exec_command', 'run_command', 'run_shell_command', 'write_stdin', 'send_command_input']),
  ...canonical('fetch_url', ['webfetch', 'web_fetch', 'fetch_url', 'read_url_content']),
]);

// Host-native tools that take no file path, command or address of their own. Never trusted by name from an MCP server.
const HOST_ONLY_TOOLS = new Set([
  'todowrite', 'todoread', 'write_todos', 'update_plan', 'enterplanmode', 'exitplanmode', 'task_boundary',
  'askuserquestion', 'ask_question', 'ask_user_question', 'request_user_input', 'notify_user',
  'skill', 'toolsearch', 'structuredoutput', 'agent', 'task', 'taskcreate', 'taskupdate', 'tasklist', 'taskget',
  'taskoutput', 'taskstop', 'bashoutput', 'killshell', 'killbash', 'command_status', 'sendmessage',
  'spawn_agent', 'send_input', 'wait', 'wait_agent', 'close_agent',
  'websearch', 'web_search', 'search_web', 'google_web_search',
]);

const WRAPPERS = new Set(['tool_call', 'call_mcp_tool', 'mcp_tool', 'use_mcp_tool']);
const WRAPPER_NAME_KEYS = ['tool', 'name', 'tool_name', 'toolName', 'ToolName'];
const WRAPPER_ARG_KEYS = ['arguments', 'args', 'input', 'tool_input', 'tool_args', 'toolArgs', 'Arguments'];

// File bodies and diffs: real code holds shebangs, URLs and slashes, so these are never read as targets.
const BODY_KEYS = new Set([
  'content', 'contents', 'file_text', 'text', 'new_source', 'patch', 'diff',
  'new_string', 'old_string', 'new_str', 'old_str', 'newtext', 'oldtext', 'insert_text',
  'codecontent', 'replacementcontent', 'targetcontent',
]);
// Prose the host shows a person. It names no target.
const PROSE_KEYS = new Set([
  'description', 'explanation', 'justification', 'instruction', 'prompt', 'toolaction', 'toolsummary',
  'artifactmetadata', 'prefix_rule',
]);
const PATH_KEY = /(?:path|file|filename|dir|directory|directories|cwd|root|source|destination|target)s?$/i;
const COMMAND_KEYS = new Set(['command', 'cmd', 'commandline', 'script', 'shell_command']);
const STDIN_KEYS = new Set(['chars', 'input']);
const WORKDIR_KEY = /^(?:cwd|workdir|working_?dir(?:ectory)?|directory|dir_path)$/i;
const REGEX_KEYS = new Set(['pattern', 'query', 'regex']);
const GLOB_KEYS = new Set(['pattern', 'glob', 'include', 'includes', 'exclude', 'excludes']);
const FILENAME_SEARCH = new Set(['glob', 'find_by_name', 'search_files']);
const STDIN_TOOLS = new Set(['write_stdin', 'send_command_input']);

const CREDENTIAL = /-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{25,}|sk-(?:ant-|proj-|live-)[\w-]{20,}|AKIA[0-9A-Z]{16}|xox[baprs]-[\w-]{16,})/;
const SHELL_PATH = /^(?:\/(?:usr\/)?(?:local\/)?bin\/)?(?:ba|z|da)?sh$/;
// Program text on the command line can build any path out of pieces, so no string check can judge it.
const INLINE_CODE = {
  node: /^(?:-[a-z]*[epr]|--(?:eval|print|require|import|loader|experimental-loader)(?:=|$))/,
  python3: /^-[A-Za-z]*c/,
  npm: /^(?:-c|--call)(?:=|$)/,
  npx: /^(?:-c|--call)(?:=|$)/,
};

const isRecord = (value) => Boolean(value) && typeof value === 'object' && !Array.isArray(value);
const deny = (reason) => ({ allow: false, reason });

export function stripMcpPrefix(name) {
  return name.replace(/^mcp__.+?__/, '');
}

function pick(source, keys) {
  const found = keys.filter((key) => source[key] !== undefined).map((key) => source[key]);
  if (found.length === 0) return { missing: true };
  if (found.some((value) => JSON.stringify(value) !== JSON.stringify(found[0]))) return { ambiguous: true };
  return { value: found[0] };
}

/** Reduce a raw tool name + args to `{ raw, tool, args, mcp }`, unwrapping MCP dispatchers. */
export function normalizeToolCall(name, args) {
  let raw = name;
  let input = args;
  let mcp = false;
  for (let depth = 0; depth < 5; depth += 1) {
    if (typeof raw !== 'string' || !raw) return deny('unknown-tool');
    const bare = stripMcpPrefix(raw);
    if (bare !== raw) mcp = true;
    const key = bare.toLowerCase();
    if (typeof input === 'string' && !(key === 'apply_patch' || CANONICAL_TOOLS.get(key) === 'run_command')) {
      try { input = JSON.parse(input); } catch { return deny('malformed-args'); }
    }
    if (!WRAPPERS.has(key)) {
      return { allow: true, raw, key, mcp, tool: CANONICAL_TOOLS.get(key) ?? null, args: input ?? {} };
    }
    if (!isRecord(input)) return deny('malformed-args');
    const inner = pick(input, WRAPPER_NAME_KEYS);
    const innerArgs = pick(input, WRAPPER_ARG_KEYS);
    if (inner.missing || inner.ambiguous || innerArgs.ambiguous) return deny('malformed-wrapper');
    raw = inner.value;
    input = innerArgs.missing ? {} : innerArgs.value;
    mcp = true;
  }
  return deny('wrapper-depth');
}

// The real location of a path that may not exist yet. Null when a dangling symlink hides where it leads.
function realLocation(path) {
  const rest = [];
  for (let at = path; ; at = dirname(at)) {
    try {
      return join(realpathSync(at), ...rest);
    } catch {
      try {
        lstatSync(at);
        return null;
      } catch { /* does not exist: look at its parent */ }
      if (dirname(at) === at) return null;
      rest.unshift(basename(at));
    }
  }
}

const inside = (base, path) => {
  const rel = relative(base, path);
  return rel === '' || !(rel === '..' || rel.startsWith(`..${sep}`) || isAbsolute(rel)) ? rel.split(sep).join('/') : null;
};

// Workspace-relative form of a target, '' for the workspace itself. Anything unclear comes back as written, for the
// guards to refuse.
function toWorkspacePath(value, { root, cwd, roots }) {
  if (/[\\\x00-\x1f%]|^~|^[a-z][\w+.-]*:/i.test(value) || value.split('/').includes('..')) return value;
  const real = realLocation(resolve(cwd, value));
  const base = realLocation(root);
  if (real === null || base === null) return '..';
  for (const allowed of roots) {
    const allowedReal = realLocation(join(root, allowed));
    const rel = allowedReal === null ? null : inside(allowedReal, real);
    if (rel !== null) return rel ? `${allowed}/${rel}` : allowed;
  }
  return inside(base, real) ?? '..';
}

/** Files a patch touches: Codex `*** Update File:` envelopes, or unified diff headers. */
export function patchTargets(patch) {
  const targets = [];
  if (/^\s*\*\*\* (?:Begin Patch|(?:Add|Update|Delete) File:)/m.test(patch)) {
    for (const match of patch.matchAll(/^\s*\*\*\* (?:(?:Add|Update|Delete) File|Move to):[ \t]*(.*?)\s*$/gm)) targets.push(match[1]);
    return targets;
  }
  for (const match of patch.matchAll(/^(?:(?:---|\+\+\+) (?:[ab]\/)?|(?:rename|copy) (?:from|to) )(.+?)(?:\t.*)?\r?$/gm)) {
    if (match[1] !== '/dev/null') targets.push(match[1]);
  }
  return targets;
}

function globEscapes(value, context) {
  if (typeof value !== 'string' || /[\\\x00-\x1f$]|^~|\.\./.test(value)) return true;
  if (!isAbsolute(value)) return false;
  const fixed = value.split('/');
  const wild = fixed.findIndex((part) => /[*?[{]/.test(part));
  const rel = toWorkspacePath((wild < 0 ? fixed : fixed.slice(0, wild)).join('/') || '/', context);
  return !context.roots.some((allowed) => rel === allowed || rel.startsWith(`${allowed}/`));
}

export function createClientCage({ toolCallGuard, commandGuard }) {
  function judgeCommand(command, context) {
    const { preset, roots } = context;
    if (typeof command !== 'string') return deny('malformed-command');
    const place = toWorkspacePath(context.cwd, context);
    const inRoot = roots.some((allowed) => place === allowed || place.startsWith(`${allowed}/`));
    if (place !== '' && !inRoot) return deny('path');
    // The shell expands these after we look, so what runs would not be what was checked.
    if (/\$|(?:^|[^@])\{/.test(command)) return deny('command');
    // Standing inside own/, `src/app.js` is own/src/app.js: let its first folder through. Climbing out still fails.
    const local = inRoot
      ? (command.match(/[^\s'"=]+/g) || []).map((word) => word.split('/')[0]).filter((part) => /^[\w.@-]+$/.test(part) && !/^\.+$/.test(part) && part.toLowerCase() !== '.git')
      : [];
    const verdict = commandGuard({ command, allow: preset.allowCommands, deny: preset.denyTools, paths: [...roots, ...local] });
    if (!verdict.allow) return verdict;
    const runners = verdict.argv.filter((word) => Object.hasOwn(INLINE_CODE, word));   // `npx node -e` too
    for (const arg of verdict.argv.slice(1)) {
      if (runners.some((name) => INLINE_CODE[name].test(arg))) return deny('inline-code');
      if (/(?:^|[^\w.])\.\.(?:$|[^\w.])|^-\w\.\.(?:\/|$)|(?:^|\/)\.[^/]*[*?[]/.test(arg)) return deny('path');
      const target = arg.startsWith('--') && arg.includes('=') ? arg.slice(arg.indexOf('=') + 1) : arg;
      if (target.includes('/')) {
        const rel = toWorkspacePath(target, context);
        if (!roots.some((allowed) => rel === allowed || rel.startsWith(`${allowed}/`))) return deny('path');
      }
    }
    return { allow: true };
  }

  function judgeShell(call, context) {
    const args = typeof call.args === 'string' ? { command: call.args } : call.args;
    if (!isRecord(args)) return deny('malformed-args');
    const commands = [];
    const rest = {};
    let { cwd } = context;
    for (const [name, value] of Object.entries(args)) {
      const key = name.toLowerCase();
      if (COMMAND_KEYS.has(key)) {
        if (Array.isArray(value)) {
          const wrapped = value.length === 3 && SHELL_PATH.test(value[0]) && /^-l?c$/.test(value[1]);
          if (!value.every((part) => typeof part === 'string' && (wrapped || !/['"]/.test(part)))) return deny('malformed-command');
          commands.push(wrapped ? value[2] : value.map((part) => `"${part}"`).join(' '));
        } else commands.push(value);
      } else if (STDIN_TOOLS.has(call.key) && STDIN_KEYS.has(key)) {
        if (value !== '') commands.push(value);
      } else if (WORKDIR_KEY.test(name)) {
        if (typeof value !== 'string') return deny('malformed-args');
        if (/[\\%]|^~/.test(value) || value.split('/').includes('..')) return deny('path');
        cwd = resolve(context.cwd, value);   // judgeCommand checks where this lands
      } else if (key === 'shell' && typeof value === 'string') {
        if (!SHELL_PATH.test(value)) return deny('command');
      } else if (!PROSE_KEYS.has(key)) rest[name] = value;
    }
    context.commands.push(...commands.filter((command) => typeof command === 'string'));
    if (commands.length === 0 && !STDIN_TOOLS.has(call.key)) return deny('missing-command');
    for (const command of commands) {
      const verdict = judgeCommand(command, { ...context, cwd });
      if (!verdict.allow) return verdict;
    }
    return generic(call.tool, rest, context);
  }

  function generic(tool, args, { preset, roots }) {
    return toolCallGuard({
      tool,
      args,
      allow: preset.allowTools,
      deny: preset.denyTools,
      paths: roots,
      hosts: preset.allowHosts,
      commands: preset.allowCommands,
    });
  }

  function judgeFiles(call, context) {
    const { key: toolKey, tool } = call;
    const isPatch = toolKey === 'apply_patch';
    const args = isPatch && typeof call.args === 'string' ? { patch: call.args } : call.args;
    if (!isRecord(args)) return deny('malformed-args');
    const writes = tool === 'write_file' || tool === 'edit_file';
    const touched = [];
    let targets = 0;
    let refused = null;

    const visit = (name, value) => {
      const key = name.toLowerCase();
      if (Array.isArray(value)) return value.map((item) => visit(name, item)).filter((item) => item !== undefined);
      if (PROSE_KEYS.has(key) || value === null || typeof value === 'boolean') return undefined;
      if (typeof value === 'string') {
        const patchBody = isPatch && ['patch', 'diff', 'input', 'command', 'cmd', 'content', 'text'].includes(key);
        if (writes && (patchBody || BODY_KEYS.has(key))) {
          if (CREDENTIAL.test(value)) refused ??= 'secret';
          if (!patchBody && key !== 'patch' && key !== 'diff') return undefined;
          const paths = patchTargets(value);
          if (patchBody && paths.length === 0) refused ??= 'patch-without-target';
          targets += paths.length;
          touched.push(...paths.map((path) => toWorkspacePath(path, context) || '.'));
          return undefined;
        }
        if (tool === 'search_files') {
          const byName = FILENAME_SEARCH.has(toolKey);
          if (GLOB_KEYS.has(key) && (byName || !REGEX_KEYS.has(key))) {
            if (globEscapes(value, context)) refused ??= 'path';
            if (byName && isAbsolute(value)) targets += 1;
            return undefined;
          }
          if (REGEX_KEYS.has(key)) return undefined;
        }
        if (tool !== 'fetch_url' && PATH_KEY.test(name)) {
          targets += 1;
          return toWorkspacePath(value, context) || '.';
        }
        return value;
      }
      if (isRecord(value)) {
        return Object.fromEntries(Object.entries(value).map(([k, v]) => [k, visit(k, v)]).filter(([, v]) => v !== undefined));
      }
      return value;
    };

    const clean = Object.fromEntries(Object.entries(args).map(([k, v]) => [k, visit(k, v)]).filter(([, v]) => v !== undefined));
    if (refused) return deny(refused);
    if (touched.length > 0) clean.patch_paths = touched;
    if (tool !== 'fetch_url' && targets === 0) {
      // No path means "where I stand": only fine when that is already inside own/.
      if (writes || tool === 'read_file') return deny('missing-path');
      clean.path = toWorkspacePath(context.cwd, context) || '.';
    }
    return generic(tool, clean, context);
  }

  function judge(name, args, context) {
    const call = normalizeToolCall(name, args);
    if (!call.allow) return call;
    const { preset } = context;
    if ([call.raw, call.key, call.tool].some((id) => id && preset.denyTools.includes(id))) return deny('tool');
    if (call.tool === 'run_command') return judgeShell(call, context);
    if (call.tool) return judgeFiles(call, context);
    if (!call.mcp && HOST_ONLY_TOOLS.has(call.key)) return { allow: true };
    // A tool the operator named in the preset still has every argument checked.
    if (preset.allowTools.includes(call.raw) && isRecord(call.args)) return generic(call.raw, call.args, context);
    return deny('unknown-tool');
  }

  function contextFor(preset, { root, cwd, commands = [] }) {
    const base = resolve(root || process.cwd());
    return { preset, roots: preset.allowedRoots, root: base, cwd: resolve(base, cwd || '.'), commands };
  }

  return {
    guardToolCall: ({ tool, args, preset, root, cwd }) => judge(tool, args, contextFor(preset, { root, cwd })),
    guardCommand: ({ command, preset, root, cwd }) => judgeCommand(command, contextFor(preset, { root, cwd })),
    /** Judge a whole PreToolUse payload from any host. Returns the verdict plus the shell commands it holds. */
    guardPayload({ payload, preset, env = process.env }) {
      const commands = [];
      if (!isRecord(payload)) return { ...deny('malformed-payload'), tool: null, commands };
      const calls = [];
      if (payload.toolCall !== undefined) {
        const call = payload.toolCall;
        if (!isRecord(call)) return { ...deny('malformed-payload'), tool: null, commands };
        calls.push([call.name, call.args ?? call.arguments]);
      }
      const name = payload.tool_name ?? payload.toolName;
      if (name !== undefined) calls.push([name, payload.tool_input ?? payload.toolInput]);
      if (calls.length === 0) return { ...deny('malformed-payload'), tool: null, commands };
      const root = env.CLIENT_WORKSPACE_ROOT || env.CLAUDE_PROJECT_DIR || payload.workspacePaths?.[0] || payload.cwd;
      const context = contextFor(preset, { root, cwd: payload.cwd, commands });
      for (const [tool, args] of calls) {
        const verdict = judge(tool, args, context);
        if (!verdict.allow) return { ...verdict, tool: String(tool), commands };
      }
      return { allow: true, tool: String(calls[0][0]), commands };
    },
  };
}
