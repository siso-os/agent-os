// Fail-closed leak scanner and zero-SISO-runtime-dependency auditor for siso-client-agent-pack.
// Shared identically by build-client-pack.mjs (build gate) and verify-client-pack.mjs (verify gate).
import { posix as pathPosix } from 'node:path';

const OCTET = '(?:25[0-5]|2[0-4]\\d|1?\\d?\\d)';

// Note: home-path rules use \x2f and character classes so this public MIT rule file
// never embeds a literal host home-directory prefix.
const LEAK_RULES = [
  {
    id: 'tailscale-hostname',
    description: 'Tailscale .ts.net hostname',
    pattern: /(?:^|[\s"'`=:(/@])([a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?(?:\.[a-z0-9-]+)*\.ts\.net)\b/i,
  },
  {
    id: 'tailnet-token',
    description: 'Tailscale tailnet identifier',
    pattern: /\btail[0-9a-f]{6}\b/i,
  },
  {
    id: 'tailscale-cgnat-ip',
    description: 'Tailscale CGNAT 100.64.0.0/10 IP address',
    pattern: new RegExp(`(?<![0-9.])100\\.(?:6[4-9]|[7-9]\\d|1[01]\\d|12[0-7])\\.${OCTET}\\.${OCTET}(?![0-9.])(?!(?<=100\\.64\\.0\\.0)/10\\b)`),
  },
  {
    id: 'internal-mdns-hostname',
    description: 'Private internal LAN/mDNS hostname',
    pattern: /(?:^|[\s"'`=:(/@])([a-z0-9][a-z0-9-]{1,62}\.(?:local|internal|lan|home\.arpa))\b/i,
  },
  {
    id: 'home-directory-path',
    description: 'Absolute macOS, Linux, or Windows user home directory path',
    pattern: new RegExp('(?<![A-Za-z0-9_\\\\])(?:\\x2f(?:Users|home)\\x2f[A-Za-z0-9._-]+|[A-Z]:\\\\+[U]sers\\\\+[A-Za-z0-9._-]+)', 'i'),
  },
  {
    id: 'private-workspace-marker',
    description: 'Internal SISO workspace, overlay, or fleet repo path',
    pattern: /\b(?:SISO_Workspace|Projects\/siso-os|Projects\/siso-ecosystem|factory\/overlay|repo-homes\.tsv|siso-team\.md)\b|overlay\(\s*['"]kit-hooks['"]\s*\)/i,
  },
  {
    id: 'private-repo-org',
    description: 'Internal or private SISO repository reference',
    pattern: /\b(?:siso-os\/kit|siso-os\/siso-hosts|siso-os\/siso-fleet|siso-os\/siso-ecosystem|sisodias\/|siso-private\/|siso-internal\/)\b/i,
  },
  {
    id: 'internal-fleet-skill',
    description: 'Internal-only SISO fleet skill or control-plane reference',
    pattern: /\b(?:siso-bedrock-owner|siso-platform-owner|siso-fleet-monitor|siso-lease-plane|siso-room-fast|siso-route|siso-brief|siso-speed-audit|siso-paper-video|siso-research-pack|prompts-os|gold-miner|people-graph|machine-reach|full-send)\b/i,
  },
  {
    id: 'private-key-material',
    description: 'Embedded PEM private key block',
    pattern: /-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----\s*[A-Za-z0-9+/=\r\n]{16,}/,
  },
  {
    id: 'credential-token',
    description: 'Embedded API key, cloud credential, or bearer secret',
    pattern: /\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{25,}|sk-(?:ant-|proj-|live-)?[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{16,}|AIza[0-9A-Za-z_-]{30,}|glpat-[A-Za-z0-9_-]{16,})\b/,
  },
  {
    id: 'secret-file-name',
    description: 'Forbidden credential or private key filename',
    pathOnly: true,
    pattern: /(?:^|\/)(?:\.env(?!.*(?:example|sample|template)$)[^/]*|[^/]+\.(?:pem|p12|pfx|key|keystore)|id_(?:rsa|ed25519))$/i,
  },
];

const CODE_EXT_RE = /\.(?:m?js|cjs|[cm]?ts|tsx)$/i;
const TYPESCRIPT_RE = /\.(?:[cm]?ts|tsx)$/i;
const IMPORT_SPECIFIER_RE = /(?:^|[;\n])\s*(?:import|export)\s+(?:[^'"\n]*?\s+from\s+)?['"]([^'"]+)['"]|(?:^|[^.\w$])(?:import|require)\(\s*['"]([^'"]+)['"]\s*\)/gm;

function lineNumberAt(text, index) {
  let line = 1;
  for (let i = 0; i < index; i += 1) {
    if (text.charCodeAt(i) === 10) line += 1;
  }
  return line;
}

/**
 * Scan a single staged file for forbidden internal markers or credentials.
 * Never returns raw secret payloads in findings; only rule ID, path, and line.
 */
export function scanFileForLeaks(archivePath, content, { extraDenyTerms = [] } = {}) {
  const findings = [];
  const text = Buffer.isBuffer(content) ? content.toString('utf8') : String(content);

  for (const rule of LEAK_RULES) {
    if (rule.pathOnly) {
      if (rule.pattern.test(archivePath)) {
        findings.push({
          rule: rule.id,
          path: archivePath,
          line: 0,
          message: rule.description,
        });
      }
      continue;
    }

    const match = rule.pattern.exec(text);
    if (match) {
      findings.push({
        rule: rule.id,
        path: archivePath,
        line: lineNumberAt(text, match.index),
        message: rule.description,
      });
    }
  }

  for (const rawTerm of extraDenyTerms) {
    const term = String(rawTerm || '').trim();
    if (!term || term.startsWith('#')) continue;
    const escaped = term.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    const re = new RegExp(`(?<![A-Za-z0-9_])${escaped}(?![A-Za-z0-9_])`, 'i');
    const match = re.exec(text);
    if (match) {
      findings.push({
        rule: 'extra-deny-term',
        path: archivePath,
        line: lineNumberAt(text, match.index),
        message: 'Matched caller-supplied extra deny term',
      });
    }
  }

  return findings;
}

/**
 * Audit every JS/TS file in the pack to prove sisoRuntimeDeps === 0.
 * Allows ONLY node:* built-ins and relative imports that resolve inside the pack.
 */
export function auditRuntimeDeps(filesMap) {
  const violations = [];
  const available = new Set(filesMap.keys());

  for (const [archivePath, raw] of filesMap.entries()) {
    if (!CODE_EXT_RE.test(archivePath)) continue;
    if (TYPESCRIPT_RE.test(archivePath)) {
      violations.push({
        rule: 'typescript-runtime-file',
        path: archivePath,
        line: 0,
        message: 'TypeScript cannot run on Node 20: ship plain JavaScript',
      });
    }
    const text = Buffer.isBuffer(raw) ? raw.toString('utf8') : String(raw);
    // Strip single-line and block comments so comment prose mentioning example imports is not misread.
    const stripped = text
      .replace(/\/\*[\s\S]*?\*\//g, (m) => m.replace(/[^\n]/g, ' '))
      .replace(/(^|[^:])\/\/[^\n]*/g, '$1');

    IMPORT_SPECIFIER_RE.lastIndex = 0;
    let match;
    while ((match = IMPORT_SPECIFIER_RE.exec(stripped)) !== null) {
      const specifier = match[1] || match[2];
      if (!specifier) continue;
      if (specifier.startsWith('node:')) continue;

      if (specifier.startsWith('./') || specifier.startsWith('../')) {
        const resolved = pathPosix.normalize(pathPosix.join(pathPosix.dirname(archivePath), specifier));
        if (resolved === '..' || resolved.startsWith('../') || resolved.startsWith('/')) {
          violations.push({
            rule: 'external-relative-import',
            path: archivePath,
            line: lineNumberAt(stripped, match.index),
            message: `Relative import escapes client pack boundary: ${specifier}`,
          });
        } else if (!available.has(resolved)) {
          violations.push({
            rule: 'unresolved-pack-import',
            path: archivePath,
            line: lineNumberAt(stripped, match.index),
            message: `Relative import target missing from client pack: ${specifier} -> ${resolved}`,
          });
        }
        continue;
      }

      violations.push({
        rule: 'nonzero-runtime-dependency',
        path: archivePath,
        line: lineNumberAt(stripped, match.index),
        message: `Forbidden external/SISO package dependency: ${specifier}`,
      });
    }
  }

  return violations;
}

/**
 * Run both content leak scanning and runtime dependency auditing across all staged files.
 */
export function scanPackFiles(filesMap, { extraDenyTerms = [] } = {}) {
  const leaks = [];
  const sortedPaths = [...filesMap.keys()].sort();
  for (const archivePath of sortedPaths) {
    const content = filesMap.get(archivePath);
    leaks.push(...scanFileForLeaks(archivePath, content, { extraDenyTerms }));
  }
  const runtimeDepViolations = auditRuntimeDeps(filesMap);
  return {
    ok: leaks.length === 0 && runtimeDepViolations.length === 0,
    leakCount: leaks.length,
    sisoRuntimeDeps: runtimeDepViolations.length,
    leaks,
    runtimeDepViolations,
  };
}
