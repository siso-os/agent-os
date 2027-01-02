import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { homedir, tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { ConfigError, parseConfig } from "../src/config.mjs";
import { ROLLUP_MODEL, externalRowsFrom, readLedger, sumTokens } from "../src/ledger.mjs";
import { buildReport } from "../src/report.mjs";
import { ledgerFiles, problemsIn, readStatus, sync } from "../src/sync.mjs";
import { bucket, fakeT3, success, summary } from "./fake-t3.mjs";

const BIN = fileURLToPath(new URL("../bin/token-lifetime.mjs", import.meta.url));
const NOON = (day) => Date.parse(`${day}T12:00:00Z`);
const seenAt = "2026-04-01T12:00:00.000Z";
const machine = { name: "laptop", url: "ws://127.0.0.1:3773", tokenFile: "~/.config/token-lifetime/laptop.token" };

function runCli(args, env = {}) {
  return new Promise((resolve) => {
    execFile(process.execPath, [BIN, ...args], { env: { ...process.env, ...env } }, (error, stdout, stderr) =>
      resolve({ code: error ? error.code : 0, stdout, stderr }),
    );
  });
}

function writeJsonl(file, entries) {
  const text = entries.map((entry) => (typeof entry === "string" ? entry : JSON.stringify(entry))).join("\n") + "\n";
  writeFileSync(file, text);
  return file;
}

test("externalSources config validates shape, expands paths, and enforces unique names across machines and sources", () => {
  const cfg = parseConfig(
    {
      machines: [machine],
      externalSources: [
        { name: "token-factory", path: "${DATA_DIR:-$HOME/exports}/token-factory.jsonl", provider: "token-factory" },
        { name: "client-vertex", path: "~/exports/vertex.jsonl", provider: "vertex", rollup: "Client A" },
      ],
    },
    { HOME: "/home/user" },
  );
  assert.deepEqual(cfg.externalSources, [
    { name: "token-factory", path: "/home/user/exports/token-factory.jsonl", provider: "token-factory", rollup: null },
    { name: "client-vertex", path: "/home/user/exports/vertex.jsonl", provider: "vertex", rollup: "Client A" },
  ]);

  const bad = (raw, pattern) =>
    assert.throws(() => parseConfig(raw), (error) => error instanceof ConfigError && pattern.test(error.message), JSON.stringify(raw));

  bad({ externalSources: "nope" }, /externalSources must be a list/);
  bad({ externalSources: [null] }, /externalSources\[0\] must be a JSON object/);
  bad({ externalSources: [[]] }, /externalSources\[0\] must be a JSON object/);
  bad({ externalSources: [{ path: "/tmp/a.jsonl" }] }, /externalSources\[0\]\.name must be a non-empty string/);
  bad({ externalSources: [{ name: "ext", path: "" }] }, /externalSources\[0\]\.path must be a non-empty string/);
  bad({ externalSources: [{ name: "ext", path: "/tmp/a.jsonl", provider: "" }] }, /externalSources\[0\]\.provider must be a non-empty string/);
  bad({ externalSources: [{ name: "ext", path: "/tmp/a.jsonl", rollup: "   " }] }, /externalSources\[0\]\.rollup must be a non-empty string/);
  bad({ machines: [machine], externalSources: [{ name: "laptop", path: "/tmp/a.jsonl" }] }, /externalSources\[0\]\.name "laptop" is used twice/);
  bad(
    {
      externalSources: [
        { name: "colab-gpu", path: "/tmp/a.jsonl" },
        { name: "colab-gpu", path: "/tmp/b.jsonl" },
      ],
    },
    /externalSources\[1\]\.name "colab-gpu" is used twice/,
  );

  // Tilde expands against default homedir when env is omitted.
  const defaultHome = parseConfig({ externalSources: [{ name: "cloud-run", path: "~/data/cloud-run.jsonl" }] });
  assert.equal(defaultHome.externalSources[0].path, join(homedir(), "data/cloud-run.jsonl"));
});

test("externalRowsFrom parses channel rows and total-only rows, strips extra fields, and aggregates duplicates", () => {
  const source = { name: "token-factory", path: "/exports/tf.jsonl", provider: "vertex", rollup: null };
  const content = [
    JSON.stringify({
      day: "2026-03-31",
      model: "gemini-pro",
      input: 100,
      cachedInput: 20,
      cacheWrite: 10,
      output: 30,
      reasoning: 12,
      costUsd: 0.25,
      records: 2,
      sessions: 1,
      prompt: "secret prompt must never be stored",
      apiKey: "secret-key",
    }),
    "",
    JSON.stringify({
      day: "2026-03-31",
      model: "gemini-pro",
      input: 5,
      output: 5,
      tokens: 10,
      costUsd: 0.05,
      records: 1,
      sessions: 1,
    }),
    JSON.stringify({
      day: "2026-04-01",
      provider: "colab",
      model: "qwen-coder",
      tokens: 500,
      costUsd: 0,
    }),
  ].join("\n");

  const rows = externalRowsFrom(content, source, { seenAt });
  assert.equal(rows.length, 2);

  const mar31 = rows.find((row) => row.day === "2026-03-31");
  assert.deepEqual(mar31, {
    day: "2026-03-31",
    machine: "token-factory",
    provider: "vertex",
    account: "token-factory",
    source: "ext:token-factory",
    model: "gemini-pro",
    input: 105,
    cachedInput: 20,
    cacheWrite: 10,
    output: 35,
    reasoning: 12,
    tokens: 170,
    costUsd: 0.3,
    records: 3,
    sessions: 2,
    seenAt,
  });
  assert.ok(!JSON.stringify(rows).includes("secret prompt"));
  assert.ok(!JSON.stringify(rows).includes("secret-key"));

  const apr01 = rows.find((row) => row.day === "2026-04-01");
  assert.deepEqual(apr01, {
    day: "2026-04-01",
    machine: "token-factory",
    provider: "colab",
    account: "token-factory",
    source: "ext:token-factory",
    model: "qwen-coder",
    input: 0,
    cachedInput: 0,
    cacheWrite: 0,
    output: 0,
    reasoning: 0,
    tokens: 500,
    costUsd: 0,
    records: 0,
    sessions: 0,
    seenAt,
  });
});

test("externalRowsFrom honors explicit source rollup and sourcePath rollup rules without leaking model or source names", () => {
  const explicit = externalRowsFrom(
    [
      JSON.stringify({ day: "2026-03-31", provider: "vertex", model: "gemini-flash", source: "partner-proj", account: "partner-acct", tokens: 40 }),
      JSON.stringify({ day: "2026-03-31", provider: "vertex", model: "gemini-pro", source: "partner-proj-2", tokens: 60 }),
    ].join("\n"),
    { name: "partner-export", path: "/exports/p.jsonl", provider: null, rollup: "Client A" },
    { seenAt },
  );
  assert.equal(explicit.length, 1);
  assert.deepEqual([explicit[0].machine, explicit[0].account, explicit[0].source, explicit[0].model, explicit[0].tokens], [
    "partner-export",
    "Client A",
    "Client A",
    ROLLUP_MODEL,
    100,
  ]);
  assert.ok(!JSON.stringify(explicit).includes("gemini-"));
  assert.ok(!JSON.stringify(explicit).includes("partner-proj"));

  const { rollups } = parseConfig({ rollups: [{ name: "Client B", sourcePath: "client-b" }] });
  const byRule = externalRowsFrom(
    JSON.stringify({ day: "2026-03-31", provider: "cloud-run", source: "jobs/CLIENT-B/run", model: "secret-model", tokens: 25 }),
    { name: "cloud-run-jobs", path: "/exports/cr.jsonl", provider: null, rollup: null },
    { rollups, seenAt },
  );
  assert.deepEqual([byRule[0].account, byRule[0].source, byRule[0].model, byRule[0].tokens], ["Client B", "Client B", ROLLUP_MODEL, 25]);
  assert.ok(!JSON.stringify(byRule).includes("CLIENT-B"));
  assert.ok(!JSON.stringify(byRule).includes("secret-model"));
});

test("externalRowsFrom fails closed on malformed JSON, bad UTC dates, missing fields, negative/non-integer counts, mismatched sums, and bad costs", () => {
  const source = { name: "vertex", path: "/exports/v.jsonl", provider: "vertex", rollup: null };
  const expectFail = (content, pattern, src = source) =>
    assert.throws(() => externalRowsFrom(content, src, { seenAt }), pattern, content);

  expectFail("{not json", /line 1 is not valid JSON/);
  expectFail("[]", /line 1 must be a JSON object/);
  expectFail("null", /line 1 must be a JSON object/);
  expectFail(JSON.stringify({ day: "2026-02-31", tokens: 1 }), /bad day/);
  expectFail(JSON.stringify({ day: "03/31/2026", tokens: 1 }), /bad day/);
  expectFail(JSON.stringify({ day: "2026-13-01", tokens: 1 }), /bad day/);
  expectFail(JSON.stringify({ day: "2026-03-31", tokens: 1 }), /no provider/, { ...source, provider: null });
  expectFail(JSON.stringify({ day: "2026-03-31", provider: "", tokens: 1 }), /bad provider/);
  expectFail(JSON.stringify({ day: "2026-03-31", model: "", tokens: 1 }), /bad model/);
  expectFail(JSON.stringify({ day: "2026-03-31", source: 42, tokens: 1 }), /bad source/);
  expectFail(JSON.stringify({ day: "2026-03-31", account: "   ", tokens: 1 }), /bad account/);
  expectFail(JSON.stringify({ day: "2026-03-31" }), /no token counts/);
  for (const bad of [-1, 1.5, "10", null, true, Number.MAX_SAFE_INTEGER + 1]) {
    expectFail(JSON.stringify({ day: "2026-03-31", tokens: bad }), /bad tokens/);
  }
  expectFail(JSON.stringify({ day: "2026-03-31", input: -5, output: 10 }), /bad input/);
  expectFail(JSON.stringify({ day: "2026-03-31", input: 10, output: -1 }), /bad output/);
  expectFail(JSON.stringify({ day: "2026-03-31", cachedInput: 2.2, output: 1 }), /bad cachedInput/);
  expectFail(JSON.stringify({ day: "2026-03-31", cacheWrite: "3", output: 1 }), /bad cacheWrite/);
  expectFail(JSON.stringify({ day: "2026-03-31", output: 10, reasoning: -2 }), /bad reasoning/);
  expectFail(JSON.stringify({ day: "2026-03-31", tokens: 10, records: -1 }), /bad records/);
  expectFail(JSON.stringify({ day: "2026-03-31", tokens: 10, sessions: 1.5 }), /bad sessions/);
  expectFail(JSON.stringify({ day: "2026-03-31", input: 10, output: 5, tokens: 20 }), /does not match channel sum/);
  expectFail(JSON.stringify({ day: "2026-03-31", tokens: 10, costUsd: -0.01 }), /bad costUsd/);
  expectFail(JSON.stringify({ day: "2026-03-31", tokens: 10, costUsd: "0.5" }), /bad costUsd/);
  expectFail(
    [
      JSON.stringify({ day: "2026-03-31", tokens: Number.MAX_SAFE_INTEGER }),
      JSON.stringify({ day: "2026-03-31", tokens: 1 }),
    ].join("\n"),
    /overflows safe integer/,
  );
  // A bad line after a valid line fails the whole parse.
  expectFail(
    [JSON.stringify({ day: "2026-03-31", tokens: 100 }), "{broken"].join("\n"),
    /line 2 is not valid JSON/,
  );
});

test("sync keeps T3 and external rows cleanly separated, merges external days monotonically, and reports bad external files without writing partial rows", async () => {
  const dir = mkdtempSync(join(tmpdir(), "token-lifetime-ext-sync-"));
  const tokenFile = join(dir, "t3.token");
  writeFileSync(tokenFile, "good-token\n", { mode: 0o600 });
  const tfFile = writeJsonl(join(dir, "token-factory.jsonl"), [
    { day: "2026-03-30", model: "gemini-pro", input: 200, output: 50, costUsd: 0.4 },
    { day: "2026-03-31", model: "gemini-pro", tokens: 100, costUsd: 0.1 },
  ]);
  const badFile = writeJsonl(join(dir, "bad.jsonl"), [
    { day: "2026-03-31", tokens: 999 },
    { day: "2026-04-01", tokens: -5 },
  ]);

  const server = await fakeT3({
    answer: () => success(summary([bucket("2026-03-31", "claude", "opus", "/home/u/.claude/projects", 500)])),
  });
  try {
    const cfg = parseConfig({
      ledgerDir: join(dir, "ledger"),
      t3Home: join(dir, "no-t3"),
      machines: [{ name: "laptop", url: server.url, tokenFile }],
      externalSources: [
        { name: "token-factory", path: tfFile, provider: "vertex" },
        { name: "bad-colab", path: badFile, provider: "colab" },
      ],
    });
    const files = ledgerFiles(cfg.ledgerDir);

    const first = await sync(cfg, { now: NOON("2026-03-31") });
    assert.equal(first.machines.laptop.ok, true);
    assert.equal(first.machines.laptop.tokens, 500);
    assert.equal("token-factory" in first.machines, false, "external sources stay out of status.machines");
    assert.deepEqual(first.externalSources["token-factory"], {
      ok: true,
      rows: 2,
      tokens: 350,
      sinceDay: "2026-03-30",
      untilDay: "2026-03-31",
      lastOkDay: "2026-03-31",
      belowLedger: 0,
    });
    assert.equal(first.externalSources["bad-colab"].ok, false);
    assert.equal(first.externalSources["bad-colab"].lastOkDay, null);
    assert.match(first.externalSources["bad-colab"].error, /bad tokens/);

    const rows = readLedger(files.ledger);
    assert.equal(rows.length, 3, "no partial row from bad-colab entered the ledger");
    assert.deepEqual(rows.map((r) => [r.day, r.machine, r.provider, r.source, r.tokens]), [
      ["2026-03-30", "token-factory", "vertex", "ext:token-factory", 250],
      ["2026-03-31", "laptop", "claude", "/home/u/.claude/projects", 500],
      ["2026-03-31", "token-factory", "vertex", "ext:token-factory", 100],
    ]);
    assert.equal(sumTokens(rows), 850);

    const report = buildReport(rows);
    assert.equal(report.lifetimeTokens, 850);
    assert.equal(report.byMachine.laptop.tokens, 500);
    assert.equal(report.byMachine["token-factory"].tokens, 350);
    assert.equal(report.byProvider.vertex.tokens, 350);

    const problems = problemsIn(first, { now: NOON("2026-03-31") });
    assert.equal(problems.length, 1);
    assert.match(problems[0], /^bad-colab: .*bad tokens.*\(last good day: none\)$/);

    // Next sync: token-factory shrinks 2026-03-30 (refused) and grows 2026-03-31 (accepted).
    writeJsonl(tfFile, [
      { day: "2026-03-30", model: "gemini-pro", tokens: 10 },
      { day: "2026-03-31", model: "gemini-pro", tokens: 400 },
    ]);
    const cleanCfg = parseConfig({
      ledgerDir: join(dir, "ledger"),
      t3Home: join(dir, "no-t3"),
      machines: [{ name: "laptop", url: server.url, tokenFile }],
      externalSources: [{ name: "token-factory", path: tfFile, provider: "vertex" }],
    });
    const second = await sync(cleanCfg, { now: NOON("2026-04-01") });
    assert.equal(second.ledger.keptHigher, 1);
    assert.equal(second.ledger.changedDays, 1);
    assert.equal(second.externalSources["token-factory"].belowLedger, 240);
    assert.equal(sumTokens(readLedger(files.ledger)), 1150, "laptop 500 + tf mar30 250 + tf mar31 400");
    assert.match(problemsIn(second, { now: NOON("2026-04-01") })[0], /^token-factory: external source now shows 240 less/);
  } finally {
    await server.close();
  }
});

test("omitting externalSources leaves sync status and CLI output completely unchanged", async () => {
  const dir = mkdtempSync(join(tmpdir(), "token-lifetime-no-ext-"));
  const tokenFile = join(dir, "t3.token");
  writeFileSync(tokenFile, "good-token\n", { mode: 0o600 });
  const server = await fakeT3({
    answer: () => success(summary([bucket("2026-03-31", "claude", "opus", "/home/u/.claude/projects", 100)])),
  });
  try {
    const cfg = parseConfig({
      ledgerDir: join(dir, "ledger"),
      t3Home: join(dir, "no-t3"),
      machines: [{ name: "laptop", url: server.url, tokenFile }],
    });
    const status = await sync(cfg, { now: NOON("2026-03-31") });
    assert.equal("externalSources" in status, false);
    assert.deepEqual(Object.keys(status).sort(), ["ledger", "machines", "mirrors", "syncedAt"]);
    assert.deepEqual(readStatus(ledgerFiles(cfg.ledgerDir).status), status);
    assert.deepEqual(problemsIn(status, { now: NOON("2026-03-31") }), []);
  } finally {
    await server.close();
  }
});

test("CLI supports external-only configs, dry-run, sync, report, and status", async () => {
  const dir = mkdtempSync(join(tmpdir(), "token-lifetime-ext-cli-"));
  const extFile = writeJsonl(join(dir, "colab.jsonl"), [
    { day: "2026-03-31", model: "qwen-32b", tokens: 1200, costUsd: 0.12 },
  ]);
  const configFile = join(dir, "config.json");
  writeFileSync(
    configFile,
    JSON.stringify({
      ledgerDir: join(dir, "ledger"),
      t3Home: join(dir, "no-t3"),
      machines: [],
      externalSources: [{ name: "colab-gpu", path: extFile, provider: "colab" }],
    }),
  );
  const env = { TOKEN_LIFETIME_CONFIG: configFile };

  const dry = await runCli(["sync", "--dry-run", "--json"], env);
  assert.equal(dry.code, 0, dry.stderr + dry.stdout);
  const plan = JSON.parse(dry.stdout);
  assert.equal(plan.externalSources.length, 1);
  assert.equal(plan.externalSources[0].name, "colab-gpu");
  assert.equal(plan.externalSources[0].pathExists, true);

  const synced = await runCli(["sync"], env);
  assert.equal(synced.code, 0, synced.stderr + synced.stdout);
  assert.match(synced.stdout, / colab-gpu=1\.20K ledger=1\.20K rows=1 changedDays=1 keptHigher=0 mirrors=0\/0\n$/);

  const statusRes = await runCli(["status"], env);
  assert.equal(statusRes.code, 0, statusRes.stderr + statusRes.stdout);
  assert.match(statusRes.stdout, /colab-gpu: ok, 1\.20K in 1 external rows \(2026-03-31\.\.2026-03-31\)/);

  const reportRes = await runCli(["report", "--json"], env);
  assert.equal(reportRes.code, 0, reportRes.stderr + reportRes.stdout);
  assert.equal(JSON.parse(reportRes.stdout).lifetimeTokens, 1200);

  // Corrupt the external file and ensure sync exits 1 while keeping the prior ledger intact.
  writeFileSync(extFile, "{bad-json\n");
  const failed = await runCli(["sync"], env);
  assert.equal(failed.code, 1);
  assert.match(failed.stdout, / colab-gpu=FAILED ledger=1\.20K /);
  assert.equal(readLedger(join(dir, "ledger", "daily.jsonl")).length, 1);
  assert.ok(readFileSync(join(dir, "ledger", "status.json"), "utf8").includes('"ok": false'));
});
