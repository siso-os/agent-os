"""Adapter bridging ``agent-os`` planners to ``great-library``'s unified God Questions engine.

Queries ``great-library/engines/god-questions/gq.py`` via subprocess (zero third-party
dependencies, zero hardcoded user paths, fail-closed JSON decoding) so architecture and
product planning agents pull live, highest-leverage unanswered God Questions and record
usage telemetry without copying the canonical index into ``agent-os``.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any, Mapping, Sequence

ENV_GREAT_LIBRARY_ROOT = "SISO_GREAT_LIBRARY_ROOT"
GQ_REL_SCRIPT = Path("engines/god-questions/gq.py")


class GodQuestionsBridgeError(RuntimeError):
    """Raised fail-closed when the great-library God Questions engine is missing or returns invalid output."""


def resolve_gq_script(
    *,
    gq_script: str | Path | None = None,
    great_library_root: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    search_roots: Sequence[str | Path] | None = None,
) -> Path:
    """Locate ``engines/god-questions/gq.py`` without hardcoded personal paths."""
    if gq_script is not None:
        p = Path(gq_script).expanduser().resolve()
        if p.is_file():
            return p
        raise GodQuestionsBridgeError(f"God Questions script not found: {p}")

    if great_library_root is not None:
        cand = Path(great_library_root).expanduser().resolve() / GQ_REL_SCRIPT
        if cand.is_file():
            return cand
        raise GodQuestionsBridgeError(f"God Questions script not found under root: {cand}")

    env_map = env if env is not None else os.environ
    env_root = env_map.get(ENV_GREAT_LIBRARY_ROOT, "").strip()
    if env_root:
        cand = Path(env_root).expanduser().resolve() / GQ_REL_SCRIPT
        if cand.is_file():
            return cand
        raise GodQuestionsBridgeError(f"{ENV_GREAT_LIBRARY_ROOT} does not contain {GQ_REL_SCRIPT}: {cand}")

    candidates: list[Path] = []
    if search_roots is not None:
        candidates.extend(Path(r) for r in search_roots)
    else:
        here = Path(__file__).resolve()
        for parent in here.parents:
            candidates.append(parent / "great-library")
            candidates.append(parent / "Projects" / "great-library")
        candidates.append(Path.cwd().parent / "great-library")

    seen: set[Path] = set()
    for root in candidates:
        resolved = root.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        cand = resolved / GQ_REL_SCRIPT
        if cand.is_file():
            return cand

    raise GodQuestionsBridgeError(
        f"Unable to locate great-library {GQ_REL_SCRIPT}; set {ENV_GREAT_LIBRARY_ROOT} or pass great_library_root."
    )


class GodQuestionsBridge:
    """Subprocess client for ``great-library/engines/god-questions/gq.py``."""

    def __init__(
        self,
        *,
        gq_script: str | Path | None = None,
        great_library_root: str | Path | None = None,
        index_path: str | Path | None = None,
        python_exe: str | None = None,
        timeout_seconds: float = 30.0,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.gq_script = resolve_gq_script(
            gq_script=gq_script,
            great_library_root=great_library_root,
            env=env,
        )
        self.index_path = Path(index_path).resolve() if index_path is not None else None
        self.python_exe = python_exe or sys.executable
        self.timeout_seconds = timeout_seconds

    def _run_json(self, args: Sequence[str], *, allow_empty_exit_1: bool = False) -> dict[str, Any]:
        cmd = [self.python_exe, "-B", str(self.gq_script), *args]
        if self.index_path is not None and "--index" not in args:
            cmd.extend(["--index", str(self.index_path)])
        if "--json" not in args:
            cmd.append("--json")
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=self.timeout_seconds,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise GodQuestionsBridgeError(f"Failed executing gq.py: {exc}") from exc

        if proc.returncode != 0 and not (allow_empty_exit_1 and proc.returncode == 1 and proc.stdout.strip()):
            detail = (proc.stderr or proc.stdout).strip()[:400]
            raise GodQuestionsBridgeError(f"gq.py exited {proc.returncode}: {detail}")

        try:
            parsed = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise GodQuestionsBridgeError(f"gq.py returned non-JSON output: {exc.msg}") from exc
        if not isinstance(parsed, dict):
            raise GodQuestionsBridgeError("gq.py returned non-object JSON payload")
        return parsed

    def query(
        self,
        *,
        domain: str | None = None,
        pillar: str | None = None,
        status: str | None = None,
        tier: int | None = None,
        tag: str | None = None,
        q: str | None = None,
        limit: int = 5,
    ) -> dict[str, Any]:
        args: list[str] = ["query", "--limit", str(limit)]
        if domain:
            args.extend(["--domain", domain])
        if pillar:
            args.extend(["--pillar", pillar])
        if status:
            args.extend(["--status", status])
        if tier is not None:
            args.extend(["--tier", str(tier)])
        if tag:
            args.extend(["--tag", tag])
        if q:
            args.extend(["--q", q])
        return self._run_json(args, allow_empty_exit_1=True)

    def next_questions(
        self,
        *,
        domain: str | None = None,
        pillar: str | None = None,
        tier: int | None = None,
        tag: str | None = None,
        q: str | None = None,
        include_testing: bool = False,
        limit: int = 5,
        record_ask: bool = False,
        waiting: bool = False,
    ) -> dict[str, Any]:
        args: list[str] = ["next", "--limit", str(limit)]
        if domain:
            args.extend(["--domain", domain])
        if pillar:
            args.extend(["--pillar", pillar])
        if tier is not None:
            args.extend(["--tier", str(tier)])
        if tag:
            args.extend(["--tag", tag])
        if q:
            args.extend(["--q", q])
        if include_testing:
            args.append("--include-testing")
        if record_ask:
            args.append("--record-ask")
        if waiting:
            args.append("--waiting")
        return self._run_json(args, allow_empty_exit_1=True)

    def record_ask(
        self,
        question_id: str,
        *,
        count: int = 1,
        waiting_delta: int = 0,
        set_status: str | None = None,
    ) -> dict[str, Any]:
        args = ["record-ask", question_id, "--count", str(count), "--waiting-delta", str(waiting_delta)]
        if set_status:
            args.extend(["--set-status", set_status])
        return self._run_json(args)

    def validate(self, *, check_sources: bool = False) -> dict[str, Any]:
        args = ["validate"]
        if check_sources:
            args.append("--check-sources")
        return self._run_json(args, allow_empty_exit_1=True)

    def plan_brief(
        self,
        task: str,
        *,
        pillar: str | None = None,
        domain: str | None = None,
        limit: int = 3,
        budget_bytes: int = 2048,
        record_ask: bool = False,
    ) -> dict[str, Any]:
        """Build a compact, deterministic planning brief from top unanswered God Questions."""
        payload = self.next_questions(
            domain=domain,
            pillar=pillar,
            q=task,
            limit=limit,
            record_ask=record_ask,
        )
        items = payload.get("results") or payload.get("recommendations") or payload.get("records") or []
        selected: list[dict[str, Any]] = []
        for entry in items:
            rec = entry.get("record") if isinstance(entry, dict) and isinstance(entry.get("record"), dict) else entry
            if not isinstance(rec, dict):
                continue
            score = None
            if isinstance(entry, dict):
                score = entry.get("leverage_score") if "leverage_score" in entry else entry.get("score")
            selected.append(
                {
                    "id": str(rec.get("id", "")),
                    "pillar": str(rec.get("pillar", "")),
                    "domain": str(rec.get("domain", "")),
                    "question": str(rec.get("question", "")),
                    "falsifiable_test": str(rec.get("falsifiable_test", "")),
                    "score": score,
                }
            )

        def render(rows: Sequence[Mapping[str, Any]]) -> str:
            lines = ["# God Questions Planning Brief (derived from great-library)"]
            for r in rows:
                score_txt = f" [score={r['score']}]" if r.get("score") is not None else ""
                lines.append(f"## {r['id']} ({r['pillar']}/{r['domain']}){score_txt}")
                lines.append(f"- question: {r['question']}")
                if r.get("falsifiable_test"):
                    lines.append(f"- falsifier: {r['falsifiable_test']}")
            return "\n".join(lines) + "\n"

        cur = list(selected)
        truncated = False
        md = render(cur)
        while len(md.encode("utf-8")) > budget_bytes and len(cur) > 1:
            cur.pop()
            truncated = True
            md = render(cur)
        if len(md.encode("utf-8")) > budget_bytes:
            md = md.encode("utf-8")[: max(0, budget_bytes - 20)].decode("utf-8", errors="ignore") + "\n[trimmed-to-budget]\n"
            truncated = True
        return {
            "schema": "siso.gq-plan-brief/1",
            "task": task,
            "count": len(cur),
            "bytes": len(md.encode("utf-8")),
            "budgetBytes": budget_bytes,
            "truncated": truncated,
            "questions": cur,
            "markdown": md,
        }
