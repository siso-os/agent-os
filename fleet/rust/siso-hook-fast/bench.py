#!/usr/bin/env python3
"""Time each JS hook against siso-hook-fast on the same call, one after the other: python3 bench.py [--runs 50] [--out FILE]

Every pair must give the same answer. `doubt` is a call siso-hook-fast cannot prove: it costs Node and a little more."""
import argparse
import json
import math
import os
import platform
import subprocess
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
KIT = HERE.parents[2] / "runtime/hooks"
BIN = HERE / "target/release/siso-hook-fast"
CASES = [
    ("safety-guard", "git status", "safety-guard, allowed"),
    ("safety-guard", "git push --force origin main", "safety-guard, refused"),
    ("merge-guard", "git status", "merge-guard, allowed"),
    ("diet-router", "mkdir -p build", "diet-router, nothing to do"),
    ("diet-router", "npm test", "diet-router, through siso-diet-hook"),
    ("merge-guard", "git stash", "merge-guard, doubt"),
]


def timed(argv, text):
    start = time.perf_counter()
    out = subprocess.run(argv, input=text, capture_output=True, text=True, check=True).stdout
    return (time.perf_counter() - start) * 1000, out


def stats(ms):
    ms = sorted(ms)
    return {"p50": round((ms[(len(ms) - 1) // 2] + ms[len(ms) // 2]) / 2, 2), "p95": round(ms[math.ceil(len(ms) * 0.95) - 1], 2)}


def main():
    ask = argparse.ArgumentParser(description=__doc__)
    ask.add_argument("--runs", type=int, default=50)
    ask.add_argument("--out", type=Path)
    args = ask.parse_args()
    rows = []
    for hook, command, name in CASES:
        text = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
        node = ["node", str(KIT / f"hooks/{hook}.mjs")]
        fast = [str(BIN), hook, "--kit", str(KIT), "--fallback", f"node '{node[1]}'"]
        took = {"node": [], "rust": []}
        for _ in range(args.runs):
            (a, said_node), (b, said_rust) = timed(node, text), timed(fast, text)
            assert (json.loads(said_node or "null")) == json.loads(said_rust or "null"), name
            took["node"].append(a)
            took["rust"].append(b)
        node_ms, rust_ms = stats(took["node"]), stats(took["rust"])
        rows.append({"case": name, "command": command, "node_ms": node_ms, "rust_ms": rust_ms,
                     "faster_p50": round(node_ms["p50"] / rust_ms["p50"], 1), "faster_p95": round(node_ms["p95"] / rust_ms["p95"], 1)})
        print(f"{name:38} node {node_ms['p50']:7.2f} / {node_ms['p95']:7.2f}   rust {rust_ms['p50']:6.2f} / {rust_ms['p95']:6.2f}   {rows[-1]['faster_p50']}x / {rows[-1]['faster_p95']}x")
    receipt = {"runs": args.runs, "unit": "ms, p50 and p95 of whole processes, started from Python", "system": f"{platform.system()} {platform.machine()}",
               "cpus": os.cpu_count(), "load": [round(x, 1) for x in os.getloadavg()],
               "node": subprocess.run(["node", "--version"], capture_output=True, text=True).stdout.strip(), "rows": rows}
    if args.out:
        args.out.write_text(json.dumps(receipt, indent=1) + "\n")


if __name__ == "__main__":
    main()
