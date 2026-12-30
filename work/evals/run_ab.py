#!/usr/bin/env python3
"""Plan or run the frozen paired evaluation. See README.md for the JSON adapter protocol."""
import argparse
from decimal import Decimal
import fcntl
import json
import math
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import uuid

if __package__:
    from . import scar_compiler, score, task_bank
else:
    import scar_compiler
    import score
    import task_bank

HERE = Path(__file__).resolve().parent
ARMS = ("ours", "stock")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def plan(args):
    contract = json.loads((HERE / "contract.json").read_text(encoding="utf-8"))
    require(contract["jobs"] == 40 and set(contract["arms"]) == set(ARMS), "unexpected evaluation contract")
    scars = HERE / "scars.json"
    require(scars.is_file(), "missing frozen scars")
    verified = scar_compiler.verify_jobs(args.jobs, scars_path=scars)
    require(verified["ok"], "invalid frozen suite: " + ", ".join(f["rule"] for f in verified["findings"]))
    jobs = score.rows(args.jobs)
    require(jobs == score.rows(HERE / contract["jobs_file"]), "jobs differ from scorer input")
    task_bank.load(args.tasks, jobs)
    require(args.model.strip() and args.effort.strip(), "model and effort must be nonempty")
    requests = {}
    probes = []
    for n, job in enumerate(jobs):
        common = {"job": job["id"], "repo": job["repo"], "base_sha": job["base"], "task": job["task"],
                  "model": args.model, "effort": args.effort, "suite_id": contract["suite_id"]}
        # The provider caches the shared prompt, so the arm that runs second pays less for it. Take turns.
        for arm in ARMS if n % 2 == 0 else ARMS[::-1]:
            request = {**common, "arm": arm}
            requests[job["id"], arm] = request
            # Only exercise the output schema in memory. Never persist or score these probes.
            probe = result_row(request, {"checkout_sha256": "0" * 64, "cost": 1},
                               {"test_bundle_sha256": job["hidden_tests_sha256"], "passed": False})
            require(set(probe) == score.ROW_KEYS, "scorer schema changed")
            probes.append(probe)
    gaps = score.job_gaps(contract, jobs) + score.result_gaps(contract, jobs, probes)
    require(not gaps, "invalid plan: " + ", ".join(gaps))
    return contract, jobs, requests


def result_row(request, attempt, test):
    return {**{k: request[k] for k in ("job", "arm", "suite_id", "base_sha", "model", "effort")},
            "cost": attempt["cost"], "checkout_sha256": attempt["checkout_sha256"],
            "test_bundle_sha256": test["test_bundle_sha256"], "passed": test["passed"]}


def unique_fields(pairs):
    fields = dict(pairs)
    require(len(fields) == len(pairs), "duplicate JSON fields")
    return fields


def invoke(cmd, payload, stage):
    proc = subprocess.run(cmd, input=json.dumps(payload) + "\n", capture_output=True, encoding="utf-8")
    require(proc.returncode == 0, f"{stage} command exited {proc.returncode}")
    reply = json.loads(proc.stdout, object_pairs_hook=unique_fields)
    require(isinstance(reply, dict), f"{stage} expected one JSON object")
    return reply


def validate_attempt(request, attempt, checkouts):
    expected = {k: v for k, v in request.items() if k != "task"}
    expected["task_sha256"] = scar_compiler.sha256_text(request["task"])
    require(all(attempt.get(k) == v for k, v in expected.items()), "arm changed a job pin, model, effort or task")
    for name in ("checkout_sha256", "artifact_sha256"):
        value = attempt.get(name)
        require(isinstance(value, str) and score.SHA256_RE.fullmatch(value), f"invalid {name}")
    checkout = attempt["checkout_sha256"]
    require(checkouts.setdefault(request["job"], checkout) == checkout, "arms used different starting checkouts")
    cost, tokens = attempt.get("cost"), attempt.get("tokens")
    require(type(cost) in (int, float) and math.isfinite(cost) and cost > 0, "invalid cost")
    require(type(tokens) is int and tokens > 0, "invalid tokens")
    # Discard logs, self-reported passes and any other adapter output.
    return {**expected, "checkout_sha256": checkout, "artifact_sha256": attempt["artifact_sha256"],
            "cost": cost, "tokens": tokens}


def read_rows(stream, requests):
    rows = {}
    for n, line in enumerate(stream, 1):
        require(line.endswith("\n"), f"incomplete line {n}")
        row = json.loads(line, object_pairs_hook=unique_fields)
        require(isinstance(row, dict), f"invalid row {n}")
        key = row.get("job"), row.get("arm")
        require(key in requests and key not in rows, f"unknown or duplicate row {n}")
        rows[key] = row
    return rows


def append(stream, row):
    stream.write(json.dumps(row, sort_keys=True, allow_nan=False) + "\n")
    stream.flush()
    os.fsync(stream.fileno())


def batch(args, contract, jobs, requests, attempts, completed):
    pending = [key for key in requests if key not in completed]
    selected = [job for job in dict.fromkeys(job for job, arm in pending) if not args.only or job in args.only][:args.max_jobs]
    keys = [key for key in pending if key[0] in selected]
    limit = Decimal(str(args.max_cost)) if args.max_cost is not None else None
    spent = sum((Decimal(str(a["cost"])) for a in attempts.values()), Decimal(0))
    require(limit is None or spent <= limit, "journal exceeds --max-cost")
    if args.plan:
        calls = sum(key not in attempts for key in keys)
        remaining = limit - spent if limit is not None else None
        require(not calls or remaining != 0, "--max-cost exhausted before next arm")
        report = {"schema": "siso.eval-plan/1", "verdict": "UNPROVEN", "suite_id": contract["suite_id"],
                  "jobs": len(jobs), "tasks_sha256": task_bank.BANK_SHA256, "arms": list(ARMS),
                  "planned_rows": len(requests), "measured_runs": len(completed), "max_jobs": args.max_jobs,
                  "batch_jobs": selected, "batch_rows": len(keys), "max_cost": args.max_cost,
                  "spent": str(spent), "remaining_cost": str(remaining) if remaining is not None else None,
                  "provider_calls": calls, "result_fields": sorted(score.ROW_KEYS)}
        validate_plan(report, contract)
        print(json.dumps(report, sort_keys=True, allow_nan=False))
    return keys, spent, limit


def validate_plan(report, contract):
    fields = {"schema", "verdict", "suite_id", "jobs", "tasks_sha256", "arms", "planned_rows", "measured_runs",
              "max_jobs", "batch_jobs", "batch_rows", "max_cost", "spent", "remaining_cost", "provider_calls",
              "result_fields"}
    require(set(report) == fields, "invalid plan fields")
    jobs = report["batch_jobs"]
    require(isinstance(jobs, list) and all(isinstance(job, str) and job for job in jobs)
            and all(type(report[k]) is int for k in ("jobs", "max_jobs", "planned_rows", "batch_rows",
                                                     "measured_runs", "provider_calls")), "invalid plan fields")
    require(report["schema"] == "siso.eval-plan/1" and report["verdict"] == "UNPROVEN"
            and report["suite_id"] == contract["suite_id"] and report["jobs"] == contract["jobs"]
            and report["tasks_sha256"] == task_bank.BANK_SHA256
            and report["arms"] == list(ARMS)
            and report["result_fields"] == sorted(score.ROW_KEYS), "invalid plan schema")
    spent, remaining = report["spent"], report["remaining_cost"]
    require(isinstance(spent, str) and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?(?:E[+-]?[0-9]+)?", spent), "invalid plan spend")
    if report["max_cost"] is None:
        require(remaining is None, "unexpected remaining budget")
    else:
        valid_limit(report["max_cost"])
        balance = Decimal(str(report["max_cost"])) - Decimal(spent)
        require(balance >= 0 and remaining == str(balance), "invalid plan balance")
    require(report["planned_rows"] == contract["jobs"] * len(ARMS)
            and 1 <= report["max_jobs"] <= contract["jobs"]
            and len(set(jobs)) == len(jobs) <= report["max_jobs"]
            and len(jobs) <= report["batch_rows"] <= len(jobs) * len(ARMS)
            and 0 <= report["provider_calls"] <= report["batch_rows"]
            and 0 <= report["measured_runs"] <= report["planned_rows"] - report["batch_rows"],
            "invalid plan counts")


def valid_limit(value):
    require(type(value) in (int, float) and math.isfinite(value) and value > 0,
            "--max-cost must be positive and finite")


def run(args, contract, jobs, requests, results, journal):
    bundles = {job["id"]: job["hidden_tests_sha256"] for job in jobs}
    checkouts = {}
    # An interrupted adapter may already have incurred cost. Reuse its idempotency key on resume.
    metadata = {"model": args.model, "effort": args.effort, "suite_id": contract["suite_id"],
                "jobs_sha256": scar_compiler.sha256_text(scar_compiler.canonical_json(jobs))}
    if not args.resume:
        if args.max_cost is not None:
            metadata["max_cost"] = args.max_cost
        append(journal, {**metadata, "run_id": uuid.uuid4().hex})
        journal.seek(0)
    line = journal.readline()
    require(line.endswith("\n"), "incomplete journal header")
    header = json.loads(line, object_pairs_hook=unique_fields)
    run_id = header.pop("run_id") if isinstance(header, dict) else None
    if args.resume and isinstance(header, dict) and "max_cost" in header:
        saved_limit = header.pop("max_cost")
        valid_limit(saved_limit)
        if args.max_cost is None:
            args.max_cost = saved_limit
    require(header == metadata and isinstance(run_id, str) and len(run_id) == 32, "resume metadata mismatch")
    for request in requests.values():
        request["run_id"] = run_id
    attempts = read_rows(journal, requests)
    completed = read_rows(results, requests)
    for key, attempt in attempts.items():
        require(validate_attempt(requests[key], attempt, checkouts) == attempt, "invalid journal fields")
    for key, row in completed.items():
        require(key in attempts and type(row.get("passed")) is bool and type(row.get("cost")) in (int, float),
                "missing attempt or invalid result")
        test = {"test_bundle_sha256": bundles[key[0]], "passed": row["passed"]}
        require(row == result_row(requests[key], attempts[key], test), "result differs from frozen attempt")
    keys, spent, limit = batch(args, contract, jobs, requests, attempts, completed)
    if args.plan:
        return 0
    commands = {"ours": args.agent_os_cmd, "stock": args.stock_cmd, "test": args.hidden_test_cmd}
    if keys:
        require(all(commands.values()), "live runs require all three adapter commands")
        commands = {key: shlex.split(value) for key, value in commands.items()}
        require(all(commands.values()), "empty adapter command")
    for key in keys:
        request = requests[key]
        job, arm = key
        if key not in attempts:
            payload = request
            if limit is not None:
                require(spent < limit, "--max-cost exhausted before next arm")
                payload = {**request, "remaining_cost": str(limit - spent)}
            reply = invoke(commands[arm], payload, arm)
            attempts[key] = validate_attempt(request, reply, checkouts)
            append(journal, attempts[key])
            spent += Decimal(str(attempts[key]["cost"]))
            require(limit is None or spent <= limit, "adapter exceeded --max-cost")
        attempt = attempts[key]
        # The independent adapter obtains the pinned hidden tests and a clean base itself.
        spec = {k: attempt[k] for k in ("job", "repo", "base_sha", "artifact_sha256")}
        test = invoke(commands["test"], spec, "hidden test")
        require(all(test.get(k) == v for k, v in spec.items()), "hidden test ran on another artifact or base")
        require(test.get("checkout_sha256") == attempt["checkout_sha256"], "hidden test checkout mismatch")
        require(test.get("test_bundle_sha256") == bundles[job], "wrong hidden test bundle")
        require(type(test.get("passed")) is bool, "hidden test must return boolean passed")
        completed[key] = result_row(request, attempt, test)
        append(results, completed[key])
    if len(completed) < len(requests):
        print(json.dumps({"verdict": "UNPROVEN", "status": "incomplete", "measured_runs": len(completed),
                          "jobs_completed": sum(all((j["id"], arm) in completed for arm in ARMS) for j in jobs),
                          "spent": str(spent)}))
        return 0
    return score.main([str(args.results)])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", "--dry-run", action="store_true")
    parser.add_argument("--max-jobs", type=int, default=1, help="unfinished paired jobs per invocation (default 1)")
    parser.add_argument("--only", type=lambda text: text.split(","), help="run only these job IDs, separated by commas")
    parser.add_argument("--max-cost", type=float, help="cumulative cost ceiling including journaled attempts")
    parser.add_argument("--jobs", type=Path, default=HERE / "jobs.jsonl")
    parser.add_argument("--tasks", type=Path, default=task_bank.DEFAULT, help="frozen public case bank")
    parser.add_argument("--model")
    parser.add_argument("--effort")
    parser.add_argument("--agent-os-cmd")
    parser.add_argument("--stock-cmd")
    parser.add_argument("--hidden-test-cmd")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--results", type=Path, default=Path("results.jsonl"))
    output.add_argument("--resume", type=Path, metavar="RESULTS")
    args = parser.parse_args(argv)
    try:
        require(1 <= args.max_jobs <= 40, "--max-jobs must be between 1 and 40")
        if args.max_cost is not None:
            valid_limit(args.max_cost)
        known = {job["id"] for job in score.rows(args.jobs)}
        require(not args.only or set(args.only) <= known, "--only names an unknown job")
        if args.plan and not args.resume:
            args.model = args.model if args.model is not None else "plan-only"
            args.effort = args.effort if args.effort is not None else "plan-only"
        require(args.model and args.effort, "live runs require --model and --effort")
        contract, jobs, requests = plan(args)
        if args.plan and not args.resume:
            batch(args, contract, jobs, requests, {}, {})
            return 0
        if not args.resume:
            require(all(cmd and cmd.strip() for cmd in (args.agent_os_cmd, args.stock_cmd, args.hidden_test_cmd)),
                    "live runs require all three adapter commands")
        args.results = args.resume or args.results
        journal = args.results.with_suffix(args.results.suffix + ".attempts")
        mode = "r" if args.plan else ("r+" if args.resume else "x+")
        with args.results.open(mode, encoding="utf-8") as results:
            fcntl.flock(results, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with journal.open(mode, encoding="utf-8") as attempts:
                return run(args, contract, jobs, requests, results, attempts)
    except (OSError, ValueError, TypeError, KeyError, OverflowError) as exc:
        print(json.dumps({"verdict": "UNPROVEN", "error": str(exc)}))
        return 2


if __name__ == "__main__":
    sys.exit(main())
