# _archive: retired, not deleted

- One folder per retirement: `_archive/YYYY-MM-DD-<slug>/`.
- Each needs a row below: what it was, why it went, what replaced it, and where a second copy is.
- Nothing in `runtime/`, `fleet/`, `work/` or `bin/` may import, run or link to anything here. `bin/check-repo.py` fails the build if it does.
- To bring something back, move it out in a pull request. Never point at it from here.

| Folder | What | Why | Replaced by | Second copy |
|---|---|---|---|---|
| `2027-01-01-pr-plumber` | `work/kit/skills/pr-plumber/SKILL.md` | Permanent PR-watching agent wasted model tokens and spawned unnecessary cross-thread chatter | GitHub auto-merge (`gh pr merge --auto`), repo auto-landers, and deterministic stall alerts | None |
