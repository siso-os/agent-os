// Local-only verbatim owner prompts, super-prompts, and chat transcript pointers.
// Hard privacy wall: rows in `prompt` stay inside the house SQLite DB and local web/MCP/CLI surfaces.
// They are NEVER attached to `board()` rows and NEVER exported to `client_status`, `app` sync, or external APIs.
import { createHash } from 'node:crypto'

export const PROMPT_KINDS = ['prompt', 'super_prompt', 'transcript']

function resolveWorkId(store, asked) {
  const id = /^\d+$/.test(String(asked)) ? `T-${asked}` : String(asked ?? '').toUpperCase()
  const had = store.one('select id, joined from work where id = ?', id)
  if (!had) throw new Error(`There is no ${asked}`)
  return had.joined ? resolveWorkId(store, had.joined) : had.id
}

const KIND_LABELS = {
  prompt: 'Prompt',
  super_prompt: 'Super-prompt',
  transcript: 'Transcript',
}

function cleanOptional(value) {
  if (value === undefined || value === null) return null
  const text = String(value).trim()
  return text ? text : null
}

function normalizeGoal(goal) {
  if (goal === undefined || goal === null || goal === '') return null
  const text = String(goal).trim()
  return text ? text : null
}

export function promptHash(body) {
  return createHash('sha256').update(String(body), 'utf8').digest('hex')
}

/**
 * Save a verbatim prompt, super-prompt, or chat transcript pointer to a work item and/or goal.
 * Idempotent by normalized `(coalesce(work,''), coalesce(goal,''), sha256(body))`.
 */
export function addPrompt(store, {
  work = null,
  goal = null,
  kind = 'prompt',
  who = 'owner',
  title = null,
  thread_id = null,
  transcript_path = null,
  body,
  asked_at = null,
  by = null,
  now = Date.now(),
} = {}) {
  const cleanKind = String(kind ?? 'prompt').trim()
  if (!PROMPT_KINDS.includes(cleanKind)) {
    throw new Error(`Invalid prompt kind "${cleanKind}" (expected ${PROMPT_KINDS.join(', ')})`)
  }
  if (typeof body !== 'string' || !body.trim()) {
    throw new Error('Prompt body is empty')
  }
  const workId = work !== undefined && work !== null && String(work).trim() !== ''
    ? resolveWorkId(store, work)
    : null
  const goalVal = normalizeGoal(goal)
  if (!workId && !goalVal) {
    throw new Error('Prompt requires at least one of work or goal')
  }
  const cleanWho = cleanOptional(who) ?? 'owner'
  const cleanTitle = cleanOptional(title)
  const cleanThread = cleanOptional(thread_id)
  const cleanTranscript = cleanOptional(transcript_path)
  const cleanAskedAt = cleanOptional(asked_at)
  const hash = promptHash(body)
  const at = new Date(now).toISOString()
  const actor = cleanOptional(by) ?? cleanWho

  return store.inOne(() => {
    const existing = store.one(
      "select * from prompt where coalesce(work, '') = ? and coalesce(goal, '') = ? and hash = ?",
      workId ?? '',
      goalVal ?? '',
      hash,
    )
    if (existing) return { ...existing, deduplicated: true }

    const res = store.run(
      'insert into prompt (work, goal, kind, who, title, thread_id, transcript_path, body, hash, asked_at, at) values (?,?,?,?,?,?,?,?,?,?,?)',
      workId,
      goalVal,
      cleanKind,
      cleanWho,
      cleanTitle,
      cleanThread,
      cleanTranscript,
      body,
      hash,
      cleanAskedAt,
      at,
    )
    const row = store.one('select * from prompt where id = ?', Number(res.lastInsertRowid))
    const logLine = [cleanKind, cleanTitle, goalVal ? `goal ${goalVal}` : null].filter(Boolean).join(' · ')
    store.log(at, workId, 'prompt', actor, logLine)
    return { ...row, deduplicated: false }
  })
}

/**
 * List saved verbatim prompts & transcript pointers chronologically.
 * When `work` is provided and `includeGoal` is true, returns BOTH task-specific prompts
 * and goal-level prompts/transcripts inherited from the task's goal (deduped, chronological).
 */
export function listPrompts(store, { work = null, goal = null, includeGoal = true } = {}) {
  const workId = work !== undefined && work !== null && String(work).trim() !== ''
    ? resolveWorkId(store, work)
    : null
  const goalVal = normalizeGoal(goal)

  let rows
  if (workId) {
    let effectiveGoal = goalVal
    if (includeGoal && !effectiveGoal) {
      const w = store.one('select goal, said_goal from work where id = ?', workId)
      const assigned = !w?.said_goal && !w?.goal
        ? store.one('select goal_id from goal_assignment where work = ?', workId)
        : null
      effectiveGoal = normalizeGoal(w?.said_goal ?? w?.goal ?? assigned?.goal_id ?? null)
    }
    if (includeGoal && effectiveGoal) {
      rows = store.all(
        `select * from prompt
         where work = ? or (goal = ? and work is null)
         order by coalesce(asked_at, at) asc, id asc`,
        workId,
        effectiveGoal,
      )
    } else {
      rows = store.all(
        'select * from prompt where work = ? order by coalesce(asked_at, at) asc, id asc',
        workId,
      )
    }
  } else if (goalVal) {
    rows = store.all(
      'select * from prompt where goal = ? order by coalesce(asked_at, at) asc, id asc',
      goalVal,
    )
  } else {
    rows = store.all('select * from prompt order by coalesce(asked_at, at) asc, id asc')
  }

  const directHashes = new Set(rows.filter((r) => workId && r.work === workId).map((r) => r.hash))
  const seen = new Set()
  const out = []
  for (const row of rows) {
    if (seen.has(row.id)) continue
    if (workId && !row.work && directHashes.has(row.hash)) continue
    seen.add(row.id)
    out.push({
      ...row,
      inherited: Boolean(workId && !row.work && row.goal),
    })
  }
  return out
}

/** Count prompts attached directly to each work ID and each goal number (for lightweight UI badges). */
export function promptCounts(store) {
  const byWork = new Map()
  const byGoal = new Map()
  for (const row of store.all('select work, count(*) as n from prompt where work is not null group by work')) {
    byWork.set(row.work, Number(row.n))
  }
  for (const row of store.all('select goal, count(*) as n from prompt where goal is not null and work is null group by goal')) {
    byGoal.set(String(row.goal), Number(row.n))
  }
  return { byWork, byGoal }
}

/** Format full, untruncated prompts and transcript pointers for CLI `show`, `prompt list`, and MCP `read_work`/`read_prompts`. */
export function formatPrompts(prompts) {
  if (!prompts?.length) return ''
  return prompts.map((p) => {
    const label = KIND_LABELS[p.kind] ?? p.kind
    const scope = p.work
      ? (p.goal ? `${p.work}, goal ${p.goal}` : p.work)
      : `goal ${p.goal}${p.inherited ? ' (inherited)' : ''}`
    const when = (p.asked_at ?? p.at ?? '').slice(0, 19).replace('T', ' ')
    const meta = [
      `#${p.id} [${label}]`,
      p.title,
      `(${scope})`,
      `by ${p.who}`,
      when && `@ ${when}`,
    ].filter(Boolean).join(' ')
    const pointers = [
      p.thread_id && `  thread: ${p.thread_id}`,
      p.transcript_path && `  transcript: ${p.transcript_path}`,
    ].filter(Boolean)
    return [meta, ...pointers, p.body].join('\n')
  }).join('\n\n')
}

/** Concise one-line indicator for `buildPacket` so claiming agents always know verbatim prompts exist. */
export function promptPacketHint(prompts, workId) {
  if (!prompts?.length) return null
  const preview = prompts.slice(0, 3).map((p) => {
    const name = p.title || (p.transcript_path ? p.transcript_path : p.body.replace(/\s+/g, ' ').trim().slice(0, 40))
    return `${p.kind}${p.inherited ? '(goal)' : ''}: ${name}`
  }).join('; ')
  const more = prompts.length > 3 ? ` (+${prompts.length - 3} more)` : ''
  return `Prompts & transcripts (${prompts.length}): ${preview}${more} — call read_prompts(work="${workId}") for full verbatim text`
}
