#!/usr/bin/env python3
"""Zero-dependency CLI model backend driver for work/evals/adapters/arm_adapter.py (--backend-cmd).

Reads one JSON backend request from arm_adapter.py on stdin, invokes a real non-interactive CLI
harness (codex, claude, or gemini) inside the isolated checkout without a shell, enforces clean
process-group timeout termination, parses structured JSON/NDJSON usage with exact Decimal USD
accounting, and emits the JSON contract arm_adapter.py expects on stdout.

Never writes prompt files or logs inside the git checkout directory. Zero external dependencies
(Python 3.12+ stdlib).
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
import math
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
from typing import Any

if __package__:
    from . import workspace_runner as wr
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import workspace_runner as wr  # type: ignore[no-redef]

PROVIDERS = ("codex", "claude", "gemini")
COST_UNITS = ("auto", "usd", "tokens")
PROMPT_DELIVERIES = ("stdin", "file")
MILLION = Decimal("1000000")
USD_QUANT = Decimal("0.000001")
TIMEOUT_EXIT_CODE = 124

REQUIRED_BACKEND_KEYS = frozenset({"job", "arm", "repo", "base_sha", "model", "effort", "task"})
AGENT_OS_ENV_KEYS = ("SISO_AGENT_OS_MOUNT", "SISO_HOOKS_MANIFEST", "SISO_AGENT_INSTRUCTIONS")


class BackendTimeoutError(TimeoutError):
    """Raised when the wrapped CLI harness exceeds its timeout and its process group is killed."""

    def __init__(self, message: str, *, stdout: str = "", stderr: str = "") -> None:
        super().__init__(message)
        self.stdout = stdout
        self.stderr = stderr


@dataclass(frozen=True)
class Pricing:
    """Exact Decimal USD pricing per 1,000,000 tokens."""

    input_per_mtok: Decimal
    output_per_mtok: Decimal
    cached_per_mtok: Decimal

    def compute_usd(self, usage: UsageSummary) -> Decimal:
        uncached_cost = Decimal(usage.uncached_input_tokens) * self.input_per_mtok
        cached_cost = Decimal(usage.cached_input_tokens) * self.cached_per_mtok
        output_cost = Decimal(usage.output_tokens) * self.output_per_mtok
        return (uncached_cost + cached_cost + output_cost) / MILLION


@dataclass(frozen=True)
class UsageSummary:
    """Normalized token and explicit USD cost accounting across CLI providers."""

    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    explicit_cost_usd: Decimal | None = None

    def __post_init__(self) -> None:
        for name, val in (
            ("input_tokens", self.input_tokens),
            ("cached_input_tokens", self.cached_input_tokens),
            ("output_tokens", self.output_tokens),
        ):
            if type(val) is not int or val < 0:
                raise ValueError(f"invalid {name}: must be non-negative integer")
        if self.cached_input_tokens > self.input_tokens:
            raise ValueError(
                f"cached_input_tokens ({self.cached_input_tokens}) exceeds input_tokens ({self.input_tokens})"
            )
        if self.total_tokens <= 0:
            raise ValueError("CLI reported zero total tokens")
        if self.explicit_cost_usd is not None:
            if not self.explicit_cost_usd.is_finite() or self.explicit_cost_usd < 0:
                raise ValueError(f"invalid explicit cost_usd: {self.explicit_cost_usd}")

    @property
    def uncached_input_tokens(self) -> int:
        return self.input_tokens - self.cached_input_tokens

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


def _parse_non_neg_int(value: Any, field: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"invalid {field}: expected non-negative integer, got {value!r}")
    return value


def _parse_decimal(value: Any, field: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise ValueError(f"invalid {field}: expected decimal number, got {value!r}")
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"invalid {field}: {value!r}") from exc
    if not dec.is_finite() or dec < 0:
        raise ValueError(f"invalid {field}: must be finite and >= 0")
    return dec


def _format_usd(amount: Decimal) -> str:
    if amount == 0:
        return "0.000000"
    quantized = amount.quantize(USD_QUANT, rounding=ROUND_HALF_UP)
    if quantized == 0:
        return format(amount.normalize(), "f")
    return format(quantized, "f")


def _extract_optional_cost(obj: dict[str, Any]) -> Decimal | None:
    for key in ("total_cost_usd", "cost_usd", "costUSD"):
        if key in obj and obj[key] is not None:
            return _parse_decimal(obj[key], key)
    return None


def _parse_json_or_ndjson(raw_stdout: str) -> list[dict[str, Any]]:
    """Parse either a single JSON object, a JSON array of objects, or NDJSON lines."""
    text = raw_stdout.strip()
    if not text:
        raise ValueError("CLI emitted empty stdout")
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return [parsed]
        if isinstance(parsed, list) and all(isinstance(item, dict) for item in parsed):
            return parsed
    except json.JSONDecodeError:
        pass

    events: list[dict[str, Any]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            item = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ValueError(f"CLI emitted non-JSON line on stdout: {stripped[:120]!r}") from exc
        if not isinstance(item, dict):
            raise ValueError("CLI NDJSON line must be a JSON object")
        events.append(item)
    if not events:
        raise ValueError("CLI emitted no JSON events")
    return events


def parse_codex_output(raw_stdout: str) -> UsageSummary:
    """Parse `codex exec --json` NDJSON (or single JSON) output into UsageSummary."""
    events = _parse_json_or_ndjson(raw_stdout)

    total_input = 0
    total_cached = 0
    total_output = 0
    total_cost: Decimal | None = None
    saw_usage = False
    last_error: str | None = None

    for event in events:
        ev_type = event.get("type")
        if ev_type in ("turn.failed", "error"):
            err = event.get("error")
            if isinstance(err, dict):
                last_error = str(err.get("message") or err)
            else:
                last_error = str(event.get("message") or err or ev_type)
            continue

        usage = event.get("usage")
        if isinstance(usage, dict) and (ev_type in (None, "turn.completed", "response.completed", "result")):
            inp = _parse_non_neg_int(usage.get("input_tokens", 0), "usage.input_tokens")
            if "cached_input_tokens" in usage and usage["cached_input_tokens"] is not None:
                cached = _parse_non_neg_int(usage["cached_input_tokens"], "usage.cached_input_tokens")
            elif isinstance(usage.get("input_tokens_details"), dict):
                cached = _parse_non_neg_int(
                    usage["input_tokens_details"].get("cached_tokens", 0),
                    "usage.input_tokens_details.cached_tokens",
                )
            else:
                cached = 0
            out = _parse_non_neg_int(usage.get("output_tokens", 0), "usage.output_tokens")
            if cached > inp:
                raise ValueError(f"codex cached_input_tokens ({cached}) exceeds input_tokens ({inp})")
            total_input += inp
            total_cached += cached
            total_output += out
            saw_usage = True

        cost = _extract_optional_cost(event)
        if cost is None and isinstance(usage, dict):
            cost = _extract_optional_cost(usage)
        if cost is not None:
            total_cost = cost if total_cost is None else total_cost + cost

    if last_error is not None and not saw_usage:
        raise ValueError(f"codex failed: {last_error}")
    if not saw_usage:
        raise ValueError("codex output missing turn.completed usage payload")
    return UsageSummary(
        input_tokens=total_input,
        cached_input_tokens=total_cached,
        output_tokens=total_output,
        explicit_cost_usd=total_cost,
    )


def parse_claude_output(raw_stdout: str) -> UsageSummary:
    """Parse `claude -p --output-format json` output into UsageSummary."""
    events = _parse_json_or_ndjson(raw_stdout)

    # A session that wakes for background work reports several results. Cost is a running total, usage is per result.
    results = [event for event in events if event.get("type") == "result"]
    if not results:
        results = [event for event in events if "usage" in event or "modelUsage" in event][-1:]
    if not results:
        raise ValueError("claude output missing result JSON object")
    result_obj = results[-1]

    if result_obj.get("is_error") is True:
        detail = result_obj.get("result") or result_obj.get("error") or result_obj.get("subtype") or "is_error=true"
        raise ValueError(f"claude reported error: {detail}")

    explicit_cost = _extract_optional_cost(result_obj)
    usage = result_obj.get("usage")
    model_usage = result_obj.get("modelUsage")

    total_input = 0
    total_cached = 0
    total_output = 0
    saw_usage = False

    if isinstance(usage, dict) and any(
        k in usage for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
    ):
        for part in (event["usage"] for event in results if isinstance(event.get("usage"), dict)):
            base_input = _parse_non_neg_int(part.get("input_tokens", 0), "usage.input_tokens")
            cache_creation = _parse_non_neg_int(
                part.get("cache_creation_input_tokens", 0), "usage.cache_creation_input_tokens"
            )
            cache_read = _parse_non_neg_int(
                part.get("cache_read_input_tokens", part.get("cached_input_tokens", 0)),
                "usage.cache_read_input_tokens",
            )
            total_input += base_input + cache_creation + cache_read
            total_cached += cache_read
            total_output += _parse_non_neg_int(part.get("output_tokens", 0), "usage.output_tokens")
        saw_usage = True
        if explicit_cost is None:
            explicit_cost = _extract_optional_cost(usage)
    elif isinstance(model_usage, dict) and model_usage:
        model_cost_sum: Decimal | None = None
        for model_name, entry in model_usage.items():
            if not isinstance(entry, dict):
                continue
            base_input = _parse_non_neg_int(entry.get("inputTokens", 0), f"modelUsage.{model_name}.inputTokens")
            cache_creation = _parse_non_neg_int(
                entry.get("cacheCreationInputTokens", 0), f"modelUsage.{model_name}.cacheCreationInputTokens"
            )
            cache_read = _parse_non_neg_int(
                entry.get("cacheReadInputTokens", 0), f"modelUsage.{model_name}.cacheReadInputTokens"
            )
            output = _parse_non_neg_int(entry.get("outputTokens", 0), f"modelUsage.{model_name}.outputTokens")
            total_input += base_input + cache_creation + cache_read
            total_cached += cache_read
            total_output += output
            saw_usage = True
            mc = _extract_optional_cost(entry)
            if mc is not None:
                model_cost_sum = mc if model_cost_sum is None else model_cost_sum + mc
        if explicit_cost is None and model_cost_sum is not None:
            explicit_cost = model_cost_sum

    if not saw_usage:
        raise ValueError("claude output missing usage/modelUsage token counts")

    return UsageSummary(
        input_tokens=total_input,
        cached_input_tokens=total_cached,
        output_tokens=total_output,
        explicit_cost_usd=explicit_cost,
    )


def parse_gemini_output(raw_stdout: str) -> UsageSummary:
    """Parse `gemini -p --output-format json` output into UsageSummary."""
    events = _parse_json_or_ndjson(raw_stdout)

    payload: dict[str, Any] | None = None
    for event in reversed(events):
        if "stats" in event or "usageMetadata" in event or "usage" in event or "error" in event:
            payload = event
            break
    if payload is None:
        raise ValueError("gemini output missing stats/usage JSON object")

    if payload.get("error"):
        raise ValueError(f"gemini reported error: {payload['error']}")

    explicit_cost = _extract_optional_cost(payload)
    total_input = 0
    total_cached = 0
    total_output = 0
    saw_usage = False

    stats = payload.get("stats")
    models = stats.get("models") if isinstance(stats, dict) else None
    if isinstance(models, dict) and models:
        model_cost_sum: Decimal | None = None
        for model_name, entry in models.items():
            if not isinstance(entry, dict):
                continue
            tokens = entry.get("tokens")
            if not isinstance(tokens, dict):
                continue
            inp = _parse_non_neg_int(
                tokens.get("prompt", tokens.get("input", tokens.get("input_tokens", 0))),
                f"stats.models.{model_name}.tokens.prompt",
            )
            cached = _parse_non_neg_int(
                tokens.get("cached", tokens.get("cached_input_tokens", 0)),
                f"stats.models.{model_name}.tokens.cached",
            )
            candidates = _parse_non_neg_int(
                tokens.get("candidates", tokens.get("output", tokens.get("output_tokens", 0))),
                f"stats.models.{model_name}.tokens.candidates",
            )
            thoughts = _parse_non_neg_int(
                tokens.get("thoughts", tokens.get("thought_tokens", 0)),
                f"stats.models.{model_name}.tokens.thoughts",
            )
            if cached > inp:
                raise ValueError(f"gemini cached tokens ({cached}) exceeds prompt tokens ({inp})")
            total_input += inp
            total_cached += cached
            total_output += candidates + thoughts
            saw_usage = True
            mc = _extract_optional_cost(entry)
            if mc is not None:
                model_cost_sum = mc if model_cost_sum is None else model_cost_sum + mc
        if explicit_cost is None and model_cost_sum is not None:
            explicit_cost = model_cost_sum
    elif isinstance(payload.get("usageMetadata"), dict):
        um = payload["usageMetadata"]
        total_input = _parse_non_neg_int(um.get("promptTokenCount", 0), "usageMetadata.promptTokenCount")
        total_cached = _parse_non_neg_int(
            um.get("cachedContentTokenCount", 0), "usageMetadata.cachedContentTokenCount"
        )
        candidates = _parse_non_neg_int(um.get("candidatesTokenCount", 0), "usageMetadata.candidatesTokenCount")
        thoughts = _parse_non_neg_int(um.get("thoughtsTokenCount", 0), "usageMetadata.thoughtsTokenCount")
        total_output = candidates + thoughts
        saw_usage = True
    elif isinstance(payload.get("usage"), dict):
        u = payload["usage"]
        total_input = _parse_non_neg_int(u.get("input_tokens", u.get("prompt_tokens", 0)), "usage.input_tokens")
        total_cached = _parse_non_neg_int(u.get("cached_input_tokens", 0), "usage.cached_input_tokens")
        total_output = _parse_non_neg_int(
            u.get("output_tokens", u.get("completion_tokens", 0)), "usage.output_tokens"
        )
        saw_usage = True
        if explicit_cost is None:
            explicit_cost = _extract_optional_cost(u)

    if not saw_usage:
        raise ValueError("gemini output missing stats.models or usageMetadata token counts")

    return UsageSummary(
        input_tokens=total_input,
        cached_input_tokens=total_cached,
        output_tokens=total_output,
        explicit_cost_usd=explicit_cost,
    )


def parse_provider_output(provider: str, raw_stdout: str) -> UsageSummary:
    if provider == "codex":
        return parse_codex_output(raw_stdout)
    if provider == "claude":
        return parse_claude_output(raw_stdout)
    if provider == "gemini":
        return parse_gemini_output(raw_stdout)
    raise ValueError(f"unsupported provider: {provider!r}")


def parse_timed_out_output(provider: str, partial_stdout: str) -> UsageSummary | None:
    """What a killed run had already reported, or None. The kill can cut the last line short."""
    whole_lines = partial_stdout[: partial_stdout.rfind("\n") + 1]
    for text in (partial_stdout, whole_lines):
        try:
            return parse_provider_output(provider, text)
        except ValueError:
            continue
    return None


def resolve_pricing(
    *,
    price_input: str | None,
    price_cached: str | None,
    price_output: str | None,
) -> Pricing | None:
    if price_input is None and price_cached is None and price_output is None:
        return None
    if price_input is None or price_output is None:
        raise ValueError("both --price-input-per-mtok and --price-output-per-mtok are required when pricing is set")
    inp = _parse_decimal(price_input, "--price-input-per-mtok")
    out = _parse_decimal(price_output, "--price-output-per-mtok")
    cached = _parse_decimal(price_cached, "--price-cached-per-mtok") if price_cached is not None else inp
    return Pricing(input_per_mtok=inp, output_per_mtok=out, cached_per_mtok=cached)


def resolve_cost(
    usage: UsageSummary,
    *,
    pricing: Pricing | None,
    allow_zero_cost: bool,
    cost_unit: str,
) -> tuple[Decimal, int | float, str]:
    """Compute exact (cost_usd_decimal, adapter_cost_number, resolved_cost_unit) or fail closed."""
    if cost_unit not in COST_UNITS:
        raise ValueError(f"unsupported cost_unit: {cost_unit!r}")

    cost_usd: Decimal | None = None
    if usage.explicit_cost_usd is not None and usage.explicit_cost_usd > 0:
        cost_usd = usage.explicit_cost_usd
    elif pricing is not None:
        cost_usd = pricing.compute_usd(usage)
    elif usage.explicit_cost_usd is not None and usage.explicit_cost_usd == 0 and allow_zero_cost:
        cost_usd = Decimal("0")
    elif allow_zero_cost:
        cost_usd = Decimal("0")
    else:
        raise ValueError(
            "CLI output did not report positive cost_usd and no pricing flags were configured; "
            "pass --price-input-per-mtok/--price-output-per-mtok or --allow-zero-cost"
        )

    if cost_usd == 0 and not allow_zero_cost:
        raise ValueError(
            "computed cost_usd is 0.000000; configure positive token pricing or pass --allow-zero-cost"
        )

    if cost_unit == "tokens":
        return cost_usd, usage.total_tokens, "tokens"
    if cost_unit == "usd":
        if cost_usd <= 0:
            raise ValueError("--cost-unit=usd requires positive cost_usd (use --cost-unit=auto or tokens with --allow-zero-cost)")
        return cost_usd, float(cost_usd), "usd"
    # cost_unit == "auto"
    if cost_usd > 0:
        return cost_usd, float(cost_usd), "usd"
    return Decimal("0"), usage.total_tokens, "tokens"


def _validate_backend_request(raw: dict[str, Any]) -> dict[str, Any]:
    missing = sorted(REQUIRED_BACKEND_KEYS - set(raw))
    if missing:
        raise ValueError(f"backend request missing fields: {missing}")
    job = wr.validate_job_id(raw["job"])
    arm = wr.validate_arm(raw["arm"])
    repo = wr.validate_repo_slug(raw["repo"])
    base_sha = wr.validate_sha1(raw["base_sha"], "base_sha")
    for field in ("model", "effort", "task"):
        val = raw.get(field)
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"invalid {field}: must be non-empty string")
    workspace_raw = raw.get("workspace_dir")
    workspace_dir = Path(workspace_raw).resolve() if isinstance(workspace_raw, str) and workspace_raw else Path.cwd().resolve()
    if not workspace_dir.is_dir():
        raise ValueError(f"workspace_dir does not exist: {workspace_dir}")

    agent_os = raw.get("agent_os")
    if agent_os is not None and not isinstance(agent_os, dict):
        raise ValueError("agent_os must be a JSON object or null")

    out: dict[str, Any] = {
        "job": job,
        "arm": arm,
        "repo": repo,
        "base_sha": base_sha,
        "model": raw["model"],
        "effort": raw["effort"],
        "task": raw["task"],
        "workspace_dir": workspace_dir,
        "agent_os": agent_os,
    }
    if "remaining_cost" in raw and raw["remaining_cost"] is not None:
        out["remaining_cost"] = raw["remaining_cost"]
    return out


def _sanitize_child_env(
    request: dict[str, Any],
    *,
    provider: str,
    prompt_file: Path | None = None,
) -> dict[str, str]:
    """Preserve arm_adapter's isolated sandbox env while scrubbing any forbidden eval vars."""
    env: dict[str, str] = {}
    for key, val in os.environ.items():
        if key.startswith(wr.FORBIDDEN_ENV_PREFIXES):
            continue
        env[key] = val

    env["SISO_EVAL_ARM"] = request["arm"]
    env["SISO_EVAL_JOB"] = request["job"]
    env["SISO_EVAL_MODEL"] = request["model"]
    env["SISO_EVAL_EFFORT"] = request["effort"]
    env["SISO_EVAL_PROVIDER"] = provider

    if request["arm"] == "stock":
        for key in AGENT_OS_ENV_KEYS:
            env.pop(key, None)
    elif isinstance(request.get("agent_os"), dict):
        meta = request["agent_os"]
        if isinstance(meta.get("mount_dir"), str):
            env["SISO_AGENT_OS_MOUNT"] = meta["mount_dir"]
        if isinstance(meta.get("hooks_manifest"), str):
            env["SISO_HOOKS_MANIFEST"] = meta["hooks_manifest"]
        if isinstance(meta.get("instructions_file"), str):
            env["SISO_AGENT_INSTRUCTIONS"] = meta["instructions_file"]

    if prompt_file is not None:
        env["SISO_PROMPT_FILE"] = str(prompt_file.resolve())
    else:
        env.pop("SISO_PROMPT_FILE", None)
    return env


def _resolve_binary(provider: str, bin_override: Path | None, env: dict[str, str]) -> str:
    if bin_override is not None:
        candidate = bin_override.resolve()
        if not candidate.is_file() or not os.access(candidate, os.X_OK):
            raise ValueError(f"--bin target is not an executable file: {candidate}")
        return str(candidate)
    found = shutil.which(provider, path=env.get("PATH"))
    if not found:
        raise ValueError(f"CLI binary for provider {provider!r} not found in PATH")
    return found


def build_provider_argv(
    provider: str,
    *,
    binary: str,
    request: dict[str, Any],
    remaining_cost: Decimal | None,
    allow_zero_cost: bool,
    cost_unit: str,
    extra_args: tuple[str, ...] = (),
) -> list[str]:
    model = request["model"]
    effort = request["effort"]
    workspace_dir: Path = request["workspace_dir"]

    if provider == "codex":
        return [
            binary,
            "exec",
            "--json",
            "--model",
            model,
            "--effort",
            effort,
            "--sandbox",
            "workspace-write",
            "--ephemeral",
            "--color",
            "never",
            "-C",
            str(workspace_dir),
            *extra_args,
            "-",
        ]
    if provider == "claude":
        cmd = [
            binary,
            "-p",
            "--output-format",
            "json",
            "--model",
            model,
            "--effort",
            effort,
            "--permission-mode",
            "bypassPermissions",
            "--no-session-persistence",
        ]
        if remaining_cost is not None and not allow_zero_cost and cost_unit != "tokens":
            cmd.extend(["--max-budget-usd", str(remaining_cost)])
        cmd.extend(extra_args)
        return cmd
    if provider == "gemini":
        return [
            binary,
            "-p",
            "",
            "--output-format",
            "json",
            "--model",
            model,
            "--yolo",
            *extra_args,
        ]
    raise ValueError(f"unsupported provider: {provider!r}")


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _write_logs(log_dir: Path | None, *, workspace_dir: Path, request: dict[str, Any], provider: str, stdout: str, stderr: str) -> None:
    if log_dir is None:
        return
    resolved_log_dir = log_dir.resolve()
    if _is_within(resolved_log_dir, workspace_dir):
        raise ValueError(f"--log-dir ({resolved_log_dir}) must stay outside workspace_dir ({workspace_dir})")
    resolved_log_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{request['job']}__{request['arm']}__{provider}"
    (resolved_log_dir / f"{stem}.stderr.log").write_text(stderr, encoding="utf-8")
    (resolved_log_dir / f"{stem}.stdout.log").write_text(stdout, encoding="utf-8")


def _terminate_process_group(proc: subprocess.Popen[str], *, kill_grace: float) -> tuple[str, str]:
    """Terminate the entire child process group (SIGTERM -> grace -> SIGKILL) and reap cleanly."""
    pgid = proc.pid
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        out, err = proc.communicate(timeout=kill_grace)
        return out or "", err or ""
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        out, err = proc.communicate(timeout=5.0)
        return out or "", err or ""
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        return "", ""


def _run_cli_process(
    cmd: list[str],
    *,
    prompt_text: str | None,
    cwd: Path,
    env: dict[str, str],
    timeout: float,
    kill_grace: float,
) -> tuple[int, str, str]:
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(cwd),
        env=env,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(input=prompt_text, timeout=timeout)
        return proc.returncode, stdout or "", stderr or ""
    except subprocess.TimeoutExpired:
        # communicate() keeps what it read before the timeout, so this is the whole output, not only the tail.
        whole_out, whole_err = _terminate_process_group(proc, kill_grace=kill_grace)
        raise BackendTimeoutError(
            f"CLI timed out after {timeout}s (process group {proc.pid} terminated)",
            stdout=whole_out,
            stderr=whole_err,
        ) from None
    except BaseException:
        if proc.poll() is None:
            _terminate_process_group(proc, kill_grace=kill_grace)
        raise


def execute_backend(
    request_raw: dict[str, Any],
    *,
    provider: str,
    bin_override: Path | None = None,
    pricing: Pricing | None = None,
    allow_zero_cost: bool = False,
    cost_unit: str = "auto",
    timeout: float = 1800.0,
    kill_grace: float = 2.0,
    log_dir: Path | None = None,
    prompt_delivery: str = "stdin",
    extra_args: tuple[str, ...] = (),
    min_cost_floor: Decimal = Decimal("0"),
) -> dict[str, Any]:
    """Run one CLI provider invocation in workspace_dir and return the validated backend JSON reply."""
    if provider not in PROVIDERS:
        raise ValueError(f"unsupported provider {provider!r}; expected one of {PROVIDERS}")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be a finite number > 0")
    if not math.isfinite(kill_grace) or kill_grace < 0:
        raise ValueError("kill_grace must be a finite number >= 0")
    if prompt_delivery not in PROMPT_DELIVERIES:
        raise ValueError(f"unsupported prompt_delivery: {prompt_delivery!r}")

    request = _validate_backend_request(request_raw)
    workspace_dir: Path = request["workspace_dir"]

    if log_dir is not None and _is_within(log_dir, workspace_dir):
        raise ValueError(f"--log-dir ({log_dir.resolve()}) must stay outside workspace_dir ({workspace_dir})")

    try:
        remaining = wr.check_budget_preflight(
            request.get("remaining_cost"),
            min_cost_floor=min_cost_floor,
        )
    except wr.BudgetExhaustedError as exc:
        return {"budget_refused": True, "error": str(exc)}

    prompt_tmp_dir: Path | None = None
    prompt_file: Path | None = None
    try:
        if prompt_delivery == "file":
            tmp_root = Path(os.environ.get("TMPDIR") or tempfile.gettempdir()).resolve()
            if _is_within(tmp_root, workspace_dir):
                tmp_root = Path(tempfile.gettempdir()).resolve()
            prompt_tmp_dir = Path(tempfile.mkdtemp(prefix="siso-prompt-", dir=str(tmp_root)))
            os.chmod(prompt_tmp_dir, 0o700)
            prompt_file = prompt_tmp_dir / "prompt.txt"
            prompt_file.write_text(request["task"], encoding="utf-8")

        child_env = _sanitize_child_env(request, provider=provider, prompt_file=prompt_file)
        binary = _resolve_binary(provider, bin_override, child_env)
        cmd = build_provider_argv(
            provider,
            binary=binary,
            request=request,
            remaining_cost=remaining,
            allow_zero_cost=allow_zero_cost,
            cost_unit=cost_unit,
            extra_args=extra_args,
        )

        stdin_payload = request["task"] if prompt_delivery == "stdin" else ""
        timed_out: BackendTimeoutError | None = None
        try:
            returncode, raw_stdout, raw_stderr = _run_cli_process(
                cmd,
                prompt_text=stdin_payload,
                cwd=workspace_dir,
                env=child_env,
                timeout=timeout,
                kill_grace=kill_grace,
            )
        except BackendTimeoutError as exc:
            timed_out = exc
            returncode, raw_stdout, raw_stderr = TIMEOUT_EXIT_CODE, exc.stdout, exc.stderr + f"\n{exc}\n"

        _write_logs(
            log_dir,
            workspace_dir=workspace_dir,
            request=request,
            provider=provider,
            stdout=raw_stdout,
            stderr=raw_stderr,
        )

        if timed_out is not None:
            # The attempt was paid for. Keep the last cost it reported, so its files are graded and the money counts.
            # Spend after that report is unknown, so this cost is a floor.
            partial = parse_timed_out_output(provider, raw_stdout)
            if partial is None:
                raise timed_out
            usage = partial
        elif returncode != 0:
            snippet = (raw_stderr.strip() or raw_stdout.strip())[:400]
            raise ValueError(f"{provider} CLI exited {returncode}: {snippet}")
        else:
            usage = parse_provider_output(provider, raw_stdout)
        try:
            cost_usd_dec, adapter_cost, resolved_unit = resolve_cost(
                usage,
                pricing=pricing,
                allow_zero_cost=allow_zero_cost,
                cost_unit=cost_unit,
            )
        except ValueError:
            if timed_out is not None:
                raise timed_out from None
            raise

        return {
            **({"timed_out": True} if timed_out is not None else {}),
            "provider": provider,
            "model": request["model"],
            "arm": request["arm"],
            "cost": adapter_cost,
            "cost_usd": _format_usd(cost_usd_dec),
            "cost_unit": resolved_unit,
            "tokens": usage.total_tokens,
            "input_tokens": usage.input_tokens,
            "cached_input_tokens": usage.cached_input_tokens,
            "output_tokens": usage.output_tokens,
        }
    finally:
        if prompt_tmp_dir is not None:
            shutil.rmtree(prompt_tmp_dir, ignore_errors=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--provider",
        choices=PROVIDERS,
        required=True,
        help="built-in CLI harness profile (codex, claude, or gemini)",
    )
    parser.add_argument("--bin", dest="bin_override", type=Path, help="override path to CLI executable")
    parser.add_argument("--price-input-per-mtok", type=str, help="Decimal USD per 1M uncached input tokens")
    parser.add_argument(
        "--price-cached-per-mtok",
        type=str,
        help="Decimal USD per 1M cached input tokens (defaults to --price-input-per-mtok)",
    )
    parser.add_argument("--price-output-per-mtok", type=str, help="Decimal USD per 1M output tokens")
    parser.add_argument(
        "--allow-zero-cost",
        action="store_true",
        help="allow flat-rate subscription runs without USD cost (records cost_usd='0.000000' and exact tokens)",
    )
    parser.add_argument(
        "--cost-unit",
        choices=COST_UNITS,
        default="auto",
        help="unit for arm_adapter cost field: auto (usd if >0 else tokens), usd, or tokens",
    )
    parser.add_argument("--timeout", type=float, default=1800.0, help="CLI timeout in seconds")
    parser.add_argument("--kill-grace", type=float, default=2.0, help="seconds between SIGTERM and SIGKILL on timeout")
    parser.add_argument("--log-dir", type=Path, help="directory outside checkout for raw CLI stdout/stderr logs")
    parser.add_argument(
        "--prompt-delivery",
        choices=PROMPT_DELIVERIES,
        default="stdin",
        help="deliver task prompt via stdin (default) or external temp file ($SISO_PROMPT_FILE)",
    )
    parser.add_argument(
        "--extra-arg",
        action="append",
        default=[],
        metavar="ARG",
        help="extra argument appended verbatim to the CLI invocation (repeatable)",
    )
    parser.add_argument(
        "--min-cost-floor",
        type=str,
        default="0",
        help="minimum remaining_cost required pre-flight before invoking CLI",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        raw_input = sys.stdin.read()
        request = wr.loads_strict(raw_input)
        pricing = resolve_pricing(
            price_input=args.price_input_per_mtok,
            price_cached=args.price_cached_per_mtok,
            price_output=args.price_output_per_mtok,
        )
        reply = execute_backend(
            request,
            provider=args.provider,
            bin_override=args.bin_override,
            pricing=pricing,
            allow_zero_cost=args.allow_zero_cost,
            cost_unit=args.cost_unit,
            timeout=args.timeout,
            kill_grace=args.kill_grace,
            log_dir=args.log_dir,
            prompt_delivery=args.prompt_delivery,
            extra_args=tuple(args.extra_arg),
            min_cost_floor=_parse_decimal(args.min_cost_floor, "--min-cost-floor"),
        )
        print(json.dumps(reply, sort_keys=True, allow_nan=False))
        return 0
    except BackendTimeoutError as exc:
        print(json.dumps({"error": str(exc), "provider": args.provider, "timed_out": True}), file=sys.stderr)
        return TIMEOUT_EXIT_CODE
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"error": str(exc), "provider": args.provider}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
