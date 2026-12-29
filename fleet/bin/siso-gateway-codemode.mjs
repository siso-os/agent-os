// siso-gateway-codemode: Code Mode MCP Gateway v2 (/mcp/code-mode).
// Exposes ONLY 3 tools (<= 1,800 B / <= 450 tokens):
//   - siso_search: deterministic BM25 + exact-hit search across registered backend catalogs
//   - siso_exec:   strictly read-only isolated node:vm sandbox (frozen null-proto siso binding, <=10 reads, <=3s)
//   - siso_act:    audited mutating dispatch with fail-closed --stays local-model air-gap guard
// Zero external dependencies (Node 22+ stdlib only).
import vm from 'node:vm';

export const CODE_MODE_SCHEMA_MAX_BYTES = 1_800;
export const CODE_MODE_SCHEMA_MAX_TOKENS = 450;
export const DEFAULT_EXEC_TIMEOUT_MS = 1_500;
export const MAX_EXEC_TIMEOUT_MS = 3_000;
export const MAX_EXEC_CALLS = 10;
export const MAX_EXEC_SEARCH_CALLS = 10;
export const MAX_EXEC_CODE_BYTES = 16 * 1024;
export const MAX_EXEC_RESULT_BYTES = 2 * 1024 * 1024;
export const STAYS_ERROR_CODE = 'STAYS_CLOUD_MODEL_FORBIDDEN';

export const MUTATING_VERB_RE = /^(write|delete|remove|drop|push|deploy|merge|claim|release|create|update|set|put|send|post|exec|run)_/i;
const MUTATING_HYPHEN_OR_EXACT_RE = /^(write|delete|remove|drop|push|deploy|merge|claim|release|create|update|set|put|send|post|exec|run)(?:-|$)/i;
const MUTATING_CAMEL_RE = /^(?:write|delete|remove|drop|push|deploy|merge|claim|release|create|update|set|put|send|post|exec|run)[A-Z]/;

// Static pre-check patterns rejected before compilation (defense in depth alongside VM codeGeneration:false).
const FORBIDDEN_CODE_PATTERNS = Object.freeze([
  { name: 'dynamic_import', re: /\bimport\s*\(/u },
  { name: 'static_import', re: /(?:^|[;\n])\s*import\b/u },
  { name: 'constructor_access', re: /\bconstructor\b/u },
  { name: 'proto_access', re: /\b__proto__\b/u },
]);

export const BACKEND_DOMAINS = Object.freeze({
  bedrock: 'bedrock',
  codegraph: 'agent-os',
  control: 'agent-os',
  'token-factory': 'agent-os',
  spells: 'agent-os',
  tasks: 'agent-os',
  library: 'great-library',
  'ui-bank': 'great-library',
  'ui-hub': 'great-library',
  'site-kit': 'agency-os',
  social: 'agency-os',
});

// Built-in canonical catalog metadata for all 11 canonical backends (fallback when a registered backend is absent or lazy).
export const BUILTIN_TOOL_CATALOG = Object.freeze([
  // bedrock
  { backend: 'bedrock', domain: 'bedrock', tool: 'bedrock_bench', mode: 'read', desc: 'Run unified bedrock bench scorecard across speed, lint, security, mutation, and agent-readiness', required: ['repo'], tags: ['benchmark', 'scorecard', 'grade', 'quality'] },
  { backend: 'bedrock', domain: 'bedrock', tool: 'bedrock_grade', mode: 'read', desc: 'Run 100-signal static code grader returning letter grade, ceilings, and points-per-edit queue', required: ['repo'], tags: ['grader', 'static', 'lint'] },
  { backend: 'bedrock', domain: 'bedrock', tool: 'bedrock_speed_audit', mode: 'read', desc: 'Audit build, verify, and test latency against structural physics killers', required: ['repo'], tags: ['speed', 'latency', 'perf'] },
  { backend: 'bedrock', domain: 'bedrock', tool: 'bedrock_ask', mode: 'read', desc: 'Query Bedrock verified rules, scars, and engineering knowledge base', required: ['question'], tags: ['kb', 'rules', 'scars'] },
  { backend: 'bedrock', domain: 'bedrock', tool: 'bedrock_check', mode: 'read', desc: 'Run read-only verification checks against a target repository', required: ['repo'], tags: ['verify', 'gates'] },
  { backend: 'bedrock', domain: 'bedrock', tool: 'bedrock_adopt', mode: 'mutate', desc: 'Adopt or sync Bedrock kit templates, locks, and gates into a repository', required: ['repo'], tags: ['kit', 'sync', 'adopt'] },
  // tasks
  { backend: 'tasks', domain: 'agent-os', tool: 'work', mode: 'read', desc: 'List current work items and queue summary in Task OS', required: [], tags: ['tasks', 'queue', 'list'] },
  { backend: 'tasks', domain: 'agent-os', tool: 'ready_work', mode: 'read', desc: 'List unblocked Task OS work items ready to claim', required: [], tags: ['tasks', 'ready', 'queue'] },
  { backend: 'tasks', domain: 'agent-os', tool: 'read_work', mode: 'read', desc: 'Read full work item specification, acceptance criteria, and checkpoints', required: ['id'], tags: ['tasks', 'read', 'spec'] },
  { backend: 'tasks', domain: 'agent-os', tool: 'goals_status', mode: 'read', desc: 'Inspect active goals and progress rollups in Task OS', required: [], tags: ['goals', 'status'] },
  { backend: 'tasks', domain: 'agent-os', tool: 'fleet_status', mode: 'read', desc: 'Inspect fleet task assignments and worker status', required: [], tags: ['fleet', 'workers'] },
  { backend: 'tasks', domain: 'agent-os', tool: 'add_work', mode: 'mutate', desc: 'Create a new work item in Task OS', required: ['title'], tags: ['tasks', 'create'] },
  { backend: 'tasks', domain: 'agent-os', tool: 'take_work', mode: 'mutate', desc: 'Claim a work item for execution', required: ['id'], tags: ['tasks', 'claim'] },
  { backend: 'tasks', domain: 'agent-os', tool: 'finish_work', mode: 'mutate', desc: 'Mark a claimed work item finished with verification proof', required: ['id'], tags: ['tasks', 'complete'] },
  { backend: 'tasks', domain: 'agent-os', tool: 'release_work', mode: 'mutate', desc: 'Release a claimed work item back to the queue', required: ['id'], tags: ['tasks', 'release'] },
  { backend: 'tasks', domain: 'agent-os', tool: 'block_work', mode: 'mutate', desc: 'Mark a work item blocked with a blocker reason', required: ['id'], tags: ['tasks', 'block'] },
  { backend: 'tasks', domain: 'agent-os', tool: 'triage_work', mode: 'mutate', desc: 'Triage or reprioritize queued work items', required: ['id'], tags: ['tasks', 'triage'] },
  // site-kit
  { backend: 'site-kit', domain: 'agency-os', tool: 'sitekit_facts', mode: 'read', desc: 'Read generated site-facts.v1.json metrics and proof numbers for showcase sites', required: [], tags: ['site', 'facts', 'metrics'] },
  { backend: 'site-kit', domain: 'agency-os', tool: 'sitekit_check', mode: 'read', desc: 'Validate built site HTML, links, typography, and unsourced numbers', required: ['dir'], tags: ['site', 'html', 'check'] },
  { backend: 'site-kit', domain: 'agency-os', tool: 'sitekit_preview', mode: 'read', desc: 'Inspect site-kit page sections, layouts, and design tokens', required: [], tags: ['site', 'tokens', 'preview'] },
  { backend: 'site-kit', domain: 'agency-os', tool: 'sitekit_emit', mode: 'mutate', desc: 'Emit updated site-facts.v1.json artifacts from benchmark scorecards', required: ['repo'], tags: ['site', 'emit'] },
  { backend: 'site-kit', domain: 'agency-os', tool: 'sitekit_deploy', mode: 'mutate', desc: 'Deploy a verified site-kit bundle to staging', required: ['dir'], tags: ['site', 'deploy'] },
  // ui-hub
  { backend: 'ui-hub', domain: 'great-library', tool: 'uihub_search', mode: 'read', desc: 'Search UI Hub component catalog, patterns, and licensed recipes', required: ['query'], tags: ['ui', 'components', 'catalog'] },
  { backend: 'ui-hub', domain: 'great-library', tool: 'uihub_inspect', mode: 'read', desc: 'Inspect UI Hub component source, dependencies, and SPDX licence metadata', required: ['id'], tags: ['ui', 'spdx', 'licence'] },
  { backend: 'ui-hub', domain: 'great-library', tool: 'uihub_take', mode: 'mutate', desc: 'Copy a licensed UI Hub component into a target project', required: ['id'], tags: ['ui', 'take', 'install'] },
  { backend: 'ui-hub', domain: 'great-library', tool: 'uihub_promote', mode: 'mutate', desc: 'Promote a verified MIT-only UI Hub component into shadcn registry.json', required: ['id'], tags: ['ui', 'promote', 'shadcn'] },
  // codegraph
  { backend: 'codegraph', domain: 'agent-os', tool: 'codegraph_find', mode: 'read', desc: 'Find symbols, functions, and files in the code graph index', required: ['query'], tags: ['symbols', 'search', 'code'] },
  { backend: 'codegraph', domain: 'agent-os', tool: 'codegraph_callers', mode: 'read', desc: 'Find callers and cross-file references for a symbol', required: ['symbol'], tags: ['callers', 'references'] },
  { backend: 'codegraph', domain: 'agent-os', tool: 'codegraph_slice', mode: 'read', desc: 'Extract a compact dependency slice around a file or symbol', required: ['target'], tags: ['slice', 'context'] },
  { backend: 'codegraph', domain: 'agent-os', tool: 'codegraph_blast', mode: 'read', desc: 'Compute blast radius for proposed file changes', required: ['paths'], tags: ['blast', 'impact'] },
  { backend: 'codegraph', domain: 'agent-os', tool: 'codegraph_status', mode: 'read', desc: 'Inspect codegraph index freshness and symbol counts', required: [], tags: ['status', 'index'] },
  { backend: 'codegraph', domain: 'agent-os', tool: 'codegraph_reindex', mode: 'mutate', desc: 'Rebuild the codegraph symbol index', required: [], tags: ['reindex'] },
  // library
  { backend: 'library', domain: 'great-library', tool: 'library_search', mode: 'read', desc: 'Search Great Library curated books, OSS tools, and knowledge packs', required: ['query'], tags: ['library', 'books', 'packs'] },
  { backend: 'library', domain: 'great-library', tool: 'library_query', mode: 'read', desc: 'Query cited facts and principles from Great Library', required: ['query'], tags: ['library', 'facts'] },
  { backend: 'library', domain: 'great-library', tool: 'wg_query', mode: 'read', desc: 'Query World Graph public datasets and cited entities', required: ['query'], tags: ['world-graph', 'datasets', 'facts'] },
  { backend: 'library', domain: 'great-library', tool: 'cite_verify', mode: 'read', desc: 'Verify citations against Great Library and World Graph sources', required: ['citation'], tags: ['citations', 'verify'] },
  // control
  { backend: 'control', domain: 'agent-os', tool: 'lease_list', mode: 'read', desc: 'List active edit path leases across shared repositories', required: [], tags: ['leases', 'shared'] },
  { backend: 'control', domain: 'agent-os', tool: 'lease_check', mode: 'read', desc: 'Check whether repository paths are currently leased', required: ['paths'], tags: ['leases', 'check'] },
  { backend: 'control', domain: 'agent-os', tool: 'leverage_map', mode: 'read', desc: 'Inspect leverage pool and highest-ROI work candidates', required: [], tags: ['leverage', 'roi'] },
  { backend: 'control', domain: 'agent-os', tool: 'lease_claim', mode: 'mutate', desc: 'Claim an exclusive edit lease on repository paths', required: ['paths'], tags: ['leases', 'claim'] },
  { backend: 'control', domain: 'agent-os', tool: 'lease_release', mode: 'mutate', desc: 'Release an active edit lease', required: ['lease_id'], tags: ['leases', 'release'] },
  { backend: 'control', domain: 'agent-os', tool: 'friction_report', mode: 'mutate', desc: 'Record an operational friction report', required: ['summary'], tags: ['friction'] },
  // token-factory
  { backend: 'token-factory', domain: 'agent-os', tool: 'tf_status', mode: 'read', desc: 'Inspect shared model capacity, routes, and quota headroom', required: [], tags: ['models', 'quota', 'capacity'] },
  { backend: 'token-factory', domain: 'agent-os', tool: 'tf_route', mode: 'read', desc: 'Resolve recommended model route for a task profile', required: ['task'], tags: ['routing', 'models'] },
  { backend: 'token-factory', domain: 'agent-os', tool: 'tf_slice', mode: 'read', desc: 'Rank minimal test slices for a code change', required: ['files'], tags: ['tests', 'slice'] },
  { backend: 'token-factory', domain: 'agent-os', tool: 'tf_fanout', mode: 'mutate', desc: 'Fan out a checked multi-model batch job', required: ['prompts'], tags: ['fanout', 'batch'] },
  // ui-bank
  { backend: 'ui-bank', domain: 'great-library', tool: 'ui_bank_search', mode: 'read', desc: 'Search UI Bank verified visual references and layout specimens', required: ['query'], tags: ['ui', 'visual', 'references'] },
  { backend: 'ui-bank', domain: 'great-library', tool: 'ui_bank_log_gap', mode: 'mutate', desc: 'Record a missing UI component gap in UI Bank', required: ['gap'], tags: ['ui', 'gap'] },
  // spells
  { backend: 'spells', domain: 'agent-os', tool: 'spell_query', mode: 'read', desc: 'Search compiled spells and living god questions', required: ['query'], tags: ['spells', 'questions'] },
  { backend: 'spells', domain: 'agent-os', tool: 'spell_exec', mode: 'mutate', desc: 'Execute a compiled spell workflow', required: ['spell'], tags: ['spells', 'exec'] },
  // social
  { backend: 'social', domain: 'agency-os', tool: 'social_feed_read', mode: 'read', desc: 'Read staged social posts and audience metrics', required: [], tags: ['social', 'feed'] },
  { backend: 'social', domain: 'agency-os', tool: 'social_draft_create', mode: 'mutate', desc: 'Create a staged social draft', required: ['text'], tags: ['social', 'draft'] },
]);

function isPlainObject(v) {
  return Boolean(v && typeof v === 'object' && !Array.isArray(v));
}

export function isMutatingTool(toolName, actOnlyTools = new Set()) {
  if (typeof toolName !== 'string') return true;
  const trimmed = toolName.trim();
  if (!trimmed) return true;
  if (actOnlyTools.has(trimmed)) return true;
  if (MUTATING_VERB_RE.test(trimmed)) return true;
  if (MUTATING_HYPHEN_OR_EXACT_RE.test(trimmed)) return true;
  if (MUTATING_CAMEL_RE.test(trimmed)) return true;
  return false;
}

export function buildCodeModeTools(backendNames = []) {
  const names = [...backendNames];
  const makeTools = (includeEnum) => [
    {
      name: 'siso_search',
      description: 'Search SISO tools by query/domain. Returns compact top-N handles.',
      inputSchema: {
        type: 'object',
        properties: {
          query: { type: 'string' },
          domain: { type: 'string' },
          limit: { type: 'integer', minimum: 1, maximum: 25 },
        },
        required: ['query'],
      },
    },
    {
      name: 'siso_exec',
      description: 'Run read-only JS in isolated VM with siso.search(q) and siso.read(backend,tool,args). Max 10 reads, <=3s.',
      inputSchema: {
        type: 'object',
        properties: {
          code: { type: 'string' },
          timeoutMs: { type: 'integer', minimum: 1, maximum: MAX_EXEC_TIMEOUT_MS },
        },
        required: ['code'],
      },
    },
    {
      name: 'siso_act',
      description: 'Run audited mutating tool on a SISO backend (enforces --stays local-only air-gap).',
      inputSchema: {
        type: 'object',
        properties: {
          backend: includeEnum ? { type: 'string', enum: names } : { type: 'string' },
          tool: { type: 'string' },
          args: { type: 'object' },
        },
        required: ['backend', 'tool'],
      },
    },
  ];
  if (names.length === 0) return makeTools(false);
  const withEnum = makeTools(true);
  const bytes = Buffer.byteLength(JSON.stringify({ jsonrpc: '2.0', id: 1, result: { tools: withEnum } }), 'utf8');
  if (bytes <= CODE_MODE_SCHEMA_MAX_BYTES && Math.ceil(bytes / 4) <= CODE_MODE_SCHEMA_MAX_TOKENS) {
    return withEnum;
  }
  return makeTools(false);
}

export function tokenizeSearchText(text) {
  if (typeof text !== 'string' || !text.trim()) return [];
  const raw = text.trim();
  const tokens = [];
  // Keep hyphenated/underscored identifiers AND split sub-tokens & camelCase parts.
  const chunks = raw.split(/\s+/u).filter(Boolean);
  for (const chunk of chunks) {
    const cleaned = chunk.toLowerCase().replace(/^[^a-z0-9_-]+|[^a-z0-9_-]+$/gu, '');
    if (!cleaned) continue;
    tokens.push(cleaned);
    const camelSplit = chunk.replace(/([a-z0-9])([A-Z])/gu, '$1 $2').toLowerCase();
    const parts = camelSplit.split(/[^a-z0-9]+/u).filter(Boolean);
    for (const part of parts) {
      if (part !== cleaned) tokens.push(part);
    }
  }
  return tokens;
}

function normalizeDomain(value) {
  if (typeof value !== 'string') return '';
  return value.trim().toLowerCase();
}

export function searchToolCatalog(catalog, { query = '', domain = '', limit = 8 } = {}) {
  const safeLimit = Number.isFinite(Number(limit)) ? Math.max(1, Math.min(25, Math.floor(Number(limit)))) : 8;
  const normDomain = normalizeDomain(domain);
  const normQuery = typeof query === 'string' ? query.trim().toLowerCase() : '';
  const queryTokens = [...new Set(tokenizeSearchText(normQuery))];
  const compactRow = (e, score) => ({
    backend: e.backend,
    tool: e.tool,
    domain: e.domain,
    mode: e.mode,
    origin: e.origin ?? 'builtin',
    available: Boolean(e.available),
    desc: (e.desc ?? '').slice(0, 72),
    ...(Array.isArray(e.required) && e.required.length > 0 ? { required: e.required } : {}),
    score,
  });

  const filtered = catalog.filter((entry) => {
    if (!normDomain || normDomain === '*') return true;
    const entryDomain = normalizeDomain(entry.domain);
    const entryBackend = normalizeDomain(entry.backend);
    return entryDomain === normDomain || entryBackend === normDomain;
  });

  if (!normQuery || normQuery === '*' || queryTokens.length === 0) {
    const ordered = [...filtered].sort((a, b) => {
      if (Boolean(b.available) !== Boolean(a.available)) return b.available ? 1 : -1;
      if (a.backend !== b.backend) return a.backend.localeCompare(b.backend);
      return a.tool.localeCompare(b.tool);
    });
    return {
      query: normQuery || '*',
      domain: normDomain || null,
      total: ordered.length,
      results: ordered.slice(0, safeLimit).map((e) => compactRow(e, 1)),
    };
  }

  // Build weighted term bags per document for deterministic Okapi BM25.
  const docs = filtered.map((entry) => {
    const tf = new Map();
    const addTokens = (text, weight) => {
      for (const tok of tokenizeSearchText(text)) {
        tf.set(tok, (tf.get(tok) ?? 0) + weight);
      }
    };
    addTokens(entry.tool, 3.0);
    addTokens(entry.backend, 2.5);
    addTokens(entry.domain, 2.0);
    addTokens(entry.mode, 0.75);
    if (Array.isArray(entry.tags)) {
      for (const tag of entry.tags) addTokens(tag, 1.5);
    }
    addTokens(entry.desc ?? '', 1.0);
    let len = 0;
    for (const w of tf.values()) len += w;
    return { entry, tf, len: Math.max(len, 1) };
  });

  const N = docs.length;
  const avgdl = N > 0 ? docs.reduce((sum, d) => sum + d.len, 0) / N : 1;
  const df = new Map();
  for (const tok of queryTokens) {
    let count = 0;
    for (const d of docs) {
      if (d.tf.has(tok)) count++;
    }
    df.set(tok, count);
  }

  const k1 = 1.2;
  const b = 0.75;
  const scored = [];
  for (const d of docs) {
    let bm25 = 0;
    let matchedTerms = 0;
    for (const tok of queryTokens) {
      const f = d.tf.get(tok) ?? 0;
      if (f <= 0) continue;
      matchedTerms++;
      const termDf = df.get(tok) ?? 0;
      const idf = Math.log(1 + (N - termDf + 0.5) / (termDf + 0.5));
      bm25 += idf * ((f * (k1 + 1)) / (f + k1 * (1 - b + b * (d.len / avgdl))));
    }

    const toolLower = d.entry.tool.toLowerCase();
    const backendLower = d.entry.backend.toLowerCase();
    const domainLower = (d.entry.domain ?? '').toLowerCase();
    let bonus = 0;
    if (toolLower === normQuery) bonus += 12;
    else if (toolLower.startsWith(normQuery) || toolLower.includes(normQuery)) bonus += 4;
    if (backendLower === normQuery) bonus += 8;
    else if (queryTokens.includes(backendLower)) bonus += 3.5;
    if (domainLower === normQuery) bonus += 3;
    if (matchedTerms === 0 && bonus === 0) continue;

    // Reward covering all query tokens and preferring currently available backends on close matches.
    const coverage = matchedTerms / queryTokens.length;
    const totalScore = bm25 + bonus + coverage * 2 + (d.entry.available ? 0.25 : 0);
    scored.push({ entry: d.entry, score: Math.round(totalScore * 1000) / 1000 });
  }

  scored.sort((a, b) => {
    if (b.score !== a.score) return b.score - a.score;
    if (Boolean(b.entry.available) !== Boolean(a.entry.available)) return b.entry.available ? 1 : -1;
    if (a.entry.backend !== b.entry.backend) return a.entry.backend.localeCompare(b.entry.backend);
    return a.entry.tool.localeCompare(b.entry.tool);
  });

  return {
    query: normQuery,
    domain: normDomain || null,
    total: scored.length,
    results: scored.slice(0, safeLimit).map(({ entry, score }) => compactRow(entry, score)),
  };
}

async function discoverTools(backend, timeoutMs) {
  // A binary on disk says nothing about whether its MCP server answered.
  try {
    if (!backend.isAvailable()) return { error: 'BACKEND_UNAVAILABLE' };
    const cached = backend.toolsListResult;
    const reply = await backend.send({ jsonrpc: '2.0', id: 1, method: 'tools/list', params: {} }, timeoutMs);
    const tools = reply?.result?.tools;
    if (reply?.error || reply?.result?.isError || !Array.isArray(tools) ||
        tools.some((t) => typeof t?.name !== 'string' || !t.name.trim())) {
      return { error: 'INVALID_TOOLS_LIST' };
    }
    // StdioBackend returns the same result object on a cache hit.
    return { tools, origin: reply.result === cached ? 'cached' : 'live' };
  } catch {
    // Backend exceptions and JSON-RPC errors can contain private paths and credentials.
    return { error: 'DISCOVERY_FAILED' };
  }
}

export async function collectGatewayCatalog(pool, { domain = '', timeoutMs = 5_000, actOnlyTools = new Set(), status } = {}) {
  const normDomain = normalizeDomain(domain);
  const builtinByBackend = new Map();
  for (const row of BUILTIN_TOOL_CATALOG) {
    const arr = builtinByBackend.get(row.backend) ?? [];
    arr.push(row);
    builtinByBackend.set(row.backend, arr);
  }

  const targets = [];
  for (const [name, backend] of pool) {
    if (backend.spec?.facade === false) continue;
    const backendDomain = normalizeDomain(backend.spec?.domain || BACKEND_DOMAINS[name] || 'agent-os');
    if (normDomain && normDomain !== '*' && normDomain !== name.toLowerCase() && normDomain !== backendDomain) {
      continue;
    }
    targets.push({ name, backend, backendDomain });
  }

  const perBackend = await Promise.all(targets.map(async ({ name, backend, backendDomain }) => {
    const { tools, origin, error } = await discoverTools(backend, timeoutMs);
    const configured = Array.isArray(backend.spec?.catalog) && backend.spec.catalog.length > 0;
    status?.set(name, { origin: origin ?? (configured ? 'configured' : 'builtin'), available: !error, error });

    if (configured) {
      const advertised = new Set(tools?.map((t) => t.name));
      return backend.spec.catalog.map((t) => ({
        backend: name,
        domain: normalizeDomain(t.domain || backendDomain),
        tool: t.tool ?? t.name,
        mode: t.mode ?? (isMutatingTool(t.tool ?? t.name, actOnlyTools) ? 'mutate' : 'read'),
        origin: 'configured',
        available: advertised.has(t.tool ?? t.name),
        desc: typeof t.desc === 'string' ? t.desc : (typeof t.description === 'string' ? t.description : ''),
        required: Array.isArray(t.required) ? t.required : [],
        tags: Array.isArray(t.tags) ? t.tags : [],
      })).filter((t) => typeof t.tool === 'string' && t.tool.length > 0);
    }

    const builtin = builtinByBackend.get(name) ?? [];
    if (error) return builtin.map((r) => ({ ...r, origin: 'builtin', available: false }));

    const builtinMap = new Map(builtin.map((r) => [r.tool, r]));
    return tools.map((t) => {
      const meta = builtinMap.get(t.name);
      return {
        backend: name,
        domain: normalizeDomain(meta?.domain || backendDomain),
        tool: t.name,
        mode: isMutatingTool(t.name, actOnlyTools) ? 'mutate' : 'read',
        origin,
        available: true,
        desc: typeof t.description === 'string' && t.description ? t.description : (meta?.desc ?? ''),
        required: Array.isArray(t.inputSchema?.required) ? t.inputSchema.required : (meta?.required ?? []),
        tags: meta?.tags ?? [],
      };
    });
  }));

  return perBackend.flat();
}

// Fail-closed model tier resolution: ONLY server-side gateway config or process.env.SISO_GATEWAY_MODEL_TIER is trusted.
// Any untrusted caller header (x-siso-model-tier) or argument claim (args.isLocalModel) is explicitly ignored.
export function resolveTrustedModelTier(configuredTier = undefined, env = process.env) {
  const raw = configuredTier !== undefined && configuredTier !== null
    ? String(configuredTier)
    : (typeof env?.SISO_GATEWAY_MODEL_TIER === 'string' ? env.SISO_GATEWAY_MODEL_TIER : '');
  return raw.trim().toLowerCase() === 'local' ? 'local' : 'cloud';
}

function isStaysString(val) {
  if (typeof val !== 'string') return false;
  const norm = val.trim().toLowerCase();
  return norm === 'stays' || norm === 'local' || norm === 'true';
}

export function detectStaysFlagInArgs(args, depth = 0) {
  if (depth > 8 || args === null || args === undefined) return false;
  if (Array.isArray(args)) {
    return args.some((item) => detectStaysFlagInArgs(item, depth + 1));
  }
  if (!isPlainObject(args)) return false;

  if (args.stays === true || isStaysString(args.stays)) return true;
  if (typeof args.spacePolicy === 'string' && args.spacePolicy.trim().toLowerCase() === 'stays') return true;
  if (typeof args.space_policy === 'string' && args.space_policy.trim().toLowerCase() === 'stays') return true;
  if (typeof args.policy === 'string' && args.policy.trim().toLowerCase() === 'stays') return true;
  if (Array.isArray(args.flags) && args.flags.some((f) => typeof f === 'string' && f.trim().toLowerCase() === '--stays')) return true;
  if (typeof args.flags === 'string' && /(?:^|\s)--stays(?:\s|$)/iu.test(args.flags)) return true;

  for (const val of Object.values(args)) {
    if (val && typeof val === 'object' && detectStaysFlagInArgs(val, depth + 1)) {
      return true;
    }
  }
  return false;
}

function extractSpaceIdentifier(args) {
  if (!isPlainObject(args)) return null;
  for (const key of ['space', 'spaceId', 'space_id', 'workspace', 'tenant', 'client', 'repo', 'target']) {
    const val = args[key];
    if (typeof val === 'string' && val.trim()) return val.trim();
    if (isPlainObject(val) && typeof val.id === 'string' && val.id.trim()) return val.id.trim();
    if (isPlainObject(val) && typeof val.name === 'string' && val.name.trim()) return val.name.trim();
  }
  return null;
}

export async function checkStaysAccess({
  backend,
  tool,
  args = {},
  configuredTier = undefined,
  env = process.env,
  resolveSpacePolicy = null,
} = {}) {
  const tier = resolveTrustedModelTier(configuredTier, env);
  let stays = detectStaysFlagInArgs(args);

  if (!stays && typeof resolveSpacePolicy === 'function') {
    const space = extractSpaceIdentifier(args);
    try {
      const meta = await resolveSpacePolicy({ backend, tool, args, space });
      if (meta === true) {
        stays = true;
      } else if (typeof meta === 'string' && meta.trim().toLowerCase() === 'stays') {
        stays = true;
      } else if (isPlainObject(meta)) {
        if (meta.stays === true || isStaysString(meta.stays)) stays = true;
        if (typeof meta.spacePolicy === 'string' && meta.spacePolicy.trim().toLowerCase() === 'stays') stays = true;
        if (typeof meta.space_policy === 'string' && meta.space_policy.trim().toLowerCase() === 'stays') stays = true;
      }
    } catch {
      // Fail-closed: if space policy lookup errors, refuse cloud callers without leaking details.
      if (tier !== 'local') {
        return {
          allowed: false,
          stays: true,
          tier,
          code: STAYS_ERROR_CODE,
          errorKind: 'stays_cloud_model_forbidden',
          message: `${STAYS_ERROR_CODE}: space policy verification failed; local model tier required`,
        };
      }
    }
  }

  if (stays && tier !== 'local') {
    return {
      allowed: false,
      stays: true,
      tier,
      code: STAYS_ERROR_CODE,
      errorKind: 'stays_cloud_model_forbidden',
      message: `${STAYS_ERROR_CODE}: target space requires a server-verified local model tier`,
    };
  }

  return { allowed: true, stays, tier };
}

export function validateExecCode(code) {
  if (typeof code !== 'string' || !code.trim()) {
    return { ok: false, code: 'EXEC_EMPTY_CODE', message: 'siso_exec requires a non-empty "code" string' };
  }
  const bytes = Buffer.byteLength(code, 'utf8');
  if (bytes > MAX_EXEC_CODE_BYTES) {
    return {
      ok: false,
      code: 'EXEC_CODE_TOO_LARGE',
      message: `siso_exec code exceeds ${MAX_EXEC_CODE_BYTES} byte limit (${bytes}B)`,
    };
  }
  for (const rule of FORBIDDEN_CODE_PATTERNS) {
    if (rule.re.test(code)) {
      return {
        ok: false,
        code: 'SANDBOX_FORBIDDEN_PATTERN',
        message: `SANDBOX_FORBIDDEN_PATTERN: forbidden syntax (${rule.name}) rejected before execution`,
      };
    }
  }
  return { ok: true, bytes };
}

const VM_BOOTSTRAP_SRC = `(function initCodeModeSandbox(hostSearchJson, hostReadJson) {
  const VM_JSON_parse = JSON.parse;
  const VM_JSON_stringify = JSON.stringify;
  const VM_Promise = Promise;
  const VM_Error = Error;
  const VM_String = String;
  const VM_DefineProperty = Object.defineProperty;
  const VM_Freeze = Object.freeze;
  const VM_Create = Object.create;

  const makeErr = (code, msg) => {
    const e = new VM_Error(VM_String(msg));
    e.code = VM_String(code);
    return e;
  };

  const callBridge = (fn, payloadJson) => new VM_Promise((resolve, reject) => {
    fn(
      payloadJson,
      (okJson) => {
        try {
          resolve(VM_JSON_parse(okJson));
        } catch (err) {
          reject(makeErr('SANDBOX_DESERIALIZE_ERROR', err && typeof err.message === 'string' ? err.message : 'bridge decode error'));
        }
      },
      (errCode, errMsg) => {
        reject(makeErr(errCode || 'SANDBOX_BRIDGE_ERROR', errMsg || 'bridge call failed'));
      },
    );
  });

  const siso = VM_Create(null);
  siso.search = function search(query, opts) {
    let payload;
    try {
      payload = VM_JSON_stringify([query, opts === undefined ? null : opts]);
    } catch {
      return VM_Promise.reject(makeErr('INVALID_ARGS', 'siso.search arguments must be JSON-serializable'));
    }
    return callBridge(hostSearchJson, payload);
  };
  siso.read = function read(backend, tool, args) {
    let payload;
    try {
      payload = VM_JSON_stringify([backend, tool, args === undefined ? null : args]);
    } catch {
      return VM_Promise.reject(makeErr('INVALID_ARGS', 'siso.read arguments must be JSON-serializable'));
    }
    return callBridge(hostReadJson, payload);
  };
  VM_Freeze(siso.search);
  VM_Freeze(siso.read);
  VM_Freeze(siso);
  VM_DefineProperty(globalThis, 'siso', {
    value: siso,
    writable: false,
    enumerable: true,
    configurable: false,
  });

  return function marshalOutcome(promise, onOk, onErr) {
    const safeStr = (v) => {
      try { return typeof v === 'string' ? v : VM_String(v); }
      catch { return 'unprintable error'; }
    };
    const emitErr = (err) => {
      let code = 'EXEC_ERROR';
      let name = 'Error';
      let msg = 'execution failed';
      try {
        if (err && typeof err === 'object') {
          if (typeof err.code === 'string' && err.code) code = err.code;
          if (typeof err.name === 'string' && err.name) name = err.name;
          if (typeof err.message === 'string' && err.message) msg = err.message;
          else msg = safeStr(err);
        } else {
          msg = safeStr(err);
        }
      } catch {
        // fail closed
      }
      onErr(code, name, msg);
    };
    VM_Promise.resolve(promise).then(
      (value) => {
        try {
          const json = value === undefined ? 'null' : VM_JSON_stringify(value);
          onOk(typeof json === 'string' ? json : 'null');
        } catch (serErr) {
          emitErr(makeErr('EXEC_SERIALIZE_ERROR', serErr && typeof serErr.message === 'string' ? serErr.message : 'result not JSON-serializable'));
        }
      },
      (err) => emitErr(err),
    );
  };
})`;

function compileUserScript(code) {
  const opts = {
    filename: 'siso-exec.vm.js',
    importModuleDynamically: () => {
      throw new Error('DYNAMIC_IMPORT_FORBIDDEN');
    },
  };
  // Allow both single expressions (e.g. `await siso.read(...)`) and multi-statement bodies with explicit `return`.
  try {
    return new vm.Script(`(async () => {\n"use strict";\nreturn (\n${code}\n);\n})()`, opts);
  } catch {
    return new vm.Script(`(async () => {\n"use strict";\n${code}\n})()`, opts);
  }
}

export async function runCodeModeExec({
  code,
  timeoutMs = DEFAULT_EXEC_TIMEOUT_MS,
  searchFn,
  readFn,
} = {}) {
  const valid = validateExecCode(code);
  if (!valid.ok) {
    return { ok: false, code: valid.code, message: valid.message, readCalls: 0, searchCalls: 0 };
  }

  let effectiveTimeoutMs = DEFAULT_EXEC_TIMEOUT_MS;
  if (timeoutMs !== undefined && timeoutMs !== null) {
    const num = Number(timeoutMs);
    if (!Number.isFinite(num) || num < 1) {
      return { ok: false, code: 'INVALID_TIMEOUT', message: 'timeoutMs must be a positive number', readCalls: 0, searchCalls: 0 };
    }
    effectiveTimeoutMs = Math.min(MAX_EXEC_TIMEOUT_MS, Math.max(10, Math.floor(num)));
  }

  let script;
  try {
    script = compileUserScript(code);
  } catch (err) {
    return {
      ok: false,
      code: 'EXEC_SYNTAX_ERROR',
      message: `EXEC_SYNTAX_ERROR: ${err instanceof Error ? err.message : String(err)}`,
      readCalls: 0,
      searchCalls: 0,
    };
  }

  const ctx = vm.createContext(Object.create(null), {
    codeGeneration: { strings: false, wasm: false },
  });

  let readCalls = 0;
  let searchCalls = 0;
  let timedOut = false;
  const deadline = Date.now() + effectiveTimeoutMs;
  const remainingMs = () => Math.max(1, deadline - Date.now());

  const hostSearchJson = (argsJson, onOk, onErr) => {
    if (timedOut || Date.now() >= deadline) {
      onErr('EXEC_TIMEOUT', `siso_exec timed out after ${effectiveTimeoutMs}ms`);
      return;
    }
    searchCalls += 1;
    if (searchCalls > MAX_EXEC_SEARCH_CALLS) {
      onErr('EXEC_SEARCH_LIMIT_EXCEEDED', `siso_exec search call limit exceeded (max ${MAX_EXEC_SEARCH_CALLS})`);
      return;
    }
    let parsed;
    try {
      parsed = JSON.parse(argsJson);
    } catch {
      onErr('INVALID_ARGS', 'invalid siso.search arguments');
      return;
    }
    const [rawQuery, rawOpts] = Array.isArray(parsed) ? parsed : [null, null];
    let queryParams;
    if (isPlainObject(rawQuery)) {
      queryParams = rawQuery;
    } else if (typeof rawQuery === 'string') {
      queryParams = { query: rawQuery, ...(isPlainObject(rawOpts) ? rawOpts : {}) };
    } else {
      onErr('INVALID_ARGS', 'siso.search requires a query string or options object');
      return;
    }
    Promise.resolve()
      .then(() => searchFn(queryParams, remainingMs()))
      .then((res) => {
        if (timedOut) return;
        const json = JSON.stringify(res ?? null);
        if (Buffer.byteLength(json, 'utf8') > MAX_EXEC_RESULT_BYTES) {
          onErr('EXEC_RESULT_TOO_LARGE', 'siso.search result exceeds size cap');
          return;
        }
        onOk(json);
      })
      .catch((err) => {
        if (timedOut) return;
        const errCode = err && typeof err === 'object' && typeof err.code === 'string' ? err.code : 'SEARCH_ERROR';
        onErr(errCode, err instanceof Error ? err.message : String(err));
      });
  };

  const hostReadJson = (argsJson, onOk, onErr) => {
    if (timedOut || Date.now() >= deadline) {
      onErr('EXEC_TIMEOUT', `siso_exec timed out after ${effectiveTimeoutMs}ms`);
      return;
    }
    readCalls += 1;
    if (readCalls > MAX_EXEC_CALLS) {
      onErr('EXEC_CALL_LIMIT_EXCEEDED', `siso_exec read call limit exceeded (max ${MAX_EXEC_CALLS})`);
      return;
    }
    let parsed;
    try {
      parsed = JSON.parse(argsJson);
    } catch {
      onErr('INVALID_ARGS', 'invalid siso.read arguments');
      return;
    }
    const [backend, tool, args] = Array.isArray(parsed) ? parsed : [null, null, null];
    if (typeof backend !== 'string' || !backend.trim() || typeof tool !== 'string' || !tool.trim()) {
      onErr('INVALID_ARGS', 'siso.read(backend, tool, args) requires non-empty backend and tool strings');
      return;
    }
    if (args !== null && args !== undefined && !isPlainObject(args)) {
      onErr('INVALID_ARGS', 'siso.read args must be a plain object');
      return;
    }
    Promise.resolve()
      .then(() => readFn(backend.trim(), tool.trim(), args ?? {}, remainingMs()))
      .then((res) => {
        if (timedOut) return;
        const json = JSON.stringify(res ?? null);
        if (Buffer.byteLength(json, 'utf8') > MAX_EXEC_RESULT_BYTES) {
          onErr('EXEC_RESULT_TOO_LARGE', 'siso.read result exceeds size cap');
          return;
        }
        onOk(json);
      })
      .catch((err) => {
        if (timedOut) return;
        const errCode = err && typeof err === 'object' && typeof err.code === 'string' ? err.code : 'READ_ERROR';
        onErr(errCode, err instanceof Error ? err.message : String(err));
      });
  };

  const initFn = vm.runInContext(VM_BOOTSTRAP_SRC, ctx, { timeout: 250 });
  const marshalOutcome = initFn(hostSearchJson, hostReadJson);

  let vmPromise;
  try {
    vmPromise = script.runInContext(ctx, { timeout: effectiveTimeoutMs, breakOnSigint: true });
  } catch (err) {
    timedOut = true;
    const isTimeout = err && typeof err === 'object' && (
      err.code === 'ERR_SCRIPT_EXECUTION_TIMEOUT' || /timed out/iu.test(String(err.message ?? ''))
    );
    return {
      ok: false,
      code: isTimeout ? 'EXEC_TIMEOUT' : (err?.code || err?.name || 'EXEC_ERROR'),
      message: isTimeout
        ? `EXEC_TIMEOUT: script execution timed out after ${effectiveTimeoutMs}ms`
        : `${err?.name || 'Error'}: ${err instanceof Error ? err.message : String(err)}`,
      readCalls,
      searchCalls,
    };
  }

  let timer;
  try {
    const outcome = await new Promise((resolve) => {
      let settled = false;
      const done = (payload) => {
        if (settled) return;
        settled = true;
        resolve(payload);
      };
      timer = setTimeout(() => {
        timedOut = true;
        done({
          ok: false,
          code: 'EXEC_TIMEOUT',
          message: `EXEC_TIMEOUT: script execution timed out after ${effectiveTimeoutMs}ms`,
        });
      }, effectiveTimeoutMs);
      if (typeof timer.unref === 'function') timer.unref();

      marshalOutcome(
        vmPromise,
        (jsonStr) => {
          if (Buffer.byteLength(jsonStr, 'utf8') > MAX_EXEC_RESULT_BYTES) {
            done({ ok: false, code: 'EXEC_RESULT_TOO_LARGE', message: 'EXEC_RESULT_TOO_LARGE: script return value exceeds size cap' });
            return;
          }
          try {
            done({ ok: true, value: JSON.parse(jsonStr) });
          } catch {
            done({ ok: false, code: 'EXEC_SERIALIZE_ERROR', message: 'EXEC_SERIALIZE_ERROR: invalid JSON from sandbox' });
          }
        },
        (errCode, errName, errMsg) => {
          const prefix = errCode && errCode !== 'EXEC_ERROR' ? errCode : errName;
          const message = errMsg.startsWith(`${prefix}:`) ? errMsg : `${prefix}: ${errMsg}`;
          done({ ok: false, code: errCode || errName || 'EXEC_ERROR', message });
        },
      );
    });
    return { ...outcome, readCalls, searchCalls };
  } finally {
    if (timer) clearTimeout(timer);
    timedOut = true;
  }
}

function unwrapMcpResultForVm(result) {
  if (!isPlainObject(result)) return result;
  if (result.isError === true) {
    const text = Array.isArray(result.content)
      ? result.content.filter((c) => isPlainObject(c) && typeof c.text === 'string').map((c) => c.text).join('\n')
      : JSON.stringify(result);
    const err = new Error(text || 'backend tool returned error');
    err.code = 'BACKEND_TOOL_ERROR';
    throw err;
  }
  if (Array.isArray(result.content)) {
    const textParts = result.content.filter((c) => isPlainObject(c) && c.type === 'text' && typeof c.text === 'string');
    if (textParts.length === 1 && result.content.length === 1) {
      const rawText = textParts[0].text;
      try {
        return JSON.parse(rawText);
      } catch {
        return rawText;
      }
    }
  }
  return result;
}

export function createCodeModeHandler({
  pool,
  installed,
  actOnlyTools,
  timeoutMs,
  stateDir,
  spillThresholdBytes,
  spillMaxSummaryBytes,
  modelTier = undefined,
  resolveSpacePolicy = null,
  applySpillGuard,
  normalizeToMcpResult,
  mcpToolError,
  recordMeter,
  errorKind,
}) {
  const codeModeTools = Object.freeze(buildCodeModeTools(installed));
  const codeModeSchemaBytes = Buffer.byteLength(
    JSON.stringify({ jsonrpc: '2.0', id: 1, result: { tools: codeModeTools } }),
    'utf8',
  );

  async function doSearch(params, searchTimeoutMs) {
    const status = new Map();
    const catalog = await collectGatewayCatalog(pool, {
      status,
      domain: params.domain ?? '',
      timeoutMs: Math.min(timeoutMs, searchTimeoutMs ?? timeoutMs),
      actOnlyTools,
    });
    const result = searchToolCatalog(catalog, {
      query: params.query ?? '',
      domain: params.domain ?? '',
      limit: params.limit ?? 8,
    });
    // Report even failures with no matching fallback rows, in stable backend order.
    const entries = [...status].sort(([a], [b]) => a.localeCompare(b));
    const errors = entries.filter(([, s]) => s.error).map(([name, s]) => [name, s.error]);
    result.discoveryError = errors.length ? Object.fromEntries(errors) : null;
    if (!result.total) result.backends = Object.fromEntries(entries);
    return result;
  }

  async function doSandboxedRead(backendName, toolName, toolArgs, callTimeoutMs) {
    if (isMutatingTool(toolName, actOnlyTools)) {
      const err = new Error(`READ_ONLY_VIOLATION: tool "${toolName}" is mutating and forbidden inside siso_exec; use siso_act instead`);
      err.code = 'READ_ONLY_VIOLATION';
      throw err;
    }
    const staysCheck = await checkStaysAccess({
      backend: backendName,
      tool: toolName,
      args: toolArgs,
      configuredTier: modelTier,
      resolveSpacePolicy,
    });
    if (!staysCheck.allowed) {
      const err = new Error(staysCheck.message);
      err.code = staysCheck.code;
      throw err;
    }
    const backend = pool.get(backendName);
    if (!backend) {
      const err = new Error(`unknown backend "${backendName}"; available: ${installed.join(', ')}`);
      err.code = 'UNKNOWN_BACKEND';
      throw err;
    }
    if (backend.spec?.facade === false) {
      const err = new Error(`backend "${backendName}" is direct-only (facade disabled)`);
      err.code = 'DIRECT_ONLY';
      throw err;
    }
    if (!backend.isAvailable()) {
      const err = new Error(`backend "${backendName}" unavailable on this host (missing binary)`);
      err.code = 'BACKEND_UNAVAILABLE';
      throw err;
    }
    const reply = await backend.send(
      { jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name: toolName, arguments: toolArgs } },
      Math.min(timeoutMs, Math.max(50, callTimeoutMs)),
    );
    if (!reply || reply.error) {
      const err = new Error(reply?.error?.message ?? `backend ${backendName} returned empty reply`);
      err.code = 'BACKEND_RPC_ERROR';
      throw err;
    }
    return unwrapMcpResultForVm(reply.result);
  }

  async function handleCodeModeCall(id, name, rawArgs, inBytes) {
    if (name !== 'siso_search' && name !== 'siso_exec' && name !== 'siso_act') {
      return { jsonrpc: '2.0', id, error: { code: -32602, message: `Unknown tool: ${name}` } };
    }
    const args = isPlainObject(rawArgs) ? rawArgs : {};
    const t0 = Date.now();

    const finishWithSpill = ({ backend, tool, resultPayload, kind = null }) => {
      const wrapped = { jsonrpc: '2.0', id, result: normalizeToMcpResult(resultPayload) };
      const guarded = applySpillGuard({
        reply: wrapped,
        id,
        stateDir,
        thresholdBytes: spillThresholdBytes,
        maxSummaryBytes: spillMaxSummaryBytes,
        forceMcpContent: true,
      });
      recordMeter({
        route: 'code-mode',
        backend,
        method: 'tools/call',
        tool,
        inBytes,
        outBytes: guarded.outBytes,
        returnedBytes: guarded.returnedBytes,
        spilled: guarded.spilled,
        durationMs: Date.now() - t0,
        kind,
      });
      return guarded.reply;
    };

    const refuse = ({ backend = 'code-mode', tool = name, kind, message }) => {
      recordMeter({
        route: 'code-mode',
        backend,
        method: 'tools/call',
        tool,
        inBytes,
        outBytes: 0,
        returnedBytes: 0,
        spilled: false,
        durationMs: Date.now() - t0,
        kind,
      });
      return mcpToolError(id, message);
    };

    if (name === 'siso_search') {
      const query = typeof args.query === 'string' ? args.query : '';
      const domain = typeof args.domain === 'string' ? args.domain : '';
      const limit = args.limit;
      const searchResult = await doSearch({ query, domain, limit }, timeoutMs);
      return finishWithSpill({ backend: 'code-mode', tool: 'siso_search', resultPayload: searchResult });
    }

    if (name === 'siso_exec') {
      const outcome = await runCodeModeExec({
        code: args.code,
        timeoutMs: args.timeoutMs,
        searchFn: (qParams, remMs) => doSearch(qParams, remMs),
        readFn: (b, t, a, remMs) => doSandboxedRead(b, t, a, remMs),
      });
      if (!outcome.ok) {
        const kind = String(outcome.code || 'exec_error').toLowerCase();
        return refuse({ backend: 'code-mode', tool: 'siso_exec', kind, message: outcome.message });
      }
      return finishWithSpill({ backend: 'code-mode', tool: 'siso_exec', resultPayload: outcome.value });
    }

    // siso_act: audited mutating dispatch with fail-closed --stays air-gap guard.
    const backendName = typeof args.backend === 'string' ? args.backend.trim() : '';
    const toolName = typeof args.tool === 'string' ? args.tool.trim() : '';
    const toolArgs = isPlainObject(args.args) ? args.args : {};

    if (!backendName) {
      return refuse({ backend: 'code-mode', tool: toolName || 'siso_act', kind: 'missing_backend', message: 'siso_act requires "backend"' });
    }
    if (!toolName) {
      return refuse({ backend: pool.has(backendName) ? backendName : 'code-mode', tool: 'siso_act', kind: 'missing_tool', message: 'siso_act requires "tool"' });
    }

    // Fail-closed --stays air-gap guard executes BEFORE any backend lookup/spawn/call so zero data can leak.
    const staysCheck = await checkStaysAccess({
      backend: backendName,
      tool: toolName,
      args: toolArgs,
      configuredTier: modelTier,
      resolveSpacePolicy,
    });
    if (!staysCheck.allowed) {
      return refuse({
        backend: pool.has(backendName) ? backendName : 'code-mode',
        tool: toolName,
        kind: staysCheck.errorKind,
        message: staysCheck.message,
      });
    }

    const backend = pool.get(backendName);
    if (!backend) {
      return refuse({
        backend: 'code-mode',
        tool: toolName,
        kind: 'unknown_backend',
        message: `unknown backend "${backendName}"; available: ${installed.join(', ')}`,
      });
    }
    if (backend.spec?.facade === false) {
      return refuse({
        backend: backendName,
        tool: toolName,
        kind: 'direct_only',
        message: `backend "${backendName}" is direct-only (facade disabled); connect to /mcp/${backendName}`,
      });
    }
    if (!backend.isAvailable()) {
      return refuse({
        backend: backendName,
        tool: toolName,
        kind: 'backend_unavailable',
        message: `backend "${backendName}" unavailable on this host (missing binary)`,
      });
    }

    let backendReply;
    try {
      backendReply = await backend.send(
        { jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name: toolName, arguments: toolArgs } },
        timeoutMs,
      );
    } catch (err) {
      return refuse({
        backend: backendName,
        tool: toolName,
        kind: errorKind({ err }),
        message: err instanceof Error ? err.message : String(err),
      });
    }

    if (!backendReply || backendReply.error) {
      const msg = backendReply?.error?.message ?? `backend ${backendName} returned empty reply`;
      return refuse({
        backend: backendName,
        tool: toolName,
        kind: errorKind({ reply: backendReply }),
        message: msg,
      });
    }

    return finishWithSpill({
      backend: backendName,
      tool: toolName,
      resultPayload: backendReply.result,
      kind: errorKind({ reply: backendReply }),
    });
  }

  async function handleCodeModeRpc(rpc) {
    if (!isPlainObject(rpc)) {
      return { jsonrpc: '2.0', id: null, error: { code: -32600, message: 'Invalid Request' } };
    }
    if (rpc.method === undefined && (rpc.result !== undefined || rpc.error !== undefined)) {
      return null;
    }
    const isNotification = rpc.id === undefined || rpc.id === null;
    const id = rpc.id ?? null;
    const method = typeof rpc.method === 'string' && rpc.method.trim() ? rpc.method.trim() : null;
    if (!method) {
      return { jsonrpc: '2.0', id, error: { code: -32600, message: 'Invalid Request: missing method' } };
    }
    const params = isPlainObject(rpc.params) ? rpc.params : {};

    if (isNotification && method.startsWith('notifications/')) {
      return null;
    }
    if (method === 'initialize') {
      return {
        jsonrpc: '2.0',
        id,
        result: {
          protocolVersion: typeof params.protocolVersion === 'string' ? params.protocolVersion : '2024-11-05',
          capabilities: { tools: {} },
          serverInfo: { name: 'siso-mcp-gateway-codemode', version: '2.0.0' },
        },
      };
    }
    if (method === 'ping') {
      return isNotification ? null : { jsonrpc: '2.0', id, result: {} };
    }
    if (method === 'tools/list') {
      return { jsonrpc: '2.0', id, result: { tools: codeModeTools } };
    }
    if (method === 'resources/list') {
      return isNotification ? null : { jsonrpc: '2.0', id, result: { resources: [] } };
    }
    if (method === 'resources/templates/list') {
      return isNotification ? null : { jsonrpc: '2.0', id, result: { resourceTemplates: [] } };
    }
    if (method === 'prompts/list') {
      return isNotification ? null : { jsonrpc: '2.0', id, result: { prompts: [] } };
    }
    if (method === 'logging/setLevel') {
      return isNotification ? null : { jsonrpc: '2.0', id, result: {} };
    }
    if (method === 'completion/complete') {
      return isNotification ? null : { jsonrpc: '2.0', id, result: { completion: { values: [], hasMore: false } } };
    }
    if (method === 'tools/call') {
      const inBytes = Buffer.byteLength(JSON.stringify(rpc), 'utf8');
      return handleCodeModeCall(id, params.name, params.arguments, inBytes);
    }
    if (isNotification) {
      return null;
    }
    return { jsonrpc: '2.0', id, error: { code: -32601, message: `Method not found: ${method}` } };
  }

  return {
    codeModeTools,
    codeModeSchemaBytes,
    handleCodeModeRpc,
  };
}
