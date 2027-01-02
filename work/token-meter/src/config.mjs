// The config file: which T3 Code servers to ask, where the ledger lives, what to roll up and where to copy it.
import { readFileSync } from "node:fs";
import { homedir } from "node:os";
import { join, resolve } from "node:path";

export class ConfigError extends Error {}

export function expandEnv(value, env = process.env) {
  const home = env.HOME || homedir();
  const lookup = (name) => (name === "HOME" ? home : env[name]);
  // Expand ${VAR:-default}, ${VAR}, and $VAR safely without shell execution.
  let out = String(value);
  for (let pass = 0; pass < 3; pass += 1) {
    const next = out
      .replace(/\$\{([A-Za-z_][A-Za-z0-9_]*):-([^}]*)\}/g, (_, name, fallback) => {
        const v = lookup(name);
        return v !== undefined && v !== "" ? v : fallback;
      })
      .replace(/\$\{([A-Za-z_][A-Za-z0-9_]*)\}/g, (match, name) => {
        const v = lookup(name);
        return v !== undefined ? v : match;
      })
      .replace(/\$([A-Za-z_][A-Za-z0-9_]*)/g, (match, name) => {
        const v = lookup(name);
        return v !== undefined ? v : match;
      });
    if (next === out) break;
    out = next;
  }
  return out;
}

export function expandHome(path, env = process.env) {
  const home = env.HOME || homedir();
  const expanded = expandEnv(path, env);
  if (expanded === "~") return home;
  return expanded.startsWith("~/") ? join(home, expanded.slice(2)) : resolve(expanded);
}

export function defaultConfigPath(env = process.env) {
  if (env.TOKEN_LIFETIME_CONFIG) return expandHome(env.TOKEN_LIFETIME_CONFIG, env);
  return join(env.XDG_CONFIG_HOME || join(env.HOME || homedir(), ".config"), "token-lifetime", "config.json");
}

const fail = (message) => {
  throw new ConfigError(message);
};

function text(value, field) {
  if (typeof value !== "string" || value.trim() === "") fail(`${field} must be a non-empty string`);
  return value.trim();
}

function wholeNumber(value, field, fallback, min = 1) {
  if (value === undefined) return fallback;
  if (!Number.isInteger(value) || value < min) fail(`${field} must be a whole number of at least ${min}`);
  return value;
}

function pattern(value, field) {
  if (value === undefined) return null;
  try {
    return new RegExp(text(value, field), "i");
  } catch (error) {
    return fail(`${field} is not a valid regular expression: ${error.message}`);
  }
}

function list(value, field) {
  if (value === undefined) return [];
  if (!Array.isArray(value)) fail(`${field} must be a list`);
  return value;
}

function parseMirror(mirror, field, env = process.env) {
  if (mirror?.type === "scp") {
    const rawTarget = text(mirror.target, `${field}.target`);
    const split = rawTarget.indexOf(":");
    if (split <= 0 || split === rawTarget.length - 1 || /\s/.test(rawTarget.slice(0, split))) {
      fail(`${field}.target must look like host:/folder`);
    }
    const host = rawTarget.slice(0, split);
    const remoteDir = expandEnv(rawTarget.slice(split + 1), env);
    const target = `${host}:${remoteDir}`;
    if (!/^[^:\s]+:.+/.test(target)) fail(`${field}.target must look like host:/folder`);
    return { type: "scp", target };
  }
  if (mirror?.type === "git") {
    return { type: "git", dir: expandHome(text(mirror.dir, `${field}.dir`), env), push: mirror.push !== false };
  }
  return fail(`${field}.type must be "scp" or "git"`);
}

/** Turns the parsed JSON into a checked config; every problem names its field. */
export function parseConfig(raw, env = process.env) {
  if (raw === null || typeof raw !== "object" || Array.isArray(raw)) fail("the config must be a JSON object");

  const rollups = list(raw.rollups, "rollups").map((rollup, index) => {
    const field = `rollups[${index}]`;
    const parsed = {
      name: text(rollup?.name, `${field}.name`),
      sourcePath: pattern(rollup.sourcePath, `${field}.sourcePath`),
      instanceName: pattern(rollup.instanceName, `${field}.instanceName`),
    };
    if (!parsed.sourcePath && !parsed.instanceName) fail(`${field} needs sourcePath or instanceName`);
    return parsed;
  });

  const names = new Set();
  const machines = list(raw.machines, "machines").map((machine, index) => {
    const field = `machines[${index}]`;
    const name = text(machine?.name, `${field}.name`);
    if (names.has(name)) fail(`${field}.name "${name}" is used twice`);
    names.add(name);
    const url = expandEnv(text(machine.url, `${field}.url`), env).replace(/\/+$/, "");
    if (!/^wss?:\/\/[^/\s]+$/.test(url)) fail(`${field}.url must look like ws://host:port or wss://host:port`);
    return {
      name,
      url,
      tokenFile: expandHome(text(machine.tokenFile, `${field}.tokenFile`), env),
      rollup: machine.rollup === undefined ? null : text(machine.rollup, `${field}.rollup`),
    };
  });

  const externalSources = list(raw.externalSources, "externalSources").map((entry, index) => {
    const field = `externalSources[${index}]`;
    if (entry === null || typeof entry !== "object" || Array.isArray(entry)) fail(`${field} must be a JSON object`);
    const name = text(entry.name, `${field}.name`);
    if (names.has(name)) fail(`${field}.name "${name}" is used twice`);
    names.add(name);
    return {
      name,
      path: expandHome(text(entry.path, `${field}.path`), env),
      provider: entry.provider === undefined ? null : text(entry.provider, `${field}.provider`),
      rollup: entry.rollup === undefined ? null : text(entry.rollup, `${field}.rollup`),
    };
  });

  return {
    ledgerDir: expandHome(raw.ledgerDir === undefined ? "~/.local/share/token-lifetime" : text(raw.ledgerDir, "ledgerDir"), env),
    t3Home: expandHome(raw.t3Home === undefined ? "~/.t3" : text(raw.t3Home, "t3Home"), env),
    machines,
    externalSources,
    rollups,
    mirrors: list(raw.mirrors, "mirrors").map((mirror, index) => parseMirror(mirror, `mirrors[${index}]`, env)),
    windowDays: wholeNumber(raw.windowDays, "windowDays", 14),
    catchUpDays: wholeNumber(raw.catchUpDays, "catchUpDays", 92),
    timeoutMinutes: wholeNumber(raw.timeoutMinutes, "timeoutMinutes", 20),
  };
}

export function loadConfig(path = defaultConfigPath(), env = process.env) {
  let source;
  try {
    source = readFileSync(path, "utf8");
  } catch {
    fail(`no config at ${path}; run "token-lifetime init" to write a starter`);
  }
  try {
    return parseConfig(JSON.parse(source), env);
  } catch (error) {
    if (error instanceof ConfigError) fail(`${path}: ${error.message}`);
    return fail(`${path} is not valid JSON: ${error.message}`);
  }
}
