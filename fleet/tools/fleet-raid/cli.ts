import { closeSync, openSync, readSync } from 'node:fs';
import { parseArgs } from 'node:util';
import { generateManifest } from './manifest.ts';
import { aggregateReports, REPORT_BYTES, validateScoutReport } from './contract.ts';

const usage = `usage: agent-os fleet-raid manifest [repo] [--git] [--scratch] > REPO-MANIFEST.json
       agent-os fleet-raid validate report.json
       agent-os fleet-raid aggregate report.json ...
Use - for one report on stdin. Exit 1 holds conflicts, 2 rejects invalid input.`;

// Read at most one byte beyond the contract even for an oversized pipe or file.
function report(path: string) {
  const fd = path === '-' ? 0 : openSync(path, 'r');
  const data = Buffer.alloc(REPORT_BYTES + 1);
  let n = 0;
  try {
    while (n < data.length) {
      const count = readSync(fd, data, n, data.length - n, null);
      if (!count) break;
      n += count;
    }
  } finally {
    if (path !== '-') closeSync(fd);
  }
  if (n > REPORT_BYTES) throw Error('expected at most 2048 UTF-8 bytes');
  return new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(data.subarray(0, n));
}

function main() {
  const { positionals: [command, ...args], values } = parseArgs({
    allowPositionals: true, options: {
      git: { type: 'boolean' }, scratch: { type: 'boolean' }, help: { type: 'boolean', short: 'h' },
    },
  });
  if (values.help) return console.log(usage);
  if (command === 'manifest' && args.length <= 1) {
    console.log(JSON.stringify(generateManifest(args[0] ?? '.', values)));
    return;
  }
  if (values.git || values.scratch || !args.length || args.filter(p => p === '-').length > 1) throw Error(usage);
  if (command === 'validate' && args.length === 1) {
    console.log(JSON.stringify(validateScoutReport(report(args[0]))));
  } else if (command === 'aggregate') {
    const plan = aggregateReports(args.map(report));
    console.log(JSON.stringify(plan));
    if (plan.conflicts.length) process.exitCode = 1;
  } else throw Error(usage);
}

try {
  main();
} catch (error) {
  console.error('fleet-raid:', error instanceof Error ? error.message : 'invalid input');
  process.exitCode = 2;
}
