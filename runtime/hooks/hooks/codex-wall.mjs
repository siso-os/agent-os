#!/usr/bin/env node
// The safety walls in Codex seats. Codex asks a person to accept each hook's command line once, so this file's name and the
// line that calls it never change: whatever else must guard a Codex command goes in here.
import './merge-guard.mjs';
