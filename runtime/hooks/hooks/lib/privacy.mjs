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

export function redactPrivacy(value) {
  if (typeof value !== 'string') return value;
  let out = value;
  for (const [pattern, replacement] of REDACT_RULES) {
    out = out.replace(pattern, replacement);
  }
  return out;
}

export function findPrivacyLeaks(text, { allowPlaceholders = false } = {}) {
  if (typeof text !== 'string' || !text) return [];
  const detectors = allowPlaceholders ? PUBLISH_DETECTORS : STRICT_DETECTORS;
  const found = [];
  for (const [kind, pattern] of detectors) {
    if (pattern.test(text)) found.push(kind);
  }
  return found;
}
