// Runs JS hooks many times in one Node process, for parity.rs: a line of JSON { file, args, payload } in, what the hook printed out.
import fs from 'node:fs';
import { syncBuiltinESMExports } from 'node:module';
import { createInterface } from 'node:readline';
import { pathToFileURL } from 'node:url';

const lines = [];
for await (const line of createInterface({ input: process.stdin })) lines.push(JSON.parse(line));
const { readFileSync, writeSync } = fs, EXIT = Symbol('exit'), exit = process.exit;
let text = '', out = '';
fs.readFileSync = (path, ...rest) => (path === 0 ? text : readFileSync(path, ...rest));
syncBuiltinESMExports();
Object.defineProperty(process, 'stdin', { value: { async *[Symbol.asyncIterator]() { yield text; } } });
Object.defineProperty(process, 'stdout', { value: { write: (s) => { out += s; return true; } } });
for (const [n, { file, args, payload }] of lines.entries()) {
  text = JSON.stringify(payload); out = '';
  let over = false, ended = '';
  process.argv = [process.argv[0], file, ...args];
  process.exit = () => { over = true; ended = out; throw EXIT; };
  try { await import(`${pathToFileURL(file).href}?run=${n}`); } catch (e) { if (!over) { writeSync(2, `${file}: ${e?.stack}\n`); exit(1); } }
  writeSync(1, `${JSON.stringify(over ? ended : out)}\n`);
}
exit(0);
