#!/usr/bin/env python3
"""CLI adapter for work/evals/run_ab.py (--agent-os-cmd and --stock-cmd).

Reads one JSON request on stdin, isolates a fresh base_sha checkout, enforces remaining_cost
pre-flight before invoking any model backend, captures a canonical git patch, caches the result
idempotently under (run_id, job, arm), and prints the validated attempt JSON on stdout.

Never invokes a shell on untrusted input. Zero external dependencies (Python 3.12+ stdlib).
"""
from __future__ import annotations

import argparse
from decimal import Decimal
import json
from pathlib import Path
import shlex
import subprocess
import sys
from typing import Any

if __package__:
    from . import bank, workspace_runner as wr
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import bank  # type: ignore[no-redef]
    import workspace_runner as wr  # type: ignore[no-redef]

DEFAULT_AGENT_OS_ROOT = Path(__file__).resolve().parents[3]
REQUIRED_REQUEST_KEYS = frozenset(
    {"run_id", "suite_id", "job", "arm", "repo", "base_sha", "model", "effort", "task"}
)


def _validate_request(raw: dict[str, Any], expected_arm: str) -> dict[str, Any]:
    missing = sorted(REQUIRED_REQUEST_KEYS - set(raw))
    if missing:
        raise ValueError(f"arm request missing fields: {missing}")
    arm = wr.validate_arm(raw["arm"])
    if arm != expected_arm:
        raise ValueError(f"arm mismatch: CLI configured for {expected_arm!r}, request sent {arm!r}")
    run_id = wr.validate_run_id(raw["run_id"])
    job = wr.validate_job_id(raw["job"])
    repo = wr.validate_repo_slug(raw["repo"])
    base_sha = wr.validate_sha1(raw["base_sha"], "base_sha")
    for field in ("suite_id", "model", "effort", "task"):
        val = raw.get(field)
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"invalid {field}: must be non-empty string")
    out: dict[str, Any] = {
        "run_id": run_id,
        "suite_id": raw["suite_id"],
        "job": job,
        "arm": arm,
        "repo": repo,
        "base_sha": base_sha,
        "model": raw["model"],
        "effort": raw["effort"],
        "task": raw["task"],
    }
    if "remaining_cost" in raw and raw["remaining_cost"] is not None:
        out["remaining_cost"] = raw["remaining_cost"]
    return out


def _matches_cached_attempt(cached: dict[str, Any], request: dict[str, Any], task_sha256: str) -> bool:
    expected = {
        "run_id": request["run_id"],
        "suite_id": request["suite_id"],
        "job": request["job"],
        "arm": request["arm"],
        "repo": request["repo"],
        "base_sha": request["base_sha"],
        "model": request["model"],
        "effort": request["effort"],
        "task_sha256": task_sha256,
    }
    return all(cached.get(k) == v for k, v in expected.items())


def _run_offline_mock_backend(
    repo_dir: Path,
    backend_request: dict[str, Any],
    *,
    mock_cost: float,
    mock_tokens: int,
    mock_patch_dir: Path | None,
) -> tuple[int | float, int]:
    """Deterministic offline backend for zero-network harness tests (never for live scoring)."""
    if mock_patch_dir is not None:
        job = backend_request["job"]
        arm = backend_request["arm"]
        candidates = [
            mock_patch_dir / f"{job}__{arm}.patch",
            mock_patch_dir / f"{job}.patch",
        ]
        for patch_file in candidates:
            if patch_file.is_file():
                patch_bytes = patch_file.read_bytes()
                if not wr.apply_patch(repo_dir, patch_bytes):
                    raise ValueError(f"mock patch {patch_file.name} failed to apply cleanly")
                break
    return wr.validate_positive_cost(mock_cost), wr.validate_positive_tokens(mock_tokens)


def _run_external_backend(
    backend_argv: list[str],
    backend_request: dict[str, Any],
    *,
    repo_dir: Path,
    env: dict[str, str],
    timeout: float,
) -> tuple[int | float, int]:
    if not backend_argv:
        raise ValueError("empty --backend-cmd")
    proc = subprocess.run(
        backend_argv,
        input=json.dumps(backend_request, sort_keys=True) + "\n",
        cwd=str(repo_dir),
        env=env,
        capture_output=True,
        encoding="utf-8",
        timeout=timeout,
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        raise ValueError(f"backend command exited {proc.returncode}: {detail}")
    reply = wr.loads_strict(proc.stdout)
    if reply.get("budget_refused") is True:
        raise wr.BudgetExhaustedError("backend refused attempt due to remaining_cost limit")
    cost = wr.validate_positive_cost(reply.get("cost"))
    tokens = wr.validate_positive_tokens(reply.get("tokens"))
    return cost, tokens


def execute_arm(
    request_raw: dict[str, Any],
    *,
    expected_arm: str,
    store: wr.ArtifactStore,
    resolver: wr.RepoResolver,
    backend_mode: str = "json-stdio",
    backend_argv: list[str] | None = None,
    agent_os_root: Path = DEFAULT_AGENT_OS_ROOT,
    min_cost_floor: Decimal = Decimal("0"),
    passthrough_vars: tuple[str, ...] = (),
    timeout: float = 1800.0,
    mock_cost: float = 1.0,
    mock_tokens: int = 100,
    mock_patch_dir: Path | None = None,
    hidden_bank: Path | None = None,
) -> dict[str, Any]:
    """Execute one isolated arm attempt or replay the saved idempotent attempt."""
    request = _validate_request(request_raw, expected_arm)
    task_sha256 = wr.compute_task_sha256(request["task"])

    with store.attempt_lock(request["run_id"], request["job"], request["arm"]):
        cached = store.load_attempt(request["run_id"], request["job"], request["arm"])
        if cached is not None:
            if not _matches_cached_attempt(cached, request, task_sha256):
                raise ValueError("idempotent attempt cache mismatch for (run_id, job, arm)")
            return cached

        # Enforce remaining_cost strictly BEFORE invoking any model runner.
        remaining = wr.check_budget_preflight(
            request.get("remaining_cost"),
            min_cost_floor=min_cost_floor,
        )

        source_repo, effective_sha = resolver.resolve(request["repo"], request["base_sha"])

        with wr.isolated_sandbox(prefix=f"siso-arm-{request['arm']}-") as (repo_dir, home_dir, tmp_dir):
            checkout_sha256 = wr.checkout_isolated_base(source_repo, effective_sha, repo_dir)
            if hidden_bank is not None:
                patch = bank.load_plant(hidden_bank, bank.find_scar(request["job"]))
                effective_sha, checkout_sha256 = bank.plant(repo_dir, patch)

            extra_env: dict[str, str] = {"SISO_EVAL_ARM": request["arm"]}
            agent_os_meta: dict[str, Any] | None = None
            if request["arm"] == "ours":
                agent_os_meta = wr.mount_agent_os_home(home_dir, agent_os_root)
                extra_env["SISO_AGENT_OS_MOUNT"] = agent_os_meta["mount_dir"]
                extra_env["SISO_HOOKS_MANIFEST"] = agent_os_meta["hooks_manifest"]
                extra_env["SISO_AGENT_INSTRUCTIONS"] = agent_os_meta["instructions_file"]
            else:
                wr.assert_stock_home_clean(home_dir)

            env = wr.build_sanitized_env(
                home_dir,
                tmp_dir,
                extra_env=extra_env,
                passthrough_vars=passthrough_vars,
            )

            backend_request: dict[str, Any] = {
                "job": request["job"],
                "arm": request["arm"],
                "repo": request["repo"],
                "base_sha": request["base_sha"],
                "model": request["model"],
                "effort": request["effort"],
                "task": request["task"],
                "workspace_dir": str(repo_dir.resolve()),
                "agent_os": agent_os_meta,
            }
            if remaining is not None:
                backend_request["remaining_cost"] = str(remaining)

            if backend_mode == "offline-mock":
                cost, tokens = _run_offline_mock_backend(
                    repo_dir,
                    backend_request,
                    mock_cost=mock_cost,
                    mock_tokens=mock_tokens,
                    mock_patch_dir=mock_patch_dir,
                )
            elif backend_mode == "json-stdio":
                if not backend_argv:
                    raise ValueError("--backend-cmd is required when --backend-mode=json-stdio")
                cost, tokens = _run_external_backend(
                    backend_argv,
                    backend_request,
                    repo_dir=repo_dir,
                    env=env,
                    timeout=timeout,
                )
            else:
                raise ValueError(f"unsupported backend_mode: {backend_mode!r}")

            patch_bytes = wr.capture_patch(repo_dir, effective_sha)
            artifact_sha256 = store.save_patch(patch_bytes)

            result: dict[str, Any] = {
                "run_id": request["run_id"],
                "suite_id": request["suite_id"],
                "job": request["job"],
                "arm": request["arm"],
                "repo": request["repo"],
                "base_sha": request["base_sha"],
                "model": request["model"],
                "effort": request["effort"],
                "task_sha256": task_sha256,
                "checkout_sha256": checkout_sha256,
                "artifact_sha256": artifact_sha256,
                "cost": cost,
                "tokens": tokens,
            }
            store.save_attempt(request["run_id"], request["job"], request["arm"], result)
            return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arm", choices=wr.ARMS, required=True, help="which arm this adapter serves")
    parser.add_argument("--artifact-dir", type=Path, required=True, help="external patch + idempotency store")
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
    parser.add_argument(
        "--backend-mode",
        choices=("json-stdio", "offline-mock"),
        default="json-stdio",
        help="model runner transport (default: json-stdio)",
    )
    parser.add_argument("--backend-cmd", help="trusted executable command (parsed with shlex.split, no shell)")
    parser.add_argument("--hidden-bank", type=Path, help="private test bank; its plant puts the job's fault in the checkout")
    parser.add_argument("--agent-os-root", type=Path, default=DEFAULT_AGENT_OS_ROOT)
    parser.add_argument("--min-cost-floor", type=str, default="0", help="minimum remaining_cost required pre-flight")
    parser.add_argument("--pass-env", action="append", default=[], metavar="VAR", help="allowlisted env var for backend")
    parser.add_argument("--timeout", type=float, default=1800.0, help="backend timeout in seconds")
    parser.add_argument("--mock-cost", type=float, default=1.0, help="offline-mock cost")
    parser.add_argument("--mock-tokens", type=int, default=100, help="offline-mock tokens")
    parser.add_argument("--mock-patch-dir", type=Path, help="optional directory of offline-mock patches")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        raw_input = sys.stdin.read()
        request = wr.loads_strict(raw_input)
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
        backend_argv = shlex.split(args.backend_cmd) if args.backend_cmd else None
        result = execute_arm(
            request,
            expected_arm=args.arm,
            store=store,
            resolver=resolver,
            backend_mode=args.backend_mode,
            backend_argv=backend_argv,
            agent_os_root=args.agent_os_root.resolve(),
            min_cost_floor=Decimal(args.min_cost_floor),
            passthrough_vars=tuple(args.pass_env),
            timeout=args.timeout,
            mock_cost=args.mock_cost,
            mock_tokens=args.mock_tokens,
            mock_patch_dir=args.mock_patch_dir,
            hidden_bank=args.hidden_bank,
        )
        print(json.dumps(result, sort_keys=True, allow_nan=False))
        return 0
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
