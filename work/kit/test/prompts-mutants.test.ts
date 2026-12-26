// Pins compose and search on a catalog built in memory.
import test from 'node:test'
import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import { join } from 'node:path'
import { composePrompt, searchPrompts } from '../src/prompt-os.ts'
import { verifyPromptsCatalogWith, type Effort } from '../src/prompt-os-types.ts'
import { assertGolden } from './golden.ts'
import { brick, catalog, catalogOf, mission, mkDir, put } from './prompts-catalog.ts'

test('composePrompt: two missions, extra and dropped bricks, a conflict, walls, goal and repo, byte for byte', () => {
  const out = composePrompt(catalog, {
    missions: ['perf-run', '', 'lean-cut'], bricks: ['evi-log', '', 'obj-zed'], dropBricks: ['con-other', ''], goal: '  Ship it  ', domain: ' Omega ',
    repo: 'demo-app', walls: [' no prod ', '  ', 'no money'],
  })
  const { prompt, ...rest } = out
  assertGolden('composed.md', prompt)
  assert.deepEqual(rest, {
    schema: 'siso.prompt-compose/1', id: 'perf-run+lean-cut', title: 'M perf-run + M lean-cut — Ship it',
    domains: ['alpha', 'beta', 'epsilon', 'gamma', 'omega', 'zeta'], effort: 'high', prLabel: 'pr-perf-run + pr-lean-cut',
    sourceMissions: ['perf-run', 'lean-cut'],
    bricks: [
      { id: 'obj-zed', role: 'objective', title: 'T obj-zed' },
      { id: 'gate-no-number-no-theory', role: 'gate', title: 'T gate-no-number-no-theory' },
      { id: 'top-fan', role: 'topology', title: 'T top-fan' },
      { id: 'evi-log', role: 'evidence', title: 'T evi-log' },
    ],
    conflictsResolved: [{ kept: 'evi-log', dropped: 'evi-old', reason: 'conflict resolved in favor of later brick "evi-log"' }],
    worldHints: [], repo: 'demo-app', walls: ['no prod', 'no money'], chars: prompt.length, maxChars: 3600, truncated: false,
    estimatedTokens: Math.ceil(prompt.length / 4), promptSha256: createHash('sha256').update(prompt).digest('hex'), antiSlopFindings: 0,
  })
})

test('composePrompt: the later brick wins a conflict declared by either side', () => {
  const out = composePrompt(catalog, { bricks: ['evi-log', 'evi-old'] })
  assert.deepEqual(out.conflictsResolved, [{ kept: 'evi-old', dropped: 'evi-log', reason: 'conflict resolved in favor of later brick "evi-old"' }])
})

test('composePrompt: bricks only, no repo, no walls', () => {
  const out = composePrompt(catalog, { bricks: ['obj-zed', 'obj-zed', 'top-fan'] })
  assert.equal(out.prompt, '# Super-Task Brief: T obj-zed\nEffort: `medium` · Domains: gamma, zeta\n\n## Objective\n- **T obj-zed** (`obj-zed`): do obj-zed.' +
    '\n\n## Execution Topology\n- **T top-fan** (`top-fan`): fan out widely.\n')
  assert.deepEqual([out.id, out.title, out.effort, out.prLabel, out.repo], ['custom', 'T obj-zed', 'medium', null, null])
  assert.equal(composePrompt(catalog, { bricks: ['top-fan'] }).title, 'Composed Super-Task')
  assert.equal(composePrompt(catalog, { bricks: ['top-fan'], goal: ' Do X ' }).title, 'Do X')
  assert.equal(composePrompt(catalog, { bricks: ['top-fan'], domain: 'My Domain!!' }).id, 'my-domain-')
  assert.equal(composePrompt(catalog, { bricks: ['top-fan'], domain: 'd'.repeat(90) }).id.length, 64)
  assert.equal(composePrompt(catalog, { bricks: ['top-fan'], effort: 'low' }).effort, 'low')
  const many = catalogOf([brick('many', 'objective', { domains: ['f', 'e', 'd', 'c', 'b', 'a'] })], [])
  assert.ok(composePrompt(many, { bricks: ['many'] }).prompt.includes('Domains: a, b, c, d, e\n'))
  const none = catalogOf([brick('none', 'objective', { domains: [] })], [])
  assert.equal(composePrompt(none, { bricks: ['none'] }).prompt.split('\n')[1], 'Effort: `medium`')
})

test('composePrompt effort is the highest mission effort, never below medium', () => {
  const efforts = (...list: Effort[]) => {
    const cat = catalogOf([brick('obj', 'objective')], list.map((effort, i) => mission(`m${i}`, ['obj'], { effort })))
    return composePrompt(cat, { missions: cat.missions.map((m) => m.id) }).effort
  }
  assert.equal(efforts('low'), 'medium')
  assert.equal(efforts('high', 'low'), 'high')
  assert.equal(efforts('low', 'high'), 'high')
  assert.equal(efforts('medium', 'low'), 'medium')
})

test('composePrompt refuses what it cannot compose, and trims to the budget', () => {
  assert.throws(() => composePrompt(catalog, {}), { message: 'compose requires at least one of --mission, --bricks, --goal, or --domain' })
  assert.throws(() => composePrompt(catalog, { goal: '  ', domain: ' ' }), /compose requires/)
  assert.throws(() => composePrompt(catalog, { missions: ['nope'] }), { message: 'unknown mission "nope"' })
  assert.throws(() => composePrompt(catalog, { bricks: ['nope'] }), { message: 'unknown brick "nope"' })
  const long = catalogOf([brick('long', 'objective', { instruction: 'word '.repeat(4000) })], [])
  for (const [asked, max] of [[1, 800], [900, 900], [99999, 12000], [undefined, 3600]] as const) {
    const out = composePrompt(long, { bricks: ['long'], maxChars: asked })
    assert.equal(out.maxChars, max)
    assert.equal(out.truncated, true)
    assert.ok(out.prompt.endsWith('\n\n[trimmed to prompt-tax budget]\n'))
    assert.ok(out.chars <= max && out.chars > max - 40, `${out.chars} of ${max}`)
    assert.ok(out.prompt.startsWith('# Super-Task Brief: T long\n'))
  }
  const fits = composePrompt(long, { bricks: ['long'], maxChars: 12000, dropBricks: ['long'] })
  assert.equal(fits.truncated, false)
  const exact = composePrompt(catalog, { bricks: ['top-fan'], maxChars: 800 })
  const padded = (length: number) => catalogOf([brick('pad', 'objective', { instruction: 'x'.repeat(length) })], [])
  const pad = padded(801 - composePrompt(padded(1), { bricks: ['pad'] }).chars)
  const full = composePrompt(pad, { bricks: ['pad'], maxChars: 800 })
  assert.deepEqual([exact.truncated, full.chars, full.truncated], [false, 800, false])
})

test('composePrompt auto-picks a strong mission, else one brick per role plus a gate and a contract', () => {
  assert.deepEqual(composePrompt(catalog, { goal: 'perf run' }).sourceMissions, ['perf-run'])
  assert.deepEqual(composePrompt(catalog, { domain: 'epsilon' }).sourceMissions, ['lean-cut'])
  const picked = composePrompt(catalog, { goal: 'fan out widely' })
  assert.deepEqual(picked.sourceMissions, [])
  assert.deepEqual(picked.bricks.map((b) => b.id), ['top-fan', 'con-auto-merge-safe-wins', 'gate-no-number-no-theory'])
  assert.deepEqual(composePrompt(catalog, { goal: 'tagword' }).bricks.map((b) => b.id), ['evi-log', 'con-auto-merge-safe-wins', 'gate-no-number-no-theory'])
  assert.deepEqual(composePrompt(catalog, { goal: 'con other' }).bricks.map((b) => b.id), ['con-other', 'gate-no-number-no-theory'])
  // Only the mission matches, and weakly (one word of its summary): it is used rather than an empty pick.
  assert.deepEqual(composePrompt(catalog, { goal: 'about' }).sourceMissions, ['lean-cut'])
})

test('composePrompt adds world hints from the spellbook script, at most three named rows', () => {
  const dir = mkDir()
  put(join(dir, 'query_spellbook.py'), [
    'import json, sys',
    'rows = [{"kind": "k1", "name": sys.argv[2], "key": " ".join(sys.argv[3:])}, {"name": "n2", "key": 2}, '
    + '{"name": "", "key": "skip"}, {"name": "n4", "key": "k4"}]',
    'print(json.dumps({"results": rows}))',
  ].join('\n'))
  const env = { SISO_WORLD_SPELLBOOK_DIR: dir }
  const out = composePrompt(catalog, { bricks: ['top-fan'], goal: 'go; now!', domain: 'beta', withWorld: true, env })
  assert.deepEqual(out.worldHints, [
    { kind: 'k1', name: 'go  now  beta', key: '--kind world_script --limit 3 --json' }, { kind: 'world_script', name: 'n2', key: '2' },
  ])
  assert.ok(out.prompt.endsWith('\n## World Spellbook Pointers\n- [k1] go  now  beta (`--kind world_script --limit 3 --json`)\n- [world_script] n2 (`2`)\n'))
  put(join(dir, 'query_spellbook.py'), 'print(\'[{"name": "a", "key": "b"}]\')')
  assert.deepEqual(composePrompt(catalog, { missions: ['perf-run'], withWorld: true, env }).worldHints, [{ kind: 'world_script', name: 'a', key: 'b' }])
  assert.deepEqual(composePrompt(catalog, { bricks: ['top-fan'], withWorld: true, env }).worldHints, [])
  assert.deepEqual(composePrompt(catalog, { bricks: ['top-fan'], goal: 'x', env }).worldHints, [])
  put(join(dir, 'query_spellbook.py'), 'raise SystemExit(1)')
  assert.deepEqual(composePrompt(catalog, { bricks: ['top-fan'], goal: 'x', withWorld: true, env }).worldHints, [])
  assert.deepEqual(composePrompt(catalog, { bricks: ['top-fan'], goal: 'x', withWorld: true, env: { SISO_WORLD_SPELLBOOK_DIR: mkDir() } }).worldHints, [])
})

test('searchPrompts scores ids, domains and text, filters by kind, domain and role, and bounds the limit', () => {
  const hits = (query: string, opts: Parameters<typeof searchPrompts>[2] = {}) => searchPrompts(catalog, query, opts).map((h) => [h.kind, h.id, h.score])
  assert.deepEqual(hits('zed'), [['brick', 'obj-zed', 5], ['mission', 'lean-cut', 1.5], ['mission', 'perf-run', 1.5]])
  assert.deepEqual(hits('BETA'), [['mission', 'perf-run', 4.5]])
  assert.deepEqual(hits('a zed'), hits('zed'))
  assert.deepEqual(hits('nothing'), [])
  assert.deepEqual(hits('', { kind: 'mission' }), [['mission', 'lean-cut', 1.5], ['mission', 'perf-run', 1.5]])
  assert.deepEqual(hits('', { domain: ' Delta ' }), [['mission', 'lean-cut', 1.5]])
  assert.deepEqual(hits('', { domain: 'beta' }), [['mission', 'perf-run', 5.5]])
  assert.deepEqual(hits('', { domain: 'zeta' }), [['brick', 'obj-zed', 5]])
  assert.deepEqual(hits('', { kind: 'brick', role: 'contract' }), [['brick', 'con-auto-merge-safe-wins', 1], ['brick', 'con-other', 1]])
  assert.equal(hits('', { limit: 0 }).length, 1)
  assert.equal(hits('').length, 9)
  const big = catalogOf(Array.from({ length: 60 }, (_, i) => brick(`b-${i}`, 'gate')), [])
  assert.equal(searchPrompts(big, '').length, 12)
  assert.equal(searchPrompts(big, '', { limit: 500 }).length, 50)
  assert.deepEqual(searchPrompts(catalog, 'perf', { kind: 'mission' }), [{
    kind: 'mission', id: 'perf-run', title: 'M perf-run', domain: 'alpha', domains: ['alpha', 'beta'], effort: 'high', source: 'here',
    summary: 'about perf-run', score: 5.5,
  }])
  assert.deepEqual(searchPrompts(catalog, 'zed', { kind: 'brick' }), [{
    kind: 'brick', id: 'obj-zed', title: 'T obj-zed', domain: 'zeta', domains: ['zeta'], role: 'objective', source: 'here', summary: 'sum obj-zed', score: 5,
  }])
  assert.equal(searchPrompts(catalogOf([brick('bare', 'gate', { domains: [] })], []), 'bare')[0]?.domain, 'general')
})

test('catalog verification distinguishes duplicate brick IDs from invalid roles', () => {
  const root = mkDir()
  const valid = brick('first', 'objective')
  const bricks = [valid, valid, { ...brick('second', 'gate'), role: 'unknown' }]
  put(join(root, 'prompts/bricks.json'), JSON.stringify({ schema: 'siso.prompt-bricks/1', bricks }))
  put(join(root, 'prompts/missions.json'), JSON.stringify({ schema: 'siso.prompt-missions/1', missions: [] }))
  const result = verifyPromptsCatalogWith(root, () => assert.fail('empty mission list'))
  assert.deepEqual(result.findings, [
    { code: 'DUPLICATE_ID', where: 'brick:first', msg: 'duplicate brick id' },
    { code: 'BAD_ROLE', where: 'brick:second', msg: 'invalid role unknown' },
  ])
})

test('planted mutations: --drop, conflict, and short-budget truncation cannot strip required gates', () => {
  // 1. Dropping a mission's required gate is refused.
  assert.throws(
    () => composePrompt(catalog, { missions: ['perf-run'], dropBricks: ['gate-no-number-no-theory'] }),
    { message: 'refusing --drop that would strip required gate "gate-no-number-no-theory"' },
  )

  // 2. A later brick declaring conflictsWith a required gate is refused.
  const hostile = catalogOf(
    [...catalog.bricks, brick('con-override-gate', 'contract', { conflictsWith: ['gate-no-number-no-theory'] })],
    [...catalog.missions],
  )
  assert.throws(
    () => composePrompt(hostile, { missions: ['perf-run'], bricks: ['con-override-gate'] }),
    { message: 'refusing conflict with "con-override-gate" that would strip required gate "gate-no-number-no-theory"' },
  )

  // 3. Tight budget trims non-gate body while preserving Hard Walls first and required gates intact.
  const paddedObj = brick('obj-big', 'objective', { instruction: 'context '.repeat(220) })
  const shortGate = brick('gate-must-hold', 'gate', { instruction: 'Verify every planted fault fails.' })
  const tightCat = catalogOf([paddedObj, shortGate], [mission('tight', ['obj-big', 'gate-must-hold'])])
  const trimmed = composePrompt(tightCat, { missions: ['tight'], walls: ['Fixed capacity only'], maxChars: 800 })
  assert.equal(trimmed.truncated, true)
  assert.ok(trimmed.chars <= 800)
  assert.ok(trimmed.prompt.indexOf('## Hard Walls') < trimmed.prompt.indexOf('## Verification & Falsifier Gate'))
  assert.ok(trimmed.prompt.includes('Fixed capacity only'))
  assert.ok(trimmed.prompt.includes('Verify every planted fault fails.'))

  // 4. Budget too small to retain required gates is refused fail-closed.
  const bigGateA = brick('gate-a', 'gate', { instruction: 'a'.repeat(390) })
  const bigGateB = brick('gate-b', 'gate', { instruction: 'b'.repeat(390) })
  const heavyGateCat = catalogOf([brick('obj-x', 'objective'), bigGateA, bigGateB], [mission('heavy', ['obj-x', 'gate-a', 'gate-b'])])
  assert.throws(
    () => composePrompt(heavyGateCat, { missions: ['heavy'], walls: ['Never skip checks'], maxChars: 800 }),
    /refusing truncation to 800 chars: would strip required gate/,
  )

  // 5. Offline composition with empty spellbook dir stays deterministic with zero world hints.
  const offlineDir = mkDir()
  const a = composePrompt(tightCat, { missions: ['tight'], withWorld: true, env: { SISO_WORLD_SPELLBOOK_DIR: offlineDir } })
  const b = composePrompt(tightCat, { missions: ['tight'], withWorld: true, env: { SISO_WORLD_SPELLBOOK_DIR: offlineDir } })
  assert.deepEqual(a.worldHints, [])
  assert.equal(a.promptSha256, b.promptSha256)
})
