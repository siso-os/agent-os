#!/usr/bin/env python3
"""Replay a closed set of CI operations and plant one behavioral fault per task."""

import json
import sys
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


def isolated_writes(broken):
    source = {"value": 1}
    target = source if broken else source.copy()
    target["value"] = 2
    return source["value"] == 1


# Run the same assertions on correct and faulty implementations.
def checks_pass(checks, broken):
    def verify_digest(actual, pinned):
        return bool(actual) if broken else actual == pinned

    def is_integer(value):
        return str(value).isdigit() if broken else type(value) is int

    def within_limit(value, limit):
        return value < limit if broken else value <= limit

    def ready(now, event):
        return now >= event - int(broken)

    shards = range(1, 4 if broken else 5)
    tests = {
        "reject bad digest": lambda: not verify_digest("changed", "pinned"),
        "include final shard": lambda: 4 in shards,
        "reject wrong type": lambda: not is_integer("42"),
        "accept exact limit": lambda: within_limit(10, 10),
        "isolate writes": lambda: isolated_writes(broken),
        "reject premature success": lambda: not ready(3, 4),
    }
    return all(tests[name]() for name in checks)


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
    if not checks_pass(checks, False):
        raise ValueError("clean implementation failed")
    killed = not checks_pass(checks, True)
    return smells, ticks + len(checks), failures, killed


def verify(case):
    if case["checks"] != [CATCHERS[case["id"]]]:
        raise ValueError("missing or substituted regression check")
    expected = [row[0] for row in RULES[case["id"]]]
    smells, before, flakes, killed = replay(case, case["baseline"])
    if smells != expected or not killed:
        raise ValueError("baseline escaped detection or lost its catcher")
    if flakes != (2 if case["id"] == "noisy-flake-and-queue-contention" else 0):
        raise ValueError("unexpected baseline failure count")
    smells, after, failures, killed = replay(case, case["fixed"])
    if smells or failures or not killed or not 0 < after < before:
        raise ValueError(f"unsafe cut: {smells=}, {failures=}, {killed=}, {after=}")
    if case["id"] == "test-purge-with-protected-catcher":
        if case["fixed"] != ["accept exact limit"] or replay(case, [])[3]:
            raise ValueError("deleting the protected catcher must let the bug survive")
    print(f"PASS {case['id']} {len(expected)} smells -> 0, {before} -> {after} ticks, "
          f"{flakes} -> 0 failures, mutant killed in both")


def main():
    cases = json.loads(Path(__file__).with_name("fixtures.json").read_text(encoding="utf-8"))
    if sorted(case["id"] for case in cases) != sorted(RULES):
        sys.exit("expected each of the six tasks exactly once")
    for case in cases:
        try:
            verify(case)
        except (KeyError, TypeError, ValueError) as error:
            sys.exit(f"FAIL {case['id']}: {error}")


if __name__ == "__main__":
    main()
