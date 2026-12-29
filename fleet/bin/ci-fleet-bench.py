#!/usr/bin/env python3
"""Rank nightly CI benchmarks and compare them with the last health snapshot.

ci-fleet-bench.py --repos project-a,project-b --with-actions --baseline yesterday.json --fail-on-drift
ci-fleet-bench.py --input fleet.json --out-json today.json --out-md today.md --out-actions actions.json
"""
import argparse
import json
import math
import os
import shlex
import shutil
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

HEALTH = "siso.fleet-ci-health/1"
FLEET = "siso.ci-bench-fleet/1"
# Checkout names relative to the fleet directory. Keep private names in the environment.
DEFAULT_REPOS = ("siso-ecosystem", "agent-os", "bedrock-machine", "great-library", "siso",
                 "siso-hosts", "siso-people-graph-data", "agency-os", "product-dev")
METRICS = {"waitSharePct": "ec2", "queueWaitP50Sec": "ec2", "smellCount": "ec1", "computeP50Sec": "ec2", "flakeRatePct": "ec4"}


def measurements(data, schema):
    if not isinstance(data, dict) or data.get("schema") != schema:
        raise ValueError(f"expected {schema}")
    reports = data.get("reports" if schema == FLEET else "repos")
    if not isinstance(reports, list) or not reports:
        raise ValueError("expected a non-empty list of reports")
    rows = {}
    for report in reports:
        name = report["repo"]
        if not isinstance(name, str) or not name.strip() or "\x00" in name or name in rows:
            raise ValueError("missing or duplicate repository name")
        row = {"repo": name}
        for key, section in METRICS.items():
            source = report[section] if schema == FLEET else report
            # Older health snapshots did not store queue time.
            value = source.get(key) if key == "queueWaitP50Sec" else source[key]
            if value is not None and (type(value) not in (int, float) or not math.isfinite(value) or value < 0):
                raise ValueError(f"invalid {key} for {name}")
            row[key] = value
        if schema == FLEET:
            stats = report["ec4"]
            row["brokenProbe"] = (
                stats.get("brokenProbe") is True
                or ((stats.get("failCount") or 0) > 0 and stats.get("passCount") == 0)
                or any(probe.get(key) not in (None, 0)
                       for probe in report.get("ec3", {}).get("probes", [])
                       for key in ("exitCode", "coldExit", "warmExit"))
            )
            levers = report.get("ec7", {}).get("topLevers", [])
            row["topLever"] = levers[0]["action"] if levers else "Review the benchmark findings."
        rows[name] = row
    return rows


def regressions(row, prior):
    if row["brokenProbe"]:
        yield "PROBE_FAILED"
    if any(prior.get(key) is not None and row[key] is None for key in ("computeP50Sec", "queueWaitP50Sec")):
        yield "TELEMETRY_MISSING"
    if (row["waitSharePct"] or 0) > 50:
        yield "HIGH_QUEUE_WAIT"
    smells = prior.get("smellCount")
    if smells is not None and row["smellCount"] is not None and row["smellCount"] > smells:
        yield "SMELL_REGRESSION"
    before, after = prior.get("computeP50Sec"), row["computeP50Sec"]
    if before is not None and after is not None and Decimal(str(after)) > Decimal(str(before)) * Decimal("1.15"):
        yield "COMPUTE_REGRESSION"
    if (row["flakeRatePct"] or 0) > 0:
        yield "FLAKE_DETECTED"


def health(data, prior):
    rows = measurements(data, FLEET)
    codes = {name: list(regressions(row, prior.get(name, {}))) for name, row in rows.items()}

    def priority(row):
        name = row["repo"]
        instability = 101 if row["brokenProbe"] else row["flakeRatePct"] or 0
        return (-len(codes[name]), -instability, -(row["waitSharePct"] or 0),
                -(row["computeP50Sec"] or 0), -(row["smellCount"] or 0), name)

    ranked = sorted(rows.values(), key=priority)
    alerts = [{"repo": r["repo"], "code": code} for r in ranked for code in codes[r["repo"]]]
    first = ranked[0]
    command = dispatch_command(first["repo"])
    dispatch = {"repo": first["repo"], "command": command, "topLever": first["topLever"]}
    return {"schema": HEALTH, "repos": ranked, "alerts": alerts, "nextDispatch": dispatch}


def dispatch_command(repo, goal=None):
    args = ["siso-prompt", "compose", "--mission", "siso-ci-bench-and-cut", "--repo", repo]
    if goal:
        args.extend(["--goal", goal])
    return shlex.join(args)


def action_queue(data, snapshot, prior):
    """One claim per repo. Keep the producer's ordered plan and rank by measured time at stake."""
    reports = {r["repo"]: r for r in data["reports"]}
    actions = []
    for row in snapshot["repos"]:
        name = row["repo"]
        report = reports[name]
        telemetry = report["ec2"]
        job = telemetry.get("slowestJob") or max(
            telemetry.get("topJobs", []), key=lambda j: j.get("computeP50") or 0, default=None)
        seconds = (job or {}).get("computeP50")
        if seconds is not None and (type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds < 0):
            raise ValueError(f"invalid job computeP50 for {name}")
        wait = row["queueWaitP50Sec"]
        previous = prior.get(name, {})
        regression = "COMPUTE_REGRESSION" in regressions(row, previous)
        zeros = report.get("ec6", {}).get("zeroAssertions")
        if zeros is not None and (not isinstance(zeros, list) or not all(isinstance(z, str) for z in zeros)):
            raise ValueError(f"invalid zeroAssertions for {name}")
        plan = report.get("cutPlan", [])
        if not isinstance(plan, list) or any(not isinstance(c.get("action"), str) or not c["action"].strip() for c in plan):
            raise ValueError(f"invalid cutPlan for {name}")
        estimate = plan[0].get("estimatedCutPct") if plan else None
        if estimate is not None and (type(estimate) not in (int, float) or not 0 <= estimate <= 100):
            raise ValueError(f"invalid cut estimate for {name}")
        if row["brokenProbe"]:
            goal = "Repair the failing benchmark probe and collect a passing baseline before cutting CI."
        elif plan:
            goal = plan[0]["action"]
            if plan[0].get("evidence"):
                goal += " Evidence: " + plan[0]["evidence"]
        elif (wait or 0) > (seconds or 0) or (row["waitSharePct"] or 0) > 50:
            goal = "Reduce queue wait by checking runner capacity and cancellation of superseded builds."
        elif seconds:
            goal = f"Profile {job['name']} ({seconds}s compute p50) and split independent checks with coverage parity."
        elif regression:
            goal = f"Find why compute p50 rose from {previous['computeP50Sec']}s to {row['computeP50Sec']}s."
        elif zeros:
            goal = f"Verify assertion coverage in {zeros[0]} with a planted defect."
        else:
            goal = row["topLever"]
        if "\x00" in goal:
            raise ValueError(f"invalid dispatch goal for {name}")
        actions.append({
            "estimatedCutPct": estimate,
            "repo": name, "action": goal, "command": dispatch_command(name, goal), "cutPlan": plan,
            "queueWaitP50Sec": wait, "waitSharePct": row["waitSharePct"], "slowestJob": job,
            "computeP50Sec": row["computeP50Sec"], "baselineComputeP50Sec": previous.get("computeP50Sec"),
            "computeRegression": regression, "brokenProbe": row["brokenProbe"], "smellCount": row["smellCount"],
            "zeroAssertionCount": len(zeros) if zeros is not None else None,
        })

    def priority(item):
        # Repair broken probes first. Rank regressions ahead of steady-state tuning.
        job = item["slowestJob"] or {}
        seconds = max(item["queueWaitP50Sec"] or 0, job.get("computeP50") or item["computeP50Sec"] or 0)
        return (not item["brokenProbe"], not item["computeRegression"], -seconds, -(item["estimatedCutPct"] or 0),
                -(item["waitSharePct"] or 0), -(item["smellCount"] or 0),
                -(item["zeroAssertionCount"] or 0), item["repo"])

    actions.sort(key=priority)
    for rank, item in enumerate(actions, 1):
        item["rank"] = rank
    return {"schema": "siso.ci-fleet-actions/1", "actions": actions}


def cell(value):
    return str(value).replace("\\", "\\\\").replace("|", "\\|").replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br>")


def markdown(snapshot):
    lines = ["# Fleet CI health", "", "| Repo | Wait % | Queue p50 (s) | Smells | Compute p50 (s) | Flakes % |",
             "| --- | ---: | ---: | ---: | ---: | ---: |"]
    for row in snapshot["repos"]:
        values = [str(row[k]) if row[k] is not None else "—" for k in METRICS]
        lines.append("| " + " | ".join([cell(row["repo"]), *values]) + " |")
    lines.extend(["", "## Alerts", ""])
    lines.extend([f'- {cell(a["repo"])} — {a["code"]}' for a in snapshot["alerts"]] or ["None"])
    dispatch = snapshot["nextDispatch"]
    lines.extend(["", "## Next dispatch", "", dispatch["topLever"], "", "```sh", dispatch["command"], "```", ""])
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--input", type=Path)
    source.add_argument("--repos", help="comma-separated checkouts (default: SISO_CI_FLEET_REPOS or nine sibling checkouts)")
    parser.add_argument("--bench-bin", help="benchmark command (default: siso-ci-bench or siso ci-bench)")
    parser.add_argument("--mode", choices=("fast", "full"), default="fast")
    parser.add_argument("--with-actions", action="store_true")
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--out-json", type=Path, default=Path("FLEET-CI-HEALTH.json"))
    parser.add_argument("--out-md", type=Path, default=Path("FLEET-CI-HEALTH.md"))
    parser.add_argument("--out-actions", type=Path, help="write ranked per-repo cuts and dispatch commands")
    parser.add_argument("--fail-on-drift", action="store_true")
    args = parser.parse_args()
    try:
        prior = measurements(json.loads(args.baseline.read_text()), HEALTH) if args.baseline else {}
        if args.input:
            raw = args.input.read_text()
        else:
            if args.bench_bin is None:
                cmd = ["siso-ci-bench"] if shutil.which("siso-ci-bench") else ["siso", "ci-bench"]
            else:
                cmd = shlex.split(args.bench_bin)
                if not cmd:
                    parser.error("empty benchmark command")
            names = args.repos if args.repos is not None else os.getenv("SISO_CI_FLEET_REPOS", ",".join(DEFAULT_REPOS))
            repos = [part.strip() for part in names.split(",")]
            if not all(repos) or len({Path(p).resolve() for p in repos}) != len(repos):
                parser.error("expected distinct, non-empty checkout paths")
            cmd.extend(["--repos", ",".join(repos), "--mode", args.mode, "--json"])
            if args.with_actions:
                cmd.append("--with-actions")
            raw = subprocess.check_output(cmd, text=True)
        data = json.loads(raw)
        snapshot = health(data, prior)
        if not args.input and len(snapshot["repos"]) != len(repos):
            parser.error("benchmark returned an incomplete fleet")
        if args.out_actions:
            for other in (args.baseline, args.input, args.out_json, args.out_md):
                if other and (other.resolve() == args.out_actions.resolve() or
                              (other.exists() and args.out_actions.exists() and other.samefile(args.out_actions))):
                    parser.error("--out-actions requires a separate file")
            queue = json.dumps(action_queue(data, snapshot, prior), indent=2, allow_nan=False) + "\n"
        summary = markdown(snapshot)
        failed = args.fail_on_drift and bool(snapshot["alerts"])
        if args.baseline and args.out_md.exists() and args.baseline.samefile(args.out_md):
            parser.error("Markdown output would overwrite baseline")
        if failed and args.baseline and args.out_json.exists() and args.baseline.samefile(args.out_json):
            print("Drift detected. Baseline preserved. See " + str(args.out_md), file=sys.stderr)
        else:
            args.out_json.write_text(json.dumps(snapshot, indent=2) + "\n")
        args.out_md.write_text(summary)
        if args.out_actions:
            args.out_actions.write_text(queue)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.CalledProcessError) as exc:
        parser.error(str(exc))
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
