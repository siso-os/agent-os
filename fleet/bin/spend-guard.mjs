#!/usr/bin/env node
// The spending cut-off for cloud test boxes (22 Dec 2026). Provider cost figures arrive hours late, so this counts box
// hours itself, from the provider's operation log: a box counts whoever made it, and time this guard was not running is counted too.
//
//   spend-guard.mjs tick     count, and past a limit delete every test box (stop any other machine); run every minute
//   spend-guard.mjs check [--for <machine's name>]    exit 0 when a new box may start; 3 when stopped, or when the last count is over 15
//                            minutes old. With a name also 3 when what is left of the day is kept for others (HOLD below).
//   spend-guard.mjs status   the counts, as JSON
//   spend-guard.mjs look     count now and say it; saves nothing and stops nothing
//   spend-guard.mjs nights <names...>   print the names classified as scheduled night boxes
//
// Every project on the billing account is counted inside the one limit (24 Dec 2026: 16 processors ran in a second project, and
// neither they nor their traffic were in the day's count). A machine there is nobody's night and nobody's check: it goes first.
//
// Machines are not all that costs. On 24 and 25 Dec 2026 Cloud Run jobs took 29.7 million core-seconds in 16 hours, about GBP 510 at list price, and
// the provider closed the account: this guard counted GBP 33 and said yes to each. Cloud Run, Cloud Build and logs are now counted too, in every project on
// the bill, and at a limit running jobs are cancelled. The provider's meter is some minutes late, so a start of many jobs can still pass the limit a little.
//
// Limits: GBP 44 in all (USD 60; operator decision, 29 Dec 2026), GBP 5 in a UTC day, and 20 March 2027 (before the credit expires). The day limit lifts at midnight UTC;
// the other two stay until a person deletes `stopped` from the state file. The answer is also written to the project's metadata
// (ci-spend), so a starter on any machine reads the same one: `check --remote`.
//
// Configure deployment-specific identifiers via environment variables (no client/project IDs are hardcoded):
//   CI_BOX_PROJECT                GCP project ID (required for tick, look, and check --remote)
//   CI_SPEND_STATE                State file path (default: $XDG_STATE_HOME/ci-boxes/spend.json)
//   CI_SPEND_CONFIG_NAME          gcloud config name (default: ci-credit-locked)
//   CI_SPEND_METER                Monitoring API base URL (default: https://monitoring.googleapis.com)
//   CI_SPEND_PRIMARY_LABEL        Human label for the primary house in messages (default: primary house)
//   CI_SPEND_NIGHT_RE             Regex matching scheduled night box names
//   CI_SPEND_CHECK_NAME           Exact name of the trunk/PR check box (default: ci-pr-1)
//   CI_SPEND_DELETE_PURPOSE_RE    Regex matching labels.purpose values safe to delete on stop
//   CI_SPEND_SECONDARY_PREFIX     Prefix for secondary-house boxes & images (default: siso-)
//   CI_SPEND_DAY_LIMIT            Optional numeric override for fire drills (day + window stop)
import { execFileSync } from 'node:child_process'
import { existsSync, mkdirSync, readFileSync, renameSync, writeFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { dirname, join } from 'node:path'
import { pathToFileURL } from 'node:url'

function envRegex(name, fallback) {
  const raw = process.env[name]
  if (!raw) return fallback
  try {
    return new RegExp(raw)
  } catch (e) {
    throw new Error(`spend-guard: invalid regex in ${name}: ${e.message}`)
  }
}

const PRIMARY_LABEL = process.env.CI_SPEND_PRIMARY_LABEL || 'primary house'
const SECONDARY_PREFIX = process.env.CI_SPEND_SECONDARY_PREFIX || 'siso-'
const SECONDARY_PREFIX_RE = new RegExp(`^${SECONDARY_PREFIX.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}`)
const NIGHT_RE = envRegex('CI_SPEND_NIGHT_RE', /^ci-proof-(practice(-(there|new\d+))?|plain|drills|app)$/)
const CHECK_NAME = process.env.CI_SPEND_CHECK_NAME || 'ci-pr-1'
const DELETE_PURPOSE_RE = envRegex('CI_SPEND_DELETE_PURPOSE_RE', /^(dev-sandbox|ci-burst|ci-box)$/)
const CONFIG_NAME = process.env.CI_SPEND_CONFIG_NAME || 'ci-credit-locked'
const CONFIGURED_PROJECT = process.env.CI_BOX_PROJECT || ''
const PROJECT = CONFIGURED_PROJECT || 'example-ci-project'

// `window` (22 Dec 18:02 UTC): GBP 22 at most for both houses in these 24 hours, so everything stops at 21. It takes the day limit's
// place while it lasts; the day limit is back at its end, and what was spent inside the window does not count towards that day's GBP 5:
// it was allowed already. Without that, 23 Dec stopped every box from 18:00 to midnight. Total cap still counts every pound.
// `days`: per-day overrides (e.g. 24 Dec and 27 Dec 2026 bumped to GBP 10 for those UTC days only).
// `total: 20` (25 Dec 2026): initial hard stop to protect prepayment until credits post.
// `total: 44` (29 Dec 2026): USD 60 at 0.74 rounded down. The day limit stays GBP 5.
export const LIMITS = {
  total: 44,
  day: 5,
  days: { '2026-12-24': 10, '2026-12-27': 10 },
  lastDay: '2027-03-20',
  window: { from: '2026-12-22T18:00:00Z', until: '2026-12-23T18:00:00Z', stop: 21 },
  // Secondary share inside `total` and `day`, which still win. Counted from `sisoFrom` for every box matching `isSiso`.
  // 2026-12-30: secondary cap lifted GBP 7.40 -> 10.00 and sisoNetMax GBP 3.43 -> 7.00; total GBP 44 and GBP 5/day stay.
  siso: 10.0,
  sisoNetMax: 7.0,
  sisoFrom: '2026-12-25T12:00:00Z',
}

export const isSiso = name => SECONDARY_PREFIX_RE.test(name || '')
const IMAGE_GB_DAY = 0.05 * 0.8 * 12 / 365 // saved image ($0.05 a GB-month), per day it exists
export const sisoNetSpent = (state, now) => sum(state.sisoNet)
  // Its traffic not read for half an hour while a secondary box was on: priced like the account's own blind hours.
  + (state.sisoNetAt && now - state.sisoNetAt > HOUR / 2 && Object.values(state.seen || {}).some(b => isSiso(b.name) && b.lastOn > state.sisoNetAt) ? BLIND_HOUR * (now - state.sisoNetAt) / HOUR : 0)
export const sisoSpent = (state, now) => sum(state.siso) + sisoNetSpent(state, now) + sum(state.sisoImage)

// A part of each day is kept so that a day's money lasts the day and releases come first (24 Dec 2026: GBP 5 was gone at 14:48, in the
// middle of a counted night). It only ever stops a machine earlier; the limits above stay the last word.
//   nights   scheduled nights, from 07:30 UTC; after 15:00 UTC it is everybody's again.
//   days     alternate end hour for one UTC date.
//   check    the trunk check box: its price for the hours the day still has, GBP 1 at most.
//   again    hysteresis margin before a stopped kind may restart, avoiding short flapping each hour.
export const HOLD = { nights: 1.5, from: '07:30', until: '15:00', days: { '2026-12-24': '21:00' }, check: 1, hour: 0.12, again: 0.2 }

/** Whose money a machine uses. A name nobody knows is `other`. */
export const kind = (name, project = PROJECT, opts = {}) => {
  const expectedProject = opts.project ?? PROJECT
  const nightRe = opts.nightRe ?? NIGHT_RE
  const checkName = opts.checkName ?? CHECK_NAME
  if (project !== expectedProject) return 'other'
  if (nightRe.test(name || '')) return 'night'
  if (name === checkName) return 'check'
  return 'other'
}

export const STALE_MS = 15 * 60_000
const HOUR = 3600_000
const DAY = 24 * HOUR

// GBP a core-hour, memory included, read from GCP's price list on 22 Dec 2026. Anything not listed is priced high on purpose.
const SPOT_T2D = { 'europe-southwest1': 0.045 / 8, 'europe-west8': 0.055 / 8, 'europe-west2': 0.173 / 8 }
// n2-highmem-4 Spot in Milan/Madrid (27 Dec 2026): GBP 0.055/hr compute (0.055 / 4 per core) + BOX_EXTRA (0.013) = GBP 0.068/hr.
const SPOT_N2_HIGHMEM = { 'europe-west8': 0.055 / 4, 'europe-southwest1': 0.055 / 4 }
// Full price for t2d, from the same list on 23 Dec 2026: $0.392/hr for 8 cores in Milan, $0.399 in Madrid (GBP 0.31), plus margin.
const FULL_T2D = { 'europe-southwest1': 0.042, 'europe-west8': 0.042 }
const SPOT_OTHER = 0.03
const FULL_PRICE = 0.06
// 0.03 until 23 Dec, which held the address too: more than twice list ($0.17/GB-month for the dearer disk, $0.0014/hr gateway).
const BOX_EXTRA = 0.013      // a 60 GB disk and the gateway's hour, an hour a box
const GB = 0.036             // traffic through NAT, both ways, a GB: read from the meter (11 GB in the first 45 min, 22 Dec)
const BLIND_HOUR = 0.8       // while that meter cannot be read, traffic is counted at this an hour, more than two busy boxes used
const STANDING_DAY = 0.25    // a day, box or no box: saved images (24 GB, $0.05/GB-month) and gateway addresses in two regions

// Non-VM usage in GBP, no free share taken off except logs: $0.000018/core-s and $0.000002/GiB-s (25 Dec 2026, at 0.80).
const RUN = { cpu: 0.0000144, memory: 0.0000016 }
const LOG_GB = 0.4           // $0.50/GB of logs after the first 50 GB/month (counted across all projects as one, so high)
const LOG_FREE = 50
const BUILD_MIN = 0.052      // a build's minute at the largest ordinary machine price (32 cores, $0.064)

export const PRICING = Object.freeze({
  SPOT_T2D,
  SPOT_N2_HIGHMEM,
  FULL_T2D,
  SPOT_OTHER,
  FULL_PRICE,
  BOX_EXTRA,
  GB,
  BLIND_HOUR,
  STANDING_DAY,
  RUN,
  LOG_GB,
  LOG_FREE,
  BUILD_MIN,
  IMAGE_GB_DAY,
})

const cores = type => { const n = Number(/-(\d+)$/.exec(type || '')?.[1]); return n > 0 ? n : 16 }
export function rate({ type, zone, spot }) {
  const region = (zone || '').replace(/-[a-z]$/, '')
  const core = /^t2d-/.test(type || '') && (spot ? SPOT_T2D : FULL_T2D)[region]
    || (spot && /^n2-highmem-/.test(type || '') && SPOT_N2_HIGHMEM[region])
    || (spot ? SPOT_OTHER : FULL_PRICE)
  return cores(type) * core + BOX_EXTRA
}

const OPENS = /^(insert|start|resume|compute\.instances\.automaticRestart)$/
const CLOSES = /^(stop|delete|suspend|compute\.instances\.(preempted|guestTerminate|hostError|terminateOnHostMaintenance))$/
const last = s => (s || '').split('/').pop()

// Every stretch a box was on: [{ id, from, to }]. `live` is the project's machines now, `seen` what earlier counts knew of each.
export function stretches(ops, live, seen, now) {
  const by = new Map()
  for (const o of ops) {
    if (!/\/instances\//.test(o.targetLink || '') || o.error) continue
    const open = OPENS.test(o.operationType), close = CLOSES.test(o.operationType)
    if (!open && !close) continue
    if (!by.has(o.targetId)) by.set(o.targetId, [])
    // A box is paid from when its start began until its stop finished; a stop still in progress is still paid.
    const at = Date.parse(open ? o.startTime || o.insertTime : o.endTime || '')
    if (Number.isFinite(at)) by.get(o.targetId).push({ at, open })
  }
  const on = new Map(live.filter(i => !['TERMINATED', 'SUSPENDED'].includes(i.status)).map(i => [i.id, i]))
  for (const [id, i] of on) if (!by.has(id)) by.set(id, [{ at: Date.parse(i.lastStartTimestamp || i.creationTimestamp), open: true }])
  const out = []
  for (const [id, marks] of by) {
    marks.sort((a, b) => a.at - b.at)
    let from = null
    for (const m of marks) {
      if (m.open) from ??= m.at
      else if (from !== null) { out.push({ id, from, to: m.at }); from = null }
    }
    // Not closed in the log: on until now if it is on, else until it was last seen on, else a full day (priced high, never missed).
    if (from !== null) out.push({ id, from, to: on.has(id) ? now : Math.max(from, seen[id]?.lastOn ?? Math.min(now, from + DAY)) })
  }
  return out
}

export function perDay(spans, seen) {
  const days = {}
  for (const { id, from, to } of spans) {
    const gbp = rate(seen[id] || {})
    for (let t = from; t < to;) {
      const day = new Date(t).toISOString().slice(0, 10), end = Math.min(to, Date.parse(day) + DAY)
      days[day] = (days[day] || 0) + gbp * (end - t) / HOUR
      t = end
    }
  }
  return days
}

const sum = o => Object.values(o || {}).reduce((a, b) => a + b, 0)
/** Everything so far: box hours, traffic, non-VM services, standing daily cost, and blind traffic hours. */
export const spent = (state, now) => sum(state.days) + sum(state.net) + sum(state.other) + STANDING_DAY * Object.keys(state.days || {}).length
  + (state.netAt && now - state.netAt > HOUR / 2 ? BLIND_HOUR * (now - state.netAt) / HOUR : 0)
const inWindow = (limits, now) => limits.window && now >= Date.parse(limits.window.from) && now < Date.parse(limits.window.until)

const onDay = (state, day) => (state.days?.[day] || 0) + (state.net?.[day] || 0) + (state.other?.[day] || 0)
/** GBP a day of what is not a machine: { day: { cpu, memory, logs, builds } } in core-seconds, GiB-seconds, GB and minutes. */
export function others(used) {
  const out = {}, month = {}
  for (const day of Object.keys(used).sort()) {
    const u = used[day], m = day.slice(0, 7), before = month[m] || 0
    month[m] = before + (u.logs || 0)
    out[day] = (u.cpu || 0) * RUN.cpu + (u.memory || 0) * RUN.memory + (u.builds || 0) * BUILD_MIN + (Math.max(0, month[m] - LOG_FREE) - Math.max(0, before - LOG_FREE)) * LOG_GB
  }
  return out
}
/** What the window already allowed of this day's money. A count that was never taken allows nothing. */
export const allowed = (state, day) => state.windowDay?.day === day ? Math.max(0, state.windowDay.to - state.windowDay.from) : 0

export function verdict(state, now, limits = LIMITS) {
  const today = new Date(now).toISOString().slice(0, 10), open = inWindow(limits, now), was = state.stopped
  if (was && (was.kind === 'day' ? was.day === today && !open : was.kind === 'window' ? open : true)) return was
  const total = Math.max(spent(state, now), state.google?.gbp || 0), day = onDay(state, today) - (open ? 0 : allowed(state, today))
  const stop = (kind, why) => ({ kind, why, day: today, at: new Date(now).toISOString() })
  if (today >= limits.lastDay) return stop('date', `it is ${today}: boxes end on ${limits.lastDay}, before the credit does`)
  if (total >= limits.total) return stop('total', `GBP ${total.toFixed(2)} spent, the limit is ${limits.total}`)
  if (open) {
    const used = total - (state.windowBase ?? 0)
    return used >= limits.window.stop ? stop('window', `GBP ${used.toFixed(2)} spent since ${limits.window.from.slice(0, 16)}Z, the limit is ${limits.window.stop} until ${limits.window.until.slice(0, 16)}Z`) : null
  }
  const most = limits.days?.[today] ?? limits.day
  if (day >= most) return stop('day', `GBP ${day.toFixed(2)} spent today, the limit is ${most} a day`)
  return null
}

/** The kinds that must stop now though the day is not over: { other: why, check: why, siso: why }. */
export function held(state, now, limits = LIMITS) {
  const day = new Date(now).toISOString().slice(0, 10), clock = new Date(now).toISOString().slice(11, 16), out = {}
  const siso = limits.siso ? sisoSpent(state, now) : 0
  const sisoNet = limits.sisoNetMax ? sisoNetSpent(state, now) : 0
  if (limits.siso && siso >= limits.siso) out.siso = `secondary house has spent GBP ${siso.toFixed(2)} of its GBP ${limits.siso.toFixed(2)} in all`
  else if (limits.sisoNetMax && sisoNet >= limits.sisoNetMax) out.siso = `secondary network/NAT has spent GBP ${sisoNet.toFixed(2)} of its GBP ${limits.sisoNetMax.toFixed(2)} cap (50% network limiter)`
  if (inWindow(limits, now)) return out
  const used = onDay(state, day) - allowed(state, day), nights = clock < (HOLD.days[day] ?? HOLD.until) ? HOLD.nights : 0
  const whole = limits.days?.[day] ?? limits.day, check = Math.min(HOLD.check, HOLD.hour * (Date.parse(day) + DAY - now) / HOUR)
  const was = state.at && new Date(state.at).toISOString().slice(0, 10) === day ? state.held || {} : {}
  for (const [k, kept, whose] of [['other', nights + check, `${PRIMARY_LABEL}'s ${nights ? 'nights and ' : ''}main check`], ['check', clock < HOLD.from ? nights : 0, `${PRIMARY_LABEL}'s nights`]]) {
    const most = whole - kept - (was[k] ? HOLD.again : 0)
    if (kept && used >= most) out[k] = `GBP ${used.toFixed(2)} spent today, and the last ${kept.toFixed(2)} of ${whole} is kept for ${whose}`
  }
  return out
}

export function count(state, ops, live, now, limits = LIMITS, net = null, used = null, sisoNet = null, sisoImageGb = 0) { // net: traffic in GB a day; used: see others(); null when unreadable
  const seen = { ...state.seen }
  for (const i of live) {
    const on = !['TERMINATED', 'SUSPENDED'].includes(i.status)
    seen[i.id] = { name: i.name, type: last(i.machineType), zone: last(i.zone), spot: i.scheduling?.provisioningModel === 'SPOT', lastOn: on ? now : seen[i.id]?.lastOn }
  }
  // The log only reaches back so far, so a day never goes down once counted.
  const spans = stretches(ops, live, seen, now), fresh = perDay(spans, seen), days = { ...state.days }
  for (const [d, v] of Object.entries(fresh)) days[d] = Math.max(days[d] || 0, v)
  days[new Date(now).toISOString().slice(0, 10)] ??= 0 // a day without a box still has its STANDING_DAY
  const next = { ...state, seen, days, at: now, net: { ...state.net }, netAt: net ? now : state.netAt ?? now, used: { ...state.used } }
  for (const [d, u] of Object.entries(used || {})) next.used[d] = Object.fromEntries(['cpu', 'memory', 'logs', 'builds'].map(k => [k, Math.max(state.used?.[d]?.[k] || 0, u[k] || 0)]))
  next.other = others(next.used)
  for (const [d, gb] of Object.entries(net || {})) next.net[d] = Math.max(next.net[d] || 0, gb * GB)
  if (inWindow(limits, now)) {
    next.windowBase = state.windowBase ?? spent(next, now)
    // The window's share of today: from midnight, or from its first count on the day it opens, to the last count inside it.
    const today = new Date(now).toISOString().slice(0, 10), to = onDay(next, today)
    const from = state.windowDay?.day === today ? state.windowDay.from : Date.parse(limits.window.from) <= Date.parse(today) ? 0 : to
    next.windowDay = { day: today, from, to }
  }
  if (limits.siso) {
    const since = Date.parse(limits.sisoFrom), mine = spans.filter(x => isSiso(seen[x.id]?.name)).map(x => ({ ...x, from: Math.max(x.from, since) })).filter(x => x.to > x.from)
    next.siso = { ...state.siso }; next.sisoNet = { ...state.sisoNet }; next.sisoImage = { ...state.sisoImage }
    const day = new Date(now).toISOString().slice(0, 10)
    if (sisoImageGb) next.sisoImage[day] = Math.max(next.sisoImage[day] || 0, sisoImageGb * IMAGE_GB_DAY)
    next.sisoNetAt = sisoNet ? now : state.sisoNetAt ?? now
    for (const [d, v] of Object.entries(perDay(mine, seen))) next.siso[d] = Math.max(next.siso[d] || 0, v)
    for (const [d, gb] of Object.entries(sisoNet || {})) if (d >= limits.sisoFrom.slice(0, 10)) next.sisoNet[d] = Math.max(next.sisoNet[d] || 0, gb * GB)
  }
  next.stopped = verdict(next, now, limits)
  next.held = held({ ...next, at: state.at, held: state.held }, now, limits)
  return next
}

// What to do to each machine once stopped: a test box is throwaway and goes; anything else is only stopped.
export const plan = (live, deletePurposeRe = DELETE_PURPOSE_RE) => live.flatMap(i => deletePurposeRe.test(i.labels?.purpose || '')
  ? [{ act: 'delete', name: i.name, zone: last(i.zone), project: i.project }]
  : ['TERMINATED', 'STOPPING', 'SUSPENDED'].includes(i.status) ? [] : [{ act: 'stop', name: i.name, zone: last(i.zone), project: i.project }])

const HELD = "today's share for this machine is used up, back at midnight UTC at the latest"
export const mayStart = (s, now, name, opts = {}) => !s?.at ? 'spending has never been counted'
  : now - s.at > STALE_MS ? `spending was last counted ${Math.round((now - s.at) / 60_000)} minutes ago`
    : s.stopped ? `${/spent today/.test(s.stopped.why) ? "today's limit is reached, back at midnight UTC; " : ''}stopped: ${s.stopped.why}`
      : name && s.deny?.[name] ? `disabled: ${s.deny[name]}`
        : isSiso(name) && s.held?.siso ? `stopped: ${s.held.siso}`
        : name !== undefined && s.held?.[kind(name, opts.project ?? PROJECT, opts)] ? `${HELD}; ${s.held[kind(name, opts.project ?? PROJECT, opts)]}` : null

// ---- the command ----
const FILE = process.env.CI_SPEND_STATE || join(process.env.XDG_STATE_HOME || join(homedir(), '.local/state'), 'ci-boxes', 'spend.json')
function requireProject() {
  if (!CONFIGURED_PROJECT) throw new Error('spend-guard: CI_BOX_PROJECT is required for tick, look, and check --remote')
  return CONFIGURED_PROJECT
}
const gcloud = (...a) => gcloudIn(requireProject(), ...a)
const gcloudIn = (project, ...a) => execFileSync('gcloud', [...a, `--project=${project}`, '--quiet'],
  { encoding: 'utf8', timeout: 180_000, maxBuffer: 64 << 20, stdio: ['ignore', 'pipe', 'pipe'],
    env: { ...process.env, CLOUDSDK_ACTIVE_CONFIG_NAME: CONFIG_NAME } })
const say = m => console.log(`[${new Date().toISOString()}] spend-guard: ${m}`)
const load = () => { try { return JSON.parse(readFileSync(FILE, 'utf8')) } catch (e) { if (e.code === 'ENOENT') return { days: {}, seen: {} }; throw e } }
const save = s => { mkdirSync(dirname(FILE), { recursive: true }); writeFileSync(`${FILE}.tmp`, JSON.stringify(s, null, 1)); renameSync(`${FILE}.tmp`, FILE) }

const words = e => String(e.stderr || e.message).trim().split('\n').filter(Boolean).pop()?.slice(0, 160)
const NO_MACHINES = /SERVICE_DISABLED|has not been used in project|API .*(is not enabled|not enabled)|accessNotConfigured/i

/** The other projects on this bill that had a machine in the operation log, asked again every ten minutes. */
function elsewhereOnBill(before, now) {
  const project = requireProject()
  const old = before.projects
  if (old?.all && now - old.at < 10 * 60_000) return old
  try {
    const account = gcloud('billing', 'projects', 'describe', project, '--format=value(billingAccountName)').trim().split('/').pop()
    const all = gcloud('billing', 'projects', 'list', `--billing-account=${account}`, '--filter=billingEnabled=true', '--format=value(projectId)').split('\n').map(x => x.trim()).filter(x => x && x !== project)
    const can = all.filter(p => { try { return gcloudIn(p, 'compute', 'operations', 'list', '--filter=targetLink~/instances/', '--limit=1', '--format=value(name)').trim() !== '' } catch (e) { return !NO_MACHINES.test(String(e.stderr || e.message)) } })
    return { at: now, can, all }
  } catch (e) { say(`the account's other projects could not be listed (${words(e)})`); return { at: old?.at ?? 0, can: old?.can ?? [], all: old?.all ?? old?.can ?? [] } }
}

const KEEP = ['id', 'name', 'zone', 'status', 'machineType', 'labels', 'scheduling', 'creationTimestamp', 'lastStartTimestamp', 'project']
/** Every machine and its log, in all projects. One that does not answer keeps the machines it had: they count on, and are stopped like the rest. */
function machines(before, now) {
  const primaryProject = requireProject()
  const since = new Date(now - 6 * DAY).toISOString(), projects = elsewhereOnBill(before, now), live = [], ops = [], elsewhere = {}
  for (const project of [primaryProject, ...projects.can]) {
    try {
      const here = JSON.parse(gcloudIn(project, 'compute', 'instances', 'list', '--format=json')).map(i => ({ ...i, project }))
      ops.push(...JSON.parse(gcloudIn(project, 'compute', 'operations', 'list', `--filter=insertTime>"${since}" AND targetLink~/instances/`, '--format=json')))
      live.push(...here)
      if (project !== primaryProject) elsewhere[project] = here.map(i => Object.fromEntries(KEEP.map(k => [k, i[k]])))
    } catch (e) {
      if (project === primaryProject) throw e
      say(`project ${project} did not answer; what ran there counts on (${words(e)})`)
      live.push(...elsewhere[project] = before.elsewhere?.[project] || [])
    }
  }
  return { live, ops, projects, elsewhere }
}

/** One number of the monitoring meter for a UTC day, up to now; 0 when there is none. */
async function meter(token, project, metric, from, now, only = '') {
  const to = Math.min(now, from + DAY)
  const q = new URLSearchParams({ filter: `metric.type="${metric}"${only}`, 'interval.startTime': new Date(from).toISOString(), 'interval.endTime': new Date(to).toISOString(),
    'aggregation.alignmentPeriod': `${Math.max(60, Math.ceil((to - from) / 1000))}s`, 'aggregation.perSeriesAligner': 'ALIGN_SUM', 'aggregation.crossSeriesReducer': 'REDUCE_SUM' })
  const res = await fetch(`${METER}/v3/projects/${project}/timeSeries?${q}`, { headers: { authorization: `Bearer ${token}` }, signal: AbortSignal.timeout(20_000) })
  if (!res.ok) throw new Error(`HTTP ${res.status} for ${project}: ${(await res.text()).slice(0, 400)}`)
  return ((await res.json()).timeSeries || []).flatMap(s => s.points.map(pt => Number(pt.value.int64Value ?? pt.value.doubleValue))).reduce((a, b) => a + b, 0)
}
const METER = process.env.CI_SPEND_METER || 'https://monitoring.googleapis.com'
const days2 = now => [1, 0].map(back => Date.parse(new Date(now - back * DAY).toISOString().slice(0, 10))), dayOf = t => new Date(t).toISOString().slice(0, 10)
const add = (o, k, v) => { o[k] = (o[k] || 0) + v }

async function traffic(token, now, projects) { // GB through the gateways a UTC day, the last two days; null when unreadable
  try {
    const days = {}
    await Promise.all(projects.flatMap(p => ['sent', 'received'].flatMap(m => days2(now).map(async from => {
      const v = await meter(token, p, `router.googleapis.com/nat/${m}_bytes_count`, from, now)
      if (v) add(days, dayOf(from), v / 1e9)
    }))))
    return days
  } catch (e) { say(`traffic could not be read (${words(e).slice(0, 120)})`); return null }
}

async function sisoTraffic(token, now, projects, ids) { // GB through the gateway of secondary-prefix machines, a UTC day; null when unreadable
  try {
    const days = {}
    if (!ids.length) return days
    await Promise.all(projects.flatMap(p => ['sent', 'received'].flatMap(m => days2(now).map(async from => {
      const v = await meter(token, p, `compute.googleapis.com/nat/${m}_bytes_count`, from, now, ` AND resource.labels.instance_id = one_of(${ids.map(i => `"${i}"`).join(',')})`)
      if (v) add(days, dayOf(from), v / 1e9)
    }))))
    return days
  } catch (e) { say(`secondary traffic could not be read (${words(e).slice(0, 120)})`); return null }
}

const USED = [['cpu', 'run.googleapis.com/container/cpu/allocation_time', 1], ['memory', 'run.googleapis.com/container/memory/allocation_time', 1], ['logs', 'logging.googleapis.com/billing/bytes_ingested', 1e9]]
/** What else was used, in every project on the bill: { used, runs, blind }. */
async function services(token, now, projects) {
  const used = {}, runs = new Set(), blind = new Set()
  const put = (day, k, v) => add(used[day] ??= {}, k, v)
  await Promise.all(projects.flatMap(p => USED.flatMap(([k, metric, unit]) => days2(now).map(async from => {
    try { const v = await meter(token, p, metric, from, now); if (v) { put(dayOf(from), k, v / unit); if (k === 'cpu') runs.add(p) } }
    catch (e) { if (!NO_MACHINES.test(e.message)) blind.add(p) }
  }))))
  for (const p of projects) try {
    for (const b of JSON.parse(gcloudIn(p, 'builds', 'list', `--filter=createTime>"${new Date(days2(now)[0]).toISOString()}"`, '--format=json(startTime,finishTime)') || '[]')) {
      const from = Date.parse(b.startTime || ''), to = Date.parse(b.finishTime || '') || now
      if (from) put(dayOf(from), 'builds', (to - from) / 60_000)
    }
  } catch (e) { if (!NO_MACHINES.test(String(e.stderr || e.message))) blind.add(p) }
  if (blind.size) say(`Cloud Run, builds or logs could not be read in ${[...blind].join(', ')}; what was counted there stays`)
  return { used, runs: [...runs], blind: [...blind] }
}

/** At a limit: every running job is cancelled. Past a permanent limit Cloud Run itself is switched off there until a person re-enables it. */
function stopRuns(project, forGood) {
  let failed = 0, apiOff = false
  try {
    const jobs = JSON.parse(gcloudIn(project, 'run', 'jobs', 'list', '--format=json') || '[]')
    const regions = [...new Set(jobs.map(j => j.metadata?.labels?.['cloud.googleapis.com/location']).filter(Boolean))]
    for (const region of regions) {
      for (const x of JSON.parse(gcloudIn(project, 'run', 'jobs', 'executions', 'list', `--region=${region}`, '--format=json') || '[]')) {
        if (x.status?.completionTime) continue
        const name = x.metadata.name, loc = x.metadata.labels?.['cloud.googleapis.com/location'] || region
        try { gcloudIn(project, 'run', 'jobs', 'executions', 'cancel', name, `--region=${loc}`, '--async'); say(`cancel ${name} in ${loc}: done`) }
        catch (e) { failed++; say(`cancel ${name}: FAILED, tried again next minute (${words(e)})`) }
      }
    }
  } catch (e) {
    if (NO_MACHINES.test(String(e.stderr || e.message))) apiOff = true
    else { failed++; say(`Cloud Run in ${project} could not be stopped, tried again next minute (${words(e)})`) }
  }
  if (forGood && !apiOff) {
    try { gcloudIn(project, 'services', 'disable', 'run.googleapis.com', '--force'); say(`Cloud Run is switched off in ${project}; a person switches it on again`) }
    catch (e) { if (!NO_MACHINES.test(String(e.stderr || e.message))) { failed++; say(`Cloud Run in ${project} could not be switched off, tried again next minute (${words(e)})`) } }
  }
  return failed
}

async function tick(only = false) { // `only`: look, and touch nothing
  const primaryProject = requireProject()
  const drill = Number(process.env.CI_SPEND_DAY_LIMIT) // fire drill override
  const limits = { ...LIMITS, ...drill && { day: drill, days: {}, window: { ...LIMITS.window, stop: drill } } }
  const before = load(), now = Date.now()
  const { live, ops, projects, elsewhere } = machines(before, now)
  const all = [primaryProject, ...projects.all]
  let token = null
  try { token = gcloud('auth', 'print-access-token').trim() } catch (e) { say(`the meter could not be asked (${words(e)})`) }
  const [net, more] = token ? await Promise.all([traffic(token, now, [primaryProject, ...projects.can]), services(token, now, all)]) : [null, null]
  const ids = [...new Set([...Object.entries(before.seen || {}).filter(([, b]) => isSiso(b.name)).map(([id]) => id), ...live.filter(i => isSiso(i.name)).map(i => i.id)])].filter(id => /^\d+$/.test(id))
  const mine = token && limits.siso ? await sisoTraffic(token, now, [primaryProject, ...projects.can], ids) : null
  let images = [] // secondary saved images cost by the day, box or no box
  try { images = JSON.parse(gcloud('compute', 'images', 'list', '--no-standard-images', `--filter=name~^${SECONDARY_PREFIX}`, '--format=json(name,archiveSizeBytes)') || '[]') } catch (e) { say(`secondary images could not be listed (${words(e)})`) }
  const imageGb = images.reduce((a, i) => a + Number(i.archiveSizeBytes || 0), 0) / 1e9
  const s = { ...count(before, ops, live, now, limits, more?.blind.length ? null : net, more?.used, mine, imageGb), projects, elsewhere, runs: more?.runs ?? before.runs ?? [] }
  if (!only) save(s)
  const word = JSON.stringify({ at: s.at, stopped: s.stopped && { why: s.stopped.why }, held: s.held, ...(s.deny ? { deny: s.deny } : {}) })
  if (!only && (!!before.stopped !== !!s.stopped || Object.keys(before.held || {}).join() !== Object.keys(s.held).join() || now - (before.told || 0) > 5 * 60_000)) {
    // Writing metadata must not abort the stop loop below if the provider is slow.
    try { gcloud('compute', 'project-info', 'add-metadata', `--metadata-from-file=ci-spend=${(writeFileSync(`${FILE}.word`, word), `${FILE}.word`)}`); save({ ...s, told: now }) }
    catch (e) { say(`the note on the project was not written, tried again next minute (${String(e.message).split('\n')[0].slice(0, 120)})`) }
  }
  const today = new Date(now).toISOString().slice(0, 10)
  const hour = live.filter(i => !['TERMINATED', 'SUSPENDED'].includes(i.status)).reduce((a, i) => a + rate(s.seen[i.id]), 0)
  say(`${inWindow(limits, now) ? `GBP ${(spent(s, now) - s.windowBase).toFixed(2)} of ${limits.window.stop} since ${limits.window.from.slice(0, 16)}Z; ` : ''}today GBP ${((s.days[today] || 0) + (s.net[today] || 0) + (s.other[today] || 0)).toFixed(2)}${s.other[today] >= 0.01 ? ` (GBP ${s.other[today].toFixed(2)} of it Cloud Run, builds and logs)` : ''}, in all GBP ${spent(s, now).toFixed(2)}; ${live.length} machine(s)${live.some(i => i.project !== primaryProject) ? ` (${live.filter(i => i.project !== primaryProject).map(i => i.name).join(', ')} in another project)` : ''}, GBP ${hour.toFixed(2)} an hour and traffic${limits.siso ? `; secondary GBP ${sisoSpent(s, now).toFixed(2)} of ${limits.siso.toFixed(2)} in all (net GBP ${sisoNetSpent(s, now).toFixed(2)} of ${limits.sisoNetMax.toFixed(2)})` : ''}${s.stopped ? `; STOPPED: ${s.stopped.why}` : Object.entries(s.held).map(([k, why]) => `; ${k} machines stopped: ${why}`).join('')}`)
  if (only) return
  // Other projects first so scheduled nights and main checks are never delayed behind them.
  const go = (s.stopped ? live : live.filter(i => s.held[kind(i.name, i.project)] || (isSiso(i.name) && (s.held.siso || i.status === 'TERMINATED')))).sort((a, b) => (a.project === primaryProject) - (b.project === primaryProject))
  let failed = 0
  if (s.stopped || s.held.other) for (const p of s.runs) failed += stopRuns(p, ['total', 'date'].includes(s.stopped?.kind))
  if (s.held.siso) for (const i of images) {
    try { gcloud('compute', 'images', 'delete', i.name); say(`delete image ${i.name}: done`) }
    catch (e) { failed++; say(`delete image ${i.name}: FAILED, tried again next minute (${words(e)})`) }
  }
  for (const p of plan(go)) {
    try { gcloudIn(p.project || primaryProject, 'compute', 'instances', p.act, p.name, `--zone=${p.zone}`); say(`${p.act} ${p.name}: done`) }
    catch (e) { failed++; say(`${p.act} ${p.name}: FAILED, tried again next minute (${String(e.stderr || e.message).trim().split('\n').pop().slice(0, 160)})`) }
  }
  if (failed) process.exitCode = 1
}

function check(remote, name) {
  let s
  try {
    if (remote || !existsSync(FILE)) {
      if (remote) requireProject()
      s = remote ? JSON.parse(JSON.parse(gcloud('compute', 'project-info', 'describe', '--format=json')).commonInstanceMetadata.items.find(i => i.key === 'ci-spend').value) : null
    } else {
      s = load()
    }
  } catch (e) {
    if (remote && !CONFIGURED_PROJECT) { console.error(e.message); process.exitCode = 2; return }
    s = null
  }
  const no = mayStart(s, Date.now(), name)
  if (no) { console.error(`spend-guard: no new box: ${no}`); process.exitCode = 3 }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const [mode, ...flags] = process.argv.slice(2), at = flags.indexOf('--for')
  try {
    if (mode === 'tick') await tick()
    else if (mode === 'look') await tick(true)
    else if (mode === 'check') check(flags.includes('--remote'), at < 0 ? undefined : flags[at + 1] || '')
    else if (mode === 'nights') console.log(flags.filter((n) => kind(n) === 'night').join('\n'))
    else if (mode === 'status') console.log(JSON.stringify(load(), null, 1))
    else { console.error('spend-guard: tick, look, check [--remote] [--for <name>], nights <names> (which of them belong to a counted night) or status'); process.exitCode = 2 }
  } catch (e) {
    console.error(e.message)
    process.exitCode = 2
  }
}
