#!/usr/bin/env node
// siso-frontdoor-counts: live component counter & relative Markdown dead-link gate for README.md.
// Scans disk live (zero hardcoded counts), updates delimited frontdoor-counts blocks with --write,
// and fails closed on stale counts, missing/unbalanced markers, or broken relative links with --check.
import { existsSync, readdirSync, readFileSync, realpathSync, statSync, writeFileSync } from 'node:fs';
import { dirname, extname, join, relative, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { parseArgs } from 'node:util';

export const START_MARKER = '<!-- frontdoor-counts:start -->';
export const END_MARKER = '<!-- frontdoor-counts:end -->';

const SCRIPT_DIR = dirname(realpathSync(fileURLToPath(import.meta.url)));
const DEFAULT_ROOT = resolve(SCRIPT_DIR, '..', '..');

const TEST_FILE_RE = /^(?:test_)|(?:[._-]test\.|_test\.)/i;
const EXTERNAL_SCHEME_RE = /^(?:[a-zA-Z][a-zA-Z0-9+.-]*:|\/\/)/;
const PAIR_EXTENSIONS = new Set(['.mjs', '.py', '.sh']);

const USAGE = `usage: siso-frontdoor-counts [--check | --write] [--root DIR] [--readme PATH] [--json] [--help]

  --check   Verify README.md frontdoor-counts blocks match live disk counts and every relative
            Markdown link resolves to an existing path. Exits 1 on any drift or broken link.
  --write   Scan disk live and update delimited <!-- frontdoor-counts:start --> ... <!-- frontdoor-counts:end -->
            blocks in README.md.
  --root    Repository root to scan (defaults to this checkout).
  --readme  Markdown file to check or update (defaults to <root>/README.md).
  --json    Emit machine-readable JSON output.
`;

function safeReadJson(filePath) {
  if (!existsSync(filePath)) return null;
  try {
    return JSON.parse(readFileSync(filePath, 'utf8'));
  } catch {
    return null;
  }
}

function countHooks(root) {
  const dir = join(root, 'runtime', 'hooks', 'hooks');
  if (!existsSync(dir)) return 0;
  return readdirSync(dir, { withFileTypes: true }).filter(
    (ent) => ent.isFile() && ent.name.endsWith('.mjs') && !ent.name.startsWith('.') && !TEST_FILE_RE.test(ent.name),
  ).length;
}

function countFleetCommands(root) {
  const dir = join(root, 'fleet', 'bin');
  if (!existsSync(dir)) return 0;
  const executables = new Set();
  for (const ent of readdirSync(dir, { withFileTypes: true })) {
    if (!ent.isFile() || ent.name.startsWith('.') || TEST_FILE_RE.test(ent.name)) continue;
    const full = join(dir, ent.name);
    let st;
    try {
      st = statSync(full);
    } catch {
      continue;
    }
    if ((st.mode & 0o111) !== 0) {
      executables.add(ent.name);
    }
  }
  // Deduplicate launcher + backing script pairs (e.g. siso-price + siso-price.mjs).
  let count = 0;
  for (const name of executables) {
    const ext = extname(name);
    const stem = ext ? name.slice(0, -ext.length) : name;
    if (PAIR_EXTENSIONS.has(ext) && stem && executables.has(stem)) continue;
    count += 1;
  }
  return count;
}

function listRustCrates(root) {
  const dir = join(root, 'fleet', 'rust');
  if (!existsSync(dir)) return [];
  const crates = [];
  for (const ent of readdirSync(dir, { withFileTypes: true })) {
    if (!ent.isDirectory() || ent.name.startsWith('.')) continue;
    if (existsSync(join(dir, ent.name, 'Cargo.toml'))) {
      crates.push(ent.name);
    }
  }
  return crates.sort();
}

function countEvalTasks(root) {
  const evalDir = join(root, 'work', 'evals');
  const jobsPath = join(evalDir, 'jobs.jsonl');
  const tasksPath = join(evalDir, 'tasks_40.jsonl');
  const sourcePath = existsSync(jobsPath) ? jobsPath : existsSync(tasksPath) ? tasksPath : null;
  let tasks = 0;
  if (sourcePath) {
    tasks = readFileSync(sourcePath, 'utf8')
      .split('\n')
      .filter((line) => line.trim().length > 0).length;
  }

  const eco = safeReadJson(join(root, 'ECOSYSTEM.json'));
  const contract = safeReadJson(join(evalDir, 'contract.json'));
  const ecoEval = eco?.inspection?.receipts?.evals;

  const completed = Number.isInteger(ecoEval?.jobs_completed)
    ? ecoEval.jobs_completed
    : Number.isInteger(contract?.jobs_completed)
      ? contract.jobs_completed
      : 0;
  const rawStatus = ecoEval?.status ?? contract?.status ?? 'not_run';
  const proven = rawStatus === 'measured' && tasks > 0 && completed >= tasks;
  // A finished run says who won. test_score.py checks this verdict against score.py on the committed rows.
  const verdict = contract?.result?.verdict;
  const status = !proven ? 'UNPROVEN' : ['BEATS_STOCK', 'DOES_NOT_BEAT_STOCK'].includes(verdict) ? verdict : 'MEASURED';

  return {
    evalTasks: tasks,
    evalCompleted: completed,
    evalStatus: status,
  };
}

function resolveBedrockPin(root) {
  // 1. Prefer an explicit Bedrock pin in ECOSYSTEM.json when present.
  const eco = safeReadJson(join(root, 'ECOSYSTEM.json'));
  const ecoDirect =
    eco?.bedrock?.version ??
    eco?.pins?.bedrock ??
    eco?.inspection?.bedrock?.version ??
    eco?.inspection?.pins?.bedrock ??
    null;
  if (typeof ecoDirect === 'string' && ecoDirect.trim()) {
    return { bedrockVersion: ecoDirect.trim(), bedrockSource: 'ECOSYSTEM.json' };
  }
  const ecoSources = Array.isArray(eco?.inspection?.sources) ? eco.inspection.sources : [];
  const ecoBedrock = ecoSources.find((row) => row && (row.id === 'bedrock' || row.id === 'siso-ecosystem'));
  if (ecoBedrock) {
    const pin = ecoBedrock.version ?? ecoBedrock.pin;
    if (typeof pin === 'string' && pin.trim()) {
      return { bedrockVersion: pin.trim(), bedrockSource: 'ECOSYSTEM.json' };
    }
  }

  // 2. Otherwise read wiring-gate.config.json pin SHA and map via fleet/bin/manifests/public-estate.json.
  const wiring = safeReadJson(join(root, 'wiring-gate.config.json'));
  const estate = safeReadJson(join(root, 'fleet', 'bin', 'manifests', 'public-estate.json'));
  const sha = typeof wiring?.pins?.latest === 'string' ? wiring.pins.latest.trim() : '';
  const releases = estate?.releases && typeof estate.releases === 'object' ? estate.releases : {};

  if (sha) {
    if (typeof releases[sha] === 'string' && releases[sha].trim()) {
      return {
        bedrockVersion: releases[sha].trim(),
        bedrockPinSha: sha,
        bedrockSource: 'wiring-gate.config.json',
      };
    }
    return {
      bedrockVersion: sha.slice(0, 12),
      bedrockPinSha: sha,
      bedrockSource: 'wiring-gate.config.json',
    };
  }

  const estateLatest = estate?.latest?.bedrock;
  if (typeof estateLatest === 'string' && estateLatest.trim()) {
    return {
      bedrockVersion: estateLatest.trim(),
      bedrockSource: 'fleet/bin/manifests/public-estate.json',
    };
  }

  return { bedrockVersion: 'unpinned', bedrockSource: 'none' };
}

export function collectFrontdoorCounts(root = DEFAULT_ROOT) {
  const absRoot = resolve(root);
  const hooks = countHooks(absRoot);
  const fleetCommands = countFleetCommands(absRoot);
  const rustCrateNames = listRustCrates(absRoot);
  const { evalTasks, evalCompleted, evalStatus } = countEvalTasks(absRoot);
  const { bedrockVersion, bedrockPinSha = null, bedrockSource } = resolveBedrockPin(absRoot);

  return {
    hooks,
    fleetCommands,
    rustCrates: rustCrateNames.length,
    rustCrateNames,
    evalTasks,
    evalCompleted,
    evalStatus,
    bedrockVersion,
    bedrockPinSha,
    bedrockSource,
  };
}

export function renderFrontdoorBlock(counts) {
  const crateSuffix = counts.rustCrateNames.length
    ? ` (${counts.rustCrateNames.map((name) => `\`${name}\``).join(', ')})`
    : '';
  const evalSuffix =
    counts.evalStatus === 'UNPROVEN'
      ? ` (\`UNPROVEN\`: ${counts.evalCompleted}/${counts.evalTasks} live runs)`
      : ` (${counts.evalCompleted}/${counts.evalTasks} live runs)`;

  const bedrockLinks =
    counts.bedrockSource === 'ECOSYSTEM.json'
      ? '[`ECOSYSTEM.json`](ECOSYSTEM.json)'
      : counts.bedrockSource === 'wiring-gate.config.json'
        ? '[`wiring-gate.config.json`](wiring-gate.config.json) · [`ECOSYSTEM.json`](ECOSYSTEM.json)'
        : '[`ECOSYSTEM.json`](ECOSYSTEM.json)';

  return [
    '| Component | Live count | Source |',
    '|---|---|---|',
    `| Canonical hooks | **${counts.hooks}** | [\`runtime/hooks/hooks/\`](runtime/hooks/hooks) |`,
    `| Fleet CLI commands | **${counts.fleetCommands}** | [\`fleet/bin/\`](fleet/bin) |`,
    `| Rust crates | **${counts.rustCrates}**${crateSuffix} | [\`fleet/rust/\`](fleet/rust) |`,
    `| Frozen eval tasks | **${counts.evalTasks}**${evalSuffix} | [\`work/evals/jobs.jsonl\`](work/evals/jobs.jsonl) |`,
    `| Pinned Bedrock | **\`${counts.bedrockVersion}\`** | ${bedrockLinks} |`,
  ].join('\n');
}

export function replaceFrontdoorBlocks(markdown, blockBody) {
  const lines = markdown.split('\n');
  const out = [];
  let inBlock = false;
  let blockCount = 0;

  for (let i = 0; i < lines.length; i += 1) {
    const line = lines[i];
    const trimmed = line.trim();
    if (trimmed === START_MARKER) {
      if (inBlock) {
        throw new Error(`nested ${START_MARKER} at line ${i + 1}`);
      }
      inBlock = true;
      blockCount += 1;
      out.push(line);
      out.push(blockBody);
      continue;
    }
    if (trimmed === END_MARKER) {
      if (!inBlock) {
        throw new Error(`unexpected ${END_MARKER} without matching start at line ${i + 1}`);
      }
      inBlock = false;
      out.push(line);
      continue;
    }
    if (!inBlock) {
      out.push(line);
    }
  }

  if (inBlock) {
    throw new Error(`unclosed ${START_MARKER} (missing ${END_MARKER})`);
  }
  if (blockCount === 0) {
    throw new Error(`missing delimited count block (${START_MARKER} ... ${END_MARKER})`);
  }

  return { updated: out.join('\n'), blockCount };
}

function maskNonProse(markdown) {
  // Replace fenced code blocks, HTML comments, and inline code spans while preserving line counts.
  const lines = markdown.split('\n');
  let fenceChar = null;
  let fenceLen = 0;
  const noFences = lines.map((line) => {
    if (fenceChar === null) {
      const open = /^\s{0,3}(`{3,}|~{3,})/.exec(line);
      if (open) {
        fenceChar = open[1][0];
        fenceLen = open[1].length;
        return '';
      }
      return line;
    }
    const closeRe = new RegExp(`^\\s{0,3}${fenceChar}{${fenceLen},}\\s*$`);
    if (closeRe.test(line)) {
      fenceChar = null;
      fenceLen = 0;
    }
    return '';
  });

  let text = noFences.join('\n');
  // Mask HTML comments while preserving newlines.
  text = text.replace(/<!--[\s\S]*?-->/g, (match) => match.replace(/[^\n]/g, ' '));
  // Mask inline code spans (multi-backtick safe) while preserving newlines.
  text = text.replace(/(`+)([\s\S]*?)\1/g, (match) => match.replace(/[^\n]/g, ' '));
  return text;
}

function normalizeTarget(raw) {
  let target = raw.trim();
  if (!target) return '';
  if (target.startsWith('<')) {
    const close = target.indexOf('>');
    if (close !== -1) {
      target = target.slice(1, close).trim();
    }
  } else {
    // Strip optional Markdown link title after whitespace.
    const ws = target.search(/\s/);
    if (ws !== -1) {
      target = target.slice(0, ws);
    }
  }
  return target;
}

export function extractRelativeLinks(markdown) {
  const prose = maskNonProse(markdown);
  const found = [];

  const lineAt = (offset) => prose.slice(0, offset).split('\n').length;

  // 1. Inline Markdown links and images: [text](target) or ![alt](target)
  const inlineRe = /!?\[[^\]]*\]\(([^)\n]+)\)/g;
  for (const match of prose.matchAll(inlineRe)) {
    const target = normalizeTarget(match[1]);
    if (target) found.push({ line: lineAt(match.index), target });
  }

  // 2. Reference-style link definitions: [id]: target
  const refRe = /^[ \t]{0,3}\[[^\]]+\]:[ \t]*(\S+)/gm;
  for (const match of prose.matchAll(refRe)) {
    const target = normalizeTarget(match[1]);
    if (target) found.push({ line: lineAt(match.index), target });
  }

  // 3. HTML href="..." / src="..." attributes
  const htmlRe = /\b(?:href|src)\s*=\s*(?:"([^"]+)"|'([^']+)')/gi;
  for (const match of prose.matchAll(htmlRe)) {
    const target = (match[1] ?? match[2] ?? '').trim();
    if (target) found.push({ line: lineAt(match.index), target });
  }

  return found.filter(({ target }) => {
    if (EXTERNAL_SCHEME_RE.test(target)) return false;
    if (target.startsWith('#')) return false;
    return true;
  });
}

export function findBrokenRelativeLinks(markdown, readmePath, root = DEFAULT_ROOT) {
  const absRoot = realpathSync(resolve(root));
  const readmeDir = dirname(resolve(readmePath));
  const links = extractRelativeLinks(markdown);
  const broken = [];

  for (const { line, target } of links) {
    const stripped = target.split('#')[0].split('?')[0];
    if (!stripped) continue;

    let decoded = stripped;
    try {
      decoded = decodeURIComponent(stripped);
    } catch {
      // Keep raw path if percent-encoding is malformed; existsSync will fail closed.
    }

    const candidate = decoded.startsWith('/') ? resolve(absRoot, decoded.slice(1)) : resolve(readmeDir, decoded);
    if (!existsSync(candidate)) {
      broken.push({ line, target, reason: 'missing path' });
      continue;
    }

    let realCandidate;
    try {
      realCandidate = realpathSync(candidate);
    } catch {
      broken.push({ line, target, reason: 'unresolvable path' });
      continue;
    }

    const rel = relative(absRoot, realCandidate);
    if (rel === '..' || rel.startsWith('../') || rel.startsWith('..\\')) {
      broken.push({ line, target, reason: 'escapes repository root' });
    }
  }

  return { checked: links.length, broken };
}

export function writeFrontdoor({ root = DEFAULT_ROOT, readmePath } = {}) {
  const absRoot = resolve(root);
  const targetReadme = resolve(readmePath ?? join(absRoot, 'README.md'));
  if (!existsSync(targetReadme)) {
    throw new Error(`README not found: ${targetReadme}`);
  }
  const counts = collectFrontdoorCounts(absRoot);
  const block = renderFrontdoorBlock(counts);
  const original = readFileSync(targetReadme, 'utf8');
  const { updated, blockCount } = replaceFrontdoorBlocks(original, block);
  const changed = updated !== original;
  if (changed) {
    writeFileSync(targetReadme, updated, 'utf8');
  }
  return { ok: true, changed, blockCount, counts, readme: targetReadme };
}

export function checkFrontdoor({ root = DEFAULT_ROOT, readmePath } = {}) {
  const absRoot = resolve(root);
  const targetReadme = resolve(readmePath ?? join(absRoot, 'README.md'));
  if (!existsSync(targetReadme)) {
    return {
      ok: false,
      errors: [`README not found: ${targetReadme}`],
      counts: null,
      linksChecked: 0,
      brokenLinks: [],
      staleCounts: true,
    };
  }

  const counts = collectFrontdoorCounts(absRoot);
  const block = renderFrontdoorBlock(counts);
  const original = readFileSync(targetReadme, 'utf8');
  const errors = [];
  let staleCounts = false;

  try {
    const { updated } = replaceFrontdoorBlocks(original, block);
    if (updated !== original) {
      staleCounts = true;
      errors.push(
        `stale frontdoor-counts block in ${relative(absRoot, targetReadme) || targetReadme} (run fleet/bin/siso-frontdoor-counts --write)`,
      );
    }
  } catch (err) {
    staleCounts = true;
    errors.push(err.message);
  }

  const { checked, broken } = findBrokenRelativeLinks(original, targetReadme, absRoot);
  for (const item of broken) {
    errors.push(
      `broken relative link at ${relative(absRoot, targetReadme) || targetReadme}:${item.line} -> ${item.target} (${item.reason})`,
    );
  }

  return {
    ok: errors.length === 0,
    errors,
    counts,
    linksChecked: checked,
    brokenLinks: broken,
    staleCounts,
  };
}

export function main(argv = process.argv.slice(2)) {
  let values;
  try {
    ({ values } = parseArgs({
      args: argv,
      options: {
        write: { type: 'boolean', default: false },
        check: { type: 'boolean', default: false },
        root: { type: 'string' },
        readme: { type: 'string' },
        json: { type: 'boolean', default: false },
        help: { type: 'boolean', short: 'h', default: false },
      },
      allowPositionals: false,
    }));
  } catch (err) {
    process.stderr.write(`siso-frontdoor-counts: ${err.message}\n${USAGE}`);
    return 2;
  }

  if (values.help) {
    process.stdout.write(USAGE);
    return 0;
  }
  if (values.write && values.check) {
    process.stderr.write('siso-frontdoor-counts: pass either --write or --check, not both\n');
    return 2;
  }

  const root = values.root ? resolve(values.root) : DEFAULT_ROOT;
  const readmePath = values.readme ? resolve(values.readme) : join(root, 'README.md');

  if (values.write) {
    try {
      const result = writeFrontdoor({ root, readmePath });
      if (values.json) {
        process.stdout.write(`${JSON.stringify(result, null, 2)}\n`);
      } else {
        const c = result.counts;
        process.stdout.write(
          `frontdoor-counts: ${result.changed ? 'updated' : 'unchanged'} ` +
            `(hooks=${c.hooks}, fleet_commands=${c.fleetCommands}, rust_crates=${c.rustCrates}, ` +
            `eval_tasks=${c.evalTasks} [${c.evalStatus}], bedrock=${c.bedrockVersion})\n`,
        );
      }
      return 0;
    } catch (err) {
      process.stderr.write(`siso-frontdoor-counts: ${err.message}\n`);
      return 1;
    }
  }

  const result = checkFrontdoor({ root, readmePath });
  if (values.json) {
    process.stdout.write(`${JSON.stringify(result, null, 2)}\n`);
  } else if (result.ok) {
    const c = result.counts;
    process.stdout.write(
      `frontdoor-counts: OK (hooks=${c.hooks}, fleet_commands=${c.fleetCommands}, rust_crates=${c.rustCrates}, ` +
        `eval_tasks=${c.evalTasks} [${c.evalStatus}], bedrock=${c.bedrockVersion}, links=${result.linksChecked})\n`,
    );
  } else {
    for (const err of result.errors) {
      process.stderr.write(`frontdoor-counts: FAIL: ${err}\n`);
    }
  }
  return result.ok ? 0 : 1;
}

if (import.meta.main) {
  process.exitCode = main();
}
