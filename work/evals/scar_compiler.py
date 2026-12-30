#!/usr/bin/env python3
"""Compile, verify, and export the frozen 40-job scar-to-eval suite (work/evals/jobs.jsonl).

Stdlib-only Python 3.12+. Never makes up a result: status comes from contract.json, and
measured_runs counts the rows of its results_file (0 when it names none).

Usage:
    python3 work/evals/scar_compiler.py --verify [--json]
    python3 work/evals/scar_compiler.py --compile [--scars scars.json] [--jobs jobs.jsonl]
    python3 work/evals/scar_compiler.py --export harbor [--output path.json]
    python3 work/evals/scar_compiler.py --export inspect [--output path.json]
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Any, Callable
import urllib.error
import urllib.request

HERE = Path(__file__).resolve().parent
SCARS_SCHEMA = "siso.eval-scars/1"
JOB_SCHEMA = "siso.eval-job/1"
ALLOWED_DOMAINS = ("bedrock", "agency-os", "agent-os", "great-library")
JOBS_PER_DOMAIN = 10
TOTAL_JOBS = 40
SHA1_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$")
PUBLIC_REPO_RE = re.compile(r"^(?:siso-os|example)/[a-z0-9][a-z0-9._-]{0,62}$")

REQUIRED_SCAR_KEYS = frozenset(
    {
        "id",
        "domain",
        "repo",
        "base",
        "defect_class",
        "task",
        "planted_fault",
        "expected_gate",
        "stock_baseline_check",
        "hidden_test_spec",
        "bundle_sha256",
        "license",
    }
)
REQUIRED_JOB_KEYS = frozenset(
    {
        "schema",
        "id",
        "domain",
        "repo",
        "base",
        "defect_class",
        "task",
        "planted_fault",
        "expected_gate",
        "stock_baseline_check",
        "hidden_tests_sha256",
        "fixture_sha256",
        "license",
    }
)

MADE_UP_HOME = "user|you|me|x|a|u|someone|runner|agent|alice|dev|fixture-person|linuxbrew"
PRIVACY_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "privacy/home-path",
        re.compile(
            rf"/[U]sers/|/home/(?!(?:{MADE_UP_HOME})\b)[a-z][\w.-]*/|[A-Z]:\\+Users\\+(?!(?:{MADE_UP_HOME})\b)\w+",
            re.I,
        ),
    ),
    (
        "privacy/cgnat-ip",
        re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b(?!/10\b)"),
    ),
    (
        "privacy/tailnet-host",
        re.compile(r"\btail[0-9a-f]{6}\b|\b(?!(?:example|host)\.)[\w.-]+\.ts\.net\b", re.I),
    ),
    (
        "privacy/secret-token",
        re.compile(
            r"\b(?:gh[pousr]_[A-Za-z0-9]{36}|github_pat_\w{40}|"
            r"sk-(?:ant-|proj-|live-)[\w-]{24}|AKIA[0-9A-Z]{16}|"
            r"xox[baprs]-[\w-]{16}|AIza[\w-]{35})"
        ),
    ),
    (
        "privacy/private-key-block",
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    ),
    (
        "privacy/private-email",
        re.compile(
            r"\b[\w.%+-]+@(?!(?:[\w-]+\.)*(?:example\.(?:com|org|net)|sisolabs\.space)\b)"
            r"(?!github\.com|anthropic\.com)(?:[\w-]+\.)+(?!(?:example|invalid|test|png|git)\b)[a-z]{2,12}\b",
            re.I,
        ),
    ),
)


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def compute_hidden_tests_sha256(scar: dict[str, Any]) -> str:
    """SHA-256 over a job's public test specification and the digest of its private test files."""
    spec_payload = {
        "id": scar["id"],
        "domain": scar["domain"],
        "defect_class": scar["defect_class"],
        "planted_fault": scar["planted_fault"],
        "expected_gate": scar["expected_gate"],
        "hidden_test_spec": scar["hidden_test_spec"],
        "bundle_sha256": scar["bundle_sha256"],
    }
    return sha256_text(canonical_json(spec_payload))


def compute_fixture_sha256(job: dict[str, Any]) -> str:
    """Deterministic SHA-256 over all canonical job fields excluding fixture_sha256."""
    without_hash = {k: v for k, v in job.items() if k != "fixture_sha256"}
    return sha256_text(canonical_json(without_hash))


def load_deny_terms(path: Path | None) -> list[str]:
    if path is None:
        return []
    terms = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            terms.append(line)
    return terms


def scan_privacy(text: str, deny_terms: list[str] | None = None) -> list[str]:
    hits: list[str] = []
    for rule_id, pattern in PRIVACY_RULES:
        if pattern.search(text):
            hits.append(rule_id)
    for term in deny_terms or []:
        if re.search(rf"(?i)\b{re.escape(term)}\b", text):
            hits.append("privacy/deny-term")
            break
    return hits


def compile_scar_row(scar: dict[str, Any], deny_terms: list[str] | None = None) -> dict[str, Any]:
    """Compile one sanitized scar fixture into a deterministic, schema-validated job row."""
    missing = sorted(REQUIRED_SCAR_KEYS - set(scar.keys()))
    if missing:
        raise ValueError(f"scar {scar.get('id', '?')}: missing keys {missing}")
    if scar["license"] != "MIT":
        raise ValueError(f"scar {scar['id']}: license must be 'MIT'")
    if scar["domain"] not in ALLOWED_DOMAINS:
        raise ValueError(f"scar {scar['id']}: invalid domain {scar['domain']!r}")
    if not PUBLIC_REPO_RE.fullmatch(str(scar["repo"])):
        raise ValueError(f"scar {scar['id']}: repo must be public siso-os/* or example/*")
    if not SHA1_RE.fullmatch(str(scar["base"])):
        raise ValueError(f"scar {scar['id']}: base must be a 40-char lowercase hex commit SHA")
    if not SHA256_RE.fullmatch(str(scar["bundle_sha256"])):
        raise ValueError(f"scar {scar['id']}: bundle_sha256 must pin the private hidden test files")
    if not SLUG_RE.fullmatch(str(scar["id"])) or not SLUG_RE.fullmatch(str(scar["defect_class"])):
        raise ValueError(f"scar {scar['id']}: id and defect_class must be kebab-case slugs")

    for field in ("task", "planted_fault", "expected_gate", "stock_baseline_check", "hidden_test_spec"):
        if not isinstance(scar[field], str) or not scar[field].strip():
            raise ValueError(f"scar {scar['id']}: {field} must be a non-empty string")

    hits = scan_privacy(canonical_json(scar), deny_terms=deny_terms)
    if hits:
        raise ValueError(f"scar {scar['id']}: privacy violation ({', '.join(hits)})")

    job: dict[str, Any] = {
        "schema": JOB_SCHEMA,
        "id": str(scar["id"]),
        "domain": str(scar["domain"]),
        "repo": str(scar["repo"]),
        "base": str(scar["base"]),
        "defect_class": str(scar["defect_class"]),
        "task": str(scar["task"]),
        "planted_fault": str(scar["planted_fault"]),
        "expected_gate": str(scar["expected_gate"]),
        "stock_baseline_check": str(scar["stock_baseline_check"]),
        "hidden_tests_sha256": compute_hidden_tests_sha256(scar),
        "license": "MIT",
    }
    job["fixture_sha256"] = compute_fixture_sha256(job)
    return job


def compile_scars(
    scars_doc: dict[str, Any],
    *,
    deny_terms: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Compile a full scars.json document into 40 deterministic job rows."""
    if scars_doc.get("schema") != SCARS_SCHEMA:
        raise ValueError(f"scars schema must be {SCARS_SCHEMA!r}")
    if scars_doc.get("license") != "MIT":
        raise ValueError("scars document license must be 'MIT'")
    raw_scars = scars_doc.get("scars")
    if not isinstance(raw_scars, list):
        raise ValueError("scars must be a list")

    domain_order = {d: idx for idx, d in enumerate(ALLOWED_DOMAINS)}
    compiled = [compile_scar_row(item, deny_terms=deny_terms) for item in raw_scars]
    compiled.sort(key=lambda row: (domain_order[row["domain"]], row["id"]))
    return compiled


def render_jobs_jsonl(jobs: list[dict[str, Any]]) -> str:
    return "".join(json.dumps(row, ensure_ascii=True) + "\n" for row in jobs)


def load_jobs_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path.name}:{lineno}: invalid JSON: {exc}") from exc
        if not isinstance(row, dict):
            raise ValueError(f"{path.name}:{lineno}: row must be a JSON object")
        rows.append(row)
    return rows


def unique_bases(jobs: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Return sorted distinct (repo, base) pairs declared across jobs."""
    seen = sorted({(str(job.get("repo", "")), str(job.get("base", ""))) for job in jobs if job.get("repo") and job.get("base")})
    return [{"repo": repo, "base": base} for repo, base in seen]


def fetch_github_commit_status(repo: str, base: str, *, timeout_s: float = 10.0) -> tuple[bool, int, str]:
    """Anonymous public HTTPS check against GitHub commits API for (repo, base)."""
    if not PUBLIC_REPO_RE.fullmatch(repo) or not SHA1_RE.fullmatch(base):
        return False, 0, "invalid repo or commit SHA"
    url = f"https://api.github.com/repos/{repo}/commits/{base}"
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "siso-agent-os-eval-verifier",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            code = int(getattr(resp, "status", 200))
            return code == 200, code, "ok" if code == 200 else f"HTTP {code}"
    except urllib.error.HTTPError as exc:
        return False, int(exc.code), f"HTTP {exc.code}"
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return False, 0, str(exc)


def verify_bases(
    jobs: list[dict[str, Any]],
    *,
    fetcher: Callable[[str, str], tuple[bool, int, str]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Verify every distinct (repo, base) pair resolves to a real public commit object."""
    check_fn = fetcher or fetch_github_commit_status
    pairs = unique_bases(jobs)
    checked: list[dict[str, Any]] = []
    findings: list[dict[str, Any]] = []
    for pair in pairs:
        ok, status_code, detail = check_fn(pair["repo"], pair["base"])
        checked.append({**pair, "ok": bool(ok), "status": int(status_code), "detail": str(detail)})
        if not ok:
            findings.append(
                {
                    "rule": "evals/unreachable-base",
                    "job": "",
                    "message": f"commit object {pair['repo']}@{pair['base']} is unreachable ({detail})",
                }
            )
    return checked, findings


def measured_runs(contract: dict[str, Any]) -> int:
    """Rows of the published run. score.py says whether they count."""
    name = contract.get("results_file")
    if not name or not (HERE / str(name)).is_file():
        return 0
    return sum(1 for line in (HERE / str(name)).read_text(encoding="utf-8").splitlines() if line.strip())


def verify_jobs(
    jobs_path: Path,
    *,
    contract_path: Path | None = None,
    scars_path: Path | None = None,
    deny_terms: list[str] | None = None,
    check_bases: bool = False,
    base_fetcher: Callable[[str, str], tuple[bool, int, str]] | None = None,
) -> dict[str, Any]:
    """Verify frozen jobs.jsonl integrity, balance, hashes, provenance, and zero private leaks."""
    findings: list[dict[str, Any]] = []
    contract_file = contract_path or (HERE / "contract.json")
    contract = json.loads(contract_file.read_text(encoding="utf-8")) if contract_file.is_file() else {"jobs": TOTAL_JOBS}
    target_total = int(contract.get("jobs", TOTAL_JOBS))
    suite_id = str(contract.get("suite_id", "")).strip() or "siso.eval-suite/1"

    if "suite_id" in contract and (not isinstance(contract["suite_id"], str) or not contract["suite_id"].strip()):
        findings.append({"rule": "evals/bad-suite-id", "job": "", "message": "contract.json suite_id must be a non-empty string"})
    provenance = contract.get("provenance")
    if provenance is not None:
        if not isinstance(provenance, dict):
            findings.append({"rule": "evals/bad-provenance", "job": "", "message": "contract.json provenance must be an object"})
        else:
            prev_sha = provenance.get("previous_suite_sha256")
            if prev_sha is not None and not SHA256_RE.fullmatch(str(prev_sha)):
                findings.append(
                    {"rule": "evals/bad-provenance", "job": "", "message": "provenance.previous_suite_sha256 must be a 64-char sha256"}
                )

    results_name = contract.get("results_file")
    if results_name and not (HERE / str(results_name)).is_file():
        findings.append(
            {"rule": "evals/missing-results", "job": "", "message": f"contract.json names {results_name}, which is missing"}
        )

    if not jobs_path.is_file():
        return {
            "schema": "siso.eval-verify/1",
            "ok": False,
            "suite_id": suite_id,
            "jobs_count": 0,
            "target_jobs": target_total,
            "domain_counts": {},
            "unique_bases": [],
            "suite_sha256": "",
            "findings": [{"rule": "evals/missing-jobs", "job": "", "message": f"{jobs_path.name} is missing"}],
        }

    try:
        jobs = load_jobs_jsonl(jobs_path)
    except ValueError as exc:
        return {
            "schema": "siso.eval-verify/1",
            "ok": False,
            "suite_id": suite_id,
            "jobs_count": 0,
            "target_jobs": target_total,
            "domain_counts": {},
            "unique_bases": [],
            "suite_sha256": "",
            "findings": [{"rule": "evals/invalid-jsonl", "job": "", "message": str(exc)}],
        }

    if len(jobs) != target_total:
        findings.append(
            {
                "rule": "evals/job-count",
                "job": "",
                "message": f"expected exactly {target_total} jobs, found {len(jobs)}",
            }
        )

    seen_ids: set[str] = set()
    domain_counts: Counter[str] = Counter()

    for idx, job in enumerate(jobs, 1):
        job_id = str(job.get("id", f"line-{idx}"))
        missing = sorted(REQUIRED_JOB_KEYS - set(job.keys()))
        if missing:
            findings.append(
                {"rule": "evals/missing-keys", "job": job_id, "message": f"missing keys: {', '.join(missing)}"}
            )
            continue

        if job["schema"] != JOB_SCHEMA:
            findings.append({"rule": "evals/schema", "job": job_id, "message": f"schema must be {JOB_SCHEMA!r}"})

        if job["id"] in seen_ids:
            findings.append({"rule": "evals/duplicate-id", "job": job_id, "message": f"duplicate job id {job_id!r}"})
        seen_ids.add(str(job["id"]))

        if not SLUG_RE.fullmatch(str(job["id"])):
            findings.append({"rule": "evals/bad-id", "job": job_id, "message": "id must be kebab-case"})

        domain = str(job["domain"])
        if domain not in ALLOWED_DOMAINS:
            findings.append({"rule": "evals/bad-domain", "job": job_id, "message": f"invalid domain {domain!r}"})
        else:
            domain_counts[domain] += 1

        if not PUBLIC_REPO_RE.fullmatch(str(job["repo"])):
            findings.append({"rule": "evals/bad-repo", "job": job_id, "message": f"repo {job['repo']!r} not in public allowlist"})

        if not SHA1_RE.fullmatch(str(job["base"])):
            findings.append({"rule": "evals/bad-base", "job": job_id, "message": "base must be a 40-char hex commit SHA"})

        if not SHA256_RE.fullmatch(str(job["hidden_tests_sha256"])):
            findings.append({"rule": "evals/bad-hidden-sha", "job": job_id, "message": "hidden_tests_sha256 must be 64-char hex sha256"})

        if not SHA256_RE.fullmatch(str(job["fixture_sha256"])):
            findings.append({"rule": "evals/bad-fixture-sha", "job": job_id, "message": "fixture_sha256 must be 64-char hex sha256"})
        else:
            expected_fixture = compute_fixture_sha256(job)
            if job["fixture_sha256"] != expected_fixture:
                findings.append(
                    {
                        "rule": "evals/fixture-sha-mismatch",
                        "job": job_id,
                        "message": f"fixture_sha256 mismatch (expected {expected_fixture[:12]}..., got {job['fixture_sha256'][:12]}...)",
                    }
                )

        if job["license"] != "MIT":
            findings.append({"rule": "license/non-mit", "job": job_id, "message": f"license {job['license']!r} is not MIT"})

        for req_text in ("defect_class", "task", "planted_fault", "expected_gate", "stock_baseline_check"):
            val = job.get(req_text)
            if not isinstance(val, str) or not val.strip():
                findings.append({"rule": "evals/empty-field", "job": job_id, "message": f"{req_text} must be non-empty"})

        privacy_hits = scan_privacy(canonical_json(job), deny_terms=deny_terms)
        for rule_id in privacy_hits:
            findings.append({"rule": rule_id, "job": job_id, "message": f"privacy check failed: {rule_id}"})

    for domain in ALLOWED_DOMAINS:
        if domain_counts[domain] != JOBS_PER_DOMAIN:
            findings.append(
                {
                    "rule": "evals/domain-balance",
                    "job": "",
                    "message": f"domain {domain!r} has {domain_counts[domain]} jobs (expected {JOBS_PER_DOMAIN})",
                }
            )

    if scars_path is not None and scars_path.is_file():
        try:
            recompiled = compile_scars(json.loads(scars_path.read_text(encoding="utf-8")), deny_terms=deny_terms)
            if render_jobs_jsonl(recompiled) != jobs_path.read_text(encoding="utf-8"):
                findings.append(
                    {
                        "rule": "evals/scars-drift",
                        "job": "",
                        "message": "jobs.jsonl drifted from scars.json (rerun `python3 work/evals/scar_compiler.py --compile`)",
                    }
                )
        except Exception as exc:
            findings.append({"rule": "evals/scars-compile-error", "job": "", "message": str(exc)})

    bases_checked: list[dict[str, Any]] = []
    if check_bases or base_fetcher is not None:
        bases_checked, base_findings = verify_bases(jobs, fetcher=base_fetcher)
        findings.extend(base_findings)

    suite_sha = sha256_text(jobs_path.read_text(encoding="utf-8"))
    return {
        "schema": "siso.eval-verify/1",
        "ok": len(findings) == 0,
        "suite_id": suite_id,
        "jobs_count": len(jobs),
        "target_jobs": target_total,
        "domain_counts": {d: domain_counts[d] for d in ALLOWED_DOMAINS},
        "unique_bases": unique_bases(jobs),
        **({"bases_checked": bases_checked} if bases_checked else {}),
        "suite_sha256": suite_sha,
        "eval_status": str(contract.get("status", "not_run")),
        "measured_runs": measured_runs(contract),
        "findings": findings,
    }


def export_harbor(jobs: list[dict[str, Any]], contract: dict[str, Any]) -> dict[str, Any]:
    """Export jobs.jsonl into Harbor task schema (Apache-2.0 format, MIT dataset)."""
    tasks = [
        {
            "task_id": job["id"],
            "instruction": job["task"],
            "repo": job["repo"],
            "base_commit": job["base"],
            "domain": job["domain"],
            "defect_class": job["defect_class"],
            "verifier": {
                "expected_gate": job["expected_gate"],
                "stock_baseline_check": job["stock_baseline_check"],
                "hidden_tests_sha256": job["hidden_tests_sha256"],
            },
            "metadata": {
                "planted_fault": job["planted_fault"],
                "fixture_sha256": job["fixture_sha256"],
                "license": job["license"],
            },
        }
        for job in jobs
    ]
    return {
        "schema": "harbor.tasks/1",
        "export_format": "harbor",
        "format_license": "Apache-2.0",
        "dataset_license": "MIT",
        "eval_status": str(contract.get("status", "not_run")),
        "measured_runs": measured_runs(contract),
        "task_count": len(tasks),
        "tasks": tasks,
    }


def export_inspect(jobs: list[dict[str, Any]], contract: dict[str, Any]) -> dict[str, Any]:
    """Export jobs.jsonl into Inspect AI dataset schema (MIT format & dataset)."""
    samples = [
        {
            "id": job["id"],
            "input": job["task"],
            "target": job["expected_gate"],
            "metadata": {
                "repo": job["repo"],
                "base": job["base"],
                "domain": job["domain"],
                "defect_class": job["defect_class"],
                "planted_fault": job["planted_fault"],
                "expected_gate": job["expected_gate"],
                "stock_baseline_check": job["stock_baseline_check"],
                "hidden_tests_sha256": job["hidden_tests_sha256"],
                "fixture_sha256": job["fixture_sha256"],
                "license": job["license"],
            },
        }
        for job in jobs
    ]
    return {
        "schema": "inspect-ai.dataset/1",
        "export_format": "inspect",
        "format_license": "MIT",
        "dataset_license": "MIT",
        "eval_status": str(contract.get("status", "not_run")),
        "measured_runs": measured_runs(contract),
        "sample_count": len(samples),
        "samples": samples,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compile, verify, and export the frozen 40-job scar-to-eval suite.")
    parser.add_argument("--scars", type=Path, default=HERE / "scars.json", help="source scars JSON (default: work/evals/scars.json)")
    parser.add_argument("--jobs", type=Path, default=HERE / "jobs.jsonl", help="frozen jobs JSONL (default: work/evals/jobs.jsonl)")
    parser.add_argument("--contract", type=Path, default=HERE / "contract.json", help="eval contract JSON")
    parser.add_argument("--deny-terms-file", type=Path, default=None, help="optional newline-delimited deny terms file")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--compile", action="store_true", help="compile scars.json into deterministic jobs.jsonl")
    mode.add_argument("--verify", action="store_true", help="verify jobs.jsonl integrity, balance, hashes, and privacy")
    mode.add_argument("--export", choices=("harbor", "inspect"), help="export jobs.jsonl to Harbor (Apache-2.0) or Inspect AI (MIT)")
    parser.add_argument("--output", type=Path, default=None, help="optional output path for --export")
    parser.add_argument("--check-bases", action="store_true", help="with --verify, check anonymous HTTPS HTTP 200 for every distinct (repo, base)")
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON output")
    args = parser.parse_args(argv)

    deny_terms = load_deny_terms(args.deny_terms_file)

    if args.compile:
        scars_doc = json.loads(args.scars.read_text(encoding="utf-8"))
        jobs = compile_scars(scars_doc, deny_terms=deny_terms)
        payload = render_jobs_jsonl(jobs)
        args.jobs.write_text(payload, encoding="utf-8")
        report = verify_jobs(args.jobs, contract_path=args.contract, scars_path=args.scars, deny_terms=deny_terms)
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            print(f"scar-compiler: compiled {report['jobs_count']} jobs -> {args.jobs.name} (sha256={report['suite_sha256'][:12]})")
        return 0 if report["ok"] else 1

    if args.verify:
        scars_to_check = args.scars if args.scars.is_file() else None
        report = verify_jobs(
            args.jobs,
            contract_path=args.contract,
            scars_path=scars_to_check,
            deny_terms=deny_terms,
            check_bases=args.check_bases,
        )
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            for f in report["findings"]:
                prefix = f"[{f['job']}] " if f["job"] else ""
                print(f"FAIL {prefix}{f['rule']}: {f['message']}", file=sys.stderr)
            if report["ok"]:
                counts = ", ".join(f"{d}={report['domain_counts'][d]}" for d in ALLOWED_DOMAINS)
                print(
                    f"scar-compiler: OK ({report['jobs_count']}/{report['target_jobs']} frozen jobs, "
                    f"{counts}, status={report['eval_status']}, sha256={report['suite_sha256'][:12]})"
                )
            else:
                print(f"scar-compiler: FAILED ({len(report['findings'])} findings)", file=sys.stderr)
        return 0 if report["ok"] else 1

    # --export harbor|inspect
    report = verify_jobs(args.jobs, contract_path=args.contract, scars_path=None, deny_terms=deny_terms)
    if not report["ok"]:
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            print("scar-compiler: refusing to export invalid jobs.jsonl; run --verify for details", file=sys.stderr)
        return 1
    jobs = load_jobs_jsonl(args.jobs)
    contract = json.loads(args.contract.read_text(encoding="utf-8")) if args.contract.is_file() else {}
    exported = export_harbor(jobs, contract) if args.export == "harbor" else export_inspect(jobs, contract)
    rendered = json.dumps(exported, indent=2) + "\n"
    if args.output is not None:
        args.output.write_text(rendered, encoding="utf-8")
        if args.json:
            print(json.dumps({"ok": True, "export_format": args.export, "output": str(args.output.name), "count": len(jobs)}))
        else:
            print(f"scar-compiler: exported {len(jobs)} jobs ({args.export}) -> {args.output.name}")
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    sys.exit(main())
