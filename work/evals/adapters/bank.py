#!/usr/bin/env python3
"""Read the private hidden-test bank and put a job's fault into a clean checkout.

The bank is a private directory: `_lib.py`, `<job>.py` (the hidden test) and `plants/<job>.patch`.
Its contents never enter this repository. `scars.json` pins the SHA-256 of each job's three files, so
a result row names the exact test that graded it. `bank.py BANK --pin` rewrites those pins.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import sys

EVALS_DIR = Path(__file__).resolve().parents[1]
if __package__:
    from .. import scar_compiler
    from . import workspace_runner as wr
else:
    sys.path[:0] = [str(EVALS_DIR), str(Path(__file__).resolve().parent)]
    import scar_compiler  # type: ignore[no-redef]
    import workspace_runner as wr  # type: ignore[no-redef]

# A fixed author and date give both arms and the grader the same planted commit.
COMMIT_ENV = {"GIT_AUTHOR_NAME": "base", "GIT_AUTHOR_EMAIL": "base@example.com",
              "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z", "GIT_COMMITTER_NAME": "base",
              "GIT_COMMITTER_EMAIL": "base@example.com", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z"}


def bundle_sha256(bank: Path, job: str) -> str:
    names = ("_lib.py", f"{wr.validate_job_id(job)}.py", f"plants/{job}.patch")
    lines = [f"{name}:{hashlib.sha256((bank / name).read_bytes()).hexdigest()}\n" for name in names]
    return scar_compiler.sha256_text("".join(lines))


def load_plant(bank: Path, scar: dict) -> bytes:
    """Return the job's plant, or fail if any bank file differs from the public pin."""
    if bundle_sha256(bank, scar["id"]) != scar.get("bundle_sha256"):
        raise ValueError(f"hidden test bundle for {scar['id']} differs from the pin in scars.json")
    return (bank / "plants" / f"{scar['id']}.patch").read_bytes()


def find_scar(job: str, scars_path: Path = EVALS_DIR / "scars.json") -> dict:
    scars = wr.loads_strict(scars_path.read_text(encoding="utf-8"))["scars"]
    return next(s for s in scars if s["id"] == job)


def plant(repo_dir: Path, patch: bytes) -> tuple[str, str]:
    """Apply the plant, then rebuild Git so no diff or old object shows it. Return (commit, tree digest)."""
    if not wr.apply_patch(repo_dir, patch):
        raise ValueError("plant does not apply to the frozen base")
    shutil.rmtree(repo_dir / ".git")
    for args in (["init", "-q", "-b", "main"], ["config", "gc.auto", "0"], ["config", "core.hooksPath", "/dev/null"],
                 ["config", "user.name", "eval-agent"], ["config", "user.email", "eval-agent@example.com"],
                 ["add", "-A", "-f"], ["commit", "-q", "--no-gpg-sign", "-m", "Base"]):
        proc = wr._run_git(["-C", str(repo_dir), *args], extra_env=COMMIT_ENV)
        if proc.returncode != 0:
            raise ValueError(f"git {args[0]} failed: {proc.stderr.decode(errors='replace').strip()}")
    shutil.rmtree(repo_dir / ".git" / "logs", ignore_errors=True)
    head = wr._run_git(["-C", str(repo_dir), "rev-parse", "HEAD"]).stdout.decode().strip()
    return head, wr.compute_tree_sha256(repo_dir)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bank", type=Path)
    parser.add_argument("--pin", action="store_true", help="write the bank's digests into scars.json")
    args = parser.parse_args(argv)
    path = EVALS_DIR / "scars.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    stale = []
    for scar in doc["scars"]:
        digest = bundle_sha256(args.bank, scar["id"])
        if scar.get("bundle_sha256") != digest:
            stale.append(scar["id"])
            scar["bundle_sha256"] = digest
    if args.pin:
        path.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({"jobs": len(doc["scars"]), "stale": stale, "pinned": args.pin}))
    return 1 if stale and not args.pin else 0


if __name__ == "__main__":
    sys.exit(main())
