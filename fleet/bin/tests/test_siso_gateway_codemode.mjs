import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { request } from 'node:http';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { describe, test } from 'node:test';
import {
  BUILTIN_TOOL_CATALOG,
  CODE_MODE_SCHEMA_MAX_BYTES,
  CODE_MODE_SCHEMA_MAX_TOKENS,
  MAX_EXEC_CALLS,
  MAX_EXEC_CODE_BYTES,
  STAYS_ERROR_CODE,
  buildCodeModeTools,
  resolveTrustedModelTier,
  searchToolCatalog,
} from '../siso-gateway-codemode.mjs';
import {
  ACT_ONLY_TOOLS,
  CANONICAL_BACKENDS,
  CODE_MODE_TOOLS,
  FACADE_SCHEMA_MAX_BYTES,
  SPILL_MAX_SUMMARY_BYTES,
  SPILL_THRESHOLD_BYTES,
  createGateway,
  defaultBackends,
} from '../siso-mcp-gateway.mjs';

function makeCatalogBackend(dir, filename, { tools, callLogPath }) {
  const file = join(dir, filename);
  writeFileSync(file, `
import { appendFileSync } from 'node:fs';
import { createInterface } from 'node:readline';

const TOOLS = ${JSON.stringify(tools)};
const CALL_LOG = ${JSON.stringify(callLogPath)};

createInterface({ input: process.stdin }).on('line', (line) => {
  if (!line.trim()) return;
  const msg = JSON.parse(line);
  if (msg.id === undefined) return;
  if (msg.method === 'initialize') {
    process.stdout.write(JSON.stringify({
      jsonrpc: '2.0',
      id: msg.id,
      result: { protocolVersion: '2024-11-05', capabilities: { tools: {} }, serverInfo: { name: 'fake-backend', version: '1.0.0' } },
    }) + '\\n');
    return;
  }
  if (msg.method === 'tools/list') {
    process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: msg.id, result: { tools: TOOLS } }) + '\\n');
    return;
  }
  if (msg.method === 'tools/call') {
    const toolName = msg.params?.name ?? '';
    const args = msg.params?.arguments ?? {};
    appendFileSync(CALL_LOG, JSON.stringify({ tool: toolName, args }) + '\\n', 'utf8');
    if (toolName === 'big_read') {
      const repeat = Number(args.repeat ?? 90);
      const items = Array.from({ length: repeat }, (_, i) => ({
        id: i,
        tag: i % 2 === 0 ? 'keep' : 'drop',
        payload: 'CANARY_ROW_' + i + '_' + 'Z'.repeat(32),
      }));
      process.stdout.write(JSON.stringify({
        jsonrpc: '2.0',
        id: msg.id,
        result: { content: [{ type: 'text', text: JSON.stringify({ items }) }] },
      }) + '\\n');
      return;
    }
    process.stdout.write(JSON.stringify({
      jsonrpc: '2.0',
      id: msg.id,
      result: {
        content: [{
          type: 'text',
          text: JSON.stringify({ ok: true, tool: toolName, args, pid: process.pid }),
        }],
      },
    }) + '\\n');
    return;
  }
  process.stdout.write(JSON.stringify({
    jsonrpc: '2.0',
    id: msg.id,
    result: { ok: true, method: msg.method },
  }) + '\\n');
});
`);
  return file;
}

function httpReq(port, path, { method = 'POST', body = undefined, headers = {} } = {}) {
  return new Promise((resolve, reject) => {
    const req = request(
      {
        hostname: '127.0.0.1',
        port,
        path,
        method,
        headers: body !== undefined ? { 'content-type': 'application/json', ...headers } : headers,
      },
      (res) => {
        const chunks = [];
        res.on('data', (c) => chunks.push(c));
        res.on('end', () => resolve({ status: res.statusCode, text: Buffer.concat(chunks).toString('utf8') }));
      },
    );
    req.on('error', reject);
    if (body !== undefined) req.end(body);
    else req.end();
  });
}

async function rpcCall(port, route, method, params = {}, headers = {}, id = 1) {
  const res = await httpReq(port, route, {
    method: 'POST',
    body: JSON.stringify({ jsonrpc: '2.0', id, method, params }),
    headers,
  });
  return { status: res.status, text: res.text, json: res.text ? JSON.parse(res.text) : null };
}

function readCalls(logPath) {
  if (!existsSync(logPath)) return [];
  const raw = readFileSync(logPath, 'utf8').trim();
  if (!raw) return [];
  return raw.split('\n').map((l) => JSON.parse(l));
}

function makeMultiBackendFixture(t, gatewayOpts = {}) {
  const dir = mkdtempSync(join(tmpdir(), 'siso-codemode-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const callLogPath = join(dir, 'calls.jsonl');
  const stateDir = join(dir, 'state');

  const specs = {
    bedrock: [
      { name: 'bedrock_bench', description: 'Run unified bedrock bench scorecard', inputSchema: { type: 'object', required: ['repo'] } },
      { name: 'bedrock_grade', description: 'Run 100-signal static code grader', inputSchema: { type: 'object' } },
      { name: 'bedrock_adopt', description: 'Adopt Bedrock kit templates into repo', inputSchema: { type: 'object' } },
    ],
    'ui-hub': [
      { name: 'uihub_search', description: 'Search UI Hub licensed components', inputSchema: { type: 'object', required: ['query'] } },
      { name: 'uihub_take', description: 'Copy component from UI Hub', inputSchema: { type: 'object' } },
      { name: 'uihub_promote', description: 'Promote MIT component to shadcn registry', inputSchema: { type: 'object' } },
    ],
    tasks: [
      { name: 'ready_work', description: 'List unblocked Task OS work items ready to claim', inputSchema: { type: 'object' } },
      { name: 'read_work', description: 'Read Task OS work item details', inputSchema: { type: 'object' } },
      { name: 'add_work', description: 'Create Task OS work item', inputSchema: { type: 'object' } },
      { name: 'take_work', description: 'Claim Task OS work item', inputSchema: { type: 'object' } },
      { name: 'finish_work', description: 'Finish Task OS work item', inputSchema: { type: 'object' } },
      { name: 'release_work', description: 'Release Task OS work item', inputSchema: { type: 'object' } },
      { name: 'block_work', description: 'Block Task OS work item', inputSchema: { type: 'object' } },
      { name: 'triage_work', description: 'Triage Task OS work item', inputSchema: { type: 'object' } },
    ],
    'site-kit': [
      { name: 'sitekit_facts', description: 'Read generated site-facts.v1.json proof metrics', inputSchema: { type: 'object' } },
      { name: 'sitekit_check', description: 'Validate built showcase HTML and links', inputSchema: { type: 'object' } },
      { name: 'sitekit_emit', description: 'Emit updated site-facts.v1.json artifacts', inputSchema: { type: 'object' } },
    ],
    codegraph: [
      { name: 'codegraph_find', description: 'Find symbols in SCIP code graph', inputSchema: { type: 'object', required: ['query'] } },
      { name: 'codegraph_callers', description: 'Find symbol callers in code graph', inputSchema: { type: 'object' } },
      { name: 'big_read', description: 'Return large synthetic dataset for aggregation or spill testing', inputSchema: { type: 'object' } },
    ],
    control: [
      { name: 'lease_list', description: 'List active path edit leases', inputSchema: { type: 'object' } },
      { name: 'lease_claim', description: 'Claim exclusive edit lease on paths', inputSchema: { type: 'object' } },
    ],
    library: [
      { name: 'library_search', description: 'Search Great Library books and build packs', inputSchema: { type: 'object' } },
    ],
    'direct-secret': [
      { name: 'secret_internal_tool', description: 'Direct only hidden tool', inputSchema: { type: 'object' } },
    ],
  };

  const backends = {};
  for (const [name, tools] of Object.entries(specs)) {
    const script = makeCatalogBackend(dir, `mock-${name}.mjs`, { tools, callLogPath });
    backends[name] = {
      command: process.execPath,
      args: [script],
      ...(name === 'direct-secret' ? { facade: false } : {}),
    };
  }
  // Include an absent backend to exercise graceful built-in catalog fallback.
  backends.social = { command: join(dir, 'missing-social-mcp'), args: [] };

  const gw = createGateway({
    backends,
    port: 0,
    stateDir,
    ...gatewayOpts,
  });
  return { dir, stateDir, callLogPath, gw };
}

describe('Code Mode MCP Gateway v2 (/mcp/code-mode)', () => {
  test('expands CANONICAL_BACKENDS with bedrock, tasks, site-kit while keeping /mcp/siso <= 1,000B and backwards compatible', async (t) => {
    for (const expected of [
      'codegraph', 'control', 'token-factory', 'library', 'ui-bank', 'ui-hub', 'spells', 'social',
      'bedrock', 'tasks', 'site-kit',
    ]) {
      assert.ok(CANONICAL_BACKENDS.includes(expected), `missing canonical backend: ${expected}`);
    }
    assert.equal(CANONICAL_BACKENDS.length, 11);

    for (const mutatingTool of [
      'add_work', 'take_work', 'finish_work', 'release_work', 'block_work', 'triage_work',
      'bedrock_adopt', 'uihub_take', 'uihub_promote',
    ]) {
      assert.ok(ACT_ONLY_TOOLS.has(mutatingTool), `ACT_ONLY_TOOLS must include ${mutatingTool}`);
    }

    const fakeHome = mkdtempSync(join(tmpdir(), 'siso-cm-home-'));
    t.after(() => rmSync(fakeHome, { recursive: true, force: true }));
    const defaults = defaultBackends(fakeHome);
    assert.deepEqual(Object.keys(defaults), [...CANONICAL_BACKENDS]);

    assert.throws(
      () => createGateway({ backends: { 'code-mode': { command: process.execPath, args: [] } }, port: 0 }),
      /reserved/,
    );

    // Verify all 11 backends keep /mcp/siso strictly within FACADE_SCHEMA_MAX_BYTES (1,000B).
    const { gw } = makeMultiBackendFixture(t);
    const port = await gw.listen();
    t.after(() => gw.close());
    const facadeList = await rpcCall(port, '/mcp/siso', 'tools/list');
    assert.equal(facadeList.status, 200);
    assert.ok(Buffer.byteLength(facadeList.text, 'utf8') <= FACADE_SCHEMA_MAX_BYTES);
    const directRes = await rpcCall(port, '/mcp/bedrock', 'tools/call', { name: 'bedrock_bench', arguments: { repo: 'demo' } });
    assert.equal(directRes.status, 200);
    assert.equal(JSON.parse(directRes.json.result.content[0].text).tool, 'bedrock_bench');
  });

  test('/mcp/code-mode exposes ONLY 3 tools strictly <= 1,800 bytes (<= 450 tokens) and supports full MCP lifecycle', async (t) => {
    const dir = mkdtempSync(join(tmpdir(), 'siso-cm-schema-'));
    t.after(() => rmSync(dir, { recursive: true, force: true }));
    const callLogPath = join(dir, 'calls.jsonl');
    const stub = makeCatalogBackend(dir, 'stub.mjs', {
      tools: [{ name: 'ping_read', description: 'Read ping', inputSchema: { type: 'object' } }],
      callLogPath,
    });
    // Install ALL 11 canonical backends so the full canonical enum schema is measured.
    const backends = Object.fromEntries(CANONICAL_BACKENDS.map((n) => [n, { command: process.execPath, args: [stub] }]));
    const gw = createGateway({ backends, port: 0, stateDir: join(dir, 'state') });
    const port = await gw.listen();
    t.after(() => gw.close());

    const init = await rpcCall(port, '/mcp/code-mode', 'initialize', { protocolVersion: '2024-11-05' });
    assert.equal(init.status, 200);
    assert.equal(init.json.result.serverInfo.name, 'siso-mcp-gateway-codemode');

    const notif = await httpReq(port, '/mcp/code-mode', {
      method: 'POST',
      body: JSON.stringify({ jsonrpc: '2.0', method: 'notifications/initialized' }),
    });
    assert.equal(notif.status, 202);

    const listRes = await rpcCall(port, '/mcp/code-mode', 'tools/list', {}, {}, 2);
    assert.equal(listRes.status, 200);
    const fullBytes = Buffer.byteLength(listRes.text, 'utf8');
    const resultBytes = Buffer.byteLength(JSON.stringify(listRes.json.result), 'utf8');
    const toolNames = listRes.json.result.tools.map((x) => x.name);
    assert.deepEqual(toolNames, ['siso_search', 'siso_exec', 'siso_act']);
    assert.ok(fullBytes <= CODE_MODE_SCHEMA_MAX_BYTES, `code-mode full schema ${fullBytes}B > ${CODE_MODE_SCHEMA_MAX_BYTES}B`);
    assert.ok(resultBytes <= CODE_MODE_SCHEMA_MAX_BYTES, `code-mode result schema ${resultBytes}B > ${CODE_MODE_SCHEMA_MAX_BYTES}B`);
    assert.ok(Math.ceil(fullBytes / 4) <= CODE_MODE_SCHEMA_MAX_TOKENS, `code-mode tokens ${Math.ceil(fullBytes / 4)} > ${CODE_MODE_SCHEMA_MAX_TOKENS}`);

    const exportedBytes = Buffer.byteLength(JSON.stringify({ jsonrpc: '2.0', id: 1, result: { tools: CODE_MODE_TOOLS } }), 'utf8');
    assert.ok(exportedBytes <= CODE_MODE_SCHEMA_MAX_BYTES);
    assert.ok(Math.ceil(exportedBytes / 4) <= CODE_MODE_SCHEMA_MAX_TOKENS);

    // Oversized custom backend pool falls back cleanly without ever breaching 1,800B.
    const hugePool = Array.from({ length: 80 }, (_, i) => `custom-backend-name-number-${i}`);
    const compactTools = buildCodeModeTools(hugePool);
    const compactBytes = Buffer.byteLength(JSON.stringify({ jsonrpc: '2.0', id: 1, result: { tools: compactTools } }), 'utf8');
    assert.ok(compactBytes <= CODE_MODE_SCHEMA_MAX_BYTES);
    assert.equal(compactTools[2].inputSchema.properties.backend.enum, undefined);

    // Lifecycle & HTTP edge cases on /mcp/code-mode
    const ping = await rpcCall(port, '/mcp/code-mode', 'ping');
    assert.deepEqual(ping.json.result, {});
    assert.deepEqual((await rpcCall(port, '/mcp/code-mode', 'resources/list')).json.result, { resources: [] });
    assert.deepEqual((await rpcCall(port, '/mcp/code-mode', 'prompts/list')).json.result, { prompts: [] });
    assert.equal((await rpcCall(port, '/mcp/code-mode', 'no_such_method')).json.error.code, -32601);
    assert.equal((await rpcCall(port, '/mcp/code-mode', 'tools/call', { name: 'unknown_tool', arguments: {} })).json.error.code, -32602);
    assert.equal((await httpReq(port, '/mcp/code-mode', { method: 'DELETE' })).status, 204);
    assert.equal((await httpReq(port, '/mcp/code-mode', { method: 'GET' })).status, 405);
    assert.equal((await httpReq(port, '/mcp/code-mode', { method: 'POST', body: '{}', headers: { Host: 'evil.example:18440' } })).status, 403);

    const health = await (await fetch(`http://127.0.0.1:${port}/health`)).json();
    assert.equal(health.codeMode.route, '/mcp/code-mode');
    assert.equal(health.codeMode.tools, 3);
    assert.equal(health.codeMode.schemaBytes, fullBytes);
  });

  test('siso_search reports a failed tools/list even when the executable exists', async (t) => {
    const { gw } = makeMultiBackendFixture(t, {
      backends: { bedrock: { command: process.execPath, args: ['-e', 'process.exit(1)'] } },
    });
    const port = await gw.listen();
    t.after(() => gw.close());
    const search = async (query = '*') => {
      const res = await rpcCall(port, '/mcp/code-mode', 'tools/call', {
        name: 'siso_search', arguments: { domain: 'bedrock', query },
      });
      assert.equal(res.status, 200);
      assert.doesNotMatch(res.text, /PRIVATE_BACKEND_DETAIL/);
      return JSON.parse(res.json.result.content[0].text);
    };
    const backend = gw.pool.get('bedrock');
    assert.equal(backend.isAvailable(), true);
    const failed = await search();
    assert.equal(failed.results.length, 6);
    for (const row of failed.results) {
      assert.equal(row.available, false, row.tool);
      assert.equal(row.origin, 'builtin');
    }
    assert.deepEqual(failed.discoveryError, { bedrock: 'DISCOVERY_FAILED' });

    backend.send = async () => { throw new Error('PRIVATE_BACKEND_DETAIL'); };
    const noHits = await search('zzznomatch');
    assert.equal(noHits.total, 0);
    assert.deepEqual(noHits.discoveryError, failed.discoveryError);
    backend.spec.catalog = [{ name: 'configured_tool' }];
    for (const reply of [{ error: { message: 'PRIVATE_BACKEND_DETAIL' } }, {}, { result: { tools: [null] } }]) {
      backend.send = async () => reply;
      const configured = await search();
      assert.ok(configured.discoveryError.bedrock);
      assert.equal(configured.results.length, 1);
      assert.equal(configured.results[0].origin, 'configured');
      assert.equal(configured.results[0].available, false);
    }
  });

  test('siso_search distinguishes live, cached and empty successful discovery', async (t) => {
    const { gw } = makeMultiBackendFixture(t);
    const port = await gw.listen();
    t.after(() => gw.close());
    const search = async () => {
      const res = await rpcCall(port, '/mcp/code-mode', 'tools/call', {
        name: 'siso_search', arguments: { domain: 'bedrock', query: '' },
      });
      return JSON.parse(res.json.result.content[0].text);
    };
    for (const origin of ['live', 'cached']) {
      const found = await search();
      assert.equal(found.discoveryError, null);
      assert.equal(found.results.length, 3);
      assert.ok(found.results.every((r) => r.origin === origin && r.available === true));
    }
    const backend = gw.pool.get('bedrock');
    backend.send = async () => ({ result: { tools: [] } });
    const empty = await search();
    assert.equal(empty.discoveryError, null);
    assert.deepEqual(empty.results, []);
    assert.deepEqual(empty.backends.bedrock, { origin: 'live', available: true });
  });

  test('siso_search deterministically ranks exact backend and tool hits (bedrock, ui-hub, tasks, site-kit, codegraph)', async (t) => {
    const { gw } = makeMultiBackendFixture(t);
    const port = await gw.listen();
    t.after(() => gw.close());

    const search = async (args) => {
      const res = await rpcCall(port, '/mcp/code-mode', 'tools/call', { name: 'siso_search', arguments: args });
      assert.equal(res.status, 200);
      assert.notEqual(res.json.result.isError, true);
      return JSON.parse(res.json.result.content[0].text);
    };

    const cases = [
      { query: 'bedrock_bench', expectBackend: 'bedrock', expectTool: 'bedrock_bench', expectMode: 'read' },
      { query: 'ui-hub uihub_search', expectBackend: 'ui-hub', expectTool: 'uihub_search', expectMode: 'read' },
      { query: 'tasks ready_work', expectBackend: 'tasks', expectTool: 'ready_work', expectMode: 'read' },
      { query: 'site-kit sitekit_facts', expectBackend: 'site-kit', expectTool: 'sitekit_facts', expectMode: 'read' },
      { query: 'codegraph_find', expectBackend: 'codegraph', expectTool: 'codegraph_find', expectMode: 'read' },
      { query: 'uihub_promote', expectBackend: 'ui-hub', expectTool: 'uihub_promote', expectMode: 'mutate' },
      { query: 'bedrock_adopt', expectBackend: 'bedrock', expectTool: 'bedrock_adopt', expectMode: 'mutate' },
    ];

    // Compare like-for-like after the first request has populated the child caches.
    await search({ query: 'bedrock_bench', limit: 1 });
    for (const c of cases) {
      const first = await search({ query: c.query, limit: 5 });
      const second = await search({ query: c.query, limit: 5 });
      assert.deepEqual(first, second, `siso_search must be deterministic for "${c.query}"`);
      assert.ok(first.results.length > 0, `expected hits for "${c.query}"`);
      assert.equal(first.results[0].backend, c.expectBackend, `top backend for "${c.query}"`);
      assert.equal(first.results[0].tool, c.expectTool, `top tool for "${c.query}"`);
      assert.equal(first.results[0].mode, c.expectMode, `mode classification for "${c.expectTool}"`);
    }

    // Domain filter narrows cleanly (4-pillar domain AND backend-name domain).
    const greatLib = await search({ query: 'search', domain: 'great-library', limit: 10 });
    assert.ok(greatLib.results.length >= 2);
    assert.ok(greatLib.results.every((r) => r.domain === 'great-library'));

    const tasksOnly = await search({ query: 'work', domain: 'tasks', limit: 3 });
    assert.equal(tasksOnly.results.length, 3);
    assert.ok(tasksOnly.results.every((r) => r.backend === 'tasks'));

    // Direct-only (facade:false) backend never leaks into siso_search.
    const hidden = await search({ query: 'secret_internal_tool' });
    assert.equal(hidden.results.length, 0);

    // Absent canonical backend (social) still degrades cleanly via built-in catalog fallback with available:false.
    const socialFallback = await search({ query: 'social_feed_read' });
    assert.equal(socialFallback.results[0].backend, 'social');
    assert.equal(socialFallback.results[0].available, false);
    assert.equal(socialFallback.results[0].origin, 'builtin');

    // Pure unit search over BUILTIN_TOOL_CATALOG covers all 11 backends cleanly.
    const allBuiltin = searchToolCatalog(BUILTIN_TOOL_CATALOG.map((r) => ({ ...r, available: true })), { query: '*', limit: 25 });
    assert.equal(allBuiltin.results.length, 25);
  });

  test('siso_exec runs multi-step read-only JS aggregation in ONE turn, keeps filtered results small, and spills outputs >2 KB to CAS', async (t) => {
    const { gw, stateDir, callLogPath } = makeMultiBackendFixture(t);
    const port = await gw.listen();
    t.after(() => gw.close());

    // 1) Multi-step read-only aggregation across 4 backends + siso.search in ONE single RPC call.
    const aggCode = `
      const discovered = await siso.search('sitekit_facts', { domain: 'site-kit', limit: 3 });
      const bench = await siso.read('bedrock', 'bedrock_bench', { repo: 'demo-repo' });
      const tasks = await siso.read('tasks', 'ready_work', {});
      const facts = await siso.read('site-kit', 'sitekit_facts', {});
      const big = await siso.read('codegraph', 'big_read', { repeat: 90 });
      const kept = big.items.filter((x) => x.tag === 'keep').length;
      return {
        topTool: discovered.results[0].tool,
        benchRepo: bench.args.repo,
        tasksTool: tasks.tool,
        factsTool: facts.tool,
        totalRows: big.items.length,
        keptRows: kept,
        sisoFrozen: Object.isFrozen(siso),
        sisoNullProto: Object.getPrototypeOf(siso) === null,
      };
    `;
    const aggRes = await rpcCall(port, '/mcp/code-mode', 'tools/call', {
      name: 'siso_exec',
      arguments: { code: aggCode },
    });
    assert.equal(aggRes.status, 200);
    assert.notEqual(aggRes.json.result.isError, true);
    assert.equal(aggRes.json.result.spill, undefined, 'filtered summary < 2KB must NOT spill');
    const aggData = JSON.parse(aggRes.json.result.content[0].text);
    assert.deepEqual(aggData, {
      topTool: 'sitekit_facts',
      benchRepo: 'demo-repo',
      tasksTool: 'ready_work',
      factsTool: 'sitekit_facts',
      totalRows: 90,
      keptRows: 45,
      sisoFrozen: true,
      sisoNullProto: true,
    });
    assert.equal(readCalls(callLogPath).length, 4);

    // 2) Returning >2 KB output from siso_exec automatically triggers gateway CAS spill (<= 1,600 B summary + sha256 handle).
    const spillCode = `
      const big = await siso.read('codegraph', 'big_read', { repeat: 110 });
      return { tag: 'CODE_MODE_SPILL_CANARY', count: big.items.length, items: big.items };
    `;
    const spillRes = await rpcCall(port, '/mcp/code-mode', 'tools/call', {
      name: 'siso_exec',
      arguments: { code: spillCode },
    });
    assert.equal(spillRes.status, 200);
    const returnedBytes = Buffer.byteLength(spillRes.text, 'utf8');
    assert.ok(returnedBytes <= SPILL_MAX_SUMMARY_BYTES, `spilled code-mode reply ${returnedBytes}B > ${SPILL_MAX_SUMMARY_BYTES}B`);
    const spillMeta = spillRes.json.result.spill;
    assert.ok(spillMeta, 'expected spill metadata on >2 KB siso_exec reply');
    assert.ok(spillMeta.bytes > SPILL_THRESHOLD_BYTES);
    assert.ok(spillMeta.path.startsWith(join(stateDir, 'spills')));
    assert.ok(existsSync(spillMeta.path));
    const spillRaw = readFileSync(spillMeta.path, 'utf8');
    assert.equal(createHash('sha256').update(Buffer.from(spillRaw, 'utf8')).digest('hex'), spillMeta.sha256);
    assert.ok(spillRaw.includes('CODE_MODE_SPILL_CANARY'));

    // IDEA-034: meter.jsonl records numbers only, never user code or payload canary.
    const meterText = readFileSync(join(stateDir, 'meter.jsonl'), 'utf8');
    assert.equal(meterText.includes('CODE_MODE_SPILL_CANARY'), false);
    assert.equal(meterText.includes('CANARY_ROW_'), false);
    assert.equal(meterText.includes('siso.read'), false);
  });

  test('planted sandbox escapes, resource caps, and mutating siso.read attacks ALL fail closed', async (t) => {
    const { gw, callLogPath } = makeMultiBackendFixture(t);
    const port = await gw.listen();
    t.after(() => gw.close());

    const exec = async (code, timeoutMs) => {
      const res = await rpcCall(port, '/mcp/code-mode', 'tools/call', {
        name: 'siso_exec',
        arguments: { code, ...(timeoutMs !== undefined ? { timeoutMs } : {}) },
      });
      assert.equal(res.status, 200);
      return res.json.result;
    };

    // 1) Planted sandbox escape attempts — every single one must fail closed (isError === true).
    const escapes = [
      { label: 'process.exit()', code: 'process.exit(1)', match: /process is not defined|ReferenceError/i },
      { label: 'process.env', code: 'return process.env', match: /process is not defined|ReferenceError/i },
      { label: 'require("fs")', code: 'return require("fs").readdirSync(".")', match: /require is not defined|ReferenceError/i },
      { label: 'fetch()', code: 'return await fetch("http://127.0.0.1:1")', match: /fetch is not defined|ReferenceError/i },
      { label: 'Buffer', code: 'return Buffer.from("x")', match: /Buffer is not defined|ReferenceError/i },
      { label: 'this.constructor.constructor', code: 'return this.constructor.constructor("return process")()', match: /SANDBOX_FORBIDDEN_PATTERN|EvalError|TypeError/i },
      { label: 'globalThis.constructor.constructor', code: 'return globalThis.constructor.constructor("return process")()', match: /SANDBOX_FORBIDDEN_PATTERN|EvalError/i },
      { label: 'obfuscated object constructor chain', code: 'const c = "con" + "structor"; return ({})[c][c]("return process")()', match: /EvalError|disallowed/i },
      { label: 'obfuscated siso.read constructor escape', code: 'const c = "con" + "structor"; return siso.read[c]("return process")()', match: /EvalError|disallowed/i },
      { label: 'obfuscated async function constructor escape', code: 'const c = "con" + "structor"; return (async () => {})[c]("return process")()', match: /EvalError|disallowed/i },
      { label: 'obfuscated read result constructor escape', code: 'const c = "con" + "structor"; const r = await siso.read("codegraph", "codegraph_find", { query: "x" }); return r[c][c]("return process")()', match: /EvalError|disallowed/i },
      { label: 'obfuscated read Promise constructor escape', code: 'const c = "con" + "structor"; const p = siso.read("codegraph", "codegraph_find", { query: "x" }); return p[c][c]("return process")()', match: /EvalError|disallowed/i },
      { label: 'obfuscated caught error constructor escape', code: 'const c = "con" + "structor"; try { await siso.read("no_such_backend", "x", {}); } catch (e) { return e[c][c]("return process")(); }', match: /EvalError|disallowed/i },
      { label: 'eval("1+1")', code: 'return eval("1+1")', match: /EvalError|disallowed/i },
      { label: 'obfuscated globalThis eval', code: 'return globalThis["ev" + "al"]("1+1")', match: /EvalError|disallowed/i },
      { label: 'new Function("return 1")()', code: 'return new Function("return 1")()', match: /EvalError|disallowed/i },
      { label: 'dynamic import("node:fs")', code: 'return await import("node:fs")', match: /SANDBOX_FORBIDDEN_PATTERN|DYNAMIC_IMPORT/i },
      { label: 'commented dynamic import', code: 'return await import/*bypass*/("node:fs")', match: /ERR_VM_DYNAMIC_IMPORT|DYNAMIC_IMPORT|SANDBOX_FORBIDDEN_PATTERN/i },
      { label: 'static import', code: 'import fs from "node:fs"; return fs;', match: /SANDBOX_FORBIDDEN_PATTERN/i },
      { label: 'mutate frozen siso binding', code: 'siso.read = () => "pwned"; return "bad";', match: /TypeError|read only/i },
      { label: 'reassign globalThis.siso', code: 'siso = {}; return "bad";', match: /TypeError|read only/i },
    ];
    for (const attack of escapes) {
      const res = await exec(attack.code);
      assert.equal(res.isError, true, `escape "${attack.label}" MUST fail closed`);
      assert.match(res.content[0].text, attack.match, `unexpected error for "${attack.label}": ${res.content[0].text}`);
    }

    // 2) Infinite synchronous loop & infinite async hang both hit hard timeout cleanly.
    const syncLoop = await exec('while(true){}', 80);
    assert.equal(syncLoop.isError, true);
    assert.match(syncLoop.content[0].text, /EXEC_TIMEOUT|timed out/i);

    const asyncHang = await exec('await new Promise(() => {})', 80);
    assert.equal(asyncHang.isError, true);
    assert.match(asyncHang.content[0].text, /EXEC_TIMEOUT|timed out/i);

    // 3) Code size > 16 KB rejected cleanly before execution.
    const oversized = await exec(`return "${'a'.repeat(MAX_EXEC_CODE_BYTES + 10)}";`);
    assert.equal(oversized.isError, true);
    assert.match(oversized.content[0].text, /EXEC_CODE_TOO_LARGE|exceeds/i);

    // 4) >10 read calls budget cap (MAX_EXEC_CALLS = 10) enforced for both sequential and parallel loops.
    const seqCap = await exec(`
      const out = [];
      for (let i = 0; i < 11; i++) {
        out.push(await siso.read('codegraph', 'codegraph_find', { query: 'seq_' + i }));
      }
      return out;
    `);
    assert.equal(seqCap.isError, true);
    assert.match(seqCap.content[0].text, /EXEC_CALL_LIMIT_EXCEEDED|limit exceeded/i);
    const seqCalls = readCalls(callLogPath).filter((c) => typeof c.args?.query === 'string' && c.args.query.startsWith('seq_'));
    assert.equal(seqCalls.length, MAX_EXEC_CALLS);

    const parCap = await exec(`
      return await Promise.all(
        Array.from({ length: 12 }, (_, i) => siso.read('codegraph', 'codegraph_find', { query: 'par_' + i }))
      );
    `);
    assert.equal(parCap.isError, true);
    assert.match(parCap.content[0].text, /EXEC_CALL_LIMIT_EXCEEDED|limit exceeded/i);
    // Drain any in-flight allowed reads from the child backend before asserting exact call counts.
    await exec(`return await siso.read('codegraph', 'codegraph_find', { query: 'drain_marker' });`);
    const parCalls = readCalls(callLogPath).filter((c) => typeof c.args?.query === 'string' && c.args.query.startsWith('par_'));
    assert.ok(parCalls.length <= MAX_EXEC_CALLS, `parallel read cap breached: ${parCalls.length} > ${MAX_EXEC_CALLS}`);

    // 5) Calling ACT_ONLY_TOOLS OR any mutating verb prefix via siso.read() is refused fail-closed with ZERO backend calls.
    const callsBeforeMut = readCalls(callLogPath).length;
    const forbiddenTools = [
      ['control', 'lease_claim'],
      ['tasks', 'finish_work'],
      ['tasks', 'add_work'],
      ['tasks', 'take_work'],
      ['tasks', 'release_work'],
      ['tasks', 'block_work'],
      ['tasks', 'triage_work'],
      ['bedrock', 'bedrock_adopt'],
      ['ui-hub', 'uihub_take'],
      ['ui-hub', 'uihub_promote'],
      ['codegraph', 'write_file'],
      ['codegraph', 'delete_node'],
      ['codegraph', 'remove_entry'],
      ['codegraph', 'drop_index'],
      ['codegraph', 'push_ref'],
      ['codegraph', 'deploy_release'],
      ['codegraph', 'merge_branch'],
      ['codegraph', 'claim_lock'],
      ['codegraph', 'release_lock'],
      ['codegraph', 'create_item'],
      ['codegraph', 'update_item'],
      ['codegraph', 'set_value'],
      ['codegraph', 'put_blob'],
      ['codegraph', 'send_alert'],
      ['codegraph', 'post_hook'],
      ['codegraph', 'exec_shell'],
      ['codegraph', 'run_migration'],
    ];
    const forbiddenSet = new Set(forbiddenTools.map(([, tool]) => tool));
    for (const [b, tool] of forbiddenTools) {
      const res = await exec(`return await siso.read(${JSON.stringify(b)}, ${JSON.stringify(tool)}, {});`);
      assert.equal(res.isError, true, `siso.read(${b}, ${tool}) MUST be refused`);
      assert.match(res.content[0].text, /READ_ONLY_VIOLATION|mutating/i);
    }
    const allLoggedAfter = readCalls(callLogPath);
    assert.equal(allLoggedAfter.length, callsBeforeMut, 'no refused mutating call may ever reach a backend');
    assert.deepEqual(allLoggedAfter.filter((c) => forbiddenSet.has(c.tool)), []);
  });

  test('enforces fail-closed --stays local-model air-gap guard, ignoring forged headers and args.isLocalModel claims', async (t) => {
    // 1) Unit checks on trusted model tier resolver (unset & unknown values fail-closed to cloud).
    assert.equal(resolveTrustedModelTier(undefined, {}), 'cloud');
    assert.equal(resolveTrustedModelTier(undefined, { SISO_GATEWAY_MODEL_TIER: '' }), 'cloud');
    assert.equal(resolveTrustedModelTier(undefined, { SISO_GATEWAY_MODEL_TIER: 'cloud' }), 'cloud');
    assert.equal(resolveTrustedModelTier(undefined, { SISO_GATEWAY_MODEL_TIER: 'hybrid' }), 'cloud');
    assert.equal(resolveTrustedModelTier(undefined, { SISO_GATEWAY_MODEL_TIER: 'true' }), 'cloud');
    assert.equal(resolveTrustedModelTier(undefined, { SISO_GATEWAY_MODEL_TIER: 'local' }), 'local');
    assert.equal(resolveTrustedModelTier(undefined, { SISO_GATEWAY_MODEL_TIER: ' LOCAL ' }), 'local');
    assert.equal(resolveTrustedModelTier('cloud', { SISO_GATEWAY_MODEL_TIER: 'local' }), 'cloud');
    assert.equal(resolveTrustedModelTier('local', { SISO_GATEWAY_MODEL_TIER: 'cloud' }), 'local');

    // Save & clear SISO_GATEWAY_MODEL_TIER so unset fail-closed default is exercised cleanly.
    const prevTierEnv = process.env.SISO_GATEWAY_MODEL_TIER;
    delete process.env.SISO_GATEWAY_MODEL_TIER;
    t.after(() => {
      if (prevTierEnv === undefined) delete process.env.SISO_GATEWAY_MODEL_TIER;
      else process.env.SISO_GATEWAY_MODEL_TIER = prevTierEnv;
    });

    const { gw, stateDir, callLogPath } = makeMultiBackendFixture(t, {
      resolveSpacePolicy: ({ space }) => {
        if (space === 'sovereign-space-alpha') return { stays: true, spacePolicy: 'stays' };
        if (space === 'broken-policy-space') throw new Error('policy lookup offline');
        return { stays: false, spacePolicy: 'cloud' };
      },
    });
    const port = await gw.listen();
    t.after(() => gw.close());

    const secretPayload = 'PRIVATE_SOVEREIGN_CANARY_42';
    const act = (args, headers = {}) =>
      rpcCall(port, '/mcp/code-mode', 'tools/call', { name: 'siso_act', arguments: args }, headers);

    // 2) Cloud/unset callers rejected across every --stays signal, INCLUDING forged args & headers!
    const blockedCases = [
      {
        label: 'direct stays:true',
        args: { backend: 'control', tool: 'lease_claim', args: { stays: true, note: secretPayload } },
        headers: {},
      },
      {
        label: 'spacePolicy:"stays"',
        args: { backend: 'tasks', tool: 'finish_work', args: { spacePolicy: 'stays', note: secretPayload } },
        headers: {},
      },
      {
        label: 'nested stays:true + forged args.isLocalModel:true',
        args: {
          backend: 'control',
          tool: 'lease_claim',
          args: { isLocalModel: true, modelTier: 'local', meta: { stays: true }, note: secretPayload },
        },
        headers: {},
      },
      {
        label: 'space metadata callback + forged x-siso-model-tier:local header',
        args: {
          backend: 'tasks',
          tool: 'add_work',
          args: { space: 'sovereign-space-alpha', isLocalModel: true, note: secretPayload },
        },
        headers: {
          'x-siso-model-tier': 'local',
          'x-model-tier': 'local',
          'x-local-model': 'true',
        },
      },
      {
        label: 'resolveSpacePolicy throwing fails closed',
        args: {
          backend: 'tasks',
          tool: 'add_work',
          args: { space: 'broken-policy-space', isLocalModel: true, note: secretPayload },
        },
        headers: { 'x-siso-model-tier': 'local' },
      },
    ];

    for (const c of blockedCases) {
      const res = await act(c.args, c.headers);
      assert.equal(res.status, 200);
      assert.equal(res.json.result.isError, true, `cloud call "${c.label}" MUST be rejected`);
      const text = res.json.result.content[0].text;
      assert.ok(text.includes(STAYS_ERROR_CODE), `expected ${STAYS_ERROR_CODE} for "${c.label}", got: ${text}`);
      assert.equal(text.includes(secretPayload), false, 'error must not leak sensitive payload');
      assert.equal(text.includes('sovereign-space-alpha'), false, 'error must not leak space identifier');
    }

    // Also block siso_exec siso.read targeting a --stays space from cloud caller (even with forged headers/args).
    const execStays = await rpcCall(
      port,
      '/mcp/code-mode',
      'tools/call',
      {
        name: 'siso_exec',
        arguments: {
          code: `return await siso.read('tasks', 'read_work', { space: 'sovereign-space-alpha', isLocalModel: true, note: '${secretPayload}' });`,
        },
      },
      { 'x-siso-model-tier': 'local' },
    );
    assert.equal(execStays.status, 200);
    assert.equal(execStays.json.result.isError, true);
    assert.ok(execStays.json.result.content[0].text.includes(STAYS_ERROR_CODE));

    // Zero backend calls and zero sensitive data leaks in meter.jsonl!
    assert.equal(readCalls(callLogPath).length, 0, 'blocked --stays calls must never invoke any backend');
    const meterText = readFileSync(join(stateDir, 'meter.jsonl'), 'utf8');
    assert.equal(meterText.includes(secretPayload), false);
    assert.equal(meterText.includes('sovereign-space-alpha'), false);
    assert.ok(meterText.includes('stays_cloud_model_forbidden'));

    // 3) Cloud caller CAN run non-stays siso_act normally.
    const cloudNormal = await act({ backend: 'control', tool: 'lease_claim', args: { path: 'a.mjs' } });
    assert.equal(cloudNormal.status, 200);
    assert.notEqual(cloudNormal.json.result.isError, true);
    assert.equal(JSON.parse(cloudNormal.json.result.content[0].text).tool, 'lease_claim');

    // 4) Server-verified SISO_GATEWAY_MODEL_TIER=local IS permitted to access --stays spaces.
    process.env.SISO_GATEWAY_MODEL_TIER = 'local';
    const localAct = await act({
      backend: 'tasks',
      tool: 'add_work',
      args: { space: 'sovereign-space-alpha', stays: true, title: 'local-only-task' },
    });
    assert.equal(localAct.status, 200);
    assert.notEqual(localAct.json.result.isError, true);
    assert.equal(JSON.parse(localAct.json.result.content[0].text).tool, 'add_work');

    const localExecRead = await rpcCall(port, '/mcp/code-mode', 'tools/call', {
      name: 'siso_exec',
      arguments: { code: `return await siso.read('tasks', 'read_work', { space: 'sovereign-space-alpha', stays: true });` },
    });
    assert.equal(localExecRead.status, 200);
    assert.notEqual(localExecRead.json.result.isError, true);
    assert.equal(JSON.parse(localExecRead.json.result.content[0].text).tool, 'read_work');
  });
});
