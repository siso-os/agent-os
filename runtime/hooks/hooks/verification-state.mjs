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
  const analysis = shell ? analyzeShellCommand(command) : null;
  const mutation = (isMutationTool(toolName) && isCodeMutationPayload(payload)) || Boolean(analysis?.sawMutation);
  const succeeded = shell && responseSucceeded(payload.tool_response || payload.toolResponse || payload.response);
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
      updated_at: new Date().toISOString()
    });
  } else if (mutation) {
    writeJsonAtomic(path, {
      schema_version: 1,
      session_id: payload.session_id || payload.sessionId || 'unknown',
      mutation_observed: true,
      verified_after_mutation: false,
      updated_at: new Date().toISOString()
    });
  }
} catch {
  // Verification tracking is advisory and must fail open on unavailable storage.
}
