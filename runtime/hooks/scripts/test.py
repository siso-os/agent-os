"""Run independent hook and seat tests concurrently, locally or on a CI shard."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest


def cases(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from cases(item)
        else:
            yield item.id()


def run(command):
    start = time.monotonic()
    result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    sys.stdout.buffer.write(result.stdout)
    print(f"{command[0]} ({command[-1]}): {time.monotonic() - start:.2f}s", flush=True)
    return result.returncode


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shard", type=int, choices=range(1, 5))
    shard = parser.parse_args().shard
    os.environ["SISO_TOOLS_DIR"] = "../../fleet/bin"

    # Spread the two spawn-heavy guard files and the full release installs across runners.
    files = sorted(Path("tests").glob("*.test.mjs"))
    files.sort(key=lambda p: p.name not in ("fleet-hooks.test.mjs", "hooks.test.mjs"))
    loader = unittest.TestLoader()
    ids = sorted(cases(loader.discover("tests", pattern="test_*.py")))
    if loader.errors:
        sys.exit("\n".join(loader.errors))
    if not files or not ids or len(set(ids)) != len(ids):
        sys.exit("Expected hook files and unique seat tests")

    # Separate interpreters isolate tests that patch the environment and module globals.
    # Each worker amortizes the shared read-only checkout over several lifecycle tests.
    slots = min(6, max(2, (os.cpu_count() or 2) // 2)) if shard is None else 2
    if shard is not None:
        files = files[shard - 1::4]
        ids = ids[shard - 1::4]
    if not files or not ids:
        sys.exit("Empty test shard")
    os.environ["PYTHONPATH"] = os.pathsep.join(filter(None, [str(Path("tests").resolve()), os.getenv("PYTHONPATH")]))
    commands = [["node", "--test", f"--test-concurrency={slots}", *map(str, files)]]
    for i in range(min(slots, len(ids))):
        commands.append([sys.executable, "-B", "-m", "unittest", "-v", *ids[i::slots]])
    with ThreadPoolExecutor(len(commands)) as pool:
        results = list(pool.map(run, commands))
    return int(any(results))


if __name__ == "__main__":
    sys.exit(main())
