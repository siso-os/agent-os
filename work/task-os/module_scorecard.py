#!/usr/bin/env python3
"""Archetype 0-100 Repository Module Scorecard (JSON + Markdown).

Deterministically grades repository modules by archetype (`backend`, `frontend`,
`shared`, `infra`) across four structural dimensions:
  1. File-size hygiene (soft/hard line-count caps per archetype)
  2. Test-to-source ratio (test coverage density relative to source modules)
  3. Zero-escape type & safety discipline (penalizes `any`, `@ts-ignore`, `# type: ignore`, etc.)
  4. Real-artifact / drill coverage (fixtures, smoke/contract tests, runbooks, schemas, README)
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import sys
from typing import Any

SCHEMA = "agent-os.module-scorecard/1"
SKIP_DIRS = frozenset({".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", "target"})

SOURCE_EXTS = frozenset({
    ".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".rs", ".go", ".sh", ".bash", ".sql", ".css", ".svelte", ".vue",
})
TEST_NAME_RE = re.compile(
    r"(?:^|/)(?:test_[^/]+\.(?:py|mjs|cjs|js|ts|tsx|sh)|"
    r"[^/]+[._-](?:test|spec)\.(?:py|mjs|cjs|js|ts|tsx|sh)|"
    r"[^/]+_test\.(?:py|go|rs))$",
    re.I,
)
TEST_DIR_NAMES = frozenset({"test", "tests", "__tests__", "spec", "specs"})

TS_EXTS = frozenset({".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"})
PY_EXTS = frozenset({".py"})
SH_EXTS = frozenset({".sh", ".bash"})

# Each rule: (name, applicable_extensions, compiled_pattern)
TYPE_ESCAPE_PATTERNS: tuple[tuple[str, frozenset[str], re.Pattern[str]], ...] = (
    ("ts-any", TS_EXTS, re.compile(r":\s*any\b|\bas\s+any\b|<any>")),
    ("ts-ignore", TS_EXTS, re.compile(r"@ts-(?:ignore|nocheck|expect-error)\b")),
    ("ts-double-cast", TS_EXTS, re.compile(r"\bas\s+unknown\s+as\b")),
    ("eslint-disable", TS_EXTS, re.compile(r"eslint-disable\b")),
    ("py-type-ignore", PY_EXTS, re.compile(r"(?<!['\"])#\s*type:\s*ignore\b")),
    ("py-lint-disable", PY_EXTS, re.compile(r"(?<!['\"])#\s*(?:noqa\b|pylint:\s*disable)")),
)
INFRA_ESCAPE_PATTERNS: tuple[tuple[str, frozenset[str], re.Pattern[str]], ...] = (
    *TYPE_ESCAPE_PATTERNS,
    ("shell-ignore-err", SH_EXTS, re.compile(r"\|\|\s*true\b|\bset\s+\+e\b|--no-verify\b")),
    ("shellcheck-disable", SH_EXTS, re.compile(r"(?<!['\"])#\s*shellcheck\s+disable=")),
)


@dataclass(frozen=True)
class ArchetypeSpec:
    name: str
    soft_max_lines: int
    hard_max_lines: int
    target_test_ratio: float
    escape_penalty: float
    weights: dict[str, int]
    artifact_signals: tuple[str, ...]
    escape_patterns: tuple[tuple[str, frozenset[str], re.Pattern[str]], ...]


ARCHETYPES: dict[str, ArchetypeSpec] = {
    "backend": ArchetypeSpec(
        name="backend",
        soft_max_lines=400,
        hard_max_lines=800,
        target_test_ratio=0.50,
        escape_penalty=4.0,
        weights={"fileSize": 25, "testRatio": 30, "typeDiscipline": 25, "artifactCoverage": 20},
        artifact_signals=("readme", "fixture", "contract", "integration", "smoke", "drill", "schema"),
        escape_patterns=TYPE_ESCAPE_PATTERNS,
    ),
    "frontend": ArchetypeSpec(
        name="frontend",
        soft_max_lines=300,
        hard_max_lines=600,
        target_test_ratio=0.35,
        escape_penalty=4.0,
        weights={"fileSize": 30, "testRatio": 25, "typeDiscipline": 25, "artifactCoverage": 20},
        artifact_signals=("readme", "story", "stories", "snapshot", "fixture", "a11y", "aria", "demo", "tokens"),
        escape_patterns=TYPE_ESCAPE_PATTERNS,
    ),
    "shared": ArchetypeSpec(
        name="shared",
        soft_max_lines=350,
        hard_max_lines=700,
        target_test_ratio=0.70,
        escape_penalty=6.0,
        weights={"fileSize": 20, "testRatio": 30, "typeDiscipline": 30, "artifactCoverage": 20},
        artifact_signals=("readme", "schema", "contract", "fixture", "golden", "vector", "license"),
        escape_patterns=TYPE_ESCAPE_PATTERNS,
    ),
    "infra": ArchetypeSpec(
        name="infra",
        soft_max_lines=350,
        hard_max_lines=700,
        target_test_ratio=0.30,
        escape_penalty=4.0,
        weights={"fileSize": 20, "testRatio": 20, "typeDiscipline": 25, "artifactCoverage": 35},
        artifact_signals=("readme", "drill", "runbook", "smoke", "check", "dry-run", "fixture", "verify"),
        escape_patterns=INFRA_ESCAPE_PATTERNS,
    ),
}


@dataclass(frozen=True)
class ModuleSpec:
    name: str
    path: str
    archetype: str | None = None


def letter_grade(score: float) -> str:
    if score >= 90.0:
        return "A"
    if score >= 80.0:
        return "B"
    if score >= 70.0:
        return "C"
    if score >= 60.0:
        return "D"
    return "F"


def infer_archetype(rel_path: str, files: list[str]) -> str:
    low = rel_path.lower()
    parts = set(Path(low).parts)
    if parts & {"frontend", "web", "ui", "screens", "components", "client"}:
        return "frontend"
    if parts & {"infra", "ops", "deploy", "ci", "scripts", "terraform", "k8s"}:
        return "infra"
    if parts & {"shared", "common", "core", "lib", "contract", "contracts", "schemas", "types"}:
        return "shared"

    exts = [Path(f).suffix.lower() for f in files]
    if any(ext in (".tsx", ".jsx", ".css", ".svelte", ".vue") for ext in exts):
        return "frontend"
    if exts and all(ext in (".sh", ".bash", ".yml", ".yaml", ".tf", "") for ext in exts):
        return "infra"
    return "backend"


def _is_test_file(rel: str) -> bool:
    if TEST_NAME_RE.search(rel):
        return True
    parts = set(Path(rel).parts[:-1])
    return bool(parts & TEST_DIR_NAMES) and Path(rel).suffix.lower() in SOURCE_EXTS


def _collect_module_files(module_dir: Path) -> list[str]:
    if not module_dir.is_dir():
        return []
    files: list[str] = []
    for dirpath, dirnames, filenames in os.walk(module_dir):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for fname in sorted(filenames):
            rel = (Path(dirpath) / fname).relative_to(module_dir).as_posix()
            files.append(rel)
    return files


def score_module(repo_root: Path, spec: ModuleSpec) -> dict[str, Any]:
    """Deterministically grade a single module on a 0-100 scale."""
    mod_dir = Path(repo_root).resolve() / spec.path
    files = _collect_module_files(mod_dir)
    archetype_name = spec.archetype or infer_archetype(spec.path, files)
    if archetype_name not in ARCHETYPES:
        raise ValueError(f"unknown archetype {archetype_name!r}; expected one of {sorted(ARCHETYPES)}")
    arch = ARCHETYPES[archetype_name]
    w = arch.weights

    source_files: list[tuple[str, int, str]] = []
    test_files: list[tuple[str, int]] = []
    artifacts_found: set[str] = set()

    for rel in files:
        full = mod_dir / rel
        low_rel = rel.lower()
        for signal in arch.artifact_signals:
            if signal in low_rel:
                artifacts_found.add(signal)
        if full.suffix.lower() not in SOURCE_EXTS:
            continue
        try:
            text = full.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        line_count = len(text.splitlines())
        if _is_test_file(rel):
            test_files.append((rel, line_count))
            for signal in ("smoke", "contract", "integration", "drill", "snapshot", "golden", "a11y"):
                if signal in low_rel or signal in text.lower():
                    if signal in arch.artifact_signals:
                        artifacts_found.add(signal)
        else:
            source_files.append((rel, line_count, text))

    # Dimension 1: File-size hygiene
    oversized: list[dict[str, Any]] = []
    size_penalty = 0.0
    max_file_lines = 0
    for rel, lines, _ in source_files:
        max_file_lines = max(max_file_lines, lines)
        if lines > arch.hard_max_lines:
            oversized.append({"file": rel, "lines": lines, "tier": "hard"})
            size_penalty += 12.0 + min(8.0, (lines - arch.hard_max_lines) / 100.0)
        elif lines > arch.soft_max_lines:
            oversized.append({"file": rel, "lines": lines, "tier": "soft"})
            size_penalty += 4.0 + 4.0 * ((lines - arch.soft_max_lines) / max(1, arch.hard_max_lines - arch.soft_max_lines))
    file_size_score = round(max(0.0, w["fileSize"] - min(float(w["fileSize"]), size_penalty)), 1)

    # Dimension 2: Test-to-source ratio
    src_count = len(source_files)
    test_count = len(test_files)
    src_lines = sum(n for _, n, _ in source_files)
    test_lines = sum(n for _, n in test_files)
    if src_count == 0:
        ratio = 1.0 if test_count > 0 else 0.0
    else:
        file_ratio = test_count / src_count
        line_ratio = (test_lines / src_lines) if src_lines > 0 else 0.0
        ratio = max(file_ratio, line_ratio)
    ratio_attainment = min(1.0, ratio / arch.target_test_ratio) if arch.target_test_ratio > 0 else 1.0
    test_ratio_score = round(w["testRatio"] * ratio_attainment, 1)

    # Dimension 3: Zero-escape type & safety discipline
    escapes: list[dict[str, Any]] = []
    for rel, _lines, text in source_files:
        ext = Path(rel).suffix.lower()
        applicable = [(name, pat) for name, exts, pat in arch.escape_patterns if ext in exts]
        if not applicable:
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            if "re.compile(" in line:
                continue
            for esc_name, pattern in applicable:
                if pattern.search(line):
                    escapes.append({"file": rel, "line": lineno, "kind": esc_name})
    escape_deduction = len(escapes) * arch.escape_penalty
    type_score = round(max(0.0, w["typeDiscipline"] - min(float(w["typeDiscipline"]), escape_deduction)), 1)

    # Dimension 4: Real-artifact / drill coverage (3 distinct signals = 100%)
    artifact_target = 3
    artifact_attainment = min(1.0, len(artifacts_found) / artifact_target)
    artifact_score = round(w["artifactCoverage"] * artifact_attainment, 1)

    total_score = round(min(100.0, max(0.0, file_size_score + test_ratio_score + type_score + artifact_score)), 1)

    findings: list[str] = []
    for item in oversized:
        cap = arch.hard_max_lines if item["tier"] == "hard" else arch.soft_max_lines
        findings.append(f"oversized {item['tier']}-cap file {item['file']} ({item['lines']} lines > {cap})")
    if ratio < arch.target_test_ratio:
        findings.append(f"test-to-source ratio {ratio:.2f} below {arch.target_test_ratio:.2f} target for {arch.name}")
    if escapes:
        findings.append(f"{len(escapes)} type/safety escape(s) found")
    if len(artifacts_found) < artifact_target:
        findings.append(
            f"only {len(artifacts_found)}/{artifact_target} real-artifact/drill signals ({', '.join(sorted(artifacts_found)) or 'none'})"
        )

    return {
        "name": spec.name,
        "path": spec.path,
        "archetype": arch.name,
        "score": total_score,
        "grade": letter_grade(total_score),
        "metrics": {
            "sourceFiles": src_count,
            "testFiles": test_count,
            "sourceLines": src_lines,
            "testLines": test_lines,
            "testToSourceRatio": round(ratio, 3),
            "maxFileLines": max_file_lines,
            "oversizedFiles": oversized,
            "escapeCount": len(escapes),
            "escapes": escapes[:25],
            "artifactsFound": sorted(artifacts_found),
        },
        "dimensions": {
            "fileSize": {"score": file_size_score, "max": w["fileSize"]},
            "testRatio": {"score": test_ratio_score, "max": w["testRatio"]},
            "typeDiscipline": {"score": type_score, "max": w["typeDiscipline"]},
            "artifactCoverage": {"score": artifact_score, "max": w["artifactCoverage"]},
        },
        "findings": findings,
    }


def grade_repo(
    repo_root: Path,
    modules: list[ModuleSpec],
    *,
    min_score: float = 70.0,
) -> dict[str, Any]:
    """Grade all specified modules and return a deterministic JSON scorecard."""
    ordered_specs = sorted(modules, key=lambda m: (m.path, m.name))
    results = [score_module(repo_root, spec) for spec in ordered_specs]
    avg = round(sum(r["score"] for r in results) / len(results), 1) if results else 0.0
    passing = sum(1 for r in results if r["score"] >= min_score)
    worst = min(results, key=lambda r: (r["score"], r["path"])) if results else None
    return {
        "schema": SCHEMA,
        "repo": str(Path(repo_root).resolve()),
        "minScore": min_score,
        "summary": {
            "moduleCount": len(results),
            "passingCount": passing,
            "averageScore": avg,
            "overallGrade": letter_grade(avg),
            "worstModule": worst["name"] if worst else None,
            "worstScore": worst["score"] if worst else None,
            "passed": len(results) > 0 and passing == len(results),
        },
        "modules": results,
    }


def render_markdown(report: dict[str, Any]) -> str:
    s = report["summary"]
    lines = [
        f"# Module Scorecard · {s['averageScore']}/100 ({s['overallGrade']})",
        "",
        f"- Modules graded: **{s['moduleCount']}** · Passing (>= {report['minScore']}): **{s['passingCount']}/{s['moduleCount']}**",
        "",
        "| Module | Archetype | Score | Grade | File Size | Tests | Type Discipline | Artifacts |",
        "|---|---|---:|:---:|---:|---:|---:|---:|",
    ]
    for mod in report["modules"]:
        d = mod["dimensions"]
        lines.append(
            f"| `{mod['name']}` (`{mod['path']}`) | {mod['archetype']} | **{mod['score']}** | {mod['grade']} | "
            f"{d['fileSize']['score']}/{d['fileSize']['max']} | "
            f"{d['testRatio']['score']}/{d['testRatio']['max']} | "
            f"{d['typeDiscipline']['score']}/{d['typeDiscipline']['max']} | "
            f"{d['artifactCoverage']['score']}/{d['artifactCoverage']['max']} |"
        )
    flagged = [m for m in report["modules"] if m["findings"]]
    if flagged:
        lines.extend(["", "## Findings"])
        for mod in flagged:
            lines.append(f"- **`{mod['name']}`** ({mod['score']}/100, {mod['grade']}): " + "; ".join(mod["findings"]))
    return "\n".join(lines) + "\n"


def _parse_module_arg(raw: str) -> ModuleSpec:
    if ":" in raw:
        path_str, arch = raw.rsplit(":", 1)
        return ModuleSpec(name=Path(path_str).name or path_str, path=path_str, archetype=arch)
    return ModuleSpec(name=Path(raw).name or raw, path=raw, archetype=None)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Archetype 0-100 repository module grader.")
    parser.add_argument("--repo", type=Path, default=Path("."))
    parser.add_argument("--module", action="append", default=[], help="Module spec as path or path:archetype.")
    parser.add_argument("--config", type=Path, default=None, help="JSON file with {'modules': [{name, path, archetype}]}.")
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    parser.add_argument("--min-score", type=float, default=70.0)
    parser.add_argument("--check", action="store_true", help="Exit 1 if any module scores below --min-score.")
    args = parser.parse_args(argv)

    specs: list[ModuleSpec] = []
    if args.config:
        data = json.loads(args.config.read_text(encoding="utf-8"))
        for row in data.get("modules", []):
            specs.append(ModuleSpec(
                name=str(row.get("name") or Path(row["path"]).name),
                path=str(row["path"]),
                archetype=row.get("archetype"),
            ))
    for raw in args.module:
        specs.append(_parse_module_arg(raw))
    if not specs:
        specs = [ModuleSpec(name=args.repo.resolve().name, path=".", archetype=None)]

    report = grade_repo(args.repo, specs, min_score=args.min_score)
    if args.format == "json":
        print(json.dumps(report, indent=2))
    else:
        print(render_markdown(report), end="")
    return 1 if (args.check and not report["summary"]["passed"]) else 0


if __name__ == "__main__":
    sys.exit(main())
