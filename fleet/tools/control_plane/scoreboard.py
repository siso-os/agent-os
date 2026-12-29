#!/usr/bin/env python3
"""The scoreboard: every benchmark is a command that prints a number. This runs them, keeps every answer, and says
what went up, what went down and by how much. No number is typed in by hand and no agent's opinion moves one.

  siso-leverage measure [--domain D] [--id ID,...] [--repos DIR | --repo NAME=PATH] [--at "3 days ago"] [--dry]
  siso-leverage board   [--domain D] [--md] [--json]

leverage/measured.jsonl  one benchmark a line: what it means for a person, which way is better, and its command.
leverage/runs.jsonl      the first answers, one a line: value, code version, its date, machine.
~/.local/state/siso/leverage/runs.jsonl  every answer since, on this machine.

A command that fails, or prints no number, is written down as "could not be measured". It never becomes a 0.
Times and memory are compared on the same machine and the same Node only. The first answer is the start; the last is now.
`--at` runs them on the code of an earlier day, so a gain can be shown from real old code. A command that asks a service
with a memory (GitHub) says "as_of": true and reads the moment from AS_OF.
Runs by itself too (python3 scoreboard.py ...), so a machine without this repo can measure.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import functools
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

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1] / "leverage"
KEPT = "~/.local/state/siso/leverage/runs.jsonl"
NUMBER = re.compile(r"-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?")
MACHINE_UNITS = {"ms", "s", "us", "ns", "min", "MB", "MiB", "GB"}  # what the machine decides together with the code
KEYS = {"id", "title", "domain", "unit", "direction", "run"}
NOISE = 0.10  # a time or memory change smaller than this is the machine or the day, not us
SHOWN = "up-to-date"  # the domain that says who runs which version: distance, not speed


def rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()] if path.exists() else []


def problems(marks: list[dict]) -> list[str]:
    out, seen = [], set()
    for m in marks:
        name = m.get("id", "?")
        if KEYS - m.keys():
            out.append(f"{name}: missing {', '.join(sorted(KEYS - m.keys()))}")
            continue
        if name in seen:
            out.append(f"{name}: written twice")
        seen.add(name)
        if m["direction"] not in ("lower_is_better", "higher_is_better"):
            out.append(f"{name}: direction must be lower_is_better or higher_is_better")
        if not m["run"].get("cmd") or not m["run"].get("repo"):
            out.append(f"{name}: run needs a repo and a cmd")
        elif ".." in m["run"]["cmd"] and "reads" not in m["run"]:
            out.append(f"{name}: it looks outside its folder, so say in reads which folders it needs")
    return out + [f"{m['id']}: partner {m['partner']} does not exist" for m in marks
                  if m.get("partner") and m["partner"] not in seen]


INSTALLED = ("node_modules", "browser")  # what these need runs only where the packages are installed


def by_machine(mark: dict) -> bool:
    return mark["unit"] in MACHINE_UNITS and not mark.get("same_anywhere")


def git(path: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, timeout=120)
    return done.stdout.strip() if done.returncode == 0 else ""


def ask(mark: dict, repo: Path, root: Path, limit: float, repos_dir: Path, as_of: str = "") -> dict:
    """Runs one command. A number, or the reason there is none."""
    env = dict(os.environ, MARKS=str((root / "marks").resolve()), REPOS=str(repos_dir), AS_OF=as_of, LC_ALL="C", NO_COLOR="1")
    start = dt.datetime.now(dt.timezone.utc)
    said = {"id": mark["id"], "at": start.strftime("%Y-%m-%dT%H:%M:%SZ")}
    try:
        done = subprocess.run(["bash", "-o", "pipefail", "-c", mark["run"]["cmd"]], cwd=repo / mark["run"].get("cwd", "."),
                              env=env, capture_output=True, text=True, timeout=limit)
        lines = [line for line in done.stdout.splitlines() if line.strip()]
        found = NUMBER.findall(lines[-1]) if lines else []
        value = float(found[-1]) if found else math.nan
        if done.returncode == 0 and math.isfinite(value):
            said["value"] = int(value) if value == int(value) else round(value, 4)
        else:
            told = [line.strip() for line in done.stderr.splitlines() if line.strip()]
            why = next((line for line in told if "rror" in line), told[-1] if told else "printed no number")
            said.update(value=None, error=f"exit {done.returncode}: {why}"[:160])
    except (subprocess.TimeoutExpired, OSError) as error:
        said.update(value=None, error=(f"took longer than {limit:g} s" if isinstance(error, subprocess.TimeoutExpired)
                                       else str(error)[:160]))
    said["seconds"] = round((dt.datetime.now(dt.timezone.utc) - start).total_seconds(), 2)
    return said


@functools.cache
def node() -> str:
    """The Node these commands run on. A newer one alone can make our code look a third faster."""
    try:
        return subprocess.run(["node", "-v"], capture_output=True, text=True, timeout=20).stdout.strip().lstrip("v").split(".")[0]
    except (OSError, subprocess.TimeoutExpired):
        return ""


def same_packages(here: Path, sha: str, cwd: str) -> bool:
    """Are the packages installed in this copy the ones that code asks for?"""
    for lock in ("package-lock.json", "bun.lock", "pnpm-lock.yaml", "yarn.lock"):
        file = here / cwd / lock
        if file.exists():
            return git(here, "hash-object", str(file)) == git(here, "rev-parse", f"{sha}:./{lock}" if cwd == "." else f"{sha}:{cwd}/{lock}")
    return False


def ready(name: str, mine: list[dict], here: Path | None, when: str | None, old: list) -> tuple[Path, list[dict], dict] | None:
    """A folder that holds main (or an earlier day's main) exactly, what can be measured in it, and which code it is."""
    if when:
        mine = [m for m in mine if m["run"].get("as_of") or m["run"].get("needs", "nothing") in ("nothing", "node_modules")]
    if not here or not (here / ".git").exists():
        print(f"{name}: no copy on this machine, {len(mine)} left out", file=sys.stderr)
        return None
    git(here, "fetch", "-q", "origin", "main")
    sha = git(here, "rev-list", "-1", *([f"--before={when}"] if when else []), "origin/main")
    if not sha or not mine:
        print(f"{name}: nothing to measure{' as of ' + when if when else ''}", file=sys.stderr)
        return None
    # What needs installed packages borrows them from this copy or a sister copy, if that code asks for exactly these.
    copies = [here] + [Path(line[9:]) for line in git(here, "worktree", "list", "--porcelain").splitlines() if line.startswith("worktree ")]
    lend = {}
    for cwd in {m["run"].get("cwd", ".") for m in mine if m["run"].get("needs") in INSTALLED}:
        if found := next((c for c in copies if (c / cwd / "node_modules").exists() and same_packages(c, sha, cwd)), None):
            lend[cwd] = found / cwd / "node_modules"
    left = [m for m in mine if m["run"].get("needs") in INSTALLED and m["run"].get("cwd", ".") not in lend]
    if left:
        print(f"{name}: no installed packages that fit this code, {len(left)} left out", file=sys.stderr)
        mine = [m for m in mine if m not in left]
    part = git(here, "config", "core.sparseCheckout") == "true"
    borrowed = any(there != here / cwd / "node_modules" for cwd, there in lend.items())
    if part or borrowed or sha != git(here, "rev-parse", "HEAD") or git(here, "status", "--porcelain", "-uno"):
        # Somebody works here, it is an older day, or this copy holds only some folders: read main in a folder of its own.
        folder = Path(tempfile.mkdtemp(prefix="marks-")) / "checkout"
        old.append((here, folder))
        subprocess.run(["git", "-C", str(here), "worktree", "add", "-q", "--detach", "--no-checkout", str(folder), sha], check=True)
        reads = {r for m in mine for r in m["run"].get("reads", [m["run"].get("cwd", ".")])}
        if part:
            some = ["set", *sorted(reads)] if "." not in reads else ["disable"]
            subprocess.run(["git", "-C", str(folder), "sparse-checkout", *some], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(folder), "checkout", "-q", "--detach", sha], check=True)
        for cwd, there in lend.items():
            (folder / cwd / "node_modules").symlink_to(there.resolve())
        here = folder
    return here, mine, {"sha": sha[:12], "code_at": git(here, "log", "-1", "--format=%cI", sha), "host": platform.node().split(".")[0], "node": node()}


def measure(marks: list[dict], repos: dict[str, Path], root: Path, when: str | None = None, limit: float = 120) -> list[dict]:
    """Counts run side by side; times run alone, after them, five times over, and the fastest counts: a busy
    machine only ever makes a number worse."""
    old: list[tuple[Path, Path]] = []
    home = next(iter(repos.values())).parent if repos else Path.home()
    names = sorted({m["run"]["repo"] for m in marks})
    try:
        with ThreadPoolExecutor(max(2, (os.cpu_count() or 2) // 2)) as pool:
            made = [r for r in pool.map(lambda n: ready(n, [m for m in marks if m["run"]["repo"] == n], repos.get(n), when, old), names) if r]
            jobs = [(m, here, code) for here, mine, code in made for m in mine]
            answers = list(pool.map(lambda j: {**ask(j[0], j[1], root, limit, home, j[2]["code_at"] if when else ""), **j[2]}, [j for j in jobs if not by_machine(j[0])]))
        for m, here, code in (j for j in jobs if by_machine(j[0])):
            five = [ask(m, here, root, limit, home) for _ in range(5)]
            answers.append({**(next((t for t in five if t["value"] is None), None) or min(five, key=lambda t: t["value"])), **code})
        return answers
    finally:
        for here, folder in old:
            subprocess.run(["git", "-C", str(here), "worktree", "remove", "--force", str(folder)], capture_output=True)
            try:
                folder.parent.rmdir()
            except OSError:
                pass


def moment(run: dict) -> dt.datetime:
    return dt.datetime.fromisoformat((run.get("code_at") or run["at"]).replace("Z", "+00:00"))


def gain(mark: dict, start: float, now: float) -> float | None:
    """How many times better. None when one side is 0: 'from 5 to 0' is a fact, a multiplier of it is not."""
    if start == now:
        return 1.0
    if start <= 0 or now <= 0:
        return None
    return start / now if mark["direction"] == "lower_is_better" else now / start


def standing(mark: dict, runs: list[dict], today: dt.datetime) -> dict:
    mine = sorted((r for r in runs if r["id"] == mark["id"]), key=lambda r: (moment(r), r["at"]))
    out = {k: mark.get(k) for k in ("id", "title", "domain", "unit", "direction", "why", "partner")}
    good = [r for r in mine if r["value"] is not None]
    if good and by_machine(mark):
        good = [r for r in good if (r["host"], r.get("node")) == (good[-1]["host"], good[-1].get("node"))]
    if mine and (not good or max(mine, key=lambda r: r["at"])["value"] is None):
        out["error"] = max(mine, key=lambda r: r["at"]).get("error", "no number")
    if not good:
        return {**out, "state": "not measured"}
    first, last = good[0], good[-1]
    x = gain(mark, first["value"], last["value"])
    change = 0 if first["value"] == last["value"] else (1 if (last["value"] < first["value"]) == (mark["direction"] == "lower_is_better") else -1)
    if mark["unit"] in MACHINE_UNITS and x is not None and abs(math.log(x)) < math.log(1 + NOISE):
        change = 0
    return {**out, "start": first["value"], "start_at": moment(first).date().isoformat(), "now": last["value"],
            "now_at": last["at"], "sha": last["sha"], "x": x and round(x, 4), "answers": len(good),
            "state": "first number" if len({r["sha"] for r in good}) < 2 else ("same", "better", "worse")[change],
            "old": (today - dt.datetime.fromisoformat(last["at"].replace("Z", "+00:00"))).days >= 7}


def board(marks: list[dict], runs: list[dict], by_hand: int = 0) -> dict:
    today = dt.datetime.now(dt.timezone.utc)
    all_ = [standing(m, runs, today) for m in marks]
    state = {r["id"]: r["state"] for r in all_}
    for r in all_:
        r["look"] = r["state"] == "better" and state.get(r["partner"]) == "worse"
    domains = []
    for name in sorted({r["domain"] for r in all_} - {SHOWN}):
        mine = [r for r in all_ if r["domain"] == name]
        moved = [r["x"] for r in mine if r["state"] in ("same", "better", "worse") and r["x"]]
        domains.append({"domain": name, "benchmarks": len(mine), **{s: sum(r["state"] == s for r in mine) for s in (
            "better", "same", "worse", "first number", "not measured")},
            "middle_x": round(statistics.median(moved), 2) if moved else None, "best_x": max(moved) if moved else None})
    return {"at": today.strftime("%Y-%m-%d %H:%MZ"), "benchmarks": len(marks), "by_hand": by_hand, "domains": domains, "rows": all_}


def said(r: dict) -> str:
    if r["state"] == "not measured":
        return f"could not be measured: {r.get('error', 'never run')}"
    unit = "" if r["unit"] in ("count", "ratio") else f" {r['unit']}"
    if r["state"] == "first number":
        return f"{r['now']:g}{unit}"
    times = "" if r["state"] == "same" else (f", {r['x']:.3g}x" if r["x"] and r["x"] >= 1 else f", {1 / r['x']:.2g}x worse" if r["x"] else "")
    return f"{r['start']:g} → {r['now']:g}{unit}{times} (since {r['start_at']})"


def show(b: dict, md: bool = False) -> str:
    measured = [r for r in b["rows"] if r["state"] != "not measured"]
    out = [f"# SISO scoreboard, {b['at']}" if md else f"SISO scoreboard, {b['at']}", "",
           f"{b['benchmarks']} benchmarks with a command, {len(measured)} measured. {b['by_hand']} older ones were typed in by hand and cannot be run again.", ""]
    head = ("Domain", "Benchmarks", "Better", "Same", "Worse", "First number", "No number", "Middle gain", "Best gain")
    x = lambda v: "-" if v is None else f"{v:.3g}x"
    table = [[d["domain"], d["benchmarks"], d["better"], d["same"], d["worse"], d["first number"], d["not measured"], x(d["middle_x"]), x(d["best_x"])] for d in b["domains"]]
    if md:
        out += ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)] + ["| " + " | ".join(map(str, t)) + " |" for t in table]
    else:
        wide = [max(len(str(t[i])) for t in [head, *table]) for i in range(len(head))]
        out += ["  ".join(str(c).ljust(w) if i == 0 else str(c).rjust(w) for i, (c, w) in enumerate(zip(t, wide))) for t in [head, *table]]
    far = lambda r: -abs(math.log(r["x"])) if r.get("x") else -99
    parts = [("Who is up to date", [r for r in b["rows"] if r["domain"] == SHOWN], None),
             ("Got worse", sorted((r for r in measured if r["state"] == "worse" and r["domain"] != SHOWN), key=far), None),
             ("Got better", sorted((r for r in measured if r["state"] == "better" and r["domain"] != SHOWN), key=far), 15),
             ("Better, but its partner number got worse: look before you believe it", [r for r in b["rows"] if r["look"]], None),
             ("Could not be measured", [r for r in b["rows"] if r["state"] == "not measured" and r["domain"] != SHOWN], 10),
             ("Not measured for a week or more", [r for r in measured if r["old"]], 10)]
    for name, some, most in parts:
        if some:
            out += ["", f"## {name}", ""] if md else ["", f"{name}:"]
            out += [f"{'- ' if md else '  '}{r['title']}: {said(r)}{'' if md else '  [' + r['id'] + ']'}" for r in some[:most]]
            if most and len(some) > most:
                out.append(f"{'- ' if md else '  '}and {len(some) - most} more")
    return "\n".join(out)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="siso-leverage", description=__doc__.split("\n\n")[0])
    ap.add_argument("--dir", default=str(ROOT))
    sub = ap.add_subparsers(dest="cmd", required=True)
    m, b = sub.add_parser("measure"), sub.add_parser("board")
    for p in (m, b):
        p.add_argument("--domain", default="")
        p.add_argument("--id", default="")
    m.add_argument("--repos", default=str(Path.home() / "Projects"), help="the folder that holds the repos")
    m.add_argument("--repo", action="append", default=[], metavar="NAME=PATH")
    m.add_argument("--at", help='measure the code as it was then, for example "3 days ago"')
    m.add_argument("--limit", type=float, default=120, help="seconds one command may take")
    m.add_argument("--dry", action="store_true", help="show the answers, keep nothing")
    b.add_argument("--md", action="store_true")
    b.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    root = Path(a.dir)
    # The installed copy of this repo must stay clean, so its answers go beside our other data. A folder of your own keeps its own.
    kept = root / "runs.jsonl" if root.resolve() != ROOT.resolve() else Path(os.environ.get("SISO_SCOREBOARD_RUNS", KEPT)).expanduser()
    marks = rows(root / "measured.jsonl")
    if wrong := problems(marks):
        print("\n".join(wrong), file=sys.stderr)
        return 2
    marks = [k for k in marks if (not a.domain or k["domain"] == a.domain) and (not a.id or k["id"] in a.id.split(","))]
    if a.cmd == "board":
        made = board(marks, rows(root / "runs.jsonl") + (rows(kept) if kept != root / "runs.jsonl" else []), len(rows(root / "benchmarks.jsonl")))
        print(json.dumps(made, indent=1) if a.json else show(made, a.md))
        return 0
    repos = {p.name: p for p in Path(a.repos).iterdir()} if Path(a.repos).is_dir() else {}
    repos.update((name, Path(path).expanduser()) for name, path in (r.split("=", 1) for r in a.repo))
    answers = measure(marks, repos, root, a.at, a.limit)
    if not a.dry:
        kept.parent.mkdir(parents=True, exist_ok=True)
        with open(kept, "a") as file:  # old code that cannot answer says nothing about today
            file.writelines(json.dumps(r) + "\n" for r in answers if not (a.at and r["value"] is None))
    title = {k["id"]: k["title"] for k in marks}
    for r in answers:
        print(f"{'-' if r['value'] is None else format(r['value'], 'g'):>12}  {title[r['id']]}{'  (' + r['error'] + ')' if r['value'] is None else ''}")
    bad = sum(r["value"] is None for r in answers)
    print(f"{len(answers) - bad} measured, {bad} could not be measured{', nothing kept' if a.dry else ''}")
    return 0 if answers and not bad else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
