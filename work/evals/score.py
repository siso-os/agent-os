#!/usr/bin/env python3
"""Does our setup beat the stock tool? Reads contract.json, jobs.jsonl and a results file. Never guesses: a gap is UNPROVEN.

    score.py                  what is missing before a run can count
    score.py results.jsonl    the verdict as JSON; exit 0 for BEATS_STOCK, 1 otherwise
"""
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
JOB_KEYS = {'id', 'repo', 'base', 'task', 'hidden_tests_sha256'}
ROW_KEYS = {'job', 'arm', 'model', 'effort', 'cost', 'passed'}


def rows(path):
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()] if Path(path).is_file() else []


def job_gaps(contract, jobs):
    found = [f"{len(jobs)} of {contract['jobs']} jobs are frozen"] if len(jobs) != contract['jobs'] else []
    found += [f"job {job.get('id', at)}: needs {sorted(JOB_KEYS - job.keys())}" for at, job in enumerate(jobs) if JOB_KEYS - job.keys()]
    found += [f"job {job['id']}: base must be a full commit id" for job in jobs
              if 'base' in job and 'id' in job and not re.fullmatch(r'[0-9a-f]{40}', str(job['base']))]
    found += [f"job {job['id']}: hidden_tests_sha256 must be a sha256" for job in jobs
              if 'hidden_tests_sha256' in job and 'id' in job and not re.fullmatch(r'[0-9a-f]{64}', str(job['hidden_tests_sha256']))]
    if len({job.get('id') for job in jobs}) != len(jobs):
        found.append('two jobs share an id')
    return found


def result_gaps(contract, jobs, results):
    found, seen = [], {}
    for at, row in enumerate(results, 1):
        if ROW_KEYS - row.keys():
            found.append(f'result line {at}: needs {sorted(ROW_KEYS - row.keys())}')
        elif row['arm'] not in contract['arms']:
            found.append(f"result line {at}: no arm called {row['arm']!r}")
        elif type(row['passed']) is not bool or type(row['cost']) not in (int, float) or not row['cost'] > 0:
            found.append(f'result line {at}: passed is true or false, and cost is above zero')
        elif (row['job'], row['arm']) in seen:
            found.append(f"result line {at}: {row['job']} has two results for {row['arm']}")
        else:
            seen[row['job'], row['arm']] = row
    known = {job.get('id') for job in jobs}
    found += [f'{job}: not a frozen job' for job in sorted({str(job) for job, _ in seen if job not in known})]
    for job in sorted(map(str, known)):
        pair = [seen.get((job, arm)) for arm in contract['arms']]
        if None in pair:
            found.append(f'{job}: not run in both arms')
        elif len({(row['model'], row['effort']) for row in pair}) != 1:
            found.append(f'{job}: the arms ran on different models or effort')
    return found


def judge(contract, jobs, results):
    gaps = job_gaps(contract, jobs) + result_gaps(contract, jobs, results)
    status = contract.get('status', 'not_run') if not results else ('measured' if not gaps else 'incomplete')
    base_meta = {'status': status, 'measured_runs': len(results), 'jobs_frozen': len(jobs)}
    if gaps:
        return {'verdict': 'UNPROVEN', **base_meta, 'gaps': gaps}
    arms = {}
    for arm in contract['arms']:
        mine = [row for row in results if row['arm'] == arm]
        cost, passed = sum(row['cost'] for row in mine), sum(row['passed'] for row in mine)
        arms[arm] = {'cost': cost, 'passed': passed, 'cost_per_passed_job': cost / passed if passed else None}
    ours, stock = arms['ours'], arms['stock']
    if not ours['passed'] or not stock['passed']:
        return {'verdict': 'DOES_NOT_BEAT_STOCK' if not ours['passed'] else 'UNPROVEN', **base_meta, 'arms': arms,
                'gaps': ['an arm passed no job, so there is no price to compare']}
    cheaper = 1 - ours['cost_per_passed_job'] / stock['cost_per_passed_job']
    won = cheaper >= contract['min_improvement'] - 1e-9 and ours['passed'] >= stock['passed']
    return {'verdict': 'BEATS_STOCK' if won else 'DOES_NOT_BEAT_STOCK', **base_meta, 'cheaper_by': round(cheaper, 4),
            'needed': contract['min_improvement'], 'arms': arms, 'gaps': []}


def main(argv):
    contract = json.loads((HERE / 'contract.json').read_text())
    answer = judge(contract, rows(HERE / contract['jobs_file']), rows(argv[0]) if argv else [])
    print(json.dumps(answer, indent=1))
    return 0 if answer['verdict'] == 'BEATS_STOCK' else 1


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
