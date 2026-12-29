#!/usr/bin/env python3
"""siso-scar: capture an edge case, compile it into a gate spec, verify that every scar's guard really catches its bug.

    siso-scar capture --class <slug> --owner <repo> --symptom "<one line>" --repro "<cmd>" [--evidence file:line] [--json]
    siso-scar compile [--input edge-cases.jsonl] [--out dir] [--json]
    siso-scar verify [repo_root] [--only SCAR-ID] [--json]

Exit codes: 0 pass, 1 fail-closed (refused event, stale scar, fake or red guard), 2 input error. Offline, stdlib only.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from typing import Any

from work.rinse_queue.failure_to_gate import (
    ADR0031_REPOS,
    EVENT_KINDS,
    FAILURE_EVENT_SCHEMA,
    REPO_ALIASES,
    compile_failure_batch,
    validate_failure_event,
)

SCARS_SCHEMA = "siso.scars/1"
VERIFY_SCHEMA = "siso.scar-verify/1"
COMPILE_SCHEMA = "siso.scar-compile/1"
GUARD_TIMEOUT_S = 300
TODO = "TODO:"

_CLASS_RE = re.compile(r"[a-z0-9][a-z0-9-]{1,63}")
_EVIDENCE_RE = re.compile(r"([^\s:]+)(?::\d+)?")


class InputError(Exception):
    """The command cannot start: a bad path, a bad file, a bad argument."""


def edge_cases_path(env: Any = os.environ) -> Path:
    return Path(env.get("SISO_EDGE_CASES_FILE") or "~/.local/state/siso/edge-cases.jsonl").expanduser()


# ---- capture -------------------------------------------------------------------------------------------------------

def _head_commit() -> str:
    try:
        done = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout.strip() if done.returncode == 0 else ""


def append_event(path: Path, event: dict[str, Any]) -> None:
    """One locked O_APPEND write, so events from many agents never interleave. The file is always 0600."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    row = (json.dumps(event, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
    fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        os.fchmod(fd, 0o600)
        size = os.fstat(fd).st_size
        if size and os.pread(fd, 1, size - 1) != b"\n":  # a torn last line must not swallow this one
            row = b"\n" + row
        if os.write(fd, row) != len(row):
            raise OSError(f"short write to {path}")
    finally:
        os.close(fd)


def capture(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    problems = []
    if not _CLASS_RE.fullmatch(args.fault_class):
        problems.append("--class must be a lowercase slug such as linux-host-misnamed")
    owner = REPO_ALIASES.get(args.owner.strip().lower())
    if owner is None:
        problems.append(f"--owner must be the repo that will hold the guard: {', '.join(ADR0031_REPOS)}")
    if "\n" in args.symptom.strip():
        problems.append("--symptom must be one line")
    evidence = _EVIDENCE_RE.fullmatch(args.evidence) if args.evidence else None
    if args.evidence and not evidence:
        problems.append("--evidence must be file or file:line")
    ref = args.ref or _head_commit()
    if not ref:
        problems.append("no commit to pin this to: run inside the checkout, or pass --ref <commit>")

    now = datetime.now(timezone.utc)
    identity = f"{args.fault_class}|{owner}|{args.symptom}|{time.time_ns()}|{os.getpid()}"
    event: dict[str, Any] = {
        "schema": FAILURE_EVENT_SCHEMA,
        "event_id": f"edge-{hashlib.sha256(identity.encode()).hexdigest()[:16]}",
        "kind": args.kind,
        "summary": args.symptom.strip(),
        "repo": owner or args.owner,
        "fault_class": args.fault_class,
        "captured_at": now.isoformat(timespec="seconds"),
        "repro": {
            "command": args.repro.strip(),
            "failing_ref": ref,
            "observed_error": (args.error or args.symptom).strip(),
        },
    }
    session = args.session or os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("CODEX_THREAD_ID")
    if session:
        event["session_id"] = session   # how the scar-distill hook knows this session did its part
    if evidence:
        event["evidence"] = args.evidence
        event["affected_paths"] = [evidence.group(1)]
    problems += validate_failure_event(event)
    if problems:   # reasons name the field, never the value, so a refused secret is not printed either
        return 1, {"ok": False, "reasons": problems}
    path = edge_cases_path()
    append_event(path, event)
    return 0, {"ok": True, "file": str(path), "event": event}


# ---- compile -------------------------------------------------------------------------------------------------------

def read_events(path: Path) -> tuple[list[Any], list[dict[str, Any]]]:
    events, broken = [], []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError as exc:
            broken.append({"line": number, "reasons": [f"not JSON: {exc.msg}"]})
    return events, broken


def _same_words_per_class(events: list[Any]) -> list[Any]:
    """Two agents describe one fault in two ways. Give the compiler the first wording of each (repo, class), and its own
    dedup then merges them into one gate."""
    first: dict[tuple[str, str], dict[str, Any]] = {}
    out = []
    for event in events:
        if validate_failure_event(event) or not isinstance(event.get("fault_class"), str):
            out.append(event)
            continue
        repo = str(event["repo"]).strip().lower()
        lead = first.setdefault((REPO_ALIASES.get(repo, repo), event["fault_class"]), event)
        same = {key: value for key, value in event.items() if key not in ("affected_paths", "diff_snippet")}
        same.update({key: lead[key] for key in ("summary", "affected_paths", "diff_snippet") if key in lead})
        same["repro"] = {**event["repro"], "observed_error": lead["repro"]["observed_error"]}
        out.append(same)
    return out


def scar_template(spec: dict[str, Any], events: list[dict[str, Any]]) -> dict[str, Any]:
    """A SCARS.json row to paste. `verify` refuses it while any TODO is left, so a blank never counts as a guard."""
    paths = [path for event in events for path in event.get("affected_paths", [])]
    return {
        "id": f"SCAR-{spec['dedup_key'][:8].upper()}",
        "title": events[0]["summary"],
        "machineGuard": f"{TODO} the test file that fails when this bug comes back",
        "safeToDeleteWhen": f"{TODO} what has to be true before nobody needs this guard",
        "plant": {
            "file": paths[0] if paths else f"{TODO} the file that holds the fix",
            "search": f"{TODO} the fixed code, exactly as it is, found once",
            "replace": f"{TODO} the same code with the bug put back",
        },
    }


def compile_events(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    path = Path(args.input).expanduser() if args.input else edge_cases_path()
    if not path.exists():
        if args.input:
            raise InputError(f"{path} does not exist")
        events, broken = [], []
    else:
        events, broken = read_events(path)
    batch = compile_failure_batch(_same_words_per_class(events)) if events else {"specs": [], "rejected": []}
    by_id = {event["event_id"].strip(): event for event in events if not validate_failure_event(event)}

    out = Path(args.out).expanduser() if args.out else None
    compiled, up_to_date = [], []
    for spec in batch["specs"]:
        if out:
            kept = out / f"{spec['gate_id']}.json"
            try:
                known = set(json.loads(kept.read_text(encoding="utf-8"))["source_event_ids"])
            except (OSError, ValueError, KeyError, TypeError):
                known = set()
            if known >= set(spec["source_event_ids"]):
                up_to_date.append(spec["gate_id"])
                continue
        sources = [by_id[event_id] for event_id in by_id if event_id in spec["source_event_ids"]]
        row = {
            "fault_classes": sorted({event["fault_class"] for event in sources if event.get("fault_class")}),
            "symptoms": list(dict.fromkeys(event["summary"] for event in sources)),
            "evidence": sorted({event["evidence"] for event in sources if event.get("evidence")}),
            "spec": spec,
            "scar": scar_template(spec, sources),
        }
        if out:
            out.mkdir(parents=True, exist_ok=True)
            for name, value in ((f"{spec['gate_id']}.json", spec), (f"{spec['gate_id']}.scar.json", row["scar"])):
                temporary = out / f".{name}.{os.getpid()}.tmp"
                temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                temporary.replace(out / name)
        compiled.append(row)
    rejected = broken + batch["rejected"]
    return int(bool(rejected)), {
        "schema": COMPILE_SCHEMA, "ok": not rejected, "input_events": len(events) + len(broken),
        "compiled": compiled, "up_to_date": up_to_date, "rejected": rejected,
    }


# ---- verify --------------------------------------------------------------------------------------------------------

def _inside(name: Any) -> bool:
    if not isinstance(name, str) or not name or "\\" in name:
        return False
    path = PurePosixPath(name)
    return not path.is_absolute() and ".." not in path.parts and ".git" not in path.parts


def load_scars(root: Path) -> list[dict[str, Any]]:
    try:
        data = json.loads((root / "SCARS.json").read_text(encoding="utf-8"))
    except OSError as exc:
        raise InputError(f"no readable SCARS.json in {root}") from exc
    except json.JSONDecodeError as exc:
        raise InputError(f"SCARS.json is not JSON: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema") != SCARS_SCHEMA:
        raise InputError(f"SCARS.json must have schema {SCARS_SCHEMA!r}")
    scars = data.get("scars")
    if not isinstance(scars, list) or not scars or not all(isinstance(scar, dict) for scar in scars):
        raise InputError("SCARS.json must list at least one scar")   # nothing to check is never a pass
    ids = [scar.get("id") for scar in scars]
    if not all(isinstance(one, str) and one for one in ids) or len(set(ids)) != len(ids):
        raise InputError("every scar needs its own id")
    return scars


def scar_problems(scar: dict[str, Any], root: Path) -> list[str]:
    """What makes a scar unusable before any test runs."""
    plant = scar.get("plant") if isinstance(scar.get("plant"), dict) else {}
    words = {"title": scar.get("title"), "machineGuard": scar.get("machineGuard"),
             "safeToDeleteWhen": scar.get("safeToDeleteWhen"), "plant.file": plant.get("file"), "plant.search": plant.get("search")}
    found = [f"{name} is missing" for name, value in words.items() if not isinstance(value, str) or not value.strip()]
    if not isinstance(plant.get("replace"), str):
        found.append("plant.replace is missing")
    found += [f"{name} is still a TODO" for name, value in {**words, "plant.replace": plant.get("replace")}.items()
              if isinstance(value, str) and value.startswith(TODO)]
    if found:
        return found
    for name in ("machineGuard", "plant.file"):
        path = root / words[name] if _inside(words[name]) else None
        if path is None or not path.resolve().is_relative_to(root.resolve()):
            found.append(f"{name} must be a path inside the repo")
        elif not path.is_file():
            found.append(f"{name} {words[name]} does not exist")
    if found:
        return found
    if scar["machineGuard"] == plant["file"]:
        found.append("the plant edits the guard itself, which proves nothing")
    if plant["search"] == plant["replace"]:
        found.append("plant.search and plant.replace are the same")
    if guard_command(scar["machineGuard"]) is None:
        found.append(f"no runner for {scar['machineGuard']}: a guard is a node test (.mjs, .js, .cjs) or a python unittest (.py)")
    hits = (root / plant["file"]).read_text(encoding="utf-8").count(plant["search"])
    if hits != 1:
        found.append(f"stale scar: plant.search is found {hits} times in {plant['file']}, and it must be found once")
    return found


def guard_command(guard: str) -> list[str] | None:
    suffix = PurePosixPath(guard).suffix
    if suffix in (".mjs", ".js", ".cjs"):
        return ["node", "--test", "--test-reporter=tap", guard]
    if suffix == ".py":
        return [sys.executable, "-B", "-m", "unittest", guard]
    return None


def copy_tree(root: Path, target: Path) -> None:
    """The working tree as it stands, without ignored files. The checkout itself is only ever read."""
    done = subprocess.run(["git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                          capture_output=True, text=True)
    if done.returncode:
        raise InputError(f"{root} is not a git checkout")
    for name in sorted(set(filter(None, done.stdout.split("\0")))):
        source, goal = root / name, target / name
        if not source.is_symlink() and not source.is_file():
            continue   # deleted in the working tree, or a submodule
        goal.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, goal, follow_symlinks=False)


def guard_env(tree: Path, home: Path) -> dict[str, str]:
    """What CI gives a guard, whichever seat this runs from: no session, host, overlay or token of the caller."""
    (home / "tmp").mkdir(parents=True, exist_ok=True)
    return {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(home), "TMPDIR": str(home / "tmp"), "LANG": "C.UTF-8",
            "SISO_OVERLAY": "0", "SISO_TOOLS_DIR": str(tree / "fleet/bin"), "PYTHONDONTWRITEBYTECODE": "1"}


def run_guard(guard: str, tree: Path, home: Path, timeout: float) -> dict[str, Any]:
    """Run one guard. `passed` needs a test that ran and passed; `failed` needs a test that failed, not a timeout."""
    command = guard_command(guard)
    assert command is not None
    start = time.monotonic()
    process = subprocess.Popen(command, cwd=tree, env=guard_env(tree, home), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, start_new_session=True)
    timed_out = False
    try:
        raw, _ = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        os.killpg(process.pid, signal.SIGKILL)
        raw, _ = process.communicate()
    text = raw.decode("utf-8", errors="replace")
    if command[0] == "node":
        count = {key: int(value) for key, value in re.findall(r"^# (pass|fail) (\d+)$", text, re.M)}
        ran, broke = count.get("pass", 0), count.get("fail", 0) > 0
    else:
        summary = re.findall(r"^Ran (\d+) tests? in ", text, re.M)
        skipped = re.findall(r"^OK \(.*?skipped=(\d+)", text, re.M)
        ran = int(summary[-1]) - (int(skipped[-1]) if skipped else 0) if summary else 0
        broke = bool(re.search(r"^FAILED \(", text, re.M))
    return {"passed": process.returncode == 0 and ran > 0 and not timed_out,
            "failed": process.returncode != 0 and broke and not timed_out,
            "timed_out": timed_out, "seconds": round(time.monotonic() - start, 2), "tail": text[-1500:]}


def plant_bug(scar: dict[str, Any], tree: Path) -> str:
    """Put the bug back in the copy. Returns why it cannot count: a file that no longer parses fails every test."""
    plant = scar["plant"]
    path = tree / plant["file"]
    text = path.read_text(encoding="utf-8").replace(plant["search"], plant["replace"], 1)
    path.write_text(text, encoding="utf-8")
    try:
        if path.suffix == ".json":
            json.loads(text)
        elif path.suffix == ".py":
            compile(text, plant["file"], "exec")
        elif path.suffix in (".mjs", ".js", ".cjs"):
            subprocess.run(["node", "--check", str(path)], check=True, capture_output=True, timeout=30)
    except (SyntaxError, ValueError, subprocess.SubprocessError):
        return "the planted file does not parse, so its failure proves nothing"
    return ""


def verify_scar(scar: dict[str, Any], root: Path, scratch: Path, timeout: float) -> dict[str, Any]:
    row: dict[str, Any] = {"id": scar["id"], "title": scar.get("title"), "machineGuard": scar.get("machineGuard"),
                           "clean": "not run", "planted": "not run", "noticed": False, "ok": False, "reasons": scar_problems(scar, root)}
    if row["reasons"]:
        return row
    home = Path(tempfile.mkdtemp(prefix="scar-", dir=scratch))
    clean_tree, bad_tree = home / "clean", home / "planted"
    copy_tree(root, clean_tree)
    copy_tree(root, bad_tree)
    unusable = plant_bug(scar, bad_tree)
    if unusable:
        row["reasons"] = [unusable]
        return row
    with ThreadPoolExecutor(2) as pool:
        clean_job = pool.submit(run_guard, scar["machineGuard"], clean_tree, home / "clean-home", timeout)
        bad_job = pool.submit(run_guard, scar["machineGuard"], bad_tree, home / "planted-home", timeout)
        clean, bad = clean_job.result(), bad_job.result()
    row["clean"] = "pass" if clean["passed"] else "timeout" if clean["timed_out"] else "fail"
    row["planted"] = "fail" if bad["failed"] else "timeout" if bad["timed_out"] else "pass" if bad["passed"] else "no result"
    row["seconds"] = max(clean["seconds"], bad["seconds"])
    if not clean["passed"]:
        row["reasons"].append("the guard does not pass on clean code, so it cannot prove anything")
        row["output"] = clean["tail"]
    elif not bad["failed"]:
        row["reasons"].append("fake guard: the bug was planted and no test failed")
        row["output"] = bad["tail"]
    row["ok"] = row["noticed"] = not row["reasons"]
    shutil.rmtree(home, ignore_errors=True)
    return row


def verify(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    root = Path(args.repo_root).expanduser().resolve()
    scars = load_scars(root)
    if args.only:
        scars = [scar for scar in scars if scar["id"] == args.only]
        if not scars:
            raise InputError(f"no scar {args.only} in SCARS.json")
    slots = args.jobs or min(4, max(1, (os.cpu_count() or 2) // 4))   # a scar runs two guards at once, and some guards have clocks
    with tempfile.TemporaryDirectory(prefix="siso-scar-", ignore_cleanup_errors=True) as scratch, ThreadPoolExecutor(slots) as pool:
        rows = list(pool.map(lambda scar: verify_scar(scar, root, Path(scratch), args.timeout), scars))
    noticed = sum(row["noticed"] for row in rows)
    report = {"schema": VERIFY_SCHEMA, "ok": noticed == len(rows), "scars": len(rows),
              "clean_pass": sum(row["clean"] == "pass" for row in rows), "noticed": noticed, "missed": len(rows) - noticed,
              "results": rows}
    return int(not report["ok"]), report


# ---- command line --------------------------------------------------------------------------------------------------

def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="siso-scar", description="Turn an edge case into a check that is proved to work.")
    sub = parser.add_subparsers(dest="command", required=True)

    one = sub.add_parser("capture", help="record an edge case as a siso.failure-event/1 line")
    one.add_argument("--class", dest="fault_class", required=True, metavar="SLUG", help="the kind of fault; one class makes one gate")
    one.add_argument("--owner", required=True, help=f"the repo that will hold the guard: {', '.join(ADR0031_REPOS)}")
    one.add_argument("--symptom", required=True, help="what went wrong, in one line")
    one.add_argument("--repro", required=True, help="the command that shows it")
    one.add_argument("--evidence", help="file or file:line")
    one.add_argument("--error", help="the error text seen (default: the symptom)")
    one.add_argument("--ref", help="a commit that has the fault (default: HEAD here)")
    one.add_argument("--kind", choices=sorted(EVENT_KINDS), default="production_failure")
    one.add_argument("--session", help="session id (default: the one this shell belongs to)")
    one.set_defaults(run=capture)

    many = sub.add_parser("compile", help="turn captured edge cases into gate specs and SCARS.json templates")
    many.add_argument("--input", help="default: $SISO_EDGE_CASES_FILE or ~/.local/state/siso/edge-cases.jsonl")
    many.add_argument("--out", help="write each spec and template here, and skip those already written")
    many.set_defaults(run=compile_events)

    check = sub.add_parser("verify", help="plant each scar's bug in a copy and prove its guard fails")
    check.add_argument("repo_root", nargs="?", default=".")
    check.add_argument("--only", metavar="SCAR-ID")
    check.add_argument("--jobs", type=int, help="scars at once (default: a quarter of the cores, at most 4)")
    check.add_argument("--timeout", type=float, default=GUARD_TIMEOUT_S, help="seconds for one guard run")
    check.set_defaults(run=verify)
    for command in (one, many, check):
        command.add_argument("--json", action="store_true", help="print the full result as JSON")
    return parser


def _say(command: str, report: dict[str, Any]) -> str:
    if command == "capture":
        return f"captured {report['event']['event_id']} in {report['file']}" if report["ok"] else "\n".join(["refused:", *report["reasons"]])
    if command == "compile":
        lines = [f"{row['spec']['gate_id']}  {row['spec']['occurrence_count']}x  {row['symptoms'][0]}" for row in report["compiled"]]
        lines += [f"rejected {row.get('event_id') or row.get('line') or row.get('index')}: {'; '.join(row['reasons'])}" for row in report["rejected"]]
        return "\n".join([*lines, f"{len(report['compiled'])} compiled, {len(report['up_to_date'])} up to date, {len(report['rejected'])} rejected"])
    lines = [f"{'noticed' if row['noticed'] else 'MISSED '}  {row['id']}  {'; '.join(row['reasons']) or row['title']}" for row in report["results"]]
    return "\n".join([*lines, f"{report['noticed']} noticed, {report['missed']} missed"])


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        code, report = args.run(args)
    except (InputError, OSError, UnicodeDecodeError) as exc:
        code, report = 2, None
        print(json.dumps({"ok": False, "error": str(exc)}) if args.json else f"siso-scar: {exc}", file=sys.stdout if args.json else sys.stderr)
    if report is not None:
        print(json.dumps(report, indent=2, ensure_ascii=False) if args.json else _say(args.command, report))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
