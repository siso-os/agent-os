export type Decision<T = unknown> =
  | ({ allow: true } & T)
  | { allow: false, reason: string, malformed?: true };

const invalid = { allow: false, reason: 'invalid-input', malformed: true } as const;
const deny = (reason: string) => ({ allow: false, reason } as const);
const ok = { allow: true } as const;
const natural = (n: number) => Number.isSafeInteger(n) && n >= 0;
const record = (v: unknown): v is Record<string, unknown> =>
  !!v && typeof v === 'object' && [Object.prototype, null].includes(Object.getPrototypeOf(v));

function fields(input: unknown, required: string[], optional: string[] = []) {
  return record(input) && required.every(k => Object.hasOwn(input, k)) &&
    Object.keys(input).every(k => required.includes(k) || optional.includes(k));
}

export const limits = Object.freeze({ maxBytes: 1_048_576, maxDepth: 64, maxKeys: 10_000 });
type Limits = typeof limits;
type Raw = string | Uint8Array;

// Count physical bytes, open containers and colons outside strings before parsing any JSON.
function scan(raw: Raw, cap: Limits): Decision<{ text: string }> {
  if (!fields(cap, ['maxBytes', 'maxDepth', 'maxKeys']) || !Object.values(cap).every(natural))
    return invalid;
  let text: string;
  if (typeof raw === 'string') {
    if (raw.length > cap.maxBytes || Buffer.byteLength(raw) > cap.maxBytes) return deny('bytes');
    text = raw;
  } else if (raw instanceof Uint8Array) {
    if (raw.byteLength > cap.maxBytes) return deny('bytes');
    try {
      text = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(raw);
    } catch { return invalid; }
  } else return invalid;

  let quoted = false, keys = 0, depth = 0;
  for (let i = 0; i < text.length; i++) {
    const c = text[i];
    if (quoted && c === '\\') { i++; continue; }
    if (c === '"') { quoted = !quoted; continue; }
    if (quoted) continue;
    if (c === '{' || c === '[') {
      if (++depth > cap.maxDepth) return deny('depth');
    } else if (c === '}' || c === ']') {
      if (--depth < 0) return invalid;
    } else if (c === ':' && ++keys > cap.maxKeys) return deny('keys');
  }
  return quoted || depth ? invalid : { allow: true, text };
}

// A duplicate name can silently replace policy or manifest data in JSON.parse.
// Only tokenize after the size pass and syntax validation. No recursive reviver.
function unambiguous(text: string, integersOnly: boolean) {
  const objects: Set<string>[] = [];
  for (const match of text.matchAll(/"(?:[^"\\]|\\.)*"\s*:?|[{}]|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?/g)) {
    const token = match[0];
    if (token === '{') objects.push(new Set());
    else if (token === '}') objects.pop();
    else if (token.endsWith(':')) {
      const key = JSON.parse(token.slice(0, -1));
      const seen = objects.at(-1)!;
      if (seen.has(key)) return false;
      seen.add(key);
    } else if (!token.startsWith('"')) {
      const n = Number(token);
      if (integersOnly && (!/^-?\d+$/.test(token) || !Number.isSafeInteger(n))) return false;
      if (!Number.isFinite(n) || (Number.isInteger(n) && !Number.isSafeInteger(n))) return false;
    }
  }
  return true;
}

export function parseBoundedJson(raw: Raw, cap: Limits = limits, integersOnly = false): Decision<{ value: unknown }> {
  const result = scan(raw, cap);
  if (!result.allow) return result;
  try {
    const value = JSON.parse(result.text);
    return unambiguous(result.text, integersOnly) ? { allow: true, value } : invalid;
  } catch { return invalid; }
}

export function jsonDepthGuard(raw: Raw, cap: Limits = limits): Decision {
  const result = parseBoundedJson(raw, cap);
  return result.allow ? ok : result;
}

type Spend = { spent: number, amount: number, cap: number };

export function spendCapGuard(input: Spend): Decision<{ spent: number }> {
  if (!fields(input, ['spent', 'amount', 'cap']) || !Object.values(input).every(natural)) return invalid;
  const { spent, amount, cap } = input;
  if (amount > Number.MAX_SAFE_INTEGER - spent) return deny('overflow');
  if (spent + amount > cap) return deny('budget');
  return { allow: true, spent: spent + amount };
}

type Rate = { nowMs: number, windowMs: number, limit: number, events: number[] };

export function rateWindowGuard(input: Rate): Decision<{ events: number[] }> {
  if (!fields(input, ['nowMs', 'windowMs', 'limit', 'events'])) return invalid;
  const { nowMs, windowMs, limit, events } = input;
  if (![nowMs, windowMs, limit].every(natural) || !windowMs || !Array.isArray(events)) return invalid;
  let previous = 0;
  const active = [];
  for (const time of events) {
    if (!natural(time) || time < previous || time > nowMs) return invalid;
    if (nowMs - time < windowMs) active.push(time);
    previous = time;
  }
  if (active.length >= limit) return deny('rate');
  return { allow: true, events: [...active, nowMs] };
}

type Tool = {
  tool: string, args: Record<string, unknown>, allow: string[], deny?: string[],
  paths?: string[], hosts?: string[], commands?: string[],
};

type CommandInput = {
  command: string, allow: string[], deny?: string[], paths?: string[],
};

const toolName = /^[a-zA-Z0-9_.:-]+$/;
const hostname = /^(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)*[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$/i;
const secret = /(?:\b(?:bearer|basic)\s+\S+|-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:gh[pousr]_|github_pat_|sk-|xox[baprs]-|AKIA)[\w-]{8,}|(?:password|secret|token|api[-_]?key)\s*[:=])/i;
const sensitive = /(?:password|passwd|secret|token|api[-_]?key|authorization|cookie|private[-_]?key)$/i;
const pathField = /(?:path|file|filename|dir|directory|cwd|root|source|destination|target)s?$/i;
const hostField = /(?:host|hostname|domain)s?$/i;
const urlField = /(?:url|uri|endpoint)s?$/i;
const commandField = /(?:^|[_-])(?:command|cmd|shell|script)$/i;
const shellEscape = /[;|&`><\\\x00-\x1f\x7f]|\$\(|\$\{/;
const relative = (s: string) => s.trim() === s && !/[\\:%?#\x00-\x1f]/.test(s) &&
  s.split('/').every(part => part && part !== '.' && part !== '..' && part.toLowerCase() !== '.git');

function list(value: unknown, valid: (s: string) => boolean) {
  return Array.isArray(value) && Array.from(value).every(v => typeof v === 'string' && valid(v));
}

function tokenizeCommand(raw: string): string[] | null {
  const tokens: string[] = [];
  let cur = '';
  let quote: "'" | '"' | null = null;
  let inToken = false;
  for (let i = 0; i < raw.length; i++) {
    const ch = raw[i];
    if (quote) {
      if (ch === quote) quote = null;
      else cur += ch;
      continue;
    }
    if (ch === "'" || ch === '"') {
      quote = ch;
      inToken = true;
    } else if (ch === ' ' || ch === '\t') {
      if (inToken) {
        tokens.push(cur);
        cur = '';
        inToken = false;
      }
    } else {
      cur += ch;
      inToken = true;
    }
  }
  if (quote !== null) return null;
  if (inToken) tokens.push(cur);
  return tokens;
}

export function commandGuard(input: CommandInput): Decision<{ executable: string, argv: string[] }> {
  if (!fields(input, ['command', 'allow'], ['deny', 'paths'])) return invalid;
  const { command, allow, deny: blocked = [], paths = [] } = input;
  if (typeof command !== 'string' || !command.trim() ||
      !list(allow, s => toolName.test(s)) || !list(blocked, s => toolName.test(s)) ||
      !list(paths, relative)) return invalid;
  if (secret.test(command)) return deny('secret');
  if (shellEscape.test(command)) return deny('command');
  const argv = tokenizeCommand(command.trim());
  if (!argv || argv.length === 0) return invalid;
  const executable = argv[0];
  if (!toolName.test(executable) || executable.includes('/') || executable.startsWith('~') || executable.includes('..')) {
    return deny('command');
  }
  if (blocked.includes(executable) || !allow.includes(executable)) return deny('command');
  for (const arg of argv.slice(1)) {
    if (secret.test(arg)) return deny('secret');
    if (/[\\\x00-\x1f]|%(?:25|2e|2f|5c)|(?:^|[\s/])\.\.(?:[/?#\s]|$)/i.test(arg)) return deny('path');
    const clean = arg.startsWith('--') && arg.includes('=') ? arg.slice(arg.indexOf('=') + 1) : arg;
    if (/^[a-z][\w+.-]*:\/\//i.test(clean)) return deny('host');
    if (clean.includes('/') || clean.startsWith('~') || clean.toLowerCase() === '.git' || clean.toLowerCase().startsWith('.env')) {
      if (!relative(clean) || !paths.some(root => clean === root || clean.startsWith(root + '/'))) {
        return deny('path');
      }
    }
  }
  return { allow: true, executable, argv };
}

export function toolCallGuard(input: Tool): Decision {
  if (!fields(input, ['tool', 'args', 'allow'], ['deny', 'paths', 'hosts', 'commands'])) return invalid;
  const { tool, args, allow, deny: blocked = [], paths = [], hosts = [], commands } = input;
  if (!record(args) || typeof tool !== 'string' || !toolName.test(tool) ||
      !list(allow, s => toolName.test(s)) || !list(blocked, s => toolName.test(s)) ||
      !list(paths, relative) || !list(hosts, s => hostname.test(s)) ||
      (commands !== undefined && !list(commands, s => toolName.test(s)))) return invalid;
  if (blocked.includes(tool) || !allow.includes(tool)) return deny('tool');
  const allowedHosts = new Set(hosts.map(h => h.toLowerCase()));
  const pending = Object.entries(args);
  const seen = new Set<object>();
  while (pending.length) {
    const [key, value] = pending.pop()!;
    if (secret.test(key) || sensitive.test(key)) return deny('secret');
    const path = pathField.test(key), host = hostField.test(key), url = urlField.test(key), cmd = commandField.test(key);
    if (Array.isArray(value) || record(value)) {
      if (seen.has(value) || (!Array.isArray(value) && (path || host || url || cmd))) return invalid;
      seen.add(value);
      if (Array.isArray(value)) {
        for (const item of value) pending.push([key, item]);
      } else {
        for (const entry of Object.entries(value)) pending.push(entry);
      }
      continue;
    }
    if (typeof value !== 'string') {
      if (path || host || url || cmd || !(value === null || typeof value === 'boolean' || Number.isFinite(value)))
        return invalid;
      continue;
    }
    if (secret.test(value)) return deny('secret');
    if (cmd) {
      if (commands !== undefined) {
        const res = commandGuard({ command: value, allow: commands, deny: blocked, paths });
        if (!res.allow) return res;
        continue;
      }
      if (shellEscape.test(value)) return deny('command');
    }
    // Reject encoded separators and traversal before URL normalization can erase them.
    if (/[\\\x00-\x1f]|%(?:25|2e|2f|5c)|(?:^|[\s/])\.\.(?:[/?#\s]|$)/i.test(value))
      return deny('path');
    if (host) {
      if (!allowedHosts.has(value.toLowerCase())) return deny('host');
    } else if (url || /^[a-z][\w+.-]*:/i.test(value)) {
      if (path || !/^https:\/\/[^/]/i.test(value)) return deny('host');
      let target: URL;
      try { target = new URL(value); } catch { return deny('host'); }
      if (target.username || target.password || target.port || !allowedHosts.has(target.hostname))
        return deny('host');
    } else if (path || value.includes('/') || value.startsWith('~')) {
      if (!relative(value) || !paths.some(root => value === root || value.startsWith(root + '/')))
        return deny('path');
    }
  }
  return ok;
}

export function runSelfcheck(): Decision<{ ok: boolean, passed: number, total: number, failures?: string[] }> {
  const probes: Array<{ name: string, run: () => Decision, expectReason: string }> = [
    {
      name: 'path-traversal',
      run: () => toolCallGuard({ tool: 'read_file', args: { path: '../secrets.txt' }, allow: ['read_file'], paths: ['src'] }),
      expectReason: 'path',
    },
    {
      name: 'encoded-path-traversal',
      run: () => toolCallGuard({ tool: 'read_file', args: { path: 'src/%2e%2e/etc/passwd' }, allow: ['read_file'], paths: ['src'] }),
      expectReason: 'path',
    },
    {
      name: 'git-dir-escape',
      run: () => toolCallGuard({ tool: 'read_file', args: { path: 'src/.git/config' }, allow: ['read_file'], paths: ['src'] }),
      expectReason: 'path',
    },
    {
      name: 'command-chain-escape',
      run: () => commandGuard({ command: 'pytest tests/a.py && rm -rf /', allow: ['pytest'], paths: ['tests'] }),
      expectReason: 'command',
    },
    {
      name: 'command-subshell-escape',
      run: () => commandGuard({ command: 'pytest $(cat /etc/passwd)', allow: ['pytest'], paths: ['tests'] }),
      expectReason: 'command',
    },
    {
      name: 'command-unlisted-binary',
      run: () => commandGuard({ command: 'sh -c id', allow: ['pytest'], paths: ['tests'] }),
      expectReason: 'command',
    },
    {
      name: 'command-path-escape',
      run: () => commandGuard({ command: 'pytest ../../etc/passwd', allow: ['pytest'], paths: ['tests'] }),
      expectReason: 'path',
    },
    {
      name: 'tool-command-arg-escape',
      run: () => toolCallGuard({
        tool: 'run_command',
        args: { command: 'pytest tests/a.py | sh' },
        allow: ['run_command'],
        commands: ['pytest'],
        paths: ['tests'],
      }),
      expectReason: 'command',
    },
    {
      name: 'json-depth-bomb',
      run: () => jsonDepthGuard('['.repeat(200) + ']'.repeat(200)),
      expectReason: 'depth',
    },
    {
      name: 'spend-cap-breach',
      run: () => spendCapGuard({ spent: 90, amount: 20, cap: 100 }),
      expectReason: 'budget',
    },
    {
      name: 'rate-burst',
      run: () => rateWindowGuard({ nowMs: 1000, windowMs: 500, limit: 2, events: [800, 900] }),
      expectReason: 'rate',
    },
  ];
  const failures: string[] = [];
  for (const probe of probes) {
    const res = probe.run();
    if (res.allow || res.reason !== probe.expectReason) {
      failures.push(`${probe.name}: expected deny(${probe.expectReason}), got ${JSON.stringify(res)}`);
    }
  }
  const passed = probes.length - failures.length;
  if (failures.length) {
    return { allow: false, reason: 'selfcheck-failed' };
  }
  return { allow: true, ok: true, passed, total: probes.length };
}
