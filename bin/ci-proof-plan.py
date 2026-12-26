#!/usr/bin/env python3
"""Observation-mode CI proof planner for Agent OS (Python 3.12+ stdlib only).

Computes deterministic input + policy digests for macOS `runtime/voice` and
Linux `fleet` suites and emits an explicit observation-mode proof plan JSON.
Never skips execution of required CI jobs and always fails closed to `must_run`.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

PLAN_SCHEMA = "siso.ci-proof-plan/1"
RECEIPT_SCHEMA = "siso.ci-proof-receipt/1"
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
UNVERIFIED_IMAGE_VALUES = {"", "unknown", "unverified", "none", "null", "n/a"}
FRESH_EVENTS = {"push", "merge_group", "schedule", "workflow_dispatch"}
SHARED_INPUTS = (
    ".github/workflows/ci.yml",
    "layers.json",
    "SOURCES.json",
    "bin/ci-proof-plan.py",
)
IGNORED_PARTS = {".git", "__pycache__", "node_modules", ".siso"}


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_json(obj: object) -> bytes:
    return (json.dumps(obj, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n").encode("utf-8")


def _strict_loads(text: str) -> object:
    def no_dupes(pairs: list[tuple[str, object]]) -> dict[str, object]:
        out: dict[str, object] = {}
        for k, v in pairs:
            if k in out:
                raise ValueError(f"duplicate key: {k}")
            out[k] = v
        return out

    def bad_const(val: str) -> object:
        raise ValueError(f"invalid JSON constant: {val}")

    return json.loads(text, object_pairs_hook=no_dupes, parse_constant=bad_const)


def _list_repo_files(root: Path) -> list[str]:
    """Return sorted relative POSIX file paths in `root`, preferring git ls-files."""
    git_dir = root / ".git"
    if git_dir.exists():
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
        proc = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            capture_output=True,
            env=env,
        )
        if proc.returncode == 0:
            raw = proc.stdout.decode("utf-8", "surrogateescape").split("\0")
            files: list[str] = []
            for rel in raw:
                if not rel:
                    continue
                parts = Path(rel).parts
                if any(p in IGNORED_PARTS for p in parts):
                    continue
                if rel.startswith("runtime/voice/build/"):
                    continue
                full = root / rel
                if full.is_file() or full.is_symlink():
                    files.append(rel)
            return sorted(set(files))

    found: list[str] = []
    for path in root.rglob("*"):
        rel = path.relative_to(root).as_posix()
        parts = path.relative_to(root).parts
        if any(p in IGNORED_PARTS for p in parts) or rel.startswith("runtime/voice/build/"):
            continue
        if path.is_file() or path.is_symlink():
            found.append(rel)
    return sorted(set(found))


def _hash_paths(root: Path, paths: list[str]) -> tuple[str, int]:
    """Hash sorted `(path, mode, sha256)` entries; refuse symlinks escaping root."""
    root_real = root.resolve()
    h = hashlib.sha256()
    count = 0
    for rel in sorted(set(paths)):
        full = root / rel
        if not full.exists() and not full.is_symlink():
            h.update(f"{rel}\0missing\n".encode("utf-8"))
            continue
        if full.is_symlink():
            resolved = full.resolve()
            try:
                resolved.relative_to(root_real)
            except ValueError as exc:
                raise ValueError(f"symlink escapes repository root: {rel}") from exc
            target = os.readlink(full)
            h.update(f"{rel}\0120000\0{target}\n".encode("utf-8"))
            count += 1
            continue
        if not full.is_file():
            continue
        mode = "100755" if (full.stat().st_mode & 0o100) else "100644"
        digest = _sha256_bytes(full.read_bytes())
        h.update(f"{rel}\0{mode}\0{digest}\n".encode("utf-8"))
        count += 1
    return h.hexdigest(), count


def _parse_workflow_jobs(workflow_path: Path) -> dict[str, dict[str, str]]:
    """Minimal stdlib parser extracting `runs-on`, python/node versions and run lines per job."""
    result: dict[str, dict[str, str]] = {}
    if not workflow_path.is_file():
        return result
    in_jobs = False
    current_job: str | None = None
    for raw_line in workflow_path.read_text("utf-8", "replace").splitlines():
        stripped = raw_line.split("#", 1)[0].rstrip()
        if not stripped:
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        if indent == 0:
            in_jobs = stripped == "jobs:"
            current_job = None
            continue
        if not in_jobs:
            continue
        if indent == 2 and stripped.endswith(":"):
            current_job = stripped.strip()[:-1]
            result[current_job] = {}
            continue
        if current_job is None:
            continue
        entry = stripped.strip()
        for key in ("runs-on", "python-version", "node-version"):
            m = re.match(rf"^{key}:\s*['\"]?([^'\"]+)['\"]?$", entry)
            if m:
                result[current_job][key] = m.group(1).strip()
        if entry.startswith("- run:"):
            val = entry[len("- run:"):].strip()
            result[current_job].setdefault("run", val)
    return result


def _voice_default_toolchain(root: Path, workflow_job: dict[str, str]) -> str:
    makefile = root / "runtime/voice/Makefile"
    target = "unknown"
    if makefile.is_file():
        text = makefile.read_text("utf-8", "replace")
        m = re.search(r"-target\s+\$\(ARCH\)-apple-(macosx[0-9.]+)", text)
        if m:
            target = m.group(1)
    cmd = workflow_job.get("run", "make -C runtime/voice check")
    return f"swiftc-{target};cmd={cmd}"


def _fleet_default_toolchain(workflow_job: dict[str, str]) -> str:
    py = workflow_job.get("python-version", "unknown")
    node = workflow_job.get("node-version", "unknown")
    return f"python={py};node={node};cmd=fleet/bin/ci-run"


def _is_verified_image_id(value: str | None) -> bool:
    if not isinstance(value, str):
        return False
    norm = value.strip()
    return bool(norm) and norm.lower() not in UNVERIFIED_IMAGE_VALUES


def _suite_inputs(all_files: list[str], suite: str) -> tuple[list[str], list[str]]:
    shared = [p for p in SHARED_INPUTS]
    if suite == "voice":
        scoped = [p for p in all_files if p.startswith("runtime/voice/")]
        scopes = ["runtime/voice", *SHARED_INPUTS]
        return sorted(set(scoped + shared)), scopes
    if suite == "fleet":
        scoped = [
            p
            for p in all_files
            if p.startswith("fleet/") or (p.startswith("runtime/") and not p.startswith("runtime/voice/"))
        ]
        scopes = ["fleet", "runtime (excluding runtime/voice)", *SHARED_INPUTS]
        return sorted(set(scoped + shared)), scopes
    raise ValueError(f"unknown suite: {suite}")


def _policy_digest(suite: str, platform: str, image_identity: str | None, toolchain: str) -> str:
    payload = {
        "suite": suite,
        "platform": platform,
        "image_identity": image_identity,
        "toolchain": toolchain,
    }
    return _sha256_bytes(_canonical_json(payload))


def _combined_digest(suite: str, input_digest: str, policy_digest: str) -> str:
    payload = {
        "schema": PLAN_SCHEMA,
        "suite": suite,
        "input_digest": input_digest,
        "policy_digest": policy_digest,
    }
    return _sha256_bytes(_canonical_json(payload))


def _evaluate_trust(event_name: str, head_repo: str, base_repo: str, trust_scope: str) -> dict[str, object]:
    ev = event_name.strip().lower()
    head = head_repo.strip()
    base = base_repo.strip()
    scope = trust_scope.strip().lower()
    if scope == "untrusted":
        return {"trusted": False, "reason": "explicit_untrusted_scope", "head_repo": head or None, "base_repo": base or None}
    if scope == "trusted":
        if ev == "pull_request" and head and base and head != base:
            return {"trusted": False, "reason": "fork_pull_request_untrusted", "head_repo": head, "base_repo": base}
        return {"trusted": True, "reason": "explicit_trusted_scope", "head_repo": head or None, "base_repo": base or None}
    if ev == "pull_request":
        if not head or not base:
            return {"trusted": False, "reason": "missing_pr_repository_identity", "head_repo": head or None, "base_repo": base or None}
        if head != base:
            return {"trusted": False, "reason": "fork_pull_request_untrusted", "head_repo": head, "base_repo": base}
        return {"trusted": True, "reason": "same_repository_pr", "head_repo": head, "base_repo": base}
    if ev in ("local", *FRESH_EVENTS):
        return {"trusted": True, "reason": f"event_{ev}", "head_repo": head or None, "base_repo": base or None}
    return {"trusted": False, "reason": f"unknown_event_{ev or 'empty'}", "head_repo": head or None, "base_repo": base or None}


def _evaluate_fresh_policy(event_name: str, require_fresh: bool) -> dict[str, object]:
    ev = event_name.strip().lower()
    if require_fresh:
        return {"require_fresh": True, "reason": "explicit_require_fresh"}
    if ev in FRESH_EVENTS:
        return {"require_fresh": True, "reason": f"event_{ev}_requires_fresh"}
    if ev in ("pull_request", "local"):
        return {"require_fresh": False, "reason": "observation_reuse_evaluation_allowed"}
    return {"require_fresh": True, "reason": f"unknown_event_{ev or 'empty'}_requires_fresh"}


def _load_receipt(path: Path | None) -> tuple[str, dict[str, object] | None, str]:
    if path is None or not path.exists():
        return "missing", None, "no trusted receipt supplied"
    if not path.is_file():
        return "corrupted", None, "receipt path is not a regular file"
    try:
        raw = _strict_loads(path.read_text("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return "corrupted", None, f"unreadable or malformed receipt JSON: {exc}"
    if not isinstance(raw, dict) or raw.get("schema") != RECEIPT_SCHEMA:
        return "corrupted", None, f"receipt schema must equal {RECEIPT_SCHEMA}"
    if not isinstance(raw.get("suites"), dict):
        return "corrupted", None, "receipt missing suites object"
    if not isinstance(raw.get("generated_at"), str):
        return "corrupted", None, "receipt missing generated_at ISO timestamp"
    if not isinstance(raw.get("source_trusted"), bool):
        return "corrupted", None, "receipt source_trusted must be boolean"
    return "loaded", raw, "loaded"


def _parse_iso_utc(value: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(timezone.utc)


def _validate_suite_receipt(entry: object) -> dict[str, object] | None:
    if not isinstance(entry, dict):
        return None
    required_str = ("verdict", "platform", "toolchain", "input_digest", "policy_digest", "combined_digest")
    for key in required_str:
        if not isinstance(entry.get(key), str) or not entry[key].strip():
            return None
    for dkey in ("input_digest", "policy_digest", "combined_digest"):
        if not SHA256_RE.match(entry[dkey]):
            return None
    img = entry.get("image_identity")
    if img is not None and not isinstance(img, str):
        return None
    return entry


def compute_suite_state(
    root: Path,
    suite: str,
    *,
    all_files: list[str] | None = None,
    workflow_jobs: dict[str, dict[str, str]] | None = None,
    platform_override: str | None = None,
    image_identity: str | None = None,
    toolchain_override: str | None = None,
) -> dict[str, object]:
    files = all_files if all_files is not None else _list_repo_files(root)
    jobs = workflow_jobs if workflow_jobs is not None else _parse_workflow_jobs(root / ".github/workflows/ci.yml")
    job = jobs.get(suite, {})
    paths, scopes = _suite_inputs(files, suite)
    input_digest, file_count = _hash_paths(root, paths)

    if suite == "voice":
        platform = (platform_override or job.get("runs-on") or "macos-15").strip()
        toolchain = (toolchain_override or _voice_default_toolchain(root, job)).strip()
    elif suite == "fleet":
        platform = (platform_override or job.get("runs-on") or "ubuntu-24.04").strip()
        toolchain = (toolchain_override or _fleet_default_toolchain(job)).strip()
    else:
        raise ValueError(f"unknown suite: {suite}")

    img = image_identity.strip() if isinstance(image_identity, str) and image_identity.strip() else None
    img_verified = _is_verified_image_id(img)
    pol_digest = _policy_digest(suite, platform, img, toolchain)
    comb_digest = _combined_digest(suite, input_digest, pol_digest)
    return {
        "suite": suite,
        "input_digest": input_digest,
        "policy_digest": pol_digest,
        "combined_digest": comb_digest,
        "input_file_count": file_count,
        "input_scopes": scopes,
        "policy": {
            "platform": platform,
            "image_identity": img,
            "image_identity_verified": img_verified,
            "toolchain": toolchain,
        },
    }


def build_receipt(
    root: Path,
    *,
    repository: str = "siso-os/agent-os",
    source_trusted: bool = True,
    generated_at: str | None = None,
    voice_platform: str | None = None,
    voice_image_id: str | None = None,
    voice_toolchain: str | None = None,
    fleet_platform: str | None = None,
    fleet_image_id: str | None = None,
    fleet_toolchain: str | None = None,
    verdicts: dict[str, str] | None = None,
) -> dict[str, object]:
    """Create a deterministic proof receipt matching the current checkout's suite digests."""
    files = _list_repo_files(root)
    jobs = _parse_workflow_jobs(root / ".github/workflows/ci.yml")
    vmap = verdicts or {"voice": "pass", "fleet": "pass"}
    suites: dict[str, object] = {}
    for suite, plat, img, tc in (
        ("voice", voice_platform, voice_image_id, voice_toolchain),
        ("fleet", fleet_platform, fleet_image_id, fleet_toolchain),
    ):
        st = compute_suite_state(
            root,
            suite,
            all_files=files,
            workflow_jobs=jobs,
            platform_override=plat,
            image_identity=img,
            toolchain_override=tc,
        )
        pol = st["policy"]
        assert isinstance(pol, dict)
        suites[suite] = {
            "verdict": vmap.get(suite, "pass"),
            "platform": pol["platform"],
            "image_identity": pol["image_identity"],
            "toolchain": pol["toolchain"],
            "input_digest": st["input_digest"],
            "policy_digest": st["policy_digest"],
            "combined_digest": st["combined_digest"],
        }
    ts = generated_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "schema": RECEIPT_SCHEMA,
        "repository": repository,
        "source_trusted": source_trusted,
        "generated_at": ts,
        "suites": suites,
    }


def plan_ci_proof(
    root: Path,
    *,
    event_name: str = "pull_request",
    head_repo: str = "",
    base_repo: str = "",
    trust_scope: str = "auto",
    require_fresh: bool = False,
    receipt_path: Path | None = None,
    max_age_hours: float = 168.0,
    now_utc: datetime | None = None,
    voice_platform: str | None = None,
    voice_image_id: str | None = None,
    voice_toolchain: str | None = None,
    fleet_platform: str | None = None,
    fleet_image_id: str | None = None,
    fleet_toolchain: str | None = None,
) -> dict[str, object]:
    root = Path(root).resolve()
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    trust = _evaluate_trust(event_name, head_repo, base_repo, trust_scope)
    fresh = _evaluate_fresh_policy(event_name, require_fresh)
    r_status, r_doc, r_detail = _load_receipt(receipt_path)
    all_files = _list_repo_files(root)
    workflow_jobs = _parse_workflow_jobs(root / ".github/workflows/ci.yml")

    planned: dict[str, dict[str, object]] = {}
    specs = (
        ("voice", voice_platform, voice_image_id, voice_toolchain),
        ("fleet", fleet_platform, fleet_image_id, fleet_toolchain),
    )
    for suite, plat, img, tc in specs:
        st = compute_suite_state(
            root,
            suite,
            all_files=all_files,
            workflow_jobs=workflow_jobs,
            platform_override=plat,
            image_identity=img,
            toolchain_override=tc,
        )
        pol = st["policy"]
        assert isinstance(pol, dict)
        decision, reason = _decide_suite(
            suite=suite,
            state=st,
            policy=pol,
            fresh=fresh,
            trust=trust,
            base_repo=base_repo.strip(),
            receipt_status=r_status,
            receipt_doc=r_doc,
            max_age_hours=max_age_hours,
            now=now,
        )
        planned[suite] = {
            **st,
            "decision": decision,
            "execute": True,  # Observation mode NEVER skips required CI execution.
            "observation_only": True,
            "reason": reason,
            "receipt_matched": decision == "eligible_verified_hit",
        }

    return {
        "schema": PLAN_SCHEMA,
        "mode": "observation",
        "never_skip": True,
        "event_name": event_name,
        "trust": trust,
        "fresh_policy": fresh,
        "receipt": {
            "path": str(receipt_path) if receipt_path else None,
            "status": r_status,
            "detail": r_detail,
        },
        "suites": planned,
    }


def _decide_suite(
    *,
    suite: str,
    state: dict[str, object],
    policy: dict[str, object],
    fresh: dict[str, object],
    trust: dict[str, object],
    base_repo: str,
    receipt_status: str,
    receipt_doc: dict[str, object] | None,
    max_age_hours: float,
    now: datetime,
) -> tuple[str, str]:
    if fresh["require_fresh"]:
        return "must_run", "policy_requires_fresh_run"
    if not trust["trusted"]:
        return "must_run", "untrusted_source"
    if suite == "voice" and not policy["image_identity_verified"]:
        return "must_run", "unverified_macos_image_identity"
    if receipt_status == "missing":
        return "must_run", "missing_receipt"
    if receipt_status != "loaded" or receipt_doc is None:
        return "must_run", "corrupted_receipt"
    if receipt_doc.get("source_trusted") is not True:
        return "must_run", "untrusted_source"
    rec_repo = receipt_doc.get("repository")
    if base_repo and (not isinstance(rec_repo, str) or rec_repo.strip() != base_repo):
        return "must_run", "untrusted_source"
    gen_at = _parse_iso_utc(str(receipt_doc.get("generated_at", "")))
    if gen_at is None:
        return "must_run", "corrupted_receipt"
    age_sec = (now - gen_at).total_seconds()
    if age_sec < -300 or age_sec > max_age_hours * 3600:
        return "must_run", "expired_receipt"

    suites_obj = receipt_doc.get("suites")
    if not isinstance(suites_obj, dict) or suite not in suites_obj:
        return "must_run", "missing_receipt"
    entry = _validate_suite_receipt(suites_obj[suite])
    if entry is None:
        return "must_run", "corrupted_receipt"
    if entry["verdict"] != "pass":
        return "must_run", "receipt_verdict_not_pass"
    if suite == "voice" and not _is_verified_image_id(entry.get("image_identity") if isinstance(entry.get("image_identity"), str) else None):
        return "must_run", "unverified_macos_image_identity"
    if (
        entry["platform"] != policy["platform"]
        or entry["toolchain"] != policy["toolchain"]
        or entry.get("image_identity") != policy["image_identity"]
        or entry["policy_digest"] != state["policy_digest"]
    ):
        return "must_run", "platform_or_toolchain_mismatch"
    if entry["input_digest"] != state["input_digest"] or entry["combined_digest"] != state["combined_digest"]:
        return "must_run", "input_digest_changed"
    return "eligible_verified_hit", "verified_trusted_receipt_match"


def format_summary(plan: dict[str, object]) -> str:
    lines = [f"ci-proof-plan (mode={plan['mode']}, never_skip={str(plan['never_skip']).lower()}, event={plan['event_name']})"]
    suites = plan["suites"]
    assert isinstance(suites, dict)
    for name in ("voice", "fleet"):
        s = suites[name]
        lines.append(
            f"  {name:5s}: decision={s['decision']} execute={str(s['execute']).lower()} "
            f"reason={s['reason']} files={s['input_file_count']} digest={s['combined_digest'][:12]}"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    ap.add_argument("--event-name", default=os.environ.get("GITHUB_EVENT_NAME", "local"))
    ap.add_argument("--head-repo", default="")
    ap.add_argument("--base-repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    ap.add_argument("--trust-scope", choices=("auto", "trusted", "untrusted"), default="auto")
    ap.add_argument("--require-fresh", action="store_true")
    ap.add_argument("--receipt", type=Path, default=None)
    ap.add_argument("--max-age-hours", type=float, default=168.0)
    ap.add_argument("--voice-runner-os", default=None)
    ap.add_argument("--voice-image-id", default=os.environ.get("SISO_CI_MACOS_IMAGE_ID"))
    ap.add_argument("--voice-toolchain", default=os.environ.get("SISO_CI_VOICE_TOOLCHAIN"))
    ap.add_argument("--fleet-runner-os", default=None)
    ap.add_argument("--fleet-image-id", default=os.environ.get("SISO_CI_LINUX_IMAGE_ID"))
    ap.add_argument("--fleet-toolchain", default=os.environ.get("SISO_CI_FLEET_TOOLCHAIN"))
    ap.add_argument("--out", type=Path, default=None, help="write plan JSON to this file")
    ap.add_argument("--summary", action="store_true", help="print compact human summary instead of full JSON")
    ap.add_argument("--emit-receipt", action="store_true", help="emit a receipt JSON for the current checkout")
    args = ap.parse_args(argv)

    try:
        if args.emit_receipt:
            doc = build_receipt(
                args.root,
                repository=args.base_repo or "siso-os/agent-os",
                source_trusted=args.trust_scope != "untrusted",
                voice_platform=args.voice_runner_os,
                voice_image_id=args.voice_image_id,
                voice_toolchain=args.voice_toolchain,
                fleet_platform=args.fleet_runner_os,
                fleet_image_id=args.fleet_image_id,
                fleet_toolchain=args.fleet_toolchain,
            )
            payload = json.dumps(doc, indent=2, sort_keys=True) + "\n"
            if args.out:
                args.out.parent.mkdir(parents=True, exist_ok=True)
                args.out.write_text(payload, encoding="utf-8")
            else:
                sys.stdout.write(payload)
            return 0

        plan = plan_ci_proof(
            args.root,
            event_name=args.event_name,
            head_repo=args.head_repo,
            base_repo=args.base_repo,
            trust_scope=args.trust_scope,
            require_fresh=args.require_fresh,
            receipt_path=args.receipt,
            max_age_hours=args.max_age_hours,
            voice_platform=args.voice_runner_os,
            voice_image_id=args.voice_image_id,
            voice_toolchain=args.voice_toolchain,
            fleet_platform=args.fleet_runner_os,
            fleet_image_id=args.fleet_image_id,
            fleet_toolchain=args.fleet_toolchain,
        )
        payload = json.dumps(plan, indent=2, sort_keys=True) + "\n"
        if args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(payload, encoding="utf-8")
        if args.summary:
            print(format_summary(plan))
        elif not args.out:
            sys.stdout.write(payload)
        return 0
    except ValueError as exc:
        print(f"ci-proof-plan: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
