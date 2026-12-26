// src/prompt-os-receipts.ts — Append-only JSONL run receipts and ablation leaderboard (siso how 13).
import { appendFileSync, existsSync, mkdirSync, readFileSync } from 'node:fs'
import { dirname, join, resolve } from 'node:path'
import { RECEIPT_SCHEMA, type Outcome, type PromptsCatalog } from './prompt-os-types.ts'
import { isRecord, tryParseJson } from './parse-json.ts'

export const EVIDENCE_REF_SCHEMA = 'siso.prompt-evidence-ref/1'
const SHA256_RE = /^[0-9a-f]{64}$/i

export interface PromptEvidenceRef {
  readonly schema: typeof EVIDENCE_REF_SCHEMA
  readonly kind: string
  readonly id: string
  readonly path?: string | undefined
  readonly sha256?: string | undefined
}

export interface PromptReceipt {
  readonly schema: typeof RECEIPT_SCHEMA
  readonly timestamp: string
  readonly missionId: string | null
  readonly brickIds: readonly string[]
  readonly promptSha256: string | null
  readonly repo: string | null
  readonly outcome: Outcome
  readonly prsMerged: number
  readonly metricBefore: string | null
  readonly metricAfter: string | null
  readonly delta: string | null
  readonly baselineCompared: boolean
  readonly evidenceRef?: PromptEvidenceRef | undefined
}

export interface LeaderboardRow {
  readonly id: string
  readonly kind: 'mission' | 'brick'
  readonly title: string
  readonly runs: number
  readonly wins: number
  readonly neutral: number
  readonly fails: number
  readonly winRate: number
  readonly prsMerged: number
  readonly baselineRuns: number
  readonly status: 'proven' | 'measured' | 'untested'
  readonly latestDelta: string | null
}

function normalizeEvidenceRef(raw: unknown): PromptEvidenceRef {
  if (!isRecord(raw)) throw new Error('invalid evidenceRef: expected object')
  if (raw['schema'] !== EVIDENCE_REF_SCHEMA) throw new Error(`invalid evidenceRef schema "${String(raw['schema'])}"`)
  const kind = typeof raw['kind'] === 'string' ? raw['kind'].trim() : ''
  const id = typeof raw['id'] === 'string' ? raw['id'].trim() : ''
  if (!kind || !id) throw new Error('invalid evidenceRef: kind and id must be non-empty strings')
  const path = raw['path'] === undefined ? undefined : typeof raw['path'] === 'string' ? raw['path'].trim() : null
  if (path === null || path === '') throw new Error('invalid evidenceRef: path must be a non-empty string when provided')
  const sha = raw['sha256'] === undefined ? undefined : typeof raw['sha256'] === 'string' ? raw['sha256'].trim().toLowerCase() : null
  if (sha === null || (sha !== undefined && !SHA256_RE.test(sha))) {
    throw new Error('invalid evidenceRef: sha256 must be 64 lowercase hex characters when provided')
  }
  return {
    schema: EVIDENCE_REF_SCHEMA,
    kind,
    id,
    ...(path !== undefined ? { path } : {}),
    ...(sha !== undefined ? { sha256: sha } : {}),
  }
}

function isValidEvidenceRef(raw: unknown): boolean {
  try { normalizeEvidenceRef(raw); return true } catch { return false }
}

function receiptsLogPath(stateDir?: string, env: Record<string, string | undefined> = process.env): string {
  const dir = resolve(stateDir ?? env['SISO_PROMPTS_STATE_DIR'] ?? env['SISO_SPELLS_STATE_DIR'] ?? '.siso')
  return join(dir, 'prompt-receipts.jsonl')
}

export function recordReceipt(
  input: Omit<PromptReceipt, 'schema' | 'timestamp'> & { timestamp?: string },
  opts: { stateDir?: string | undefined; env?: Record<string, string | undefined> } = {},
): PromptReceipt {
  if (!['win', 'neutral', 'fail'].includes(input.outcome)) throw new Error(`invalid outcome "${input.outcome}"`)
  const evidenceRef = input.evidenceRef === undefined || input.evidenceRef === null
    ? undefined
    : normalizeEvidenceRef(input.evidenceRef)
  const receipt: PromptReceipt = {
    schema: RECEIPT_SCHEMA,
    timestamp: input.timestamp ?? new Date().toISOString(),
    missionId: input.missionId ?? null,
    brickIds: [...input.brickIds],
    promptSha256: input.promptSha256 ?? null,
    repo: input.repo ?? null,
    outcome: input.outcome,
    prsMerged: Math.max(0, Math.trunc(input.prsMerged || 0)),
    metricBefore: input.metricBefore ?? null,
    metricAfter: input.metricAfter ?? null,
    delta: input.delta ?? null,
    baselineCompared: input.baselineCompared,
    ...(evidenceRef ? { evidenceRef } : {}),
  }
  const logFile = receiptsLogPath(opts.stateDir, opts.env)
  mkdirSync(dirname(logFile), { recursive: true })
  appendFileSync(logFile, JSON.stringify(receipt) + '\n', 'utf8')
  return receipt
}

const isPromptReceipt = (row: unknown): row is PromptReceipt =>
  isRecord(row)
  && row['schema'] === RECEIPT_SCHEMA
  && (row['evidenceRef'] === undefined || isValidEvidenceRef(row['evidenceRef']))

export function readReceipts(opts: { stateDir?: string | undefined; env?: Record<string, string | undefined> } = {}): PromptReceipt[] {
  const logFile = receiptsLogPath(opts.stateDir, opts.env)
  if (!existsSync(logFile)) return []
  const out: PromptReceipt[] = []
  for (const line of readFileSync(logFile, 'utf8').split('\n')) {
    if (!line.trim()) continue
    // A torn trailing line parses to undefined and is skipped.
    const row = tryParseJson(line)
    if (isPromptReceipt(row)) out.push(row)
  }
  return out
}

export function buildLeaderboard(
  catalog: PromptsCatalog,
  receipts: readonly PromptReceipt[],
): { missions: LeaderboardRow[]; bricks: LeaderboardRow[]; totalReceipts: number } {
  const tally = (kind: 'mission' | 'brick', id: string, title: string, rows: readonly PromptReceipt[]): LeaderboardRow => {
    const wins = rows.filter((r) => r.outcome === 'win').length
    const neutral = rows.filter((r) => r.outcome === 'neutral').length
    const fails = rows.filter((r) => r.outcome === 'fail').length
    const runs = rows.length
    const winRate = runs ? Number((wins / runs).toFixed(3)) : 0
    const prsMerged = rows.reduce((sum, r) => sum + (r.prsMerged || 0), 0)
    const baselineRuns = rows.filter((r) => r.baselineCompared).length
    const status: LeaderboardRow['status'] = baselineRuns >= 1 && wins >= 1 && winRate >= 0.5 ? 'proven' : runs > 0 ? 'measured' : 'untested'
    const latestDelta = [...rows].toReversed().find((r) => r.delta)?.delta ?? null
    return { id, kind, title, runs, wins, neutral, fails, winRate, prsMerged, baselineRuns, status, latestDelta }
  }

  const missions = catalog.missions
    .map((m) => tally('mission', m.id, m.title, receipts.filter((r) => r.missionId === m.id)))
    .toSorted((a, b) => b.wins - a.wins || b.runs - a.runs || a.id.localeCompare(b.id))
  const bricks = catalog.bricks
    .map((b) => tally('brick', b.id, b.title, receipts.filter((r) => r.brickIds.includes(b.id))))
    .toSorted((a, b) => b.wins - a.wins || b.runs - a.runs || a.id.localeCompare(b.id))
  return { missions, bricks, totalReceipts: receipts.length }
}
