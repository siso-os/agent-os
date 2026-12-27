#!/usr/bin/env python3
"""CI proof planner for Agent OS (Python 3.12+ stdlib only).

Computes deterministic input, workflow, commit-SHA, and policy digests for
macOS `runtime/voice` and Linux `fleet` suites. Supports:
- `observation` mode (default): emits an observation-only plan JSON and never
  skips execution of required CI jobs.
- `trusted` mode: validates SHA-bound, workflow-digest-bound, and optionally
  HMAC-SHA256 signed PR proof receipts so merges can avoid re-running identical
  suites already proven on the exact PR head SHA, while failing closed on any
  SHA, tree, workflow, input, policy, digest, expiry, trust, or signature mismatch.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import subprocess
import sys

PLAN_SCHEMA = "siso.ci-proof-plan/1"
RECEIPT_SCHEMA = "siso.ci-proof-receipt/1"
SHA1_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
HMAC_ALG = "hmac-sha256"
UNVERIFIED_IMAGE_VALUES = {"", "unknown", "unverified", "none", "null", "n/a"}
FRESH_EVENTS = {"push", "merge_group", "schedule", "workflow_dispatch"}
TRUSTED_REUSE_EVENTS = {"pull_request", "merge_group", "push", "local"}
WORKFLOW_REL = ".github/workflows/ci.yml"
SHARED_INPUTS = (
    WORKFLOW_REL,
    "layers.json",
    "SOURCES.json",
    "bin/ci-proof-plan.py",
)
IGNORED_PARTS = {".git", "__pycache__", "node_modules", ".siso"}


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_json(obj: object) -> bytes:
    return (json.dumps(obj, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n").encode("utf-8")


def _normalize_oid(value: str | None) -> str | None:
    if value is None:
        return None
    norm = value.strip().lower()
    if not norm:
        return None
    if not SHA1_RE.match(norm):
        raise ValueError(f"invalid git commit/tree SHA: {value!r}")
    return norm


def _git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
    return env


def _git_oid(root: Path, rev: str) -> str | None:
    """Return lowercase 40-hex OID for `rev`, or None when unavailable (e.g. unborn HEAD)."""
    if not (root / ".git").exists():
        return None
    proc = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--verify", f"{rev}^{{object}}"],
        capture_output=True,
        text=True,
        env=_git_env(),
    )
    if proc.returncode != 0:
        return None
    out = proc.stdout.strip().lower()
    return out if SHA1_RE.match(out) else None


def _workflow_digest(root: Path) -> str | None:
    wf = root / WORKFLOW_REL
    if not wf.is_file():
        return None
    return _sha256_bytes(wf.read_bytes())


def _receipt_body_without_attestation(receipt: dict[str, object]) -> dict[str, object]:
    return {k: v for k, v in receipt.items() if k not in ("receipt_digest", "signature")}


def compute_receipt_digest(receipt: dict[str, object]) -> str:
    """Return deterministic SHA-256 digest of a receipt excluding digest and signature fields."""
    return _sha256_bytes(_canonical_json(_receipt_body_without_attestation(receipt)))


def _hmac_key_bytes(key: str | bytes) -> bytes:
    raw = key.encode("utf-8") if isinstance(key, str) else bytes(key)
    if not raw:
        raise ValueError("HMAC signing key must not be empty")
    return raw


def sign_receipt(receipt: dict[str, object], key: str | bytes, *, key_id: str = "default") -> dict[str, object]:
    """Attach canonical `receipt_digest` and an HMAC-SHA256 `signature` over the full receipt body."""
    key_bytes = _hmac_key_bytes(key)
    kid = key_id.strip() if isinstance(key_id, str) and key_id.strip() else "default"
    signed = _receipt_body_without_attestation(receipt)
    signed["receipt_digest"] = compute_receipt_digest(signed)
    mac = hmac.new(key_bytes, _canonical_json(signed), hashlib.sha256).hexdigest()
    signed["signature"] = {
        "alg": HMAC_ALG,
        "key_id": kid,
        "value": mac,
    }
    return signed


def verify_receipt_signature(
    receipt: dict[str, object],
    key: str | bytes,
    *,
    expected_key_id: str | None = None,
) -> tuple[bool, str]:
    """Verify `receipt_digest` and HMAC-SHA256 `signature` using constant-time comparison."""
    try:
        key_bytes = _hmac_key_bytes(key)
    except ValueError:
        return False, "missing_signing_key"
    sig = receipt.get("signature")
    if not isinstance(sig, dict):
        return False, "missing_signature"
    if sig.get("alg") != HMAC_ALG:
        return False, "invalid_signature"
    kid = sig.get("key_id")
    if not isinstance(kid, str) or not kid.strip():
        return False, "invalid_signature"
    if expected_key_id and kid.strip() != expected_key_id.strip():
        return False, "invalid_signature"
    val = sig.get("value")
    if not isinstance(val, str) or not SHA256_RE.match(val):
        return False, "invalid_signature"
    rec_digest = receipt.get("receipt_digest")
    expected_digest = compute_receipt_digest(receipt)
    if not isinstance(rec_digest, str) or not hmac.compare_digest(rec_digest, expected_digest):
        return False, "receipt_digest_mismatch"
    payload_to_mac = {k: v for k, v in receipt.items() if k != "signature"}
    expected_mac = hmac.new(key_bytes, _canonical_json(payload_to_mac), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(val, expected_mac):
        return False, "invalid_signature"
    return True, "verified"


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
        proc = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            capture_output=True,
            env=_git_env(),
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


def _evaluate_fresh_policy(event_name: str, require_fresh: bool, *, mode: str = "observation") -> dict[str, object]:
    ev = event_name.strip().lower()
    if require_fresh:
        return {"require_fresh": True, "reason": "explicit_require_fresh"}
    if mode == "trusted" and ev in TRUSTED_REUSE_EVENTS:
        return {"require_fresh": False, "reason": f"trusted_receipt_reuse_allowed_{ev}"}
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
    head_sha: str | None = None,
    pr_head_sha: str | None = None,
    tree_sha: str | None = None,
    voice_platform: str | None = None,
    voice_image_id: str | None = None,
    voice_toolchain: str | None = None,
    fleet_platform: str | None = None,
    fleet_image_id: str | None = None,
    fleet_toolchain: str | None = None,
    verdicts: dict[str, str] | None = None,
    hmac_key: str | bytes | None = None,
    hmac_key_id: str = "default",
) -> dict[str, object]:
    """Create a deterministic SHA- and workflow-bound proof receipt for the current checkout."""
    root = Path(root).resolve()
    files = _list_repo_files(root)
    jobs = _parse_workflow_jobs(root / WORKFLOW_REL)
    resolved_head = _normalize_oid(head_sha) if head_sha is not None else _git_oid(root, "HEAD")
    resolved_pr_head = _normalize_oid(pr_head_sha) if pr_head_sha is not None else resolved_head
    resolved_tree = _normalize_oid(tree_sha) if tree_sha is not None else _git_oid(root, "HEAD^{tree}")
    wf_digest = _workflow_digest(root)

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
    doc: dict[str, object] = {
        "schema": RECEIPT_SCHEMA,
        "repository": repository,
        "source_trusted": source_trusted,
        "generated_at": ts,
        "head_sha": resolved_head,
        "pr_head_sha": resolved_pr_head,
        "tree_sha": resolved_tree,
        "workflow_digest": wf_digest,
        "suites": suites,
    }
    doc["receipt_digest"] = compute_receipt_digest(doc)
    if hmac_key is not None:
        doc = sign_receipt(doc, hmac_key, key_id=hmac_key_id)
    return doc


def plan_ci_proof(
    root: Path,
    *,
    mode: str = "observation",
    event_name: str = "pull_request",
    head_repo: str = "",
    base_repo: str = "",
    head_sha: str | None = None,
    tree_sha: str | None = None,
    trust_scope: str = "auto",
    require_fresh: bool = False,
    receipt_path: Path | None = None,
    max_age_hours: float = 168.0,
    now_utc: datetime | None = None,
    hmac_key: str | bytes | None = None,
    hmac_key_id: str | None = None,
    require_signature: bool = False,
    missing_hmac_key_env: str | None = None,
    voice_platform: str | None = None,
    voice_image_id: str | None = None,
    voice_toolchain: str | None = None,
    fleet_platform: str | None = None,
    fleet_image_id: str | None = None,
    fleet_toolchain: str | None = None,
) -> dict[str, object]:
    if mode not in ("observation", "trusted"):
        raise ValueError(f"unknown mode: {mode!r}")
    root = Path(root).resolve()
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    expected_head_sha = _normalize_oid(head_sha) if head_sha is not None else _git_oid(root, "HEAD")
    expected_tree_sha = _normalize_oid(tree_sha) if tree_sha is not None else _git_oid(root, "HEAD^{tree}")
    wf_digest = _workflow_digest(root)

    trust = _evaluate_trust(event_name, head_repo, base_repo, trust_scope)
    fresh = _evaluate_fresh_policy(event_name, require_fresh, mode=mode)
    r_status, r_doc, r_detail = _load_receipt(receipt_path)
    all_files = _list_repo_files(root)
    workflow_jobs = _parse_workflow_jobs(root / WORKFLOW_REL)

    sig_checked = False
    sig_status = "not_checked"
    if r_status == "loaded" and r_doc is not None:
        if missing_hmac_key_env:
            sig_checked = True
            sig_status = "missing_signing_key"
        elif hmac_key is not None:
            sig_checked = True
            ok, reason = verify_receipt_signature(r_doc, hmac_key, expected_key_id=hmac_key_id)
            sig_status = "verified" if ok else reason
        elif require_signature or (mode == "trusted" and r_doc.get("signature") is not None):
            sig_checked = True
            sig_status = "missing_signing_key"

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
            mode=mode,
            state=st,
            policy=pol,
            fresh=fresh,
            trust=trust,
            base_repo=base_repo.strip(),
            expected_head_sha=expected_head_sha,
            expected_tree_sha=expected_tree_sha,
            expected_workflow_digest=wf_digest,
            sig_checked=sig_checked,
            sig_status=sig_status,
            receipt_status=r_status,
            receipt_doc=r_doc,
            max_age_hours=max_age_hours,
            now=now,
        )
        matched = decision in ("eligible_verified_hit", "reuse_verified_receipt")
        execute = True if mode == "observation" else (decision != "reuse_verified_receipt")
        planned[suite] = {
            **st,
            "decision": decision,
            "execute": execute,
            "observation_only": mode == "observation",
            "reason": reason,
            "receipt_matched": matched,
        }

    return {
        "schema": PLAN_SCHEMA,
        "mode": mode,
        "never_skip": mode == "observation",
        "event_name": event_name,
        "trust": trust,
        "fresh_policy": fresh,
        "bindings": {
            "head_sha": expected_head_sha,
            "tree_sha": expected_tree_sha,
            "workflow_digest": wf_digest,
            "signature_checked": sig_checked,
            "signature_status": sig_status,
        },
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
    mode: str,
    state: dict[str, object],
    policy: dict[str, object],
    fresh: dict[str, object],
    trust: dict[str, object],
    base_repo: str,
    expected_head_sha: str | None,
    expected_tree_sha: str | None,
    expected_workflow_digest: str | None,
    sig_checked: bool,
    sig_status: str,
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

    rec_digest = receipt_doc.get("receipt_digest")
    if mode == "trusted":
        if not isinstance(rec_digest, str) or not SHA256_RE.match(rec_digest):
            return "must_run", "receipt_digest_mismatch"
    if rec_digest is not None:
        if not isinstance(rec_digest, str) or not hmac.compare_digest(rec_digest, compute_receipt_digest(receipt_doc)):
            return "must_run", "receipt_digest_mismatch"

    if sig_checked and sig_status != "verified":
        return "must_run", sig_status

    rec_head = receipt_doc.get("head_sha")
    if mode == "trusted":
        if not expected_head_sha:
            return "must_run", "missing_head_sha"
        if not isinstance(rec_head, str) or not SHA1_RE.match(rec_head):
            return "must_run", "missing_head_sha"
        if not hmac.compare_digest(rec_head, expected_head_sha):
            return "must_run", "head_sha_mismatch"
    elif rec_head is not None:
        if not isinstance(rec_head, str) or not SHA1_RE.match(rec_head):
            return "must_run", "corrupted_receipt"
        if expected_head_sha and not hmac.compare_digest(rec_head, expected_head_sha):
            return "must_run", "head_sha_mismatch"

    rec_tree = receipt_doc.get("tree_sha")
    if rec_tree is not None:
        if not isinstance(rec_tree, str) or not SHA1_RE.match(rec_tree):
            return "must_run", "corrupted_receipt"
        if expected_tree_sha and not hmac.compare_digest(rec_tree, expected_tree_sha):
            return "must_run", "tree_sha_mismatch"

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

    rec_wf = receipt_doc.get("workflow_digest")
    if mode == "trusted":
        if not expected_workflow_digest or not isinstance(rec_wf, str) or not SHA256_RE.match(rec_wf):
            return "must_run", "workflow_digest_mismatch"
        if not hmac.compare_digest(rec_wf, expected_workflow_digest):
            return "must_run", "workflow_digest_mismatch"
    elif rec_wf is not None:
        if not isinstance(rec_wf, str) or not SHA256_RE.match(rec_wf):
            return "must_run", "corrupted_receipt"
        if expected_workflow_digest and not hmac.compare_digest(rec_wf, expected_workflow_digest):
            return "must_run", "workflow_digest_mismatch"

    if mode == "trusted":
        return "reuse_verified_receipt", "verified_trusted_receipt_reuse"
    return "eligible_verified_hit", "verified_trusted_receipt_match"


def format_summary(plan: dict[str, object]) -> str:
    bindings = plan.get("bindings")
    head = bindings.get("head_sha") if isinstance(bindings, dict) else None
    head_part = f", head={head[:12]}" if isinstance(head, str) and head else ""
    lines = [
        f"ci-proof-plan (mode={plan['mode']}, never_skip={str(plan['never_skip']).lower()}, "
        f"event={plan['event_name']}{head_part})"
    ]
    suites = plan["suites"]
    assert isinstance(suites, dict)
    for name in ("voice", "fleet"):
        s = suites[name]
        lines.append(
            f"  {name:5s}: decision={s['decision']} execute={str(s['execute']).lower()} "
            f"reason={s['reason']} files={s['input_file_count']} digest={s['combined_digest'][:12]}"
        )
    return "\n".join(lines)


def _resolve_hmac_key(env_name: str | None) -> tuple[str | None, str | None]:
    """Return `(key_value, missing_env_name)` without ever printing secret values."""
    if not env_name:
        return None, None
    val = os.environ.get(env_name, "")
    if not val:
        return None, env_name
    return val, None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    ap.add_argument("--mode", choices=("observation", "trusted"), default="observation")
    ap.add_argument("--event-name", default=os.environ.get("GITHUB_EVENT_NAME", "local"))
    ap.add_argument("--head-repo", default="")
    ap.add_argument("--base-repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    ap.add_argument("--head-sha", default=None, help="expected 40-hex commit / PR head SHA")
    ap.add_argument("--pr-head-sha", default=None, help="optional 40-hex PR head SHA recorded in emitted receipts")
    ap.add_argument("--tree-sha", default=None, help="expected 40-hex git tree SHA")
    ap.add_argument("--trust-scope", choices=("auto", "trusted", "untrusted"), default="auto")
    ap.add_argument("--require-fresh", action="store_true")
    ap.add_argument("--receipt", type=Path, default=None)
    ap.add_argument("--verify-receipt", type=Path, default=None, help="verify receipt in trusted mode; exit 0 only if all suites reuse")
    ap.add_argument("--max-age-hours", type=float, default=168.0)
    ap.add_argument("--hmac-key-env", default=None, help="name of env var holding HMAC-SHA256 key")
    ap.add_argument("--hmac-key-id", default=None, help="key_id label for HMAC-SHA256 signing/verification")
    ap.add_argument("--require-signature", action="store_true", help="fail closed unless receipt has a verified HMAC-SHA256 signature")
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
        hmac_key, missing_env = _resolve_hmac_key(args.hmac_key_env)
        if args.emit_receipt:
            if missing_env:
                print(f"ci-proof-plan: signing key env var {missing_env} is unset or empty", file=sys.stderr)
                return 2
            doc = build_receipt(
                args.root,
                repository=args.base_repo or "siso-os/agent-os",
                source_trusted=args.trust_scope != "untrusted",
                head_sha=args.head_sha,
                pr_head_sha=args.pr_head_sha,
                tree_sha=args.tree_sha,
                voice_platform=args.voice_runner_os,
                voice_image_id=args.voice_image_id,
                voice_toolchain=args.voice_toolchain,
                fleet_platform=args.fleet_runner_os,
                fleet_image_id=args.fleet_image_id,
                fleet_toolchain=args.fleet_toolchain,
                hmac_key=hmac_key,
                hmac_key_id=args.hmac_key_id or "default",
            )
            payload = json.dumps(doc, indent=2, sort_keys=True) + "\n"
            if args.out:
                args.out.parent.mkdir(parents=True, exist_ok=True)
                args.out.write_text(payload, encoding="utf-8")
            else:
                sys.stdout.write(payload)
            return 0

        verify_mode = args.verify_receipt is not None
        receipt_path = args.verify_receipt if verify_mode else args.receipt
        mode = "trusted" if verify_mode else args.mode
        plan = plan_ci_proof(
            args.root,
            mode=mode,
            event_name=args.event_name,
            head_repo=args.head_repo,
            base_repo=args.base_repo,
            head_sha=args.head_sha,
            tree_sha=args.tree_sha,
            trust_scope=args.trust_scope,
            require_fresh=args.require_fresh,
            receipt_path=receipt_path,
            max_age_hours=args.max_age_hours,
            hmac_key=hmac_key,
            hmac_key_id=args.hmac_key_id,
            require_signature=args.require_signature,
            missing_hmac_key_env=missing_env,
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
        if verify_mode:
            suites = plan["suites"]
            assert isinstance(suites, dict)
            all_reused = all(suites[s]["decision"] == "reuse_verified_receipt" for s in ("voice", "fleet"))
            return 0 if all_reused else 1
        return 0
    except ValueError as exc:
        print(f"ci-proof-plan: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
