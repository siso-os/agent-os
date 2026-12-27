import test from 'node:test'
import assert from 'node:assert/strict'
import { intentConfidence, readChat } from '../src/read.mjs'
import { standing, LOSS_AFTER } from '../src/state.mjs'
import { openStore } from '../src/store.mjs'
import { verbs } from '../src/say.mjs'
import { joinWork } from '../src/gather.mjs'
import { call } from '../src/mcp.mjs'

const now = Date.parse('2026-12-24T12:00:00Z'), day = 864e5, EXPECTED_LOSS = { now: 3, month: 14, year: 60, ten: 180, hundred: 365 }
const ago = (n) => new Date(now - n * day).toISOString()
const base = (more = {}) => ({ distance: 'now', made_at: ago(0), asked_at: ago(0), ...more })
const place = (days = 0) => ({ state: 'left', moved_at: ago(days), facts: {} })

test('information and question intents are discarded, ideas remain triage candidates', () => {
  const typed = 'maybe build a harbour booking board one day'
  assert.equal(intentConfidence({ intent: 'information', quote: typed, title: 'status' }, typed).keep, false)
  assert.equal(intentConfidence({ intent: 'question', quote: typed, title: 'question' }, typed).keep, false)
  const idea = intentConfidence({ intent: 'idea', kind: 'idea', quote: 'maybe build a harbour booking board one day', title: 'Booking board idea' }, typed)
  assert.equal(idea.keep, true)
  assert.match(idea.reason, /idea/i)
  assert.equal(standing(base({ kind: 'idea', asked_at: ago(40) }), [place(40)], { now, lossAfter: {} }).state, 'triage')
})

test('confidence bands keep low-confidence asks in triage and age strong actions by distance', () => {
  const typed = 'please sort the harbour list by price this week'
  const low = intentConfidence({ quote: 'harbour list by price', title: 'list' }, 'harbour list by price')
  assert.ok(low.confidence >= 0.5 && low.confidence < 0.8)
  assert.equal(standing(base({ triage_confidence: low.confidence, triage_reason: low.reason, asked_at: ago(30) }), [place(30)], { now, lossAfter: {} }).state, 'triage')
  for (const [distance, days] of Object.entries(EXPECTED_LOSS)) {
    const work = base({ distance, asked_at: ago(days), made_at: ago(days) })
    assert.equal(standing(work, [place(days)], { now, lossAfter: {} }).state, 'lost', distance)
    assert.equal(standing({ ...work, asked_at: ago(days - 0.01), made_at: ago(days - 0.01) }, [place(days - 0.01)], { now, lossAfter: {} }).state, 'new', distance)
  }
})

test('a failed source freezes loss aging', () => {
  const work = base({ asked_at: ago(100), made_at: ago(100) })
  assert.equal(standing(work, [place(100)], { now, lossAfter: {}, completeSources: false }).state, 'triage')
  assert.match(standing(work, [place(100)], { now, lossAfter: {}, completeSources: false }).why, /source/i)
})

test('readChat filters information and keeps deterministic intent confidence without an LLM call', async () => {
  const store = openStore(':memory:')
  const chat = { ref: 'chat-1', title: 'Harbour asks', turns: () => [{ at: '2026-12-24 10:00Z', said: 'please sort the harbour list by price this week', answer: 'not yet' }] }
  let calls = 0
  const got = await readChat(store, { people: ['Mara'], goals: [] }, async () => { calls++; return { about: 'work', left: [
    { title: 'A status update', quote: 'please sort the harbour list by price this week', intent: 'information' },
    { title: 'A real action', quote: 'please sort the harbour list by price this week', intent: 'action', left: 'sorting' },
  ] } }, chat, now)
  assert.equal(calls, 1); assert.equal(got.left.length, 1); assert.equal(got.left[0].triage_confidence, 1)
  const cached = await readChat(store, { people: ['Mara'], goals: [] }, async () => { throw new Error('cache miss') }, chat, now + 1)
  assert.equal(cached.fresh, false)
  store.close()
})

test('later wakes after said_until and triage verbs cover each action', () => {
  const store = openStore(':memory:'), at = now
  const id = verbs.add(store, { title: 'Sort harbour list', now: at })
  verbs.later(store, { id, until: new Date(at + day).toISOString(), by: 'Mara', now: at })
  assert.equal(standing(store.one('select * from work where id = ?', id), [place(0)], { now: at + 12 * 3600000, lossAfter: {} }).state, 'later')
  assert.notEqual(standing(store.one('select * from work where id = ?', id), [place(0)], { now: at + day, lossAfter: {} }).state, 'later')
  verbs.triage(store, { id, action: 'accept', by: 'Mara', now: at })
  verbs.triage(store, { id, action: 'distance', distance: 'year', by: 'Mara', now: at })
  assert.equal(store.one('select said_distance from work where id = ?', id).said_distance, 'year')
  verbs.triage(store, { id, action: 'drop', why: 'no longer needed', by: 'Mara', now: at })
  assert.equal(store.one('select said_state from work where id = ?', id).said_state, 'dropped')
  const id2 = verbs.add(store, { title: 'Merge harbour list', now: at }), id3 = verbs.add(store, { title: 'Target harbour list', now: at })
  verbs.triage(store, { id: id2, action: 'merge', into: id3, by: 'Mara', now: at }); assert.equal(store.one('select joined from work where id = ?', id2).joined, id3)
  const id4 = verbs.add(store, { title: 'Finish harbour list', now: at }); verbs.triage(store, { id: id4, action: 'done', proof: 'https://harbour.example/done', by: 'Mara', person: false, now: at }); assert.equal(store.one('select said_state from work where id = ?', id4).said_state, 'done')
  store.close()
})

test('active claim blocks merge/joinWork until released, and merge preserves proofs and folded lineage in read_work', () => {
  const store = openStore(':memory:'), at = now, house = { name: 'Quay', people: ['Mara'], goals: [] }
  const parent = verbs.add(store, { title: 'Harbour streaming umbrella', now: at })
  const child = verbs.add(store, { title: 'Fix quay relay stall', about: 'Keep stream steady', now: at })
  store.run('update work set quote = ?, left_over = ? where id = ?', 'Make sure the quay relay never stalls mid-show', 'Add stall metric', child)
  store.run(
    "insert into proof (work, kind, ref, by, at, ok, checked_at, says) values (?, 'pr', 'quay/app!42', 'ci', ?, 1, ?, 'Merged PR quay/app!42')",
    child, new Date(at).toISOString(), new Date(at).toISOString(),
  )
  store.run('update work set proof = ? where id = ?', 'quay/app!42', child)

  const claim = verbs.claim(store, { id: child, who: 'builder-1', run: 'run-secret-99', by: 'builder-1', now: at })
  assert.throws(() => verbs.triage(store, { id: child, action: 'merge', into: parent, by: 'Mara', now: at }), /actively held by builder-1/)
  assert.equal(joinWork(store, child, parent, new Date(at).toISOString(), 'reader'), false)
  assert.equal(store.one('select joined from work where id = ?', child).joined, null)

  verbs.release(store, { id: child, token: claim.token, run: 'run-secret-99', by: 'builder-1', now: at + 1000 })
  assert.equal(verbs.triage(store, { id: child, action: 'merge', into: parent, by: 'Mara', now: at + 2000 }), parent)
  assert.equal(store.one('select joined from work where id = ?', child).joined, parent)

  const parentProof = store.one('select ref, ok from proof where work = ? and ref = ?', parent, 'quay/app!42')
  assert.equal(parentProof?.ok, 1)
  assert.equal(store.one('select proof from work where id = ?', parent).proof, 'quay/app!42')

  const text = call(store, house, 'read_work', { id: parent }, 'agent', { now: at + 3000 })
  assert.match(text, /Folded children \(1\):/)
  assert.match(text, /Fix quay relay stall/)
  assert.match(text, /Make sure the quay relay never stalls mid-show/)
  assert.match(text, /missing: Add stall metric/)
  assert.match(text, /proof: quay\/app!42/)
  assert.doesNotMatch(text, /run-secret-99/)
  store.close()
})
