import { readSync } from 'node:fs';
import { jsonDepthGuard, limits, parseBoundedJson, rateWindowGuard, spendCapGuard, toolCallGuard } from './index.ts';

const USAGE = `usage: policy-cages <guard> [json]
       policy-cages <guard> < input.json

Guards:
  toolCallGuard    Validate tool name, workspace-relative paths, hosts and secret egress
  spendCapGuard    Check integer micro-unit spend against cap without floating point
  jsonDepthGuard   Check JSON byte size, nesting depth, key count and safe numbers before parse
  rateWindowGuard  Check sliding rate window using caller-supplied nowMs

Exit codes:
  0  allow
  2  refuse (policy violation)
  1  malformed input or invalid invocation`;

function stdin() {
  const bytes = Buffer.alloc(limits.maxBytes + 1);
  let size = 0;
  while (size < bytes.length) {
    const n = readSync(0, bytes, size, bytes.length - size, null);
    if (!n) break;
    size += n;
  }
  return bytes.subarray(0, size);
}

function run(argv: string[]) {
  if (argv.length === 1 && (argv[0] === '-h' || argv[0] === '--help')) {
    console.log(USAGE);
    return null;
  }
  const [guard, argument, ...extra] = argv;
  if (!guard || extra.length) throw Error();
  const raw = argument ?? stdin();
  if (guard === 'jsonDepthGuard') return jsonDepthGuard(raw);
  const integersOnly = guard === 'spendCapGuard' || guard === 'rateWindowGuard';
  const parsed = parseBoundedJson(raw, limits, integersOnly);
  if (!parsed.allow) return parsed;
  // Each guard validates its entire input shape at the boundary.
  switch (guard) {
    case 'toolCallGuard': return toolCallGuard(parsed.value as Parameters<typeof toolCallGuard>[0]);
    case 'spendCapGuard': return spendCapGuard(parsed.value as Parameters<typeof spendCapGuard>[0]);
    case 'rateWindowGuard': return rateWindowGuard(parsed.value as Parameters<typeof rateWindowGuard>[0]);
    default: throw Error();
  }
}

try {
  const result = run(process.argv.slice(2));
  if (result !== null) {
    console.log(JSON.stringify(result));
    process.exitCode = result.allow ? 0 : result.malformed ? 1 : 2;
  }
} catch {
  console.log(JSON.stringify({ allow: false, reason: 'invalid-input', malformed: true }));
  process.exitCode = 1;
}
