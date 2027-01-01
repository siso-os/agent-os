import test from 'node:test'
import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { DatabaseSync } from 'node:sqlite'
import { openStore } from '../src/store.mjs'
import { addPrompt, listPrompts } from '../src/prompts.mjs'
import { verbs } from '../src/say.mjs'
import { call as mcpCall } from '../src/mcp.mjs'
import { buildProjection } from '../src/project.mjs'
import { appRound } from '../src/app.mjs'
import { houseRequest } from '../src/house-api.mjs'
import { picture, server } from '../src/serve.mjs'

const CLI = path.join(import.meta.dirname, '../bin/task-os.mjs')

function quayHouse(folder) {
  return {
    id: 'quay',
    name: 'Quay',
    folder,
    db: path.join(folder, 'quay.sqlite'),
    people: ['Mara'],
    goals: [
      { title: 'Anyone can book a boat in a minute', distance: 'year' },
      { title: 'Harbour lights run on solar', distance: 'ten' },
    ],
    sources: [],
    projections: [{ id: 'portal', source: 'client', prefix: 'client:' }],
    app: { all: true, localOnly: true, link: ['way-in'] },
  }
}

test('migrates a v4 WAL database cleanly to v5 and installs prompt table + indexes idempotently', (t) => {
  const folder = fs.mkdtempSync(path.join(os.tmpdir(), 'task-os-v4-to-v5-'))
  t.after(() => fs.rmSync(folder, { recursive: true, force: true }))
  const file = path.join(folder, 'quay.sqlite')

  // Seed an exact v4 database (without `prompt` table).
  const store4 = openStore(file)
  store4.db.exec('drop table if exists prompt; pragma user_version = 4;')
  store4.run("insert into work (id, title, goal, made_at) values ('T-1', 'Fix quay booking form', '1', '2026-12-20T00:00:00Z')")
  assert.equal(store4.one('pragma user_version').user_version, 4)
  store4.close()

  // Open once to migrate v4 -> v5, then reopen to verify idempotency.
  const store5 = openStore(file)
  assert.equal(store5.one('pragma user_version').user_version, 5)
  assert.equal(String(store5.one('pragma journal_mode').journal_mode).toLowerCase(), 'wal')
  assert.equal(store5.one("select count(*) n from sqlite_master where type = 'table' and name = 'prompt'").n, 1)
  const indexes = new Set(store5.all("select name from sqlite_master where type = 'index' and tbl_name = 'prompt'").map((r) => r.name))
  assert.ok(indexes.has('prompt_work'))
  assert.ok(indexes.has('prompt_goal'))
  assert.ok(indexes.has('prompt_scope_hash'))
  assert.equal(store5.one("select title from work where id = 'T-1'").title, 'Fix quay booking form')
  store5.close()

  const again = openStore(file)
  assert.equal(again.one('pragma user_version').user_version, 5)
  again.close()
})

test('addPrompt validates input, deduplicates idempotently, and listPrompts inherits goal super-prompts chronologically', () => {
  const store = openStore(':memory:')
  const t1 = verbs.add(store, { title: 'Fast boat checkout', goal: '1', by: 'Mara' })
  const t2 = verbs.add(store, { title: 'Dock weather widget', goal: '1', by: 'Mara' })
  const t3 = verbs.add(store, { title: 'Solar battery cabinet', goal: '2', by: 'Mara' })

  assert.throws(() => addPrompt(store, { body: 'no scope' }), /at least one of work or goal/i)
  assert.throws(() => addPrompt(store, { work: t1, body: '   \n  ' }), /empty/i)
  assert.throws(() => addPrompt(store, { work: t1, kind: 'bogus', body: 'hi' }), /invalid prompt kind/i)
  assert.throws(() => addPrompt(store, { work: 'T-999', body: 'hi' }), /there is no/i)

  const verbatimSuper = 'Line 1: Every boat booking MUST finish in under 60 seconds.\n\n  Line 2: Keep Mara verbatim formatting intact.'
  const g1 = addPrompt(store, {
    goal: '1',
    kind: 'super_prompt',
    who: 'Mara',
    title: 'Quay 60s booking north star',
    thread_id: 'thread-quay-100',
    transcript_path: '/var/tmp/quay/transcript-100.jsonl',
    body: verbatimSuper,
    asked_at: '2026-12-20T09:00:00Z',
  })
  assert.equal(g1.deduplicated, false)
  assert.equal(g1.body, verbatimSuper)

  // Saving the exact same body on the exact same scope returns the existing row idempotently.
  const g1Dup = addPrompt(store, { goal: '1', kind: 'super_prompt', who: 'Mara', body: verbatimSuper })
  assert.equal(g1Dup.deduplicated, true)
  assert.equal(g1Dup.id, g1.id)

  const p1 = addPrompt(store, {
    work: t1,
    kind: 'prompt',
    who: 'Mara',
    title: 'Checkout form copy',
    body: 'Ask only for boat size, date, and skipper name.',
    asked_at: '2026-12-21T10:00:00Z',
  })
  const tr1 = addPrompt(store, {
    work: t1,
    kind: 'transcript',
    who: 'Mara',
    title: 'Harbour pairing session',
    thread_id: 'thread-quay-101',
    transcript_path: '/var/tmp/quay/transcript-101.jsonl',
    body: 'Transcript summary: agreed on single-page booking.',
    asked_at: '2026-12-22T11:00:00Z',
  })
  // Sibling task under the same goal has its own prompt that must NOT bleed into T-1.
  addPrompt(store, { work: t2, kind: 'prompt', who: 'Mara', body: 'Show wind knots on dock widget.', asked_at: '2026-12-21T12:00:00Z' })
  // Unrelated goal 2 prompt.
  addPrompt(store, { goal: '2', kind: 'super_prompt', who: 'Mara', body: 'Solar panels must survive winter gales.', asked_at: '2026-12-20T08:00:00Z' })

  // Task T-1 gets goal 1 super-prompt + T-1 prompt + T-1 transcript in chronological order, and NOT T-2 or goal 2.
  const forT1 = listPrompts(store, { work: t1, includeGoal: true })
  assert.deepEqual(forT1.map((p) => p.id), [g1.id, p1.id, tr1.id])
  assert.equal(forT1[0].inherited, true)
  assert.equal(forT1[1].inherited, false)
  assert.equal(forT1[2].transcript_path, '/var/tmp/quay/transcript-101.jsonl')

  // includeGoal: false returns only task-specific prompts.
  const directOnly = listPrompts(store, { work: t1, includeGoal: false })
  assert.deepEqual(directOnly.map((p) => p.id), [p1.id, tr1.id])

  // Task T-3 inherits goal 2 only.
  const forT3 = listPrompts(store, { work: t3, includeGoal: true })
  assert.equal(forT3.length, 1)
  assert.match(forT3[0].body, /winter gales/)

  // Log entry was written.
  const logRow = store.one("select what, by from log where what = 'prompt' and work = ?", t1)
  assert.ok(logRow)
  store.close()
})

test('CLI prompt add (--text, --file, stdin), prompt list, and show render full verbatim prompts', (t) => {
  const homeDir = fs.mkdtempSync(path.join(os.tmpdir(), 'task-os-cli-prompts-'))
  t.after(() => fs.rmSync(homeDir, { recursive: true, force: true }))
  const houseDir = path.join(homeDir, 'quay')
  const env = { ...process.env, HOME: homeDir }
  const runCli = (args, opts = {}) => execFileSync(process.execPath, [CLI, ...args], { env, encoding: 'utf8', ...opts })

  runCli(['init', 'quay', houseDir])
  const houseFile = path.join(houseDir, 'house.json')
  const cfg = JSON.parse(fs.readFileSync(houseFile, 'utf8'))
  cfg.people = ['Mara']
  cfg.goals = [{ title: 'Anyone can book a boat in a minute', distance: 'year' }]
  fs.writeFileSync(houseFile, JSON.stringify(cfg, null, 2))

  runCli(['add', 'Harbour checkout speed', '--house', 'quay', '--goal', '1'])

  const promptFile = path.join(homeDir, 'super.txt')
  const longSuperPrompt = 'SUPER PROMPT HEADER\n' + 'Keep every word of Mara instructions verbatim. '.repeat(25) + '\nEND_MARKER_QUAY'
  fs.writeFileSync(promptFile, longSuperPrompt)

  const addGoalOut = runCli(['prompt', 'add', '--house', 'quay', '--goal', '1', '--kind', 'super_prompt', '--title', 'Booking super prompt', '--file', promptFile, '--json'])
  const savedGoal = JSON.parse(addGoalOut)
  assert.equal(savedGoal.kind, 'super_prompt')
  assert.equal(savedGoal.goal, '1')
  assert.equal(savedGoal.body, longSuperPrompt)

  // Add via stdin onto T-1 with thread & transcript pointer.
  const stdinBody = 'Task-specific verbatim ask from Mara via stdin.'
  const addWorkOut = runCli(['prompt', 'add', 'T-1', '--house', 'quay', '--kind', 'transcript', '--thread', 'thr-quay-42', '--transcript', '/tmp/quay-42.jsonl', '--json'], { input: stdinBody })
  const savedWork = JSON.parse(addWorkOut)
  assert.equal(savedWork.work, 'T-1')
  assert.equal(savedWork.thread_id, 'thr-quay-42')
  assert.equal(savedWork.transcript_path, '/tmp/quay-42.jsonl')

  const listJson = JSON.parse(runCli(['prompt', 'list', 'T-1', '--house', 'quay', '--json']))
  assert.equal(listJson.length, 2)

  // `task-os show T-1` prints full untruncated body including END_MARKER_QUAY and transcript path.
  const showOut = runCli(['show', 'T-1', '--house', 'quay'])
  assert.match(showOut, /Prompts & Transcripts \(2\)/)
  assert.match(showOut, /END_MARKER_QUAY/)
  assert.match(showOut, /\/tmp\/quay-42\.jsonl/)
  assert.match(showOut, /Task-specific verbatim ask from Mara via stdin\./)
})

test('MCP save_prompt, read_prompts, read_work, and take_work packet indicator work end to end', (t) => {
  const folder = fs.mkdtempSync(path.join(os.tmpdir(), 'task-os-mcp-prompts-'))
  t.after(() => fs.rmSync(folder, { recursive: true, force: true }))
  const house = quayHouse(folder)
  const store = openStore(':memory:')

  const t1 = verbs.add(store, { title: 'Automate quay mooring list', goal: '1', by: 'Mara' })
  const savedGoal = mcpCall(store, house, 'save_prompt', {
    goal: '1',
    kind: 'super_prompt',
    title: 'Quay goal constitution',
    body: 'Never lose a skipper booking request.',
  }, 'Mara')
  assert.match(savedGoal, /Saved #\d+ \(super_prompt\) on goal 1/)

  const savedTask = mcpCall(store, house, 'save_prompt', {
    work: t1,
    kind: 'transcript',
    title: 'Mooring chat',
    thread_id: 't3-quay-9',
    transcript_path: '/var/tmp/quay/mooring.jsonl',
    body: 'Full mooring transcript note from Mara.',
  }, 'Mara')
  assert.match(savedTask, /Saved #\d+ \(transcript\) on T-1/)

  const readOut = mcpCall(store, house, 'read_prompts', { work: t1 }, 'agent')
  assert.match(readOut, /Never lose a skipper booking request\./)
  assert.match(readOut, /Full mooring transcript note from Mara\./)
  assert.match(readOut, /\/var\/tmp\/quay\/mooring\.jsonl/)

  const workOut = mcpCall(store, house, 'read_work', { id: t1 }, 'agent')
  assert.match(workOut, /Prompts & Transcripts \(2\)/)
  assert.match(workOut, /Never lose a skipper booking request\./)

  const packetOut = mcpCall(store, house, 'take_work', { id: t1, who: 'agent-quay', run: 'run-quay-1' }, 'agent-quay')
  assert.match(packetOut, /Prompts & transcripts \(2\)/)
  assert.match(packetOut, /read_prompts\(work="T-1"\)/)

  store.close()
})

test('local web server exposes /api/prompts and promptCount in picture() while rejecting untrusted origins', async (t) => {
  const folder = fs.mkdtempSync(path.join(os.tmpdir(), 'task-os-serve-prompts-'))
  t.after(() => fs.rmSync(folder, { recursive: true, force: true }))
  const house = quayHouse(folder)
  const store = openStore(':memory:')
  const t1 = verbs.add(store, { title: 'Publish quay tide table', goal: '1', by: 'Mara' })
  addPrompt(store, { goal: '1', kind: 'super_prompt', who: 'Mara', title: 'Tide goal rule', body: 'Always show high and low tide in UTC.' })

  const pic = picture([{ house, store }])
  assert.equal(pic.houses[0].goals[0].promptCount, 1)
  assert.equal(pic.houses[0].work[0].promptCount, 1)

  const srv = server([house], { stores: [store] })
  await new Promise((resolve) => srv.listen(0, '127.0.0.1', resolve))
  t.after(() => { srv.close(); store.close() })
  const { port } = srv.address()
  const base = `http://127.0.0.1:${port}`

  const getRes = await fetch(`${base}/api/prompts?house=quay&work=${t1}`)
  assert.equal(getRes.status, 200)
  const getJson = await getRes.json()
  assert.equal(getJson.prompts.length, 1)
  assert.equal(getJson.prompts[0].body, 'Always show high and low tide in UTC.')

  // Cross-origin POST must be rejected (403).
  const badPost = await fetch(`${base}/api/prompts`, {
    method: 'POST',
    headers: { 'content-type': 'application/json', origin: 'https://evil.example' },
    body: JSON.stringify({ house: 'quay', work: t1, body: 'nope' }),
  })
  assert.equal(badPost.status, 403)

  // Same-origin POST saves verbatim prompt locally.
  const okPost = await fetch(`${base}/api/prompts`, {
    method: 'POST',
    headers: { 'content-type': 'application/json', origin: base },
    body: JSON.stringify({ house: 'quay', work: t1, kind: 'prompt', title: 'Extra note', body: 'Include spring tide dates.' }),
  })
  assert.equal(okPost.status, 200)
  const saved = await okPost.json()
  assert.equal(saved.work, t1)

  const getAfter = await (await fetch(`${base}/api/prompts?house=quay&work=${t1}`)).json()
  assert.equal(getAfter.prompts.length, 2)
})

test('privacy regression: saved verbatim prompts and transcripts NEVER leak into client_status, app sync, or isolated house-api', async (t) => {
  const folder = fs.mkdtempSync(path.join(os.tmpdir(), 'task-os-prompt-privacy-'))
  t.after(() => fs.rmSync(folder, { recursive: true, force: true }))
  const house = quayHouse(folder)
  const store = openStore(':memory:')

  const t1 = verbs.add(store, { title: 'Public quay berth update', goal: '1', by: 'Mara' })
  // Attach a client portal place and a verified proof so client_status actually emits this work item.
  store.run(
    "insert into place (source, ref, work, title, url, state, moved_at, asked_at, seen_at, facts) values ('client', 'client:berth-7', ?, 'Berth 7', 'https://quay.example/berth-7', 'open', '2026-12-23T10:00:00Z', '2026-12-23T09:00:00Z', '2026-12-23T10:00:00Z', '{}')",
    t1,
  )
  store.run(
    "insert into proof (work, kind, ref, by, at, ok, checked_at, says) values (?, 'url', 'https://quay.example/pr/7', 'agent', '2026-12-23T11:00:00Z', 1, '2026-12-23T11:00:00Z', 'ok')",
    t1,
  )

  const SENTINEL_BODY = 'SECRET_QUAY_SUPER_PROMPT_NEVER_EXPORT_942'
  const SENTINEL_TITLE = 'SECRET_QUAY_PROMPT_TITLE_942'
  const SENTINEL_THREAD = 'SECRET_QUAY_THREAD_942'
  const SENTINEL_PATH = '/private/quay/SECRET_TRANSCRIPT_942.jsonl'

  addPrompt(store, {
    goal: '1',
    kind: 'super_prompt',
    who: 'Mara',
    title: SENTINEL_TITLE,
    thread_id: SENTINEL_THREAD,
    transcript_path: SENTINEL_PATH,
    body: SENTINEL_BODY,
  })
  addPrompt(store, {
    work: t1,
    kind: 'transcript',
    who: 'Mara',
    title: 'SECRET_TASK_PROMPT_TITLE_942',
    thread_id: 'SECRET_TASK_THREAD_942',
    transcript_path: '/private/quay/SECRET_TASK_TRANSCRIPT_942.jsonl',
    body: 'SECRET_TASK_VERBATIM_PROMPT_942',
  })

  const leakPattern = /SECRET_QUAY_|SECRET_TASK_|SECRET_TRANSCRIPT_/

  // 1. client_status projection (direct & via MCP tool).
  const proj = buildProjection(store, house, house.projections[0], { now: Date.parse('2026-12-24T12:00:00Z') })
  assert.equal(proj.items.length, 1)
  assert.doesNotMatch(JSON.stringify(proj), leakPattern)
  const mcpClientStatus = mcpCall(store, house, 'client_status', { id: 'portal' }, 'agent')
  assert.doesNotMatch(mcpClientStatus, leakPattern)

  // 2. External app sync (`appRound` HTTP capture — verify T-1 syncs and zero prompt bytes appear on the wire).
  fs.writeFileSync(path.join(folder, 'app-key.json'), JSON.stringify({ address: 'https://host.ts.net', key: 'k', agent: 'a' }))
  const wireBodies = []
  const jsonResp = (text) => new Response(JSON.stringify({ result: { content: [{ text }] } }))
  const get = async (url, options = {}) => {
    if (url.endsWith('/mcp')) {
      wireBodies.push(options.body ?? '')
      const req = JSON.parse(options.body)
      if (req.params.name === 'look') return jsonResp('Mara, Owner (person/m)\nGoals: 0 rows. Goal (text) (table/goals)\nWork: 0 rows. Job (text) (table/work)')
      if (req.params.name === 'put_rows') {
        const rows = req.params.arguments?.rows ?? []
        return jsonResp(rows.map((r, i) => `Made row/r${i + 1} ${r.values?.Job ?? r.values?.Goal ?? ''}`).join('\n'))
      }
      if (req.params.name === 'screen') return jsonResp('Made screen/s1 at #/screens/s1\nHarbour: open')
      return jsonResp('ok')
    }
    if (url.endsWith('/api/all')) return new Response(JSON.stringify({ held: { person: [], screen: [] } }), { status: 200 })
    return new Response('{}', { status: 200, headers: { 'set-cookie': 'in=1' } })
  }
  await appRound(store, house, {
    get,
    run: async () => ({ stdout: 'https://host.ts.net/#/door/once' }),
    now: Date.parse('2026-12-24T12:00:00Z'),
    ask: async () => ({ rows: [{ id: t1, part: 'Harbour' }] }),
    think: async () => ({
      parts: [
        { name: 'Harbour', about: 'Harbour work', icon: 'Anchor' },
        { name: 'Bookings', about: 'Boat bookings', icon: 'Compass' },
      ],
    }),
  })
  const wire = wireBodies.join('\n')
  assert.match(wire, /Public quay berth update/)
  assert.doesNotMatch(wire, leakPattern)

  // 3. Isolated Agency OS house API (`/v1/house/tasks` & `/v1/house/status`).
  const [, tasksPayload] = await houseRequest({ store, house }, { method: 'GET', headers: {} }, new URL('http://127.0.0.1/v1/house/tasks'), async () => ({}))
  const [, statusPayload] = await houseRequest({ store, house }, { method: 'GET', headers: {} }, new URL('http://127.0.0.1/v1/house/status'), async () => ({}))
  assert.doesNotMatch(JSON.stringify({ tasksPayload, statusPayload }), leakPattern)

  store.close()
})
