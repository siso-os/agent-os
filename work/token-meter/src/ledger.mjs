// The ledger: one JSON line per day, machine, provider, account and model. It only grows.
import { createHash } from "node:crypto";
import { existsSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";

export { mergeLedger, sumTokens, tokensBelow } from "./merge.mjs";

export const ROLLUP_MODEL = "(rollup)";
const DAY = /^\d{4}-\d{2}-\d{2}$/;
const HOME_ENV_NAMES = new Set(["CLAUDE_CONFIG_DIR", "CODEX_HOME", "GROK_HOME"]);

const slash = (value) => value.replaceAll("\\", "/").replace(/\/+$/, "");

function instanceHomes(instance) {
  const homes = [];
  for (const key of ["homePath", "configDir", "claudeConfigDir", "codexHome"]) {
    const value = instance?.config?.[key];
    if (typeof value === "string" && value.trim()) homes.push(value.trim());
  }
  for (const entry of Array.isArray(instance?.environment) ? instance.environment : []) {
    if (HOME_ENV_NAMES.has(String(entry?.name ?? "").toUpperCase()) && typeof entry?.value === "string" && entry.value.trim()) {
      homes.push(entry.value.trim());
    }
  }
  return homes;
}

function relativeUnderHome(normalizedPath, localHome) {
  if (normalizedPath.startsWith("~/")) return normalizedPath.slice(2);
  if (localHome && normalizedPath.startsWith(`${localHome}/`)) return normalizedPath.slice(localHome.length + 1);
  const unixHome = /^\/(?:home|Users)\/[^/]+\/(.+)$/.exec(normalizedPath);
  return unixHome ? unixHome[1] : null;
}

/** "<home>/projects", "<home>/sessions", "<home>/archived_sessions" and "<home>/conversations" are named by their home folder. */
export function accountOf(sourcePath) {
  if (!sourcePath) return "unknown";
  const parts = sourcePath.replace(/\/+$/, "").split("/");
  const last = parts.at(-1);
  return (["projects", "sessions", "archived_sessions", "conversations"].includes(last) ? parts.at(-2) : last) || sourcePath;
}

/**
 * T3 files managed provider instances under providers/<driver>/<sha256(instance id)>/ and custom-home instances
 * under their configured homePath or environment directory. A rollup is a wall, so settings that cannot be read stop
 * the sync.
 */
export function profileRollups(t3Home, rollups) {
  const profiles = new Map();
  const named = rollups.filter((rollup) => rollup.instanceName);
  if (named.length === 0) return profiles;
  const file = join(t3Home, "userdata", "settings.json");
  let settings;
  try {
    settings = JSON.parse(readFileSync(file, "utf8"));
  } catch (error) {
    throw new Error(`rollup "${named[0].name}" matches by instanceName, which needs ${file}: ${error.message}`);
  }
  const localHome = slash(homedir());
  for (const [id, instance] of Object.entries(settings.providerInstances ?? {})) {
    const rollup = named.find((candidate) => candidate.instanceName.test(instance?.displayName ?? ""));
    if (!rollup) continue;
    profiles.set(createHash("sha256").update(id).digest("hex"), rollup.name);
    for (const rawHome of instanceHomes(instance)) {
      const normalized = slash(rawHome);
      if (normalized === "~" || normalized === "") continue;
      const expanded = normalized.startsWith("~/") ? `${localHome}/${normalized.slice(2)}` : normalized;
      if (expanded) profiles.set(`path:${expanded}`, rollup.name);
      const rel = relativeUnderHome(normalized, localHome);
      if (rel) profiles.set(`rel:${rel}`, rollup.name);
    }
  }
  return profiles;
}

export function rollupOf(sourcePath = "", rollups = [], profiles = new Map()) {
  const byPath = rollups.find((rollup) => rollup.sourcePath?.test(sourcePath));
  if (byPath) return byPath.name;
  const profile = /\/providers\/[^/]+\/([0-9a-f]{64})(?:\/|$)/.exec(sourcePath);
  if (profile && profiles.has(profile[1])) return profiles.get(profile[1]);
  if (!sourcePath || profiles.size === 0) return null;
  const normalized = slash(sourcePath);
  const rel = relativeUnderHome(normalized, slash(homedir()));
  for (const [key, name] of profiles) {
    if (key.startsWith("path:")) {
      const base = key.slice(5);
      if (normalized === base || normalized.startsWith(`${base}/`)) return name;
    } else if (rel && key.startsWith("rel:")) {
      const base = key.slice(4);
      if (rel === base || rel.startsWith(`${base}/`)) return name;
    }
  }
  return null;
}

function count(value, field) {
  if (!Number.isSafeInteger(value) || value < 0) throw new Error(`T3's answer has a bad ${field}: ${JSON.stringify(value)}`);
  return value;
}

function isValidUtcDay(day) {
  if (typeof day !== "string" || !DAY.test(day)) return false;
  const parsed = new Date(`${day}T00:00:00.000Z`);
  return !Number.isNaN(parsed.getTime()) && parsed.toISOString().slice(0, 10) === day;
}

function externalText(value, where, field) {
  if (typeof value !== "string" || value.trim() === "") throw new Error(`${where} has a bad ${field}: ${JSON.stringify(value)}`);
  return value.trim();
}

function externalCount(value, where, field) {
  if (!Number.isSafeInteger(value) || value < 0) throw new Error(`${where} has a bad ${field}: ${JSON.stringify(value)}`);
  return value;
}

function addSafe(left, right, where, field) {
  const total = left + right;
  if (!Number.isSafeInteger(total)) throw new Error(`${where} overflows safe integer ${field}`);
  return total;
}

/**
 * Parses daily JSONL rows from an opt-in external usage export (such as Token Factory, Colab GPU, Vertex or Cloud Run).
 * Every line is validated strictly and fails closed on malformed JSON, invalid UTC days, negative or non-integer
 * counts, bad costs, or missing required fields. Only allowlisted numeric/metadata fields are kept.
 */
export function externalRowsFrom(content, extSource, { rollups = [], profiles = new Map(), seenAt, file = extSource.path } = {}) {
  const rows = new Map();
  const lines = String(content).split("\n");
  for (const [index, rawLine] of lines.entries()) {
    if (rawLine.trim() === "") continue;
    const where = `${file} line ${index + 1}`;
    let entry;
    try {
      entry = JSON.parse(rawLine);
    } catch (error) {
      throw new Error(`${where} is not valid JSON: ${error.message}`);
    }
    if (entry === null || typeof entry !== "object" || Array.isArray(entry)) {
      throw new Error(`${where} must be a JSON object`);
    }
    if (!isValidUtcDay(entry.day)) throw new Error(`${where} has a bad day: ${JSON.stringify(entry.day)}`);

    const provider = entry.provider === undefined ? extSource.provider : externalText(entry.provider, where, "provider");
    if (!provider) throw new Error(`${where} has no provider (set it on the row or externalSources[].provider)`);

    const rawSource = entry.source === undefined ? "" : externalText(entry.source, where, "source");
    const rawAccount = entry.account === undefined ? "" : externalText(entry.account, where, "account");
    const rawModel = entry.model === undefined ? "unknown" : externalText(entry.model, where, "model");

    const rollup = extSource.rollup ?? rollupOf(rawSource, rollups, profiles);
    const source = rollup ?? (rawSource || `ext:${extSource.name}`);
    const account = rollup ?? (rawAccount || extSource.name);
    const model = rollup ? ROLLUP_MODEL : rawModel;

    const hasChannels =
      entry.input !== undefined ||
      entry.cachedInput !== undefined ||
      entry.cacheWrite !== undefined ||
      entry.output !== undefined;
    if (!hasChannels && entry.tokens === undefined) {
      throw new Error(`${where} has no token counts (provide tokens or input/cachedInput/cacheWrite/output)`);
    }

    let input = 0;
    let cachedInput = 0;
    let cacheWrite = 0;
    let output = 0;
    let tokens = 0;
    if (hasChannels) {
      input = externalCount(entry.input ?? 0, where, "input");
      cachedInput = externalCount(entry.cachedInput ?? 0, where, "cachedInput");
      cacheWrite = externalCount(entry.cacheWrite ?? 0, where, "cacheWrite");
      output = externalCount(entry.output ?? 0, where, "output");
      const channelSum = addSafe(addSafe(input, cachedInput, where, "tokens"), addSafe(cacheWrite, output, where, "tokens"), where, "tokens");
      if (entry.tokens !== undefined) {
        const declared = externalCount(entry.tokens, where, "tokens");
        if (declared !== channelSum) {
          throw new Error(`${where} tokens (${declared}) does not match channel sum (${channelSum})`);
        }
      }
      tokens = channelSum;
    } else {
      tokens = externalCount(entry.tokens, where, "tokens");
    }

    const reasoning = externalCount(entry.reasoning ?? 0, where, "reasoning");
    const records = externalCount(entry.records ?? 0, where, "records");
    const sessions = externalCount(entry.sessions ?? 0, where, "sessions");
    const costUsd = entry.costUsd === undefined ? 0 : entry.costUsd;
    if (typeof costUsd !== "number" || !Number.isFinite(costUsd) || costUsd < 0) {
      throw new Error(`${where} has a bad costUsd: ${JSON.stringify(entry.costUsd)}`);
    }

    const key = [entry.day, provider, source, model].join("\u0000");
    const row = rows.get(key) ?? {
      day: entry.day,
      machine: extSource.name,
      provider,
      account,
      source,
      model,
      input: 0,
      cachedInput: 0,
      cacheWrite: 0,
      output: 0,
      reasoning: 0,
      tokens: 0,
      costUsd: 0,
      records: 0,
      sessions: 0,
      seenAt,
    };
    row.input = addSafe(row.input, input, where, "input");
    row.cachedInput = addSafe(row.cachedInput, cachedInput, where, "cachedInput");
    row.cacheWrite = addSafe(row.cacheWrite, cacheWrite, where, "cacheWrite");
    row.output = addSafe(row.output, output, where, "output");
    row.reasoning = addSafe(row.reasoning, reasoning, where, "reasoning");
    row.tokens = addSafe(row.tokens, tokens, where, "tokens");
    row.costUsd += costUsd;
    row.records = addSafe(row.records, records, where, "records");
    row.sessions = addSafe(row.sessions, sessions, where, "sessions");
    rows.set(key, row);
  }
  return [...rows.values()];
}

export function readExternalSource(extSource, options = {}) {
  const content = readFileSync(extSource.path, "utf8");
  return externalRowsFrom(content, extSource, { ...options, file: extSource.path });
}

/**
 * T3's usage buckets for one machine as ledger rows. A rolled-up source keeps its tokens and loses everything else:
 * one row per day and provider, naming no folder and no model.
 */
export function rowsFrom(summary, machine, { rollups = [], profiles = new Map(), seenAt }) {
  if (!Array.isArray(summary?.buckets)) {
    throw new Error(`T3's answer has no usage buckets (contract version ${summary?.contractVersion ?? "unknown"})`);
  }
  const rows = new Map();
  for (const bucket of summary.buckets) {
    if (!DAY.test(bucket?.day ?? "")) throw new Error(`T3's answer has a bad day: ${JSON.stringify(bucket?.day)}`);
    for (const field of ["provider", "model"]) {
      if (typeof bucket[field] !== "string" || bucket[field] === "") throw new Error(`T3's answer has a bucket with no ${field}`);
    }
    const rollup = machine.rollup ?? rollupOf(bucket.sourcePath, rollups, profiles);
    const source = rollup ?? bucket.sourcePath ?? "unknown";
    const model = rollup ? ROLLUP_MODEL : bucket.model;
    const key = [bucket.day, bucket.provider, source, model].join("\u0000");
    const row = rows.get(key) ?? {
      day: bucket.day,
      machine: machine.name,
      provider: bucket.provider,
      account: rollup ?? accountOf(bucket.sourcePath),
      source,
      model,
      input: 0,
      cachedInput: 0,
      cacheWrite: 0,
      output: 0,
      reasoning: 0,
      tokens: 0,
      costUsd: 0,
      records: 0,
      sessions: 0,
      seenAt,
    };
    const totals = bucket.totals ?? {};
    const input = count(totals.uncachedInputTokens, "uncachedInputTokens");
    const cachedInput = count(totals.cachedInputTokens, "cachedInputTokens");
    const cacheWrite = count(totals.cacheCreationTokens, "cacheCreationTokens");
    const output = count(totals.outputTokens, "outputTokens");
    row.input += input;
    row.cachedInput += cachedInput;
    row.cacheWrite += cacheWrite;
    row.output += output;
    // Reasoning is already inside output; servers that predate the field leave it at 0.
    row.reasoning += count(totals.reasoningTokens ?? 0, "reasoningTokens");
    row.tokens += input + cachedInput + cacheWrite + output;
    row.costUsd += Number.isFinite(bucket.costUsd) && bucket.costUsd > 0 ? bucket.costUsd : 0;
    row.records += count(bucket.records ?? 0, "records");
    row.sessions += count(bucket.sessions ?? 0, "sessions");
    rows.set(key, row);
  }
  return [...rows.values()];
}

/** A line that cannot be read stops everything: a sync must never write a shorter history over a damaged one. */
export function readLedger(file) {
  if (!existsSync(file)) return [];
  const rows = [];
  for (const [index, line] of readFileSync(file, "utf8").split("\n").entries()) {
    if (line.trim() === "") continue;
    let row;
    try {
      row = JSON.parse(line);
    } catch {
      row = null;
    }
    if (!row || !DAY.test(row.day ?? "") || typeof row.machine !== "string" || !Number.isFinite(row.tokens)) {
      throw new Error(`${file} line ${index + 1} is not a ledger row; repair the file or restore it from a mirror`);
    }
    rows.push(row);
  }
  return rows;
}

export function writeLedger(file, rows) {
  writeFileSync(`${file}.tmp`, rows.map((row) => JSON.stringify(row)).join("\n") + (rows.length ? "\n" : ""));
  renameSync(`${file}.tmp`, file);
}
