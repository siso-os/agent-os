#!/usr/bin/env node
import { existsSync, readFileSync } from 'node:fs';
import { analyzeShellCommand, commandFromPayload, gitDirtyCodeState, isCodeMutationPayload, isMutationTool, isShellTool, responseSucceeded, verificationStatePath } from './lib/verification.mjs';
import { readPayload, writeJsonAtomic } from './lib/common.mjs';

const payload = await readPayload();
if (!payload) process.exit(0);

try {
  const toolName = payload.tool_name || payload.toolName || payload.name;
  const command = commandFromPayload(payload);
  const path = verificationStatePath(payload);
  const previous = existsSync(path) ? JSON.parse(readFileSync(path, 'utf8')) : null;
  const shell = isShellTool(toolName);
  const response = payload.tool_response || payload.toolResponse || payload.response;
  const analysis = shell ? analyzeShellCommand(command, { output: response }) : null;
  const toolMutation = isMutationTool(toolName) && isCodeMutationPayload(payload);
  const shellMutation = Boolean(analysis?.sawMutation);
  const mutation = toolMutation || shellMutation;
  const succeeded = shell && responseSucceeded(response);
  const verifiedAtEnd = Boolean(analysis?.verifiedAtEnd && succeeded);

  if (verifiedAtEnd) {
    const gitState = gitDirtyCodeState(payload.cwd);
    const sawMutation = Boolean(previous?.mutation_observed || mutation || (gitState && gitState.files.length > 0));
    writeJsonAtomic(path, {
      schema_version: 1,
      session_id: payload.session_id || payload.sessionId || previous?.session_id || 'unknown',
      mutation_observed: sawMutation,
      verified_after_mutation: true,
      verified_git_fingerprint: gitState?.fingerprint ?? null,
      verified_git_head: gitState?.head ?? null,
      updated_at: new Date().toISOString()
    });
  } else if (mutation) {
    let repoUnchanged = false;
    if (shellMutation && !toolMutation) {
      const baseHead = previous?.verified_after_mutation ? (previous.verified_git_head ?? null) : null;
      const gitState = gitDirtyCodeState(payload.cwd, baseHead);
      if (gitState) {
        const committed = /\bgit\s+(?:-[^\n;&|]*\s+)*commit\b/.test(command);
        if (previous?.verified_after_mutation && previous.verified_git_fingerprint) {
          if (gitState.fingerprint === previous.verified_git_fingerprint) repoUnchanged = true;
        } else if (!previous?.mutation_observed && gitState.files.length === 0 && !committed) {
          repoUnchanged = true;
        }
      }
    }
    if (!repoUnchanged) {
      writeJsonAtomic(path, {
        schema_version: 1,
        session_id: payload.session_id || payload.sessionId || previous?.session_id || 'unknown',
        mutation_observed: true,
        verified_after_mutation: false,
        verified_git_fingerprint: previous?.verified_git_fingerprint ?? null,
        verified_git_head: previous?.verified_git_head ?? null,
        updated_at: new Date().toISOString()
      });
    }
  }
} catch {
  // Verification tracking is advisory and must fail open on unavailable storage.
}
