import test from 'node:test';
import assert from 'node:assert/strict';
import { existsSync, readdirSync, readFileSync } from 'node:fs';
import { join, resolve } from 'node:path';
import { DEFAULT_HARD_TOKENS, DEFAULT_MAX_ITEMS, DEFAULT_WARN_TOKENS } from '../hooks/session-guard.mjs';

const hooksRoot = resolve(import.meta.dirname, '..');
const repoRoot = resolve(hooksRoot, '..', '..');
const budgetPath = join(import.meta.dirname, 'context-budget.json');

function readSkillFrontmatterBytes(skillsDir) {
  let total = 0;
  for (const entry of readdirSync(skillsDir, { withFileTypes: true })) {
    if (!entry.isDirectory() || entry.name.startsWith('.')) continue;
    const skillMd = join(skillsDir, entry.name, 'SKILL.md');
    if (!existsSync(skillMd)) continue;
    const text = readFileSync(skillMd, 'utf8');
    const fm = /^---\n([\s\S]*?)\n---/.exec(text)?.[1] ?? text.slice(0, 200);
    total += Buffer.byteLength(fm, 'utf8');
  }
  return total;
}

test('context-budget.json enforces tight boot-payload ceilings and matches session-guard defaults', () => {
  const budget = JSON.parse(readFileSync(budgetPath, 'utf8'));
  assert.equal(budget.schema, 'siso.context-budget/1');
  assert.equal(typeof budget.total_boot_max_bytes, 'number');
  assert.ok(budget.total_boot_max_bytes > 0 && budget.total_boot_max_bytes <= 25_000);

  for (const [key, limit] of Object.entries(budget.max_bytes)) {
    assert.ok(Number.isSafeInteger(limit) && limit > 0, `invalid max_bytes for ${key}`);
  }

  // Enforce actual repo boot docs against context-budget.json
  const agentsPath = join(repoRoot, 'AGENTS.md');
  assert.ok(existsSync(agentsPath), 'AGENTS.md must exist');
  const agentsBytes = readFileSync(agentsPath).byteLength;
  assert.ok(
    agentsBytes <= budget.max_bytes['AGENTS.md (repo boot)'],
    `AGENTS.md (${agentsBytes} B) exceeds boot budget (${budget.max_bytes['AGENTS.md (repo boot)']} B)`,
  );

  const skillsDir = join(repoRoot, 'runtime', 'skills');
  assert.ok(existsSync(skillsDir), 'runtime/skills must exist');
  const skillFrontmatterBytes = readSkillFrontmatterBytes(skillsDir);
  assert.ok(
    skillFrontmatterBytes <= budget.max_bytes['skill names and descriptions'],
    `skill frontmatter (${skillFrontmatterBytes} B) exceeds budget (${budget.max_bytes['skill names and descriptions']} B)`,
  );

  assert.ok(
    agentsBytes + skillFrontmatterBytes <= budget.total_boot_max_bytes,
    `combined repo boot payload (${agentsBytes + skillFrontmatterBytes} B) exceeds total_boot_max_bytes (${budget.total_boot_max_bytes} B)`,
  );

  // Enforce session-guard ceilings stay aligned with context-budget.json
  assert.equal(DEFAULT_MAX_ITEMS, budget.session_ceilings.thread_max_items);
  assert.equal(DEFAULT_WARN_TOKENS, budget.session_ceilings.warn_tokens);
  assert.equal(DEFAULT_HARD_TOKENS, budget.session_ceilings.hard_tokens);
});
