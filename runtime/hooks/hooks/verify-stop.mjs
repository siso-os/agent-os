#!/usr/bin/env node
import { existsSync, readFileSync } from 'node:fs';
import { readJsonLinesReverse, readPayload, writeJsonAtomic } from './lib/common.mjs';
import { recordOutcomeReceipt } from './lib/outcome-receipt.mjs';
import { analyzeShellCommand, commandFrom, gitDirtyCodeState, isCodeMutationPayload, isMutationTool, isShellTool, responseSucceeded, responseText, verificationStatePath } from './lib/verification.mjs';

const client = process.argv.includes('--client');
if (client) process.env.SISO_OUTCOMES_DISABLE = '1';
const startedAt = Date.now();
const payload = await readPayload();
if (!payload || payload.stop_hook_active || typeof payload.transcript_path !== 'string') process.exit(0);

let persisted = null;
const statePath = verificationStatePath(payload);
try {
  if (!client && existsSync(statePath)) persisted = JSON.parse(readFileSync(statePath, 'utf8'));
} catch {
  // Fall back to transcript inspection when state is unavailable.
}

const gitState = gitDirtyCodeState(payload.cwd, persisted?.verified_git_head ?? null);
const GIT_COMMIT_RE = /\bgit\s+(?:-[^\n;&|]*\s+)*commit\b/;

let finalText = '';
let boundary = persisted?.verified_after_mutation ? 'verified' : (persisted?.mutation_observed ? 'mutation' : null);
const successfulResults = new Map();
let sawCommitAfter = false;

for (const event of boundary ? [] : readJsonLinesReverse(payload.transcript_path)) {
  const content = event.message?.content || event.content;
  const blocks = Array.isArray(content) ? content : [];
  const record = event.response_item?.payload || event.payload;
  if (client && record?.type === 'function_call') {
    blocks.push({ ...record, type: 'custom_tool_call', input: record.arguments });
  }
  if (client && record?.type === 'function_call_output' && !/Process exited with code [1-9]/i.test(record.output)) {
    blocks.push({ ...record, type: 'custom_tool_call_output' });
  }
  if (record?.type === 'custom_tool_call' || record?.custom_tool_call) blocks.push(record.custom_tool_call || record);
  if (record?.type === 'custom_tool_call_output' || record?.custom_tool_call_output) blocks.push(record.custom_tool_call_output || record);
  for (const block of blocks) {
    if (block?.type === 'tool_result' && !block.is_error && block.tool_use_id) {
      successfulResults.set(block.tool_use_id, responseText(block.content));
    }
    if (block?.type === 'custom_tool_call_output' && responseSucceeded(block.output) && block.call_id) {
      successfulResults.set(block.call_id, responseText(block.output));
    }
    if (block?.type === 'tool_use' || block?.type === 'custom_tool_call') {
      const name = block.name;
      const command = commandFrom(block.input);
      const id = block.id || block.call_id;
      if (isShellTool(name)) {
        const hasSuccess = successfulResults.has(id);
        const analysis = analyzeShellCommand(command, hasSuccess ? { output: successfulResults.get(id) } : {});
        if (analysis.verifiedAtEnd && hasSuccess) {
          boundary = 'verified';
          break;
        }
        const isCommit = GIT_COMMIT_RE.test(command);
        if (analysis.sawMutation) {
          const tempOnlyInCleanRepo = gitState !== null && gitState.files.length === 0 && !sawCommitAfter && !isCommit;
          if (!tempOnlyInCleanRepo) {
            boundary = 'mutation';
            break;
          }
        }
        if (isCommit) sawCommitAfter = true;
      }
      if (isMutationTool(name) && isCodeMutationPayload({ input: block.input })) {
        boundary = 'mutation';
        break;
      }
    }
    if (block?.type === 'text') finalText = block.text || finalText;
  }
  if (boundary) break;
}

// Inspect tracked + untracked repo code changes in payload.cwd (relative to verified_git_head when present)
// so edits via Bash heredocs, temp helper scripts, or unverified git commits are always caught,
// while read-only sessions, temp-file-only edits, and committed verified changes never false-block.
if (gitState) {
  if (boundary === null && gitState.files.length > 0) {
    boundary = 'mutation';
  } else if (
    boundary === 'verified'
    && persisted?.verified_after_mutation
    && gitState.files.length > 0
    && (
      (persisted.verified_git_fingerprint && gitState.fingerprint !== persisted.verified_git_fingerprint)
      || (!persisted.verified_git_fingerprint && !persisted.mutation_observed)
    )
  ) {
    boundary = 'mutation';
  }
}

let completionText = typeof payload.last_assistant_message === 'string'
  ? payload.last_assistant_message
  : finalText;
if (boundary === 'mutation' && !completionText) {
  for (const event of readJsonLinesReverse(payload.transcript_path)) {
    const content = event.message?.content || event.content;
    const blocks = Array.isArray(content) ? content : [];
    for (const block of blocks) {
      if (block?.type === 'text' && block.text) completionText = block.text;
    }
    if (completionText) break;
  }
}
const COMPLETION = /\b(done|complete|completed|fixed|implemented|shipped|all set)\b/gi;
const NEGATED = /\b(?:not|no|never|nothing|haven't|hasn't|isn't|aren't|still|to be|remains?)\s+(?:\w+\s+){0,2}$/i;
const claimsCompletion = [...completionText.matchAll(COMPLETION)]
  .some((m) => !NEGATED.test(completionText.slice(Math.max(0, m.index - 28), m.index)));
if (boundary !== 'mutation' || !claimsCompletion) {
  recordOutcomeReceipt({
    hook: 'verify-stop',
    cwd: payload.cwd,
    verdict: 'pass',
    reason: boundary || 'no_mutation',
    durationMs: Date.now() - startedAt
  });
  process.exit(0);
}
// Clear the sticky state after blocking once so a later unrelated turn cannot re-block on stale edits.
try {
  if (persisted) {
    writeJsonAtomic(statePath, {
      ...persisted,
      mutation_observed: true,
      verified_after_mutation: true,
      verified_git_fingerprint: gitState?.fingerprint ?? persisted.verified_git_fingerprint ?? null,
      verified_git_head: persisted.verified_git_head ?? gitState?.head ?? null,
      blocked_once_at: new Date().toISOString()
    });
  }
} catch { /* advisory */ }
const reason = 'SISO verify gate: code was changed and completion was claimed without a later test, build, lint, typecheck, doctor, verify, or smoke command.';
recordOutcomeReceipt({
  hook: 'verify-stop',
  cwd: payload.cwd,
  verdict: 'block',
  reason: 'unverified_completion_claim',
  durationMs: Date.now() - startedAt
});
process.stdout.write(JSON.stringify({
  decision: 'block',
  reason
}));
