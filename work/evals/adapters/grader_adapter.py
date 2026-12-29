#!/usr/bin/env python3
"""Independent hidden-test grader adapter for work/evals/run_ab.py (--hidden-test-cmd).

Reads {job, repo, base_sha, artifact_sha256} on stdin, verifies the saved patch digest against
the artifact store, checks out a fresh isolated base_sha copy, applies the patch, runs the
external hidden test or frozen task_bank spec, and prints the exact 7-field report on stdout:
  job, repo, base_sha, artifact_sha256, checkout_sha256, test_bundle_sha256, passed

Exits 0 on any completed grading run (including passed=false). Exits non-zero only on
infrastructure, integrity, or specification mismatches. Zero external dependencies.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shlex
import subprocess
import sys
from typing import Any

EVALS_DIR = Path(__file__).resolve().parents[1]
if __package__:
    from .. import scar_compiler, score, task_bank
    from . import bank, workspace_runner as wr
else:
    sys.path.insert(0, str(EVALS_DIR))
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import bank  # type: ignore[no-redef]
    import scar_compiler  # type: ignore[no-redef]
    import score  # type: ignore[no-redef]
    import task_bank  # type: ignore[no-redef]
    import workspace_runner as wr  # type: ignore[no-redef]

REQUIRED_SPEC_KEYS = frozenset({"job", "repo", "base_sha", "artifact_sha256"})


def _validate_spec(raw: dict[str, Any]) -> dict[str, str]:
    missing = sorted(REQUIRED_SPEC_KEYS - set(raw))
    if missing:
        raise ValueError(f"grader request missing fields: {missing}")
    return {
        "job": wr.validate_job_id(raw["job"]),
        "repo": wr.validate_repo_slug(raw["repo"]),
        "base_sha": wr.validate_sha1(raw["base_sha"], "base_sha"),
        "artifact_sha256": wr.validate_sha256(raw["artifact_sha256"], "artifact_sha256"),
    }


def _load_frozen_job_metadata(
    job_id: str,
    repo: str,
    base_sha: str,
    *,
    jobs_path: Path,
    scars_path: Path,
    tasks_path: Path,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], str]:
    jobs = score.rows(jobs_path)
    job_by_id = {j["id"]: j for j in jobs if isinstance(j, dict) and "id" in j}
    if job_id not in job_by_id:
        raise ValueError(f"unknown frozen job: {job_id}")
    job = job_by_id[job_id]
    if job["repo"] != repo or job["base"] != base_sha:
        raise ValueError(f"spec repo/base_sha does not match frozen job {job_id}")

    scars_doc = wr.loads_strict(scars_path.read_text(encoding="utf-8"))
    scars = scars_doc.get("scars")
    if not isinstance(scars, list):
        raise ValueError("invalid scars.json")
    scar_by_id = {s["id"]: s for s in scars if isinstance(s, dict) and "id" in s}
    if job_id not in scar_by_id:
        raise ValueError(f"missing scar spec for job {job_id}")
    scar = scar_by_id[job_id]

    test_bundle_sha256 = scar_compiler.compute_hidden_tests_sha256(scar)
    if test_bundle_sha256 != job["hidden_tests_sha256"]:
        raise ValueError(f"hidden_tests_sha256 drift detected for {job_id}")

    cases = task_bank.load(tasks_path, jobs)
    return job, scar, cases[job_id], test_bundle_sha256


def _interpret_grader_output(
    proc: subprocess.CompletedProcess[str],
    task_case: dict[str, Any],
    *,
    allow_exit_code_only: bool,
) -> bool:
    stdout = proc.stdout.strip()
    if stdout:
        if proc.returncode not in (0, 1):
            detail = proc.stderr.strip() or stdout
            raise ValueError(f"hidden test runner exited {proc.returncode}: {detail}")
        reply = wr.loads_strict(stdout)
        if "observed" in reply:
            return bool(task_bank.grade(task_case, reply["observed"]))
        passed = reply.get("passed")
        if type(passed) is not bool:
            raise ValueError("hidden test runner JSON must include boolean 'passed' or 'observed'")
        return passed
    if allow_exit_code_only:
        if proc.returncode == 0:
            return True
        if proc.returncode == 1:
            return False
    detail = proc.stderr.strip() or f"exit {proc.returncode}"
    raise ValueError(f"hidden test runner failed without JSON verdict: {detail}")


def _run_hidden_test(
    *,
    repo_dir: Path,
    env: dict[str, str],
    spec: dict[str, str],
    scar: dict[str, Any],
    task_case: dict[str, Any],
    hidden_tests_dir: Path | None,
    grader_argv: list[str] | None,
    task_bank_observation_file: str | None,
    timeout: float,
) -> bool:
    payload = {
        "job": spec["job"],
        "repo": spec["repo"],
        "base_sha": spec["base_sha"],
        "workspace_dir": str(repo_dir.resolve()),
        "expected_gate": scar["expected_gate"],
        "hidden_test_spec": scar["hidden_test_spec"],
        "task_case": task_case,
    }

    if grader_argv is not None:
        if not grader_argv:
            raise ValueError("empty --grader-cmd")
        proc = subprocess.run(
            grader_argv,
            input=json.dumps(payload, sort_keys=True) + "\n",
            cwd=str(repo_dir),
            env=env,
            capture_output=True,
            encoding="utf-8",
            timeout=timeout,
        )
        return _interpret_grader_output(proc, task_case, allow_exit_code_only=False)

    if hidden_tests_dir is not None:
        base_dir = hidden_tests_dir.resolve()
        py_script = base_dir / f"{spec['job']}.py"
        generic_script = base_dir / "grade_job.py"
        if py_script.is_file():
            cmd = [sys.executable, "-B", str(py_script)]
        elif generic_script.is_file():
            cmd = [sys.executable, "-B", str(generic_script), spec["job"]]
        else:
            raise ValueError(f"missing hidden test script for {spec['job']} under {base_dir}")
        proc = subprocess.run(
            cmd,
            input=json.dumps(payload, sort_keys=True) + "\n",
            cwd=str(repo_dir),
            env=env,
            capture_output=True,
            encoding="utf-8",
            timeout=timeout,
        )
        return _interpret_grader_output(proc, task_case, allow_exit_code_only=True)

    if task_bank_observation_file is not None:
        obs_path = (repo_dir / task_bank_observation_file).resolve()
        try:
            obs_path.relative_to(repo_dir.resolve())
        except ValueError as exc:
            raise ValueError("task-bank observation file escapes workspace") from exc
        if not obs_path.is_file():
            return False
        try:
            observed = wr.loads_strict(obs_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return bool(task_bank.grade(task_case, observed))

    raise ValueError(
        "grader_adapter requires --hidden-tests-dir, --grader-cmd, or explicit --task-bank-observation-file"
    )


def grade_artifact(
    spec_raw: dict[str, Any],
    *,
    store: wr.ArtifactStore,
    resolver: wr.RepoResolver,
    jobs_path: Path = EVALS_DIR / "jobs.jsonl",
    scars_path: Path = EVALS_DIR / "scars.json",
    tasks_path: Path = EVALS_DIR / "tasks_40.jsonl",
    hidden_tests_dir: Path | None = None,
    grader_argv: list[str] | None = None,
    task_bank_observation_file: str | None = None,
    passthrough_vars: tuple[str, ...] = (),
    timeout: float = 600.0,
) -> dict[str, Any]:
    """Verify artifact digest, apply patch to fresh isolated base_sha, run grader, return 7-field report."""
    spec = _validate_spec(spec_raw)
    _, scar, task_case, test_bundle_sha256 = _load_frozen_job_metadata(
        spec["job"],
        spec["repo"],
        spec["base_sha"],
        jobs_path=jobs_path,
        scars_path=scars_path,
        tasks_path=tasks_path,
    )

    # Fails closed if patch is missing or its SHA-256 no longer matches artifact_sha256.
    patch_bytes = store.load_patch(spec["artifact_sha256"])

    source_repo, effective_sha = resolver.resolve(spec["repo"], spec["base_sha"])

    with wr.isolated_sandbox(prefix="siso-grade-") as (repo_dir, home_dir, tmp_dir):
        checkout_sha256 = wr.checkout_isolated_base(source_repo, effective_sha, repo_dir)
        # Only an offline fixture has an aliased base. A frozen base always needs the pinned bank.
        if hidden_tests_dir is not None and effective_sha == spec["base_sha"]:
            _, checkout_sha256 = bank.plant(repo_dir, bank.load_plant(hidden_tests_dir, scar))
        applied = wr.apply_patch(repo_dir, patch_bytes)
        if not applied:
            passed = False
        else:
            env = wr.build_sanitized_env(
                home_dir,
                tmp_dir,
                extra_env={"SISO_EVAL_STAGE": "hidden-test"},
                passthrough_vars=passthrough_vars,
            )
            passed = _run_hidden_test(
                repo_dir=repo_dir,
                env=env,
                spec=spec,
                scar=scar,
                task_case=task_case,
                hidden_tests_dir=hidden_tests_dir,
                grader_argv=grader_argv,
                task_bank_observation_file=task_bank_observation_file,
                timeout=timeout,
            )

    if type(passed) is not bool:
        raise ValueError("grader must produce a strict boolean passed value")

    return {
        "job": spec["job"],
        "repo": spec["repo"],
        "base_sha": spec["base_sha"],
        "artifact_sha256": spec["artifact_sha256"],
        "checkout_sha256": checkout_sha256,
        "test_bundle_sha256": test_bundle_sha256,
        "passed": passed,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifact-dir", type=Path, required=True, help="patch store written by arm_adapter")
    parser.add_argument("--repo-map", action="append", default=[], metavar="SLUG=PATH", help="local repo checkout map")
    parser.add_argument("--repo-map-file", type=Path, help="JSON file mapping repo slugs to local paths")
    parser.add_argument("--repo-cache-dir", type=Path, help="local git mirror cache directory")
    parser.add_argument("--allow-network", action="store_true", help="allow cloning missing public repos into cache")
    parser.add_argument(
        "--base-alias",
        action="append",
        default=[],
        metavar="FROZEN_SHA=LOCAL_SHA",
        help="explicit offline test fixture commit alias (never use in live runs)",
    )
    parser.add_argument("--base-alias-file", type=Path, help="JSON file of offline fixture base aliases")
    parser.add_argument("--jobs", type=Path, default=EVALS_DIR / "jobs.jsonl")
    parser.add_argument("--scars", type=Path, default=EVALS_DIR / "scars.json")
    parser.add_argument("--tasks", type=Path, default=EVALS_DIR / "tasks_40.jsonl")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--hidden-tests-dir", type=Path, help="external private hidden tests directory")
    mode.add_argument("--grader-cmd", help="trusted external grader command (parsed with shlex.split, no shell)")
    mode.add_argument(
        "--task-bank-observation-file",
        help="offline verification only: relative JSON observation file graded via task_bank.grade",
    )
    parser.add_argument("--pass-env", action="append", default=[], metavar="VAR")
    parser.add_argument("--timeout", type=float, default=600.0)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        spec = wr.loads_strict(sys.stdin.read())
        repo_map_str = wr.parse_kv_pairs(args.repo_map, file_path=args.repo_map_file)
        repo_map = {k: Path(v) for k, v in repo_map_str.items()}
        base_alias_map = wr.parse_kv_pairs(args.base_alias, file_path=args.base_alias_file)
        resolver = wr.RepoResolver(
            repo_map=repo_map,
            cache_dir=args.repo_cache_dir,
            allow_network=args.allow_network,
            base_alias_map=base_alias_map,
        )
        store = wr.ArtifactStore(args.artifact_dir)
        grader_argv = shlex.split(args.grader_cmd) if args.grader_cmd else None
        report = grade_artifact(
            spec,
            store=store,
            resolver=resolver,
            jobs_path=args.jobs,
            scars_path=args.scars,
            tasks_path=args.tasks,
            hidden_tests_dir=args.hidden_tests_dir,
            grader_argv=grader_argv,
            task_bank_observation_file=args.task_bank_observation_file,
            passthrough_vars=tuple(args.pass_env),
            timeout=args.timeout,
        )
        print(json.dumps(report, sort_keys=True, allow_nan=False))
        return 0
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
