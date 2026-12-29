#!/usr/bin/env python3
"""Replay a closed set of CI operations and plant one behavioral fault per task."""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# Synthetic work units on matched inputs. A timeout is a bound, never a saving.
# Each row gives a smell, its replacement and the costs of the two operations.
RULES = {
    "gha-uncached-and-deep-fetch": [
        ("apt-get install", "restore locked packages", 12, 2),
        ("curl download", "restore verified artifact", 8, 1),
        ("fetch-depth: 0", "fetch-depth: 1", 10, 1),
        ("cancel-in-progress: false", "cancel-in-progress: true", 14, 0),
    ],
    "serial-loop-and-cap": [
        ("max-parallel: 1", "max-parallel: 4", 0, 0),
        ("for shard in 1 2 3 4; do test-shard $shard; done", "matrix: [1,2,3,4]", 0, 0),
        ("timeout-minutes: 60", "timeout-minutes: 10", 0, 0),
    ],
    "cold-compiler-and-legacy-lint": [
        ("tsc", "tsc --incremental", 18, 5),
        ("eslint", "oxlint", 12, 3),
        ("SISO_GATES_NO_CACHE=1", "SISO_GATES_NO_CACHE=0", 9, 1),
    ],
    "test-purge-with-protected-catcher": [
        ("assert True", None, 1, 0),
        ("assert x == x", None, 1, 0),
        ("skip empty", None, 1, 0),
        ("skip duplicate", None, 1, 0),
        ("sleep(5)", None, 5, 0),
    ],
    "barrel-taint-and-unpooled-tmp": [
        ("import from mixed barrel", "import from pure core", 13, 1),
        ("cpSync(tree, tmp, {recursive: true})", "pooled read-only tree with private overlay", 11, 2),
    ],
    "noisy-flake-and-queue-contention": [
        ("single-slot FIFO with stale runs", "single-slot latest PR only", 12, 0),
        ("sleep until tick 4", "wait for ready event", 0, 0),
    ],
}


CATCHERS = {
    "gha-uncached-and-deep-fetch": "reject bad digest",
    "serial-loop-and-cap": "include final shard",
    "cold-compiler-and-legacy-lint": "reject wrong type",
    "test-purge-with-protected-catcher": "accept exact limit",
    "barrel-taint-and-unpooled-tmp": "isolate writes",
    "noisy-flake-and-queue-contention": "reject premature success",
}


# Clean source, mutated source and a regression assertion. Only these trusted
# snippets become code. Candidate operations from fixtures remain data.
MUTATIONS = {
    "reject bad digest": ("actual == pinned", "bool(actual)", "self.assertFalse(check('changed', 'pinned'))"),
    "include final shard": ("range(1, 5)", "range(1, 4)", "self.assertIn(4, check())"),
    "reject wrong type": ("type(value) is int", "str(value).isdigit()", "self.assertFalse(check('42'))"),
    "accept exact limit": ("value <= limit", "value < limit", "self.assertTrue(check(10, 10))"),
    "isolate writes": ("source.copy()", "source",
                       "original = {'x': 1}\n        check(original)['x'] = 2\n        self.assertEqual(original['x'], 1)"),
    "reject premature success": ("now >= event", "now >= event - 1", "self.assertFalse(check(3, 4))"),
}
PARAMETERS = {
    "reject bad digest": "actual, pinned", "include final shard": "", "reject wrong type": "value",
    "accept exact limit": "value, limit", "isolate writes": "source", "reject premature success": "now, event",
}

REDUNDANT = """
    def test_true(self):
        self.assertTrue(True)
    def test_identity(self):
        x = 1
        self.assertEqual(x, x)
    @unittest.skip("empty")
    def test_empty(self):
        pass
    @unittest.skip("duplicate")
    def test_duplicate(self):
        pass
    def test_delay(self):
        import time
        time.sleep(0.005)
"""


def workflow(plan):
    cancel = "cancel-in-progress: false" not in plan and "single-slot FIFO with stale runs" not in plan
    steps = ""
    strategy = ""
    if "apt-get install" in plan:
        steps = "      - run: sudo apt-get install -y jq\n"
    if "tsc" in plan:
        steps = "      - run: SISO_GATES_NO_CACHE=1 tsc && eslint .\n"
    elif "tsc --incremental" in plan:
        steps = "      - run: tsc --incremental && oxlint .\n"
    if "max-parallel: 1" in plan or "max-parallel: 4" in plan:
        cap = 1 if "max-parallel: 1" in plan else 4
        strategy = f"    strategy:\n      max-parallel: {cap}\n      matrix:\n        shard: [1, 2, 3, 4]\n"
    return f"""name: checks
on: pull_request
concurrency:
  group: checks-${{{{ github.ref }}}}
  cancel-in-progress: {str(cancel).lower()}
jobs:
  test:
    runs-on: ubuntu-latest
    timeout-minutes: {60 if 'timeout-minutes: 60' in plan else 10}
{strategy}    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: {0 if 'fetch-depth: 0' in plan else 1}
{steps}      - run: python3 -B -m unittest
"""


def run_tests(repo, killed=False):
    result = subprocess.run([sys.executable, "-B", "-m", "unittest", "-v"], cwd=repo,
                            capture_output=True, text=True, timeout=20)
    log = result.stderr
    if killed:
        summaries = ("FAILED (failures=1)", "FAILED (failures=1, skipped=2)")
        valid = result.returncode == 1 and "FAIL: test_regression " in log and log.strip().endswith(summaries)
    else:
        valid = result.returncode == 0 and "Ran 0 tests" not in log
    if not valid:
        raise ValueError(f"unexpected unittest outcome ({killed=}): {log}")


def exercise(repo, case, arm, bench):
    plan = case[arm]
    catcher = case["checks"][0]
    clean, mutant, assertion = MUTATIONS[catcher]
    source = repo / "subject.py"
    signature = f"def check({PARAMETERS[catcher]}):\n    return "
    source.write_text(signature + clean + "\n")
    tests = repo / "test_subject.py"
    suite = "import unittest\nfrom subject import check\n\nclass Checks(unittest.TestCase):\n"
    purge = "assert True" in plan
    if purge:
        suite += REDUNDANT
    tests.write_text(suite + "    def test_regression(self):\n        " + assertion + "\n")
    workflows = repo / ".github/workflows"
    workflows.mkdir(parents=True)
    (workflows / "ci.yml").write_text(workflow(plan))
    # The suite scanner recognizes JavaScript test files for these two patterns.
    if purge or "cpSync(tree, tmp, {recursive: true})" in plan:
        (repo / "test").mkdir()
        sample = ("import {setTimeout as sleep} from 'node:timers/promises';\nawait sleep(5000);\n" if purge else
                  "import {cpSync} from 'node:fs';\ncpSync('fixtures', 'tmp', {recursive: true});\n")
        (repo / "test/setup.test.ts").write_text(sample)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.com",
                    "commit", "--no-gpg-sign", "-qm", arm], cwd=repo, check=True)
    run_tests(repo)
    count = None
    if bench:
        raw = subprocess.check_output([*bench, "--repo", repo, "--mode", "fast", "--json"], timeout=60)
        count = json.loads(raw)["ec1"]["smellCount"]
    source.write_text(signature + mutant + "\n")
    run_tests(repo, killed=True)
    if purge:
        tests.write_text(suite)
        run_tests(repo)  # The five redundant tests alone let the mutant survive.
    return count


def scanner():
    bench = shutil.which("siso-ci-bench")
    if bench:
        return [bench]
    root = os.environ.get("SISO_ECOSYSTEM_DIR")
    node = shutil.which("node")
    if root and node:
        script = Path(root) / "bin/siso-ci-bench.ts"
        if script.is_file():
            return [node, str(script)]
    return None


def compare_repos(case, bench):
    with tempfile.TemporaryDirectory() as tmp:
        counts = []
        for arm in ("baseline", "fixed"):
            repo = Path(tmp) / arm
            repo.mkdir()
            counts.append(exercise(repo, case, arm, bench))
    if not bench:
        return "scanner skipped (siso-ci-bench unavailable)"
    before, after = counts
    if not 0 <= after < before:
        raise ValueError(f"benchmark smells did not decrease: {before} -> {after}")
    return f"scanner {before} -> {after}"


def replay(case, plan):
    rules = RULES[case["id"]]
    smells = []
    ticks = 0
    remaining = list(plan)
    for old, new, slow, fast in rules:
        if old in remaining:
            remaining.remove(old)
            smells.append(old)
            ticks += slow
        elif new is not None:
            remaining.remove(new)  # Missing work fails closed.
            ticks += fast

    if "max-parallel: 1" in smells or any(s.startswith("for ") for s in smells):
        ticks += 4 * 6
    elif "max-parallel: 4" in plan:
        ticks += 6

    failures = 0
    if case["id"] == "noisy-flake-and-queue-contention":
        arrivals = case["ready_ticks"]
        if len(arrivals) != 10 or any(type(t) is not int or t < 1 for t in arrivals):
            raise ValueError("expected ten positive event times")
        waits = [4] * 10 if "sleep until tick 4" in smells else arrivals
        failures = sum(wait < event for wait, event in zip(waits, arrivals))
        ticks = ticks * 10 + sum(waits)

    if case["id"] == "test-purge-with-protected-catcher":
        checks = remaining
    else:
        if remaining:
            raise ValueError(f"unexpected operations {remaining}")
        checks = case["checks"]
    return smells, ticks + len(checks), failures, checks == case["checks"]


def verify(case, bench):
    if case["checks"] != [CATCHERS[case["id"]]]:
        raise ValueError("missing or substituted regression check")
    expected = [row[0] for row in RULES[case["id"]]]
    smells, before, flakes, retained = replay(case, case["baseline"])
    if smells != expected or not retained:
        raise ValueError("baseline escaped detection or lost its catcher")
    if flakes != (2 if case["id"] == "noisy-flake-and-queue-contention" else 0):
        raise ValueError("unexpected baseline failure count")
    smells, after, failures, retained = replay(case, case["fixed"])
    if smells or failures or not retained or not 0 < after < before:
        raise ValueError(f"unsafe cut: {smells=}, {failures=}, {retained=}, {after=}")
    scan = compare_repos(case, bench)
    print(f"PASS {case['id']} {len(expected)} modeled smells -> 0, {before} -> {after} ticks, "
          f"{flakes} -> 0 failures, mutant killed in both, {scan}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--require-scanner", action="store_true",
                        help="fail if the CI benchmark scanner is unavailable")
    args = parser.parse_args()
    bench = scanner()
    if args.require_scanner and not bench:
        parser.error("required scanner unavailable: install siso-ci-bench on PATH or set "
                     "SISO_ECOSYSTEM_DIR to a checkout with bin/siso-ci-bench.ts and install Node")
    cases = json.loads(Path(__file__).with_name("fixtures.json").read_text(encoding="utf-8"))
    if sorted(case["id"] for case in cases) != sorted(RULES):
        sys.exit("expected each of the six tasks exactly once")
    for case in cases:
        try:
            verify(case, bench)
        except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError) as error:
            sys.exit(f"FAIL {case['id']}: {error}")


if __name__ == "__main__":
    main()
