#!/usr/bin/env python3
"""Shared isolated checkout, patch capture, tree digest, budget pre-flight, and idempotent store.

Stdlib-only Python 3.12+. Designed for work/evals/run_ab.py adapters so both arms and the
independent grader share one canonical tree digest and never leak host state, hidden tests,
ledgers, or future commits into an agent workspace.
"""
from __future__ import annotations

from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
from typing import Any, Iterator

ARMS = ("ours", "stock")
SHA1_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
PUBLIC_REPO_RE = re.compile(r"^(?:siso-os|example)/[a-z0-9][a-z0-9._-]{0,62}$")
RUN_ID_RE = re.compile(r"^[0-9a-f]{32}$")
JOB_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$")
TREE_DIGEST_HEADER = b"siso.tree-digest/1\n"

# Environment variable prefixes/names that must never cross into an isolated agent sandbox.
FORBIDDEN_ENV_PREFIXES = (
    "SISO_EVAL_HIDDEN",
    "SISO_EVAL_ARTIFACT",
    "SISO_EVAL_LEDGER",
    "SISO_EVAL_RESULTS",
    "SISO_EVAL_GRADER",
)
FORBIDDEN_ENV_NAMES = frozenset(
    {
        "HOME",
        "TMPDIR",
        "TMP",
        "TEMP",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_CONFIG_GLOBAL",
        "GIT_CONFIG_SYSTEM",
        "GIT_ASKPASS",
        "SSH_AUTH_SOCK",
        "CLAUDE_CONFIG_DIR",
        "CODEX_HOME",
    }
)


class BudgetExhaustedError(ValueError):
    """Raised when remaining_cost is missing capacity before invoking a model runner."""


def unique_json_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON fields")
    return fields


def loads_strict(raw: str) -> dict[str, Any]:
    obj = json.loads(raw, object_pairs_hook=unique_json_pairs)
    if not isinstance(obj, dict):
        raise ValueError("expected a single JSON object")
    return obj


def validate_repo_slug(repo: Any) -> str:
    if not isinstance(repo, str) or not PUBLIC_REPO_RE.fullmatch(repo):
        raise ValueError(f"invalid public repo slug: {repo!r}")
    return repo


def validate_sha1(value: Any, field: str = "base_sha") -> str:
    if not isinstance(value, str) or not SHA1_RE.fullmatch(value):
        raise ValueError(f"invalid {field}: expected 40-char lowercase hex SHA-1")
    return value


def validate_sha256(value: Any, field: str = "sha256") -> str:
    if not isinstance(value, str) or not SHA256_RE.fullmatch(value):
        raise ValueError(f"invalid {field}: expected 64-char lowercase hex SHA-256")
    return value


def validate_run_id(value: Any) -> str:
    if not isinstance(value, str) or not RUN_ID_RE.fullmatch(value):
        raise ValueError("invalid run_id: expected 32-char lowercase hex")
    return value


def validate_job_id(value: Any) -> str:
    if not isinstance(value, str) or not JOB_ID_RE.fullmatch(value):
        raise ValueError(f"invalid job id: {value!r}")
    return value


def validate_arm(value: Any) -> str:
    if not isinstance(value, str) or value not in ARMS:
        raise ValueError(f"invalid arm: {value!r}")
    return value


def validate_positive_cost(value: Any, field: str = "cost") -> int | float:
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"invalid {field}: must be finite number > 0")
    return value


def validate_positive_tokens(value: Any, field: str = "tokens") -> int:
    if type(value) is not int or value <= 0:
        raise ValueError(f"invalid {field}: must be integer > 0")
    return value


def compute_task_sha256(task: str) -> str:
    """Exact UTF-8 SHA-256 matching run_ab.py / scar_compiler.sha256_text."""
    if not isinstance(task, str) or not task:
        raise ValueError("task must be a non-empty string")
    return hashlib.sha256(task.encode("utf-8")).hexdigest()


def compute_artifact_sha256(patch_bytes: bytes) -> str:
    """Content-addressed SHA-256 over the exact saved patch bytes."""
    if not isinstance(patch_bytes, (bytes, bytearray)):
        raise ValueError("patch_bytes must be bytes")
    return hashlib.sha256(patch_bytes).hexdigest()


def compute_tree_sha256(checkout_dir: Path) -> str:
    """Canonical SHA-256 over every file and symlink in checkout_dir (excluding top-level .git).

    Both arms and the independent grader call this exact function on a fresh base_sha checkout
    so checkout_sha256 verifies tree identity independent of git metadata or clone mechanics.
    """
    root = Path(checkout_dir).resolve()
    if not root.is_dir():
        raise ValueError(f"checkout directory does not exist: {root}")

    entries: list[tuple[bytes, Path]] = []
    for current, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        current_path = Path(current)
        if current_path == root and ".git" in dirnames:
            dirnames.remove(".git")
        dirnames.sort()
        # Symlinks to directories appear in dirnames in os.walk(followlinks=False).
        real_dirs: list[str] = []
        for dname in dirnames:
            dpath = current_path / dname
            if dpath.is_symlink():
                rel = dpath.relative_to(root).as_posix().encode("utf-8")
                entries.append((rel, dpath))
            else:
                real_dirs.append(dname)
        dirnames[:] = real_dirs
        for fname in sorted(filenames):
            fpath = current_path / fname
            rel = fpath.relative_to(root).as_posix().encode("utf-8")
            entries.append((rel, fpath))

    entries.sort(key=lambda item: item[0])
    hasher = hashlib.sha256(TREE_DIGEST_HEADER)
    for rel_bytes, path in entries:
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode):
            target = os.readlink(path).encode("utf-8", errors="surrogateescape")
            hasher.update(b"120000 ")
            hasher.update(rel_bytes)
            hasher.update(b"\0")
            hasher.update(str(len(target)).encode("ascii"))
            hasher.update(b"\0")
            hasher.update(target)
            hasher.update(b"\n")
        elif stat.S_ISREG(st.st_mode):
            mode = b"100755" if (st.st_mode & 0o111) else b"100644"
            file_hasher = hashlib.sha256()
            size = 0
            with path.open("rb") as fh:
                while True:
                    chunk = fh.read(65536)
                    if not chunk:
                        break
                    size += len(chunk)
                    file_hasher.update(chunk)
            hasher.update(mode)
            hasher.update(b" ")
            hasher.update(rel_bytes)
            hasher.update(b"\0")
            hasher.update(str(size).encode("ascii"))
            hasher.update(b"\0")
            hasher.update(file_hasher.digest())
            hasher.update(b"\n")
        else:
            raise ValueError(f"unsupported non-regular filesystem entry in checkout: {rel_bytes!r}")
    return hasher.hexdigest()


def check_budget_preflight(
    remaining_cost: Any,
    *,
    min_cost_floor: Decimal = Decimal("0"),
) -> Decimal | None:
    """Enforce remaining_cost before invoking any model runner.

    Returns None when uncapped (remaining_cost is None), or the validated remaining Decimal.
    Raises BudgetExhaustedError if remaining_cost <= 0 or remaining_cost < min_cost_floor.
    """
    if min_cost_floor < 0 or not min_cost_floor.is_finite():
        raise ValueError("min_cost_floor must be finite and >= 0")
    if remaining_cost is None:
        return None
    if isinstance(remaining_cost, bool) or not isinstance(remaining_cost, (str, int, float, Decimal)):
        raise BudgetExhaustedError("remaining_cost must be a decimal string or number")
    try:
        remaining = Decimal(str(remaining_cost))
    except (InvalidOperation, ValueError) as exc:
        raise BudgetExhaustedError(f"invalid remaining_cost: {remaining_cost!r}") from exc
    if not remaining.is_finite():
        raise BudgetExhaustedError("remaining_cost must be finite")
    if remaining <= 0:
        raise BudgetExhaustedError(f"remaining_cost exhausted ({remaining})")
    if remaining < min_cost_floor:
        raise BudgetExhaustedError(
            f"remaining_cost ({remaining}) below required min_cost_floor ({min_cost_floor})"
        )
    return remaining


def build_sanitized_env(
    sandbox_home: Path,
    sandbox_tmp: Path,
    *,
    extra_env: dict[str, str] | None = None,
    passthrough_vars: tuple[str, ...] = (),
) -> dict[str, str]:
    """Construct a minimal allowlisted environment for isolated execution.

    Host HOME, XDG dirs, git config, SSH agent, and eval/ledger variables are excluded so the
    agent cannot inspect hidden tests, other attempts, or host credentials.
    """
    home_str = str(sandbox_home.resolve())
    tmp_str = str(sandbox_tmp.resolve())
    env: dict[str, str] = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TZ": "UTC",
        "HOME": home_str,
        "XDG_CONFIG_HOME": str((sandbox_home / ".config").resolve()),
        "XDG_CACHE_HOME": str((sandbox_home / ".cache").resolve()),
        "XDG_DATA_HOME": str((sandbox_home / ".local" / "share").resolve()),
        "TMPDIR": tmp_str,
        "TMP": tmp_str,
        "TEMP": tmp_str,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": str((sandbox_home / ".gitconfig").resolve()),
        "GIT_TERMINAL_PROMPT": "0",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    for name in passthrough_vars:
        if not name or name in FORBIDDEN_ENV_NAMES or name.startswith(FORBIDDEN_ENV_PREFIXES):
            continue
        val = os.environ.get(name)
        if val is not None:
            env[name] = val
    if extra_env:
        for key, value in extra_env.items():
            if key.startswith(FORBIDDEN_ENV_PREFIXES):
                raise ValueError(f"forbidden environment variable in sandbox: {key}")
            env[key] = str(value)
    return env


def _git_env() -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TZ": "UTC",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
    }


def _run_git(args: list[str], *, cwd: Path | None = None, input_bytes: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd is not None else None,
        input=input_bytes,
        env=_git_env(),
        capture_output=True,
    )


def parse_kv_pairs(pairs: list[str] | None, *, file_path: Path | None = None) -> dict[str, str]:
    """Load key=value CLI mappings plus an optional JSON object file."""
    out: dict[str, str] = {}
    if file_path is not None:
        raw = loads_strict(file_path.read_text(encoding="utf-8"))
        for k, v in raw.items():
            if not isinstance(k, str) or not isinstance(v, str):
                raise ValueError(f"mapping file {file_path} must map strings to strings")
            out[k] = v
    for item in pairs or []:
        if "=" not in item:
            raise ValueError(f"expected KEY=VALUE mapping, got {item!r}")
        k, v = item.split("=", 1)
        if not k.strip() or not v.strip():
            raise ValueError(f"empty key or value in mapping {item!r}")
        out[k.strip()] = v.strip()
    return out


class RepoResolver:
    """Resolve public repo slugs to local git object stores (with optional network caching)."""

    def __init__(
        self,
        *,
        repo_map: dict[str, Path] | None = None,
        cache_dir: Path | None = None,
        allow_network: bool = False,
        base_alias_map: dict[str, str] | None = None,
    ) -> None:
        self.repo_map = {validate_repo_slug(k): Path(v).resolve() for k, v in (repo_map or {}).items()}
        self.cache_dir = Path(cache_dir).resolve() if cache_dir is not None else None
        self.allow_network = bool(allow_network)
        self.base_alias_map: dict[str, str] = {}
        for frozen_sha, local_sha in (base_alias_map or {}).items():
            self.base_alias_map[validate_sha1(frozen_sha, "base_alias key")] = validate_sha1(
                local_sha, "base_alias value"
            )

    def effective_base_sha(self, base_sha: str) -> str:
        validated = validate_sha1(base_sha, "base_sha")
        return self.base_alias_map.get(validated, validated)

    def resolve(self, repo: str, base_sha: str) -> tuple[Path, str]:
        slug = validate_repo_slug(repo)
        target_sha = self.effective_base_sha(base_sha)

        candidates: list[Path] = []
        if slug in self.repo_map:
            candidates.append(self.repo_map[slug])
        if self.cache_dir is not None:
            owner, name = slug.split("/", 1)
            candidates.extend(
                [
                    self.cache_dir / owner / f"{name}.git",
                    self.cache_dir / owner / name,
                    self.cache_dir / f"{owner}__{name}.git",
                    self.cache_dir / f"{owner}__{name}",
                ]
            )

        for candidate in candidates:
            if candidate.exists() and self._has_commit(candidate, target_sha):
                return candidate, target_sha

        if self.allow_network:
            if self.cache_dir is None:
                raise ValueError("--allow-network requires --repo-cache-dir")
            mirror = self._ensure_network_mirror(slug, target_sha)
            if self._has_commit(mirror, target_sha):
                return mirror, target_sha

        raise ValueError(f"cannot resolve commit {target_sha} for repo {slug} locally (allow_network={self.allow_network})")

    @staticmethod
    def _has_commit(repo_path: Path, commit_sha: str) -> bool:
        proc = _run_git(["-C", str(repo_path), "cat-file", "-t", commit_sha])
        return proc.returncode == 0 and proc.stdout.strip() == b"commit"

    def _ensure_network_mirror(self, slug: str, commit_sha: str) -> Path:
        assert self.cache_dir is not None
        owner, name = slug.split("/", 1)
        mirror = self.cache_dir / owner / f"{name}.git"
        mirror.parent.mkdir(parents=True, exist_ok=True)
        url = f"https://github.com/{slug}.git"
        if not mirror.exists():
            proc = _run_git(["clone", "--bare", "--filter=blob:none", url, str(mirror)])
            if proc.returncode != 0:
                raise ValueError(f"failed to clone {url}: {proc.stderr.decode(errors='replace').strip()}")
        if not self._has_commit(mirror, commit_sha):
            proc = _run_git(["-C", str(mirror), "fetch", "--no-tags", "origin", commit_sha])
            if proc.returncode != 0:
                raise ValueError(
                    f"failed to fetch {commit_sha} from {url}: {proc.stderr.decode(errors='replace').strip()}"
                )
        return mirror


def checkout_isolated_base(source_repo: Path, commit_sha: str, dest_dir: Path) -> str:
    """Create a clean, depth-1 isolated git checkout at commit_sha and return checkout_sha256.

    Only commit_sha is transferred into dest_dir (no future commits, branches, tags, remotes,
    or FETCH_HEAD host-path references) so the agent cannot inspect later fixes or host paths.
    """
    validated_sha = validate_sha1(commit_sha, "commit_sha")
    dest = Path(dest_dir).resolve()
    dest.mkdir(parents=True, exist_ok=True)

    check = _run_git(["-C", str(source_repo), "cat-file", "-t", validated_sha])
    if check.returncode != 0 or check.stdout.strip() != b"commit":
        raise ValueError(f"commit {validated_sha} not found in {source_repo}")

    for cmd in (
        ["init", "-q", str(dest)],
        ["-C", str(dest), "config", "core.hooksPath", "/dev/null"],
        ["-C", str(dest), "config", "gc.auto", "0"],
        ["-C", str(dest), "config", "user.name", "eval-agent"],
        ["-C", str(dest), "config", "user.email", "eval-agent@example.com"],
        [
            "-C",
            str(dest),
            "fetch",
            "--no-tags",
            "--depth=1",
            "--upload-pack",
            "git -c uploadpack.allowAnySHA1InWant=true upload-pack",
            str(source_repo.resolve()),
            validated_sha,
        ],
        ["-C", str(dest), "checkout", "-q", "--detach", validated_sha],
    ):
        proc = _run_git(cmd)
        if proc.returncode != 0:
            raise ValueError(f"git {' '.join(cmd[:3])} failed: {proc.stderr.decode(errors='replace').strip()}")

    # Scrub FETCH_HEAD and reflogs so host repository paths never appear inside the sandbox.
    for artifact in (dest / ".git" / "FETCH_HEAD", dest / ".git" / "ORIG_HEAD"):
        if artifact.exists():
            artifact.unlink()
    logs_dir = dest / ".git" / "logs"
    if logs_dir.exists():
        shutil.rmtree(logs_dir)

    head = _run_git(["-C", str(dest), "rev-parse", "HEAD"])
    if head.returncode != 0 or head.stdout.decode().strip() != validated_sha:
        raise ValueError(f"isolated checkout HEAD mismatch: expected {validated_sha}")

    status = _run_git(["-C", str(dest), "status", "--porcelain"])
    if status.returncode != 0 or status.stdout.strip():
        raise ValueError("isolated checkout is not clean after base checkout")

    return compute_tree_sha256(dest)


def capture_patch(checkout_dir: Path, base_commit_sha: str) -> bytes:
    """Capture all tracked, untracked, deleted, and committed changes relative to base_commit_sha."""
    validated_sha = validate_sha1(base_commit_sha, "base_commit_sha")
    repo = Path(checkout_dir).resolve()
    add = _run_git(["-C", str(repo), "add", "-A"])
    if add.returncode != 0:
        raise ValueError(f"git add -A failed: {add.stderr.decode(errors='replace').strip()}")
    diff = _run_git(["-C", str(repo), "diff", "--cached", "--binary", "--full-index", validated_sha, "--"])
    if diff.returncode != 0:
        raise ValueError(f"git diff failed: {diff.stderr.decode(errors='replace').strip()}")
    return diff.stdout


def apply_patch(checkout_dir: Path, patch_bytes: bytes) -> bool:
    """Apply a saved git binary patch onto a clean checkout. Returns False if patch fails to apply."""
    if not patch_bytes:
        return True
    repo = Path(checkout_dir).resolve()
    check = _run_git(["-C", str(repo), "apply", "--binary", "--whitespace=nowarn", "--check"], input_bytes=patch_bytes)
    if check.returncode != 0:
        return False
    applied = _run_git(["-C", str(repo), "apply", "--binary", "--whitespace=nowarn"], input_bytes=patch_bytes)
    return applied.returncode == 0


def mount_agent_os_home(sandbox_home: Path, agent_os_root: Path) -> dict[str, Any]:
    """Mount Agent OS hooks and instructions cleanly inside sandbox_home (outside repo/)."""
    mount_dir = sandbox_home / ".siso" / "agent-os"
    hooks_dest = mount_dir / "hooks"
    hooks_dest.mkdir(parents=True, exist_ok=True)

    hooks_root = agent_os_root / "runtime" / "hooks"
    manifest_src = hooks_root / "hooks.manifest.json"
    if not manifest_src.is_file():
        raise ValueError(f"missing Agent OS hooks manifest at {manifest_src}")

    manifest_data = loads_strict(manifest_src.read_text(encoding="utf-8"))
    manifest_dest = mount_dir / "hooks.manifest.json"
    manifest_dest.write_bytes(manifest_src.read_bytes())

    mounted_hooks: list[dict[str, str]] = []
    for entry in manifest_data.get("hooks", []):
        if not isinstance(entry, dict):
            continue
        rel_file = entry.get("file")
        hook_id = entry.get("id")
        profile = entry.get("profile", "")
        if not isinstance(rel_file, str) or not isinstance(hook_id, str):
            continue
        src = hooks_root / rel_file
        if src.is_file():
            dst = hooks_dest / src.name
            dst.write_bytes(src.read_bytes())
            mounted_hooks.append({"id": hook_id, "profile": str(profile), "path": str(dst.resolve())})

    instructions_dest = mount_dir / "AGENTS.md"
    agents_src = agent_os_root / "AGENTS.md"
    if agents_src.is_file():
        instructions_dest.write_bytes(agents_src.read_bytes())
    else:
        instructions_dest.write_text("# Agent OS\n", encoding="utf-8")

    # Write minimal sandbox-scoped host hook configuration files (no host paths).
    claude_dir = sandbox_home / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    baseline_paths = [h["path"] for h in mounted_hooks if h["profile"] == "baseline"]
    (claude_dir / "settings.json").write_text(
        json.dumps(
            {
                "agent_os": {
                    "enabled": True,
                    "manifest": str(manifest_dest.resolve()),
                    "baseline_hooks": baseline_paths,
                }
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )

    codex_dir = sandbox_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    (codex_dir / "hooks.json").write_text(
        json.dumps(
            {
                "agent_os_manifest": str(manifest_dest.resolve()),
                "hooks": baseline_paths,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )

    profile_info = {
        "enabled": True,
        "mount_dir": str(mount_dir.resolve()),
        "hooks_manifest": str(manifest_dest.resolve()),
        "instructions_file": str(instructions_dest.resolve()),
        "hooks_count": len(mounted_hooks),
    }
    (mount_dir / "profile.json").write_text(
        json.dumps(profile_info, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return profile_info


@contextmanager
def isolated_sandbox(prefix: str = "siso-eval-") -> Iterator[tuple[Path, Path, Path]]:
    """Create a mode-0700 isolated temp directory with repo/, home/, and tmp/ subdirectories."""
    base = Path(tempfile.mkdtemp(prefix=prefix))
    os.chmod(base, 0o700)
    try:
        repo_dir = base / "repo"
        home_dir = base / "home"
        tmp_dir = base / "tmp"
        for d in (repo_dir, home_dir, tmp_dir, home_dir / ".config", home_dir / ".cache", home_dir / ".local" / "share"):
            d.mkdir(parents=True, exist_ok=True)
        (home_dir / ".gitconfig").write_text(
            "[user]\n\tname = eval-agent\n\temail = eval-agent@example.com\n[core]\n\thooksPath = /dev/null\n",
            encoding="utf-8",
        )
        yield repo_dir, home_dir, tmp_dir
    finally:
        shutil.rmtree(base, ignore_errors=True)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


class ArtifactStore:
    """Content-addressed patch store and (run_id, job, arm) idempotent attempt cache."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root).resolve()
        self.patches_dir = self.root / "patches"
        self.attempts_dir = self.root / "attempts"
        self.patches_dir.mkdir(parents=True, exist_ok=True)
        self.attempts_dir.mkdir(parents=True, exist_ok=True)

    def patch_path(self, artifact_sha256: str) -> Path:
        digest = validate_sha256(artifact_sha256, "artifact_sha256")
        return self.patches_dir / f"{digest}.patch"

    def save_patch(self, patch_bytes: bytes) -> str:
        digest = compute_artifact_sha256(patch_bytes)
        path = self.patch_path(digest)
        if path.is_file():
            existing = path.read_bytes()
            if existing != patch_bytes:
                raise ValueError(f"existing artifact {digest} differs from patch bytes")
            return digest
        _atomic_write_bytes(path, patch_bytes)
        return digest

    def load_patch(self, artifact_sha256: str) -> bytes:
        digest = validate_sha256(artifact_sha256, "artifact_sha256")
        path = self.patch_path(digest)
        if not path.is_file():
            raise ValueError(f"missing saved patch for artifact_sha256 {digest}")
        data = path.read_bytes()
        actual = compute_artifact_sha256(data)
        if actual != digest:
            raise ValueError(f"artifact digest mismatch: expected {digest}, got {actual}")
        return data

    def _attempt_paths(self, run_id: str, job: str, arm: str) -> tuple[Path, Path]:
        rid = validate_run_id(run_id)
        jid = validate_job_id(job)
        valid_arm = validate_arm(arm)
        run_dir = self.attempts_dir / rid
        run_dir.mkdir(parents=True, exist_ok=True)
        return run_dir / f"{jid}__{valid_arm}.json", run_dir / f"{jid}__{valid_arm}.lock"

    @contextmanager
    def attempt_lock(self, run_id: str, job: str, arm: str) -> Iterator[None]:
        _, lock_path = self._attempt_paths(run_id, job, arm)
        with lock_path.open("a+", encoding="utf-8") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def load_attempt(self, run_id: str, job: str, arm: str) -> dict[str, Any] | None:
        record_path, _ = self._attempt_paths(run_id, job, arm)
        if not record_path.is_file():
            return None
        record = loads_strict(record_path.read_text(encoding="utf-8"))
        # Verify the referenced patch still exists and matches its content digest.
        self.load_patch(record["artifact_sha256"])
        return record

    def save_attempt(self, run_id: str, job: str, arm: str, record: dict[str, Any]) -> None:
        record_path, _ = self._attempt_paths(run_id, job, arm)
        payload = (json.dumps(record, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
        _atomic_write_bytes(record_path, payload)
