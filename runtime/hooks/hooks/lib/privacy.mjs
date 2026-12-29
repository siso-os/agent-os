// Shared privacy redaction and leak-detection rules for runtime/hooks.
// Covers bare *.ts.net hostnames, tail<6hex> tokens, CGNAT 100.64.0.0/10 IPs, and macOS/Linux/Windows home paths.

const OCTET = '(?:25[0-5]|2[0-4]\\d|1?\\d?\\d)';
const MADE_UP = 'user|you|me|x|a|u|someone|runner|agent|alice|dev|fixture-person|linuxbrew';

const REDACT_RULES = [
  [/(?<![A-Za-z0-9_])\/(?:Users|home)\/[^/\s,;"'<>()]+/g, '<home>'],
  [/\b[A-Z]:\\Users\\[^\\\s,;"'<>()]+/gi, '<home>'],
  [/(?:https?:\/\/)?(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+ts\.net(?::\d+)?/gi, '<private-host>'],
  [/\btail[0-9a-f]{6}\b/gi, '<private-tailnet>'],
  [new RegExp(`(?<![0-9.])100\\.(?:6[4-9]|[7-9]\\d|1[01]\\d|12[0-7])\\.${OCTET}\\.${OCTET}(?![0-9.])`, 'g'), '<private-ip>'],
];

const STRICT_DETECTORS = [
  ['bare .ts.net host', /(?:https?:\/\/)?(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+ts\.net(?::\d+)?/i],
  ['tailnet token', /\btail[0-9a-f]{6}\b/i],
  ['CGNAT 100.64.0.0/10 address', new RegExp(`(?<![0-9.])100\\.(?:6[4-9]|[7-9]\\d|1[01]\\d|12[0-7])\\.${OCTET}\\.${OCTET}(?![0-9.])`)],
  ['home path', /(?<![A-Za-z0-9_])\/(?:Users|home)\/[^/\s,;"'<>()]+|\b[A-Z]:\\Users\\[^\\\s,;"'<>()]+/i],
];

const PUBLISH_DETECTORS = [
  ['bare .ts.net host', /\b(?!(?:example|host|tail1234|tail5678)\.)[\w-]+\.ts\.net\b/i],
  ['tailnet token', /\btail[0-9a-f]{6}\b/i],
  ['CGNAT 100.64.0.0/10 address', new RegExp(`(?<![0-9.])100\\.(?:6[4-9]|[7-9]\\d|1[01]\\d|12[0-7])\\.${OCTET}\\.${OCTET}(?![0-9.])(?<!100\\.64\\.0\\.0)(?<!100\\.64\\.0\\.42)`)],
  ['home path', new RegExp(`(?<![A-Za-z0-9_])/(?:Users/|home/(?!(?:${MADE_UP})\\b)[a-z][\\w.-]*/)`, 'i')],
];

const SAFE_CHECK_LOG_TOKEN = /^(~|\$HOME|\$\{HOME\}|\/(?:Users|home)\/[^/\s,;"'<>()\\]+)\/((?:\.cache|\.local\/state\/siso\/checks)(?:\/[^,;"'<>()\\\r\n]*)?)$/i;
const SAFE_HOME_PATH_HEAD = /^\/(?:Users|home)\/[^/\s,;"'<>()\\]+/i;
const SAFE_CHECK_LOG_GLOBAL = /(?<![A-Za-z0-9_])(\/(?:Users|home)\/[^/\s,;"'<>()\\]+)\/((?:\.cache|\.local\/state\/siso\/checks)(?:\/[^\s,;"'<>()\\]*)?)(?=[\s,;"'<>()|&;]|$)/gi;
const REDIR_PREFIX = /^(?:\d*>>?|&>>?|<)(.+)$/;
const REDIR_OP = /^(?:\d*>>?|&>>?|<)$/;
const LOCAL_FILE_FLAG = /^(?:-F|--file|--body-file)$/;
const LOCAL_FILE_FLAG_INLINE = /^(-F=|--file=|--body-file=|-F)(.+)$/;
const LOCAL_LOG_CMD = /^(?:.*\/)?(?:tee|cat|tail|head|wc|grep|rg|ls|stat|test|\[|mkdir|touch|cp|mv|rm|jq)$/;
const OUTBOUND_CMD = /\b(?:git\s+(?:-[A-Za-z]\s+\S+\s+)*commit|gh\s+(?:pr|issue)\s+(?:create|comment|edit))\b/;

function hasParentTraversal(subpath) {
  return subpath.split('/').includes('..');
}

function unquoteToken(token) {
  if (token.length >= 2 && ((token.startsWith("'") && token.endsWith("'")) || (token.startsWith('"') && token.endsWith('"')))) {
    return { inner: token.slice(1, -1), quote: token[0] };
  }
  return { inner: token, quote: '' };
}

export function isSafeCheckLogPath(rawPath) {
  if (typeof rawPath !== 'string' || !rawPath) return false;
  const { inner } = unquoteToken(rawPath.trim());
  if (inner.includes('$(') || inner.includes('`')) return false;
  const match = SAFE_CHECK_LOG_TOKEN.exec(inner);
  return Boolean(match && !hasParentTraversal(match[2]));
}

function redactSafeTokenPrefix(rawToken, prefix = '') {
  const { inner, quote } = unquoteToken(rawToken);
  if (inner.includes('$(') || inner.includes('`')) return null;
  const match = SAFE_CHECK_LOG_TOKEN.exec(inner);
  if (!match || hasParentTraversal(match[2])) return null;
  if (!SAFE_HOME_PATH_HEAD.test(inner)) return null;
  return `${prefix}${quote}${inner.replace(SAFE_HOME_PATH_HEAD, '<home>')}${quote}`;
}

function redactSafeCheckLogPaths(text) {
  return text.replace(SAFE_CHECK_LOG_GLOBAL, (full, _home, subpath) => (
    hasParentTraversal(subpath) ? full : `<home>/${subpath}`
  ));
}

function tokenizeSegment(segment) {
  const tokens = [];
  let i = 0;
  while (i < segment.length) {
    while (i < segment.length && /\s/.test(segment[i])) i++;
    if (i >= segment.length) break;
    const start = i;
    // Standalone redirection operator (e.g., >, >>, 2>, 2>>, &>, <)
    const opMatch = /^(?:\d*>>?|&>>?|<)/.exec(segment.slice(i));
    if (opMatch && (i + opMatch[0].length === segment.length || /\s/.test(segment[i + opMatch[0].length]))) {
      const raw = opMatch[0];
      tokens.push({ raw, start, end: start + raw.length });
      i += raw.length;
      continue;
    }
    let inSingle = false;
    let inDouble = false;
    while (i < segment.length) {
      const ch = segment[i];
      if (inSingle) {
        if (ch === "'") inSingle = false;
        i++;
      } else if (inDouble) {
        if (ch === '\\' && i + 1 < segment.length) i += 2;
        else { if (ch === '"') inDouble = false; i++; }
      } else {
        if (/\s/.test(ch)) break;
        if (ch === '\\' && i + 1 < segment.length) i += 2;
        else if (ch === "'") { inSingle = true; i++; }
        else if (ch === '"') { inDouble = true; i++; }
        else i++;
      }
    }
    tokens.push({ raw: segment.slice(start, i), start, end: i });
  }
  return tokens;
}

function sanitizeSegment(segment) {
  const tokens = tokenizeSegment(segment);
  if (!tokens.length) return segment;
  const cmdText = tokens.map((t) => unquoteToken(t.raw).inner).join(' ');
  const isOutbound = OUTBOUND_CMD.test(cmdText);
  const cmdName = unquoteToken(tokens[0].raw).inner;
  const allowLocalArgs = !isOutbound && LOCAL_LOG_CMD.test(cmdName);
  const edits = [];
  for (let idx = 0; idx < tokens.length; idx++) {
    const tok = tokens[idx];
    const prevRaw = idx > 0 ? tokens[idx - 1].raw : '';
    let replacement = null;
    const redirInline = REDIR_PREFIX.exec(tok.raw);
    const flagInline = isOutbound ? LOCAL_FILE_FLAG_INLINE.exec(tok.raw) : null;
    if (REDIR_OP.test(prevRaw) || (isOutbound && LOCAL_FILE_FLAG.test(prevRaw))) {
      replacement = redactSafeTokenPrefix(tok.raw);
    } else if (redirInline && !/^&\d+$/.test(redirInline[1])) {
      replacement = redactSafeTokenPrefix(redirInline[1], tok.raw.slice(0, tok.raw.length - redirInline[1].length));
    } else if (flagInline) {
      replacement = redactSafeTokenPrefix(flagInline[2], flagInline[1]);
    } else if (allowLocalArgs) {
      replacement = redactSafeTokenPrefix(tok.raw);
    }
    if (replacement !== null && replacement !== tok.raw) {
      edits.push({ start: tok.start, end: tok.end, replacement });
    }
  }
  if (!edits.length) return segment;
  let out = segment;
  for (let e = edits.length - 1; e >= 0; e--) {
    const { start, end, replacement } = edits[e];
    out = out.slice(0, start) + replacement + out.slice(end);
  }
  return out;
}

// Masks only the home-directory prefix of safe local check/cache log paths (`~/.cache/`,
// `~/.local/state/siso/checks/`, and the equivalent `$HOME/` or absolute home `.cache/` and
// `.local/state/siso/checks/` paths) when they appear as shell
// redirection targets, local commit/PR file flags (`-F`, `--file`, `--body-file`), or arguments
// to local log utilities (`tee`, `cat`, `tail`, etc.) outside quotes and heredoc bodies.
// Quoted message strings, heredoc bodies, traversal (`..`), and embedded non-home leaks stay intact.
export function sanitizeSafeCheckLogs(command) {
  if (typeof command !== 'string' || !command) return command;
  let out = '';
  let segStart = 0;
  let i = 0;
  let inSingle = false;
  let inDouble = false;
  const pendingHeredocs = [];
  const flush = (end) => {
    if (end > segStart) out += sanitizeSegment(command.slice(segStart, end));
    segStart = end;
  };
  while (i < command.length) {
    const ch = command[i];
    if (inSingle) {
      if (ch === "'") inSingle = false;
      i++;
      continue;
    }
    if (inDouble) {
      if (ch === '\\' && i + 1 < command.length) i += 2;
      else { if (ch === '"') inDouble = false; i++; }
      continue;
    }
    if (ch === '\\' && i + 1 < command.length) { i += 2; continue; }
    if (ch === "'") { inSingle = true; i++; continue; }
    if (ch === '"') { inDouble = true; i++; continue; }
    if (ch === '<' && command[i + 1] === '<' && command[i + 2] !== '<') {
      const m = /^<<(-?)\s*(['"]?)([A-Za-z0-9_.-]+)\2/.exec(command.slice(i));
      if (m) {
        pendingHeredocs.push({ tag: m[3], stripTabs: m[1] === '-' });
        i += m[0].length;
        continue;
      }
    }
    if (ch === '\n' && pendingHeredocs.length) {
      flush(i);
      let cursor = i + 1;
      while (pendingHeredocs.length && cursor < command.length) {
        const { tag, stripTabs } = pendingHeredocs.shift();
        while (cursor <= command.length) {
          const nl = command.indexOf('\n', cursor);
          const lineEnd = nl < 0 ? command.length : nl;
          const line = command.slice(cursor, lineEnd);
          const cmp = stripTabs ? line.replace(/^\t+/, '') : line;
          cursor = nl < 0 ? command.length : nl + 1;
          if (cmp === tag) break;
        }
      }
      out += command.slice(i, cursor);
      segStart = cursor;
      i = cursor;
      continue;
    }
    const two = command.slice(i, i + 2);
    if (two === '&&' || two === '||') {
      flush(i);
      out += two;
      i += 2;
      segStart = i;
      continue;
    }
    if (ch === ';' || ch === '|' || ch === '\n') {
      flush(i);
      out += ch;
      i++;
      segStart = i;
      continue;
    }
    i++;
  }
  flush(command.length);
  return out;
}

export function redactPrivacy(value) {
  if (typeof value !== 'string') return value;
  let out = value;
  for (const [pattern, replacement] of REDACT_RULES) {
    out = out.replace(pattern, replacement);
  }
  return out;
}

export function findPrivacyLeaks(text, { allowPlaceholders = false, allowSafeCheckPaths = false } = {}) {
  if (typeof text !== 'string' || !text) return [];
  const sample = allowSafeCheckPaths ? redactSafeCheckLogPaths(text) : text;
  const detectors = allowPlaceholders ? PUBLISH_DETECTORS : STRICT_DETECTORS;
  const found = [];
  for (const [kind, pattern] of detectors) {
    if (pattern.test(sample)) found.push(kind);
  }
  return found;
}
