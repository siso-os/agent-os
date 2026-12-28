import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { LINES } from '../../../runtime/hooks/hooks/session-guard.mjs';

const HERE = dirname(fileURLToPath(import.meta.url));
const OS = resolve(HERE, '..', '..');

test('the two lines are the ones siso-session-guard draws', () => {
  const [, high, very] = readFileSync(join(OS, 'tools/control_plane/session_guard.py'), 'utf8').match(/^HIGH_CTX, VERY_HIGH_CTX = ([\d_]+), ([\d_]+)$/m);
  assert.deepEqual(LINES, [high, very].map((n) => Number(n.replaceAll('_', ''))));
});
