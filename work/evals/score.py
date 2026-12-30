#!/usr/bin/env python3
"""Does our setup beat the stock tool? Reads contract.json, jobs.jsonl and a results file. Never guesses: a gap is UNPROVEN.

    score.py                  the verdict on the published run (results_file in contract.json)
    score.py results.jsonl    the verdict on another run

Prints JSON. Exit 0 for BEATS_STOCK, 1 otherwise.
"""
from __future__ import annotations

import json
import math
import re
import sys
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
JOB_KEYS = {'id', 'repo', 'base', 'task', 'hidden_tests_sha256'}
ROW_KEYS = {
    'job',
    'arm',
    'model',
    'effort',
    'cost',
    'passed',
    'suite_id',
    'base_sha',
    'test_bundle_sha256',
    'checkout_sha256',
}
SHA1_RE = re.compile(r'^[0-9a-f]{40}$')
SHA256_RE = re.compile(r'^[0-9a-f]{64}$')
PUBLIC_REPO_RE = re.compile(r'^(?:siso-os|example)/[a-z0-9][a-z0-9._-]{0,62}$')


def rows(path: str | Path) -> list[Any]:
    file_path = Path(path)
    if not file_path.is_file():
        return []
    out: list[Any] = []
    for line in file_path.read_text(encoding='utf-8').splitlines():
        if not line.strip():
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            out.append(None)
    return out


def expected_suite_id(contract: dict[str, Any]) -> str:
    raw = contract.get('suite_id')
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return str(contract.get('schema', 'siso.beat-stock/1'))


def job_gaps(
    contract: dict[str, Any],
    jobs: list[Any],
    *,
    check_object: Callable[[str, str], bool] | None = None,
) -> list[str]:
    found: list[str] = []
    target = int(contract['jobs'])
    if len(jobs) != target:
        found.append(f"{len(jobs)} of {target} jobs are frozen")

    seen_ids: set[str] = set()
    checked_objects: dict[tuple[str, str], bool] = {}

    for at, job in enumerate(jobs):
        if not isinstance(job, dict):
            found.append(f"job {at}: must be a JSON object")
            continue
        missing = sorted(JOB_KEYS - job.keys())
        if missing:
            found.append(f"job {job.get('id', at)}: needs {missing}")
            continue
        job_id = str(job['id'])
        if job_id in seen_ids:
            found.append('two jobs share an id')
        seen_ids.add(job_id)

        repo = str(job['repo'])
        base = str(job['base'])
        if not PUBLIC_REPO_RE.fullmatch(repo):
            found.append(f"job {job_id}: repo {repo!r} must be a public siso-os/* or example/* slug")
        if not SHA1_RE.fullmatch(base):
            found.append(f"job {job_id}: base must be a full commit id")
        if not SHA256_RE.fullmatch(str(job['hidden_tests_sha256'])):
            found.append(f"job {job_id}: hidden_tests_sha256 must be a sha256")
        if check_object is not None and PUBLIC_REPO_RE.fullmatch(repo) and SHA1_RE.fullmatch(base):
            key = (repo, base)
            if key not in checked_objects:
                try:
                    checked_objects[key] = bool(check_object(repo, base))
                except Exception:
                    checked_objects[key] = False
            if not checked_objects[key]:
                found.append(f"job {job_id}: base object {repo}@{base} is missing or unreachable")
    return found


def _validate_results(
    contract: dict[str, Any],
    jobs: list[Any],
    results: list[Any],
    *,
    check_object: Callable[[str, str], bool] | None = None,
) -> tuple[list[str], int]:
    found: list[str] = []
    seen: dict[tuple[str, str], dict[str, Any]] = {}
    duplicate_jobs: set[str] = set()
    bad_jobs: set[str] = set()
    suite_id = expected_suite_id(contract)
    arm_names = list(contract['arms'].keys())
    job_by_id = {
        str(job['id']): job
        for job in jobs
        if isinstance(job, dict) and JOB_KEYS <= job.keys()
    }
    checked_objects: dict[tuple[str, str], bool] = {}

    for at, row in enumerate(results, 1):
        if not isinstance(row, dict):
            found.append(f'result line {at}: must be a JSON object')
            continue
        missing = sorted(ROW_KEYS - row.keys())
        if missing:
            found.append(f'result line {at}: needs {missing}')
            if isinstance(row.get('job'), str):
                bad_jobs.add(row['job'])
            continue
        job_id = str(row['job'])
        arm = row['arm']
        if arm not in contract['arms']:
            found.append(f"result line {at}: no arm called {arm!r}")
            bad_jobs.add(job_id)
            continue
        cost = row['cost']
        if (
            type(row['passed']) is not bool
            or type(cost) not in (int, float)
            or not math.isfinite(cost)
            or not cost > 0
        ):
            found.append(f'result line {at}: passed is true or false, and cost is above zero')
            bad_jobs.add(job_id)
            continue
        if not isinstance(row['model'], str) or not row['model'].strip():
            found.append(f'result line {at}: model must be a non-empty string')
            bad_jobs.add(job_id)
            continue
        if not isinstance(row['effort'], str) or not row['effort'].strip():
            found.append(f'result line {at}: effort must be a non-empty string')
            bad_jobs.add(job_id)
            continue
        if not isinstance(row['suite_id'], str) or not row['suite_id'].strip():
            found.append(f'result line {at}: suite_id must be a non-empty string')
            bad_jobs.add(job_id)
            continue
        if row['suite_id'] != suite_id:
            found.append(f"result line {at}: suite_id {row['suite_id']!r} does not match contract {suite_id!r}")
            bad_jobs.add(job_id)
            continue
        if not SHA1_RE.fullmatch(str(row['base_sha'])):
            found.append(f'result line {at}: base_sha must be a 40-char commit sha')
            bad_jobs.add(job_id)
            continue
        if not SHA256_RE.fullmatch(str(row['test_bundle_sha256'])):
            found.append(f'result line {at}: test_bundle_sha256 must be a 64-char sha256')
            bad_jobs.add(job_id)
            continue
        if not SHA256_RE.fullmatch(str(row['checkout_sha256'])):
            found.append(f'result line {at}: checkout_sha256 must be a 64-char sha256')
            bad_jobs.add(job_id)
            continue
        if row.get('base_object_verified') is False or row.get('object_exists') is False:
            found.append(f'result line {at}: base object missing or unverified for {job_id}')
            bad_jobs.add(job_id)
            continue
        if (job_id, arm) in seen:
            found.append(f"result line {at}: {job_id} has two results for {arm}")
            duplicate_jobs.add(job_id)
            bad_jobs.add(job_id)
            continue
        seen[job_id, arm] = row

    known = set(job_by_id.keys())
    unknown_jobs = sorted({job_id for job_id, _ in seen if job_id not in known})
    found += [f'{job_id}: not a frozen job' for job_id in unknown_jobs]

    expected_rows = int(contract['jobs']) * len(arm_names)
    if len(results) != expected_rows:
        found.append(f'expected {expected_rows} complete paired rows, found {len(results)}')

    validated_pairs = 0
    for job_id in sorted(known):
        job_spec = job_by_id[job_id]
        pair = [seen.get((job_id, arm)) for arm in arm_names]
        if None in pair:
            found.append(f'{job_id}: not run in both arms')
            continue

        job_ok = job_id not in bad_jobs and job_id not in duplicate_jobs
        if any(row['base_sha'] != job_spec['base'] for row in pair):
            found.append(f'{job_id}: base_sha does not match frozen job base')
            job_ok = False
        if any(row['test_bundle_sha256'] != job_spec['hidden_tests_sha256'] for row in pair):
            found.append(f'{job_id}: test_bundle_sha256 does not match frozen hidden tests')
            job_ok = False
        if len({(row['model'], row['effort']) for row in pair}) != 1:
            found.append(f'{job_id}: the arms ran on different models or effort')
            job_ok = False
        if len({(row['suite_id'], row['base_sha'], row['test_bundle_sha256'], row['checkout_sha256']) for row in pair}) != 1:
            found.append(f'{job_id}: the arms disagree on suite_id, base_sha, test_bundle_sha256, or checkout_sha256')
            job_ok = False
        if check_object is not None:
            key = (str(job_spec['repo']), str(job_spec['base']))
            if key not in checked_objects:
                try:
                    checked_objects[key] = bool(check_object(*key))
                except Exception:
                    checked_objects[key] = False
            if not checked_objects[key]:
                found.append(f'{job_id}: base object {key[0]}@{key[1]} is missing or unreachable')
                job_ok = False
        if job_ok:
            validated_pairs += 1

    return found, validated_pairs


def result_gaps(
    contract: dict[str, Any],
    jobs: list[Any],
    results: list[Any],
    *,
    check_object: Callable[[str, str], bool] | None = None,
) -> list[str]:
    found, _ = _validate_results(contract, jobs, results, check_object=check_object)
    return found


def judge(
    contract: dict[str, Any],
    jobs: list[Any],
    results: list[Any],
    *,
    check_object: Callable[[str, str], bool] | None = None,
) -> dict[str, Any]:
    j_gaps = job_gaps(contract, jobs, check_object=check_object)
    r_gaps, validated_pairs = _validate_results(contract, jobs, results, check_object=check_object)
    gaps = j_gaps + r_gaps
    status = 'not_run' if not results else 'measured' if not gaps else 'incomplete'
    base_meta = {
        'suite_id': expected_suite_id(contract),
        'status': status,
        'measured_runs': len(results),
        'jobs_frozen': len(jobs),
        'jobs_completed': validated_pairs if not j_gaps else 0,
    }
    if gaps:
        return {'verdict': 'UNPROVEN', **base_meta, 'gaps': gaps}

    arms: dict[str, dict[str, Any]] = {}
    for arm in contract['arms']:
        mine = [row for row in results if row['arm'] == arm]
        cost = sum(row['cost'] for row in mine)
        passed = sum(1 for row in mine if row['passed'])
        arms[arm] = {'cost': cost, 'passed': passed, 'cost_per_passed_job': cost / passed if passed else None}
    ours, stock = arms['ours'], arms['stock']
    if not ours['passed'] or not stock['passed']:
        return {
            'verdict': 'DOES_NOT_BEAT_STOCK' if not ours['passed'] else 'UNPROVEN',
            **base_meta,
            'arms': arms,
            'gaps': ['an arm passed no job, so there is no price to compare'],
        }
    cheaper = 1 - ours['cost_per_passed_job'] / stock['cost_per_passed_job']
    won = cheaper >= contract['min_improvement'] - 1e-9 and ours['passed'] >= stock['passed']
    return {
        'verdict': 'BEATS_STOCK' if won else 'DOES_NOT_BEAT_STOCK',
        **base_meta,
        'cheaper_by': round(cheaper, 4),
        'needed': contract['min_improvement'],
        'arms': arms,
        'gaps': [],
    }


def main(argv: list[str]) -> int:
    contract = json.loads((HERE / 'contract.json').read_text(encoding='utf-8'))
    published = contract.get('results_file')
    results = rows(argv[0]) if argv else rows(HERE / str(published)) if published else []
    answer = judge(contract, rows(HERE / contract['jobs_file']), results)
    print(json.dumps(answer, indent=1))
    return 0 if answer['verdict'] == 'BEATS_STOCK' else 1


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
