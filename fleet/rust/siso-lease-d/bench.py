#!/usr/bin/env python3
"""Time the Python lease server and siso-lease-d on this machine, turn about, and both command lines against one server.

  cargo build --release && cargo build --release --example load
  python3 bench.py [--turns 7] [--rounds 10] [--out bench-receipt.json]

One turn is a run of examples/load.rs against each server. Every figure is the median over the turns of that run's own
p50 or p95, so one bad moment of a busy machine does not decide it. Servers, databases and settings are temporary."""
import argparse
import datetime
import json
import math
import os
from pathlib import Path
import platform
import re
import statistics
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
RUST = [str(HERE / "target/release/siso-lease-d")]
LOAD = str(HERE / "target/release/examples/load")
PYTHON = [sys.executable, "-B", str(HERE.parent.parent / "bin/siso-lease-plane")]
OPS = ("claim", "list", "check", "release", "all")


def serve(command, db, env):
    p = subprocess.Popen([*command, "--db", db, "serve", "--port", "0", "--coordinator-id", "bench"], env=env,
                         stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    return p, re.search(r"http://[\d.:]+", p.stderr.readline())[0]


def largest_mib(p):
    try:
        found = re.search(r"VmHWM:\s+(\d+) kB", Path(f"/proc/{p.pid}/status").read_text())
        return round(int(found[1]) / 1024, 1)
    except OSError:
        return None


def middle(runs):
    out = {"per_second": statistics.median(r["per_second"] for r in runs),
           "requests": sum(r["requests"] for r in runs), "failed": sum(r["failed"] for r in runs)}
    return out | {op: {p: round(statistics.median(r[op][p] for r in runs), 3) for p in ("p50", "p95")} for op in OPS}


def load_run(url, agents, rounds, fill, env):
    argv = [LOAD, url, str(agents), str(rounds), "--fill", str(fill)]
    return json.loads(subprocess.run(argv, env=env, capture_output=True, text=True, check=True).stdout)


def once(argv, env):
    begin = time.perf_counter()
    subprocess.run(argv, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    return (time.perf_counter() - begin) * 1000


def summary(ms):
    ms = sorted(ms)
    return {"p50": round(ms[math.ceil(.5 * len(ms)) - 1], 2), "p95": round(ms[math.ceil(.95 * len(ms)) - 1], 2), "min": round(ms[0], 2)}


def load():
    return [round(v, 2) for v in os.getloadavg()]


cli = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
cli.add_argument("--turns", type=int, default=7)
cli.add_argument("--rounds", type=int, default=10)
cli.add_argument("--runs", type=int, default=30, help="of each command line")
cli.add_argument("--fill", type=int, default=20, help="leases that are there all the time")
cli.add_argument("--out", type=Path)
opt = cli.parse_args()
receipt = dict(schema="siso-lease-d.bench/1", at=datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
               machine=f"{platform.system()} {platform.machine()}, {os.cpu_count()} processors", python=platform.python_version(),
               turns=opt.turns, rounds=opt.rounds, standing_leases=opt.fill, binary_bytes=Path(RUST[0]).stat().st_size, load_before=load())
with tempfile.TemporaryDirectory(prefix="lease-bench-") as folder:
    env = {k: v for k, v in os.environ.items() if not k.startswith("SISO_")} | {"HOME": folder, "SISO_LEASE_CONFIG": "off"}
    (py, py_url), (rs, rs_url) = (serve(c, f"{folder}/{n}.sqlite", env) for n, c in enumerate((PYTHON, RUST)))
    try:
        for url in (py_url, rs_url):
            load_run(url, 5, 2, opt.fill, env)  # untimed
        got = {"python_50": [], "rust_50": [], "rust_200": []}
        for turn in range(opt.turns):
            todo = [("python_50", py_url, 50), ("rust_50", rs_url, 50), ("rust_200", rs_url, 200)]
            for name, url, agents in todo if turn % 2 == 0 else todo[::-1]:
                got[name].append(load_run(url, agents, opt.rounds, opt.fill, env) | {"load": load()[0]})
        receipt["servers"] = {k: middle(v) for k, v in got.items()}
        old, new = receipt["servers"]["python_50"], receipt["servers"]["rust_50"]
        receipt["times_faster_at_50"] = {op: {p: round(old[op][p] / new[op][p], 1) for p in ("p50", "p95")} for op in OPS}
        receipt["times_faster_at_50"]["per_second"] = round(new["per_second"] / old["per_second"], 1)
        receipt["largest_mib"] = {"python": largest_mib(py), "rust": largest_mib(rs)}
        receipt["every_turn"] = {k: [{"load": r["load"], "per_second": r["per_second"], **r["all"]} for r in v] for k, v in got.items()}
        # Single commands, both against the Rust server, with some leases in it.
        for n in range(opt.fill):
            once([*RUST, "--url", rs_url, "claim", "--owner", f"o{n}", "--repo", "app", "--paths", f"d{n}/**"], env)
        receipt["commands"] = {}
        for name, argv in (("list --json", ["list", "--json"]), ("check", ["check", "--repo", "app", "--paths", "x/a.py"])):
            ms = {"python": [], "rust": [], "empty_program": []}
            for _ in range(opt.runs + 1):
                ms["python"].append(once([*PYTHON, "--url", rs_url, *argv], env))
                ms["rust"].append(once([*RUST, "--url", rs_url, *argv], env))
                ms["empty_program"].append(once(["/usr/bin/true"], env))
            both = {k: summary(v[1:]) for k, v in ms.items()}
            receipt["commands"][name] = both | {"times_faster": {p: round(both["python"][p] / both["rust"][p], 1) for p in ("p50", "p95")}}
    finally:
        for p in (py, rs):
            p.terminate()
            p.wait()
receipt["load_after"] = load()
if opt.out:
    opt.out.write_text(json.dumps(receipt, indent=2) + "\n")
print(json.dumps(receipt, indent=2))
