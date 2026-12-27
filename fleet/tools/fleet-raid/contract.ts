export const REPORT_BYTES = 2048;
const engines = ['rust', 'blood', 'rattle', 'lean', 'structural'] as const;
type Lead = {
  target: string, file_line: string, before_ms: number, physics_floor: string | number,
  blocker: string, exact_files: string[], confidence: number,
};
type Report = { agent: string, lane: string, engine: typeof engines[number], leads: Lead[] };

function fields(value: unknown, keys: string[]): asserts value is Record<string, unknown> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw Error('expected object');
  for (const key of keys) if (!Object.hasOwn(value, key)) throw Error('missing ' + key);
  if (Object.keys(value).length !== keys.length) throw Error('unexpected field');
}

function text(value: unknown, key: string): string {
  if (typeof value !== 'string' || !value.trim() || /[\x00-\x1f]/.test(value))
    throw Error('invalid ' + key);
  // The scout schema carries a baseline, but no second benchmark to source a speedup.
  if (/\d\s*[x×](?![a-z])|(?:\bx|×)\s*\d+\b|\d\s*[- ]?fold\b/i.test(value))
    throw Error('unsourced multiplier in ' + key);
  return value;
}

function nonnegative(value: unknown, key: string): number {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) throw Error('invalid ' + key);
  return value;
}

function file(value: unknown): string {
  if (typeof value !== 'string' || value.trim() !== value || /[\x00-\x1f\\,:*?\[\]]/.test(value) ||
      value.split('/').some(part => !part || part === '.' || part === '..' || part.toLowerCase() === '.git'))
    throw Error('expected exact repo-relative path');
  return value;
}

function validateLead(value: unknown): Lead {
  fields(value, ['target', 'file_line', 'before_ms', 'physics_floor', 'blocker', 'exact_files', 'confidence']);
  const { file_line, exact_files, physics_floor } = value;
  if (typeof file_line !== 'string' || !/:[1-9]\d*$/.test(file_line)) throw Error('invalid file_line');
  file(file_line.slice(0, file_line.lastIndexOf(':')));
  if (!Array.isArray(exact_files) || !exact_files.length || exact_files.length > 64)
    throw Error('expected 1 to 64 exact_files');
  const confidence = nonnegative(value.confidence, 'confidence');
  if (confidence > 1) throw Error('confidence must be in [0,1]');
  return {
    target: text(value.target, 'target'), file_line,
    before_ms: nonnegative(value.before_ms, 'before_ms'),
    physics_floor: typeof physics_floor === 'string' ? text(physics_floor, 'physics_floor')
      : nonnegative(physics_floor, 'physics_floor'),
    blocker: text(value.blocker, 'blocker'),
    exact_files: [...new Set(exact_files.map(file))].sort(), confidence,
  };
}

export function validateScoutReport(json: unknown): Report {
  const raw = typeof json === 'string' ? json : JSON.stringify(json);
  if (!raw || Buffer.byteLength(raw) > REPORT_BYTES) throw Error('expected at most 2048 UTF-8 bytes');
  const value: unknown = JSON.parse(raw);
  fields(value, ['agent', 'lane', 'engine', 'leads']);
  const engine = engines.find(e => e === value.engine);
  if (!engine) throw Error('invalid engine');
  if (!Array.isArray(value.leads)) throw Error('expected leads array');
  return { agent: text(value.agent, 'agent'), lane: text(value.lane, 'lane'),
    engine, leads: value.leads.map(validateLead) };
}

type Finding = Omit<Report, 'leads'> & Lead;
type Group = { exact_files: string[], findings: Finding[] };

// A plan only. The control plane remains authoritative for granting leases.
export function aggregateReports(reports: unknown[]) {
  const unique = new Map<string, Finding>();
  for (const report of reports) {
    const { leads, ...scout } = validateScoutReport(report);
    for (const lead of leads) {
      const finding = { ...scout, ...lead };
      unique.set(JSON.stringify(finding), finding);
    }
  }
  // Connect every writer to every other writer of the same path, including
  // case aliases and file/directory replacements. Hold the entire component.
  const groups: Group[] = [];
  for (const key of [...unique.keys()].sort()) {
    const finding = unique.get(key)!;
    const files = new Set(finding.exact_files);
    const paths = finding.exact_files.map(p => p.normalize().toLowerCase());
    const findings = [finding];
    for (let i = groups.length - 1; i >= 0; i--) {
      const group = groups[i];
      const overlaps = group.exact_files.some(path => {
        const other = path.normalize().toLowerCase();
        return paths.some(p => p === other || p.startsWith(other + '/') || other.startsWith(p + '/'));
      });
      if (!overlaps) continue;
      for (const path of group.exact_files) files.add(path);
      findings.push(...group.findings);
      groups.splice(i, 1);
    }
    groups.push({ exact_files: [...files].sort(), findings });
  }
  return {
    ready: groups.filter(g => g.findings.length === 1),
    conflicts: groups.filter(g => g.findings.length > 1),
  };
}
