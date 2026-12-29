"""Public example observations for frozen jobs. Never score these as live results."""
import argparse
import hashlib
import json
from pathlib import Path
import sys

DEFAULT = Path(__file__).with_name("tasks_40.jsonl")
BANK_SHA256 = "20d69fb11e019daec7df59a02c39dfd71b1ecabef6a83c365d09f165f8217c17"
FIELDS = {"id", "fixture_sha256", "category", "input", "expected", "regression"}


def grade(case, observed):
    """Compare JSON values without Python's implicit true == 1 conversion."""
    return json.dumps(observed, sort_keys=True, allow_nan=False) == json.dumps(case["expected"], sort_keys=True)


def load(path, jobs):
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != BANK_SHA256:
        raise ValueError("tasks differ from the frozen public case bank")
    cases = {}
    for job, line in zip(jobs, raw.splitlines(), strict=True):
        case = json.loads(line)
        if (set(case) != FIELDS or case["id"] != job["id"] or case["fixture_sha256"] != job["fixture_sha256"]
                or not isinstance(case["category"], str) or not case["category"]
                or not all(isinstance(case[k], dict) and case[k] for k in ("input", "expected", "regression"))
                or grade(case, case["regression"])):
            raise ValueError(f"invalid public case for {job['id']}")
        cases[job["id"]] = case
    return cases


def main():
    parser = argparse.ArgumentParser(description="Grade one public JSON observation from stdin")
    parser.add_argument("job", help="frozen job ID")
    args = parser.parse_args()
    try:
        jobs = [json.loads(line) for line in DEFAULT.with_name("jobs.jsonl").read_bytes().splitlines()]
        cases = load(DEFAULT, jobs)
        if args.job not in cases:
            parser.error("unknown job")
        passed = grade(cases[args.job], json.load(sys.stdin))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps({"job": args.job, "example_passed": passed, "verdict": "UNPROVEN"}))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
