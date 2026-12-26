import test from 'node:test'
import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { cpSync, existsSync, readFileSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { ROOT } from '../src/brand.ts'
import {
  COMPOSE_SCHEMA, EVIDENCE_REF_SCHEMA, buildLeaderboard, composePrompt, loadPromptsCatalog,
  readReceipts, recordReceipt, searchPrompts, verifyPromptsCatalog,
} from '../src/prompt-os.ts'
import { renderPromptsHubHtml } from '../src/prompt-os-hub.ts'
import { handleMessage } from '../src/spells-mcp.ts'
import { mkTmp } from './helpers.ts'
import { must } from '../src/must.ts'

const CLI = join(import.meta.dirname, '../bin', 'siso-prompt.ts')
process.env['SISO_PROMPTS_STATE_DIR'] = mkTmp('siso-prompts-usage-')
const runCli = (args: string[], extraEnv: Record<string, string> = {}) =>
  spawnSync(process.execPath, [CLI, ...args], { encoding: 'utf8', env: { ...process.env, ...extraEnv } })

test('shipped Prompts OS catalog verifies with 0 findings, 10 Theo missions + CI speed missions/bricks, zero leaks/slop', () => {
  const rep = verifyPromptsCatalog(ROOT)
  assert.deepEqual(rep.findings, [])
  assert.equal(rep.ok, true)
  assert.ok(rep.missions >= 30)
  assert.ok(rep.bricks >= 82)
  const cat = loadPromptsCatalog(ROOT)
  const theo = cat.missions.filter((m) => m.source === 'theo-2026-12-24')
  assert.equal(theo.length, 10)
  for (const m of theo) assert.match(m.sourceUrl ?? '', /^https:\/\/x\.com\/theo\/status\/\d+$/)
  for (const id of ['siso-ci-queue-audit', 'siso-ci-reuse-audit', 'siso-speed-audit-ratchet']) assert.ok(cat.missionById.has(id), id)
  for (const id of ['ev-ci-run-jobs', 'top-one-box', 'gate-proof-parity', 'con-ci-savings']) assert.ok(cat.brickById.has(id), id)
})

test('planted defects (dangling brick, hype/slop, secret leak) fail verifyPromptsCatalog', () => {
  const tmp = mkTmp('siso-prompts-defect-')
  cpSync(join(ROOT, 'prompts'), join(tmp, 'prompts'), { recursive: true })
  const mPath = join(tmp, 'prompts', 'missions', 'theo-fleet-perf.json')
  const mDoc = JSON.parse(readFileSync(mPath, 'utf8'))
  mDoc.missions[0].bricks.push('ghost-brick')
  const syntheticLeak = ['sk', 'ant', 'a'.repeat(32)].join('-')
  mDoc.missions[1].summary = `This gives a 100x revolutionary gain and ${syntheticLeak}`
  writeFileSync(mPath, JSON.stringify(mDoc, null, 2))
  const rep = verifyPromptsCatalog(tmp)
  assert.equal(rep.ok, false)
  const codes = new Set(rep.findings.map((f) => f.code))
  assert.ok(codes.has('DANGLING_BRICK') && codes.has('BS_UNSOURCED-MULTIPLIER') && codes.has('LEAK'))
})

test('searchPrompts ranks missions and bricks by query, domain, kind, and role', () => {
  const cat = loadPromptsCatalog(ROOT)
  assert.equal(must(searchPrompts(cat, 'slop defender audit', { kind: 'mission', limit: 3 })[0]).id, 'theo-slop-audit')
  const gates = searchPrompts(cat, 'falsify prove wrong', { kind: 'brick', role: 'gate', limit: 5 })
  assert.ok(gates.length >= 1)
  assert.deepEqual(new Set(gates.map((g) => g.role)), new Set(['gate']))
  const ci = searchPrompts(cat, 'ci', { domain: 'ci', kind: 'mission' })
  assert.ok(ci.some((h) => h.id === 'theo-ci-speed-wins'))
})

test('composePrompt mashes missions, auto-routes CI speed goals, puts hard walls first, and protects required gates', () => {
  const cat = loadPromptsCatalog(ROOT)
  const mashed = composePrompt(cat, {
    missions: ['theo-slop-audit', 'theo-cost-and-app-perf'], bricks: ['gate-planted-bug-and-repro'],
    repo: 'acme-app', goal: 'Eliminate dead streaming handlers and trim redundant DB queries',
    walls: ['DEV only (prod is frozen)', 'Run heavy work off-laptop'], maxChars: 5000,
  })
  assert.equal(mashed.schema, COMPOSE_SCHEMA)
  assert.equal(mashed.id, 'theo-slop-audit+theo-cost-and-app-perf')
  assert.deepEqual(mashed.sourceMissions, ['theo-slop-audit', 'theo-cost-and-app-perf'])
  assert.ok(mashed.conflictsResolved.some((c) => c.dropped === 'con-report-only-audit' && c.kept === 'con-auto-merge-safe-wins'))
  assert.equal(mashed.bricks.some((b) => b.id === 'con-report-only-audit'), false)
  assert.equal(mashed.bricks.some((b) => b.id === 'gate-planted-bug-and-repro'), true)
  assert.ok(mashed.prompt.indexOf('## Hard Walls') < mashed.prompt.indexOf('## Objective'))
  assert.match(mashed.prompt, /Repo: `acme-app`/)
  assert.equal(mashed.antiSlopFindings, 0)
  assert.equal(mashed.promptSha256.length, 64)

  // CI-speed auto-routing: ratchet + CI mission, plus compute on contention and test review on repeated work
  const baseCi = composePrompt(cat, { goal: 'cut slow ci latency', repo: 'demo', maxChars: 6000 })
  assert.deepEqual(baseCi.sourceMissions, ['siso-speed-audit-ratchet', 'theo-ci-speed-wins'])
  const contended = composePrompt(cat, { goal: 'speed up ci with single-box runner contention', repo: 'demo', maxChars: 6000 })
  assert.deepEqual(contended.sourceMissions, ['siso-speed-audit-ratchet', 'theo-ci-speed-wins', 'theo-compute-wins'])
  const auto = composePrompt(cat, { goal: 'speed up flaky ci tests', repo: 'demo', walls: ['Fixed capacity'] })
  assert.deepEqual(auto.sourceMissions, ['siso-speed-audit-ratchet', 'theo-ci-speed-wins', 'theo-kill-useless-tests'])
  assert.ok(auto.prompt.indexOf('## Hard Walls') < auto.prompt.indexOf('## Verification & Falsifier Gate'))
  assert.match(auto.prompt, /gate-proof-parity/)
  // Explicit mission always wins over auto-routing
  const explicit = composePrompt(cat, { missions: ['siso-ci-queue-audit'], goal: 'speed up flaky ci tests with runner contention' })
  assert.deepEqual(explicit.sourceMissions, ['siso-ci-queue-audit'])

  // Short-budget trimming preserves required gate when it fits and rejects when it would strip required gates
  const tiny = composePrompt(cat, { missions: ['theo-10wh-runtime-perf'], maxChars: 850 })
  assert.equal(tiny.truncated, true)
  assert.ok(tiny.chars <= 850)
  assert.match(tiny.prompt, /gate-no-number-no-theory/)
  assert.throws(() => composePrompt(cat, { missions: ['siso-speed-audit-ratchet'], maxChars: 800 }), /refusing truncation.*required gate/)
  assert.throws(() => composePrompt(cat, { missions: ['siso-speed-audit-ratchet'], dropBricks: ['gate-ci-proof-parity'] }), /refusing --drop.*required gate/)
})

test('receipts & leaderboard track win rate, support optional versioned evidenceRef, and keep legacy receipts readable', () => {
  const cat = loadPromptsCatalog(ROOT)
  const stateDir = mkTmp('siso-prompts-state-')
  const legacy = recordReceipt({
    missionId: 'theo-ci-speed-wins', brickIds: ['obj-ci-speed-wins', 'gate-no-number-no-theory'],
    promptSha256: 'a'.repeat(64), repo: 'siso', outcome: 'win', prsMerged: 2,
    metricBefore: '2m31s', metricAfter: '58s', delta: '-61% wall time', baselineCompared: false,
  }, { stateDir })
  assert.equal('evidenceRef' in legacy, false)
  let lb = buildLeaderboard(cat, readReceipts({ stateDir }))
  let row = must(lb.missions.find((r) => r.id === 'theo-ci-speed-wins'))
  assert.equal(row.status, 'measured')
  assert.equal(row.prsMerged, 2)

  const ref = { schema: EVIDENCE_REF_SCHEMA, kind: 'ci-proof-plan', id: 'run-42', path: 'artifacts/plan.json', sha256: 'c'.repeat(64) } as const
  const withRef = recordReceipt({
    missionId: 'theo-ci-speed-wins', brickIds: ['obj-ci-speed-wins', 'gate-no-number-no-theory'],
    promptSha256: 'b'.repeat(64), repo: 'siso', outcome: 'win', prsMerged: 1,
    metricBefore: '58s', metricAfter: '41s', delta: '-29% vs bare baseline', baselineCompared: true, evidenceRef: ref,
  }, { stateDir })
  assert.deepEqual(withRef.evidenceRef, ref)
  assert.throws(() => recordReceipt({ ...withRef, evidenceRef: { ...ref, sha256: 'not-hex' } }, { stateDir }), /invalid evidenceRef/)

  const all = readReceipts({ stateDir })
  assert.equal(all.length, 2)
  assert.deepEqual(all[1]?.evidenceRef, ref)
  lb = buildLeaderboard(cat, all)
  row = must(lb.missions.find((r) => r.id === 'theo-ci-speed-wins'))
  assert.equal(row.status, 'proven')
  assert.equal(row.runs, 2)
  assert.equal(row.winRate, 1)
  assert.equal(row.latestDelta, '-29% vs bare baseline')
})

test('siso-prompt CLI passes --schema, --self-test, verify, compose, receipt, leaderboard, and hub', () => {
  const stateDir = mkTmp('siso-prompt-cli-')
  const hubPath = join(stateDir, 'hub.html')
  assert.equal(JSON.parse(runCli(['--schema']).stdout).abi, 'siso.cast-abi/1')
  assert.equal(JSON.parse(runCli(['--self-test']).stdout).ok, true)
  assert.equal(JSON.parse(runCli(['verify', '--json']).stdout).ok, true)

  const comp = runCli(['compose', '--mission', 'theo-10wh-runtime-perf', '--repo', 'demo', '--wall', 'DEV only', '--json'])
  assert.equal(comp.status, 0, comp.stderr)
  const cJson = JSON.parse(comp.stdout)
  assert.equal(cJson.id, 'theo-10wh-runtime-perf')
  assert.equal(cJson.prLabel, '10WH (10x Win Hunt)')
  assert.match(cJson.prompt, /DEV only/)

  const rec = runCli(['receipt', '--mission', 'theo-10wh-runtime-perf', '--outcome', 'win', '--prs', '1', '--delta', '-45% p95', '--baseline', '--state-dir', stateDir])
  assert.equal(rec.status, 0, rec.stderr)
  const badPrs = runCli(['receipt', '--mission', 'theo-10wh-runtime-perf', '--outcome', 'win', '--prs', '796', '--state-dir', stateDir])
  assert.equal(badPrs.status, 2)
  assert.match(badPrs.stderr, /count of PRs merged/)

  assert.equal(JSON.parse(runCli(['leaderboard', '--state-dir', stateDir, '--json']).stdout).totalReceipts, 1)
  const hub = runCli(['hub', '--out', hubPath, '--state-dir', stateDir])
  assert.equal(hub.status, 0, hub.stderr)
  assert.equal(existsSync(hubPath), true)
  assert.match(readFileSync(hubPath, 'utf8'), /Live Mashup Composer/)

  const embedded = renderPromptsHubHtml(loadPromptsCatalog(ROOT), buildLeaderboard(loadPromptsCatalog(ROOT), []), { embedded: true })
  assert.doesNotMatch(embedded, /html, body \{ background:/)
  assert.match(embedded, /var\(--card\)/)
})

test('siso-spells-mcp exposes Prompts OS via spell_query(prompts) and spell_exec(compose) within 2-tool budget', () => {
  const list = handleMessage({ jsonrpc: '2.0', id: 1, method: 'tools/list' }) as { result: { tools: { name: string }[] } }
  assert.deepEqual(list.result.tools.map((t) => t.name), ['spell_query', 'spell_exec'])
  assert.ok(JSON.stringify(list.result.tools).length < 1800)

  const q = handleMessage({
    jsonrpc: '2.0', id: 2, method: 'tools/call',
    params: { name: 'spell_query', arguments: { domain: 'prompts', query: 'slop audit', kind: 'mission', limit: 5 } },
  }) as { result: { content: { text: string }[]; isError?: boolean } }
  assert.equal(q.result.isError, undefined)
  assert.equal(JSON.parse(must(q.result.content[0]).text)[0].id, 'theo-slop-audit')

  const c = handleMessage({
    jsonrpc: '2.0', id: 3, method: 'tools/call',
    params: { name: 'spell_exec', arguments: { action: 'compose', id: 'theo-compute-wins',
      args: { bricks: ['gate-adversarial-falsifier'], repo: 'siso', walls: ['off-laptop'] } } },
  }) as { result: { content: { text: string }[]; isError?: boolean } }
  assert.equal(c.result.isError, undefined)
  const composed = JSON.parse(must(c.result.content[0]).text)
  assert.equal(composed.schema, COMPOSE_SCHEMA)
  assert.ok(composed.bricks.some((b: { id: string }) => b.id === 'gate-adversarial-falsifier'))
  assert.ok(composed.bricks.some((b: { id: string }) => b.id === 'top-one-box'))
  assert.match(composed.prompt, /off-laptop/)
})
