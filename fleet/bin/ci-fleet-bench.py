#!/usr/bin/env python3
"""Rank nightly CI benchmarks and compare them with the last health snapshot.

ci-fleet-bench.py --repos project-a,project-b --with-actions --baseline yesterday.json --fail-on-drift
ci-fleet-bench.py --input fleet.json --out-json today.json --out-md today.md
"""
import argparse
import json
import math
import shlex
import shutil
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

HEALTH = "siso.fleet-ci-health/1"
FLEET = "siso.ci-bench-fleet/1"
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
        if not isinstance(name, str) or not name.strip() or name in rows:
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
    command = "siso-prompt compose --mission siso-ci-bench-and-cut --repo " + shlex.quote(first["repo"])
    dispatch = {"repo": first["repo"], "command": command, "topLever": first["topLever"]}
    return {"schema": HEALTH, "repos": ranked, "alerts": alerts, "nextDispatch": dispatch}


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
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--input", type=Path)
    source.add_argument("--repos")
    parser.add_argument("--bench-bin", help="benchmark command (default: siso-ci-bench or siso ci-bench)")
    parser.add_argument("--mode", choices=("fast", "full"), default="fast")
    parser.add_argument("--with-actions", action="store_true")
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--out-json", type=Path, default=Path("FLEET-CI-HEALTH.json"))
    parser.add_argument("--out-md", type=Path, default=Path("FLEET-CI-HEALTH.md"))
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
            cmd.extend(["--repos", args.repos, "--mode", args.mode, "--json"])
            if args.with_actions:
                cmd.append("--with-actions")
            raw = subprocess.check_output(cmd, text=True)
        snapshot = health(json.loads(raw), prior)
        summary = markdown(snapshot)
        failed = args.fail_on_drift and bool(snapshot["alerts"])
        if args.baseline and args.out_md.exists() and args.baseline.samefile(args.out_md):
            parser.error("Markdown output would overwrite baseline")
        if failed and args.baseline and args.out_json.exists() and args.baseline.samefile(args.out_json):
            print("Drift detected. Baseline preserved. See " + str(args.out_md), file=sys.stderr)
        else:
            args.out_json.write_text(json.dumps(snapshot, indent=2) + "\n")
        args.out_md.write_text(summary)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.CalledProcessError) as exc:
        parser.error(str(exc))
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
