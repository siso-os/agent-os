#!/usr/bin/env python3
"""Write rules.json: the SHA-256 of every file behind each JS hook that siso-hook-fast answers for.

  python3 pin.py          write it (run `cargo test` first: the parity tests are the proof)
  python3 pin.py --check  exit 1 and name the hooks whose files have changed since
"""
import hashlib
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
KIT = HERE.parents[2] / "runtime/hooks"
HOOKS = ["safety-guard", "merge-guard", "codex-wall", "diet-router", "session-guard", "context-guard", "watch-guard", "model-guard",
         "read-dedupe", "verification-state", "pending-stop"]


def behind(file: Path, seen: set[Path]) -> set[Path]:
    """The file and every module it imports by a relative path."""
    if file in seen:
        return seen
    seen.add(file)
    for name in re.findall(r"""(?:from|import|import\()\s*['"](\.[^'"]+)['"]|new URL\(['"](\.[^'"]+\.mjs)['"]""", file.read_text("utf-8")):
        at = (file.parent / (name[0] or name[1])).resolve()
        if at.is_file():
            behind(at, seen)
    return seen


def pins() -> dict:
    return {hook: {hashlib.sha256(f.read_bytes()).hexdigest(): str(f.relative_to(KIT)) for f in sorted(behind(KIT / f"hooks/{hook}.mjs", set()))}
            for hook in HOOKS}


if __name__ == "__main__":
    now, file = pins(), HERE / "rules.json"
    if "--check" in sys.argv[1:]:
        was = json.loads(file.read_text("utf-8"))
        stale = [hook for hook in HOOKS if was.get(hook) != now[hook]]
        if stale:
            sys.exit(f"changed since they were proven, so siso-seats runs them in Node: {', '.join(stale)}")
    else:
        file.write_text(json.dumps(now, indent=1) + "\n", "utf-8")
