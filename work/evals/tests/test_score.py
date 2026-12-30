import json
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from runtime.outcomes import receipt  # noqa: E402
from work.evals import scar_compiler, score  # noqa: E402

CONTRACT = json.loads((score.HERE / 'contract.json').read_text(encoding='utf-8'))
LIVE_JOBS = score.rows(score.HERE / CONTRACT['jobs_file'])
JOBS = [
    {
        'id': f'job-{n:02}',
        'repo': 'example/app',
        'base': f'{n:040x}',
        'task': 'fix it',
        'hidden_tests_sha256': f'{n + 100:064x}',
    }
    for n in range(CONTRACT['jobs'])
]
SUITE_ID = score.expected_suite_id(CONTRACT)


def make_run(ours=8.0, stock=10.0, ours_fail=0, stock_fail=0, jobs=JOBS, suite_id=SUITE_ID):
    rows = []
    for at, job in enumerate(jobs):
        checkout = f'{at + 900:064x}'
        for arm, cost, fail in (('ours', ours, ours_fail), ('stock', stock, stock_fail)):
            rows.append(
                {
                    'job': job['id'],
                    'arm': arm,
                    'model': 'm',
                    'effort': 'medium',
                    'cost': cost,
                    'passed': at >= fail,
                    'suite_id': suite_id,
                    'base_sha': job['base'],
                    'test_bundle_sha256': job['hidden_tests_sha256'],
                    'checkout_sha256': checkout,
                }
            )
    return rows


class Score(unittest.TestCase):
    def verdict(self, results, jobs=JOBS, *, check_object=None):
        return score.judge(CONTRACT, jobs, results, check_object=check_object)['verdict']

    def run_cli(self, results=None):
        with tempfile.TemporaryDirectory() as folder:
            args = [sys.executable, str(score.HERE / 'score.py')]
            if results is not None:
                fixture = Path(folder) / 'mock.jsonl'
                fixture.write_text(''.join(json.dumps(row) + '\n' for row in results), encoding='utf-8')
                args.append(fixture.name)
            proc = subprocess.run(args, cwd=folder, capture_output=True, text=True)
            return proc.returncode, json.loads(proc.stdout)

    def test_the_contract_is_the_one_we_agreed(self):
        self.assertEqual((CONTRACT['jobs'], CONTRACT['min_improvement'], set(CONTRACT['arms'])), (40, 0.20, {'ours', 'stock'}))
        self.assertEqual((CONTRACT['status'], CONTRACT['results_file']), ('measured', 'results.jsonl'))
        self.assertEqual(CONTRACT['suite_id'], 'siso.eval-suite/3')
        self.assertEqual(CONTRACT['provenance']['previous_suite_version'], 2)
        self.assertEqual(len(LIVE_JOBS), 40)
        self.assertEqual(score.job_gaps(CONTRACT, LIVE_JOBS), [])

    def test_exactly_20_percent_cheaper_wins_and_less_does_not(self):
        self.assertEqual(self.verdict(make_run(8.0)), 'BEATS_STOCK')
        self.assertEqual(self.verdict(make_run(8.1)), 'DOES_NOT_BEAT_STOCK')

    def test_cheap_failures_do_not_win(self):
        self.assertEqual(self.verdict(make_run(ours=1.0, ours_fail=1)), 'DOES_NOT_BEAT_STOCK')

    def test_failed_jobs_still_cost(self):
        answer = score.judge(CONTRACT, JOBS, make_run(stock_fail=20))
        self.assertEqual(answer['arms']['stock']['cost_per_passed_job'], 20.0)
        self.assertEqual(answer['jobs_completed'], 40)

    def test_an_arm_that_passes_nothing_has_no_price(self):
        self.assertEqual(self.verdict(make_run(ours_fail=40)), 'DOES_NOT_BEAT_STOCK')
        self.assertEqual(self.verdict(make_run(stock_fail=40)), 'UNPROVEN')

    def test_live_40_jobs_score_cleanly_with_full_attribution(self):
        res = score.judge(CONTRACT, LIVE_JOBS, make_run(ours=7.5, stock=10.0, jobs=LIVE_JOBS))
        self.assertEqual(res['verdict'], 'BEATS_STOCK')
        self.assertEqual(res['jobs_frozen'], 40)
        self.assertEqual(res['jobs_completed'], 40)
        self.assertEqual(res['suite_id'], SUITE_ID)
        self.assertEqual(res['gaps'], [])

    def test_planted_failure_on_frozen_job_loses_even_at_one_tenth_the_cost(self):
        # Exercise the cheap-failure scar with synthetic pairs and a disposable OutcomeReceipt ledger.
        pairs = make_run(ours=1.0, stock=10.0, jobs=LIVE_JOBS)
        self.assertEqual(self.verdict(pairs, jobs=LIVE_JOBS), 'BEATS_STOCK')
        failed = next(row for row in pairs if row['job'] == 'agent-os-10' and row['arm'] == 'ours')
        with tempfile.TemporaryDirectory() as folder:
            ledger = Path(folder) / 'offline.jsonl'
            receipt.record(ledger, {
                'schema': 'siso.outcome-receipt/1', 'receipt_id': 'offline-failure',
                'timestamp': '2026-01-01T00:00:00Z', 'pillar': 'agent-os', 'target_id': failed['job'],
                'release_sha': failed['base_sha'], 'signal_class': 'quality', 'cause_id': None,
                'attribution_granularity': 1, 'outcome': 'fail', 'detail': 'synthetic',
            })
            with ledger.open('rb') as stream:
                evidence = receipt.read_ledger(stream)
        target, = receipt.summarize(evidence.values(), declared_attribution_class=1)['targets']
        self.assertEqual((target['target_id'], target['failures'], target['rank_delta']), (failed['job'], 1, -1))
        failed['passed'] = evidence['offline-failure']['outcome'] == 'pass'
        code, result = self.run_cli(pairs)
        self.assertEqual(result['verdict'], 'DOES_NOT_BEAT_STOCK')
        self.assertEqual(code, 1)
        self.assertEqual(result['jobs_completed'], 40)
        self.assertEqual(result['arms']['stock']['passed'], 40)
        self.assertEqual(result['arms']['ours']['passed'], 39)
        self.assertEqual(result['arms']['ours']['cost_per_passed_job'], 40 / 39)

    def test_changed_scar_invalidates_previously_winning_pairs(self):
        pairs = make_run(jobs=LIVE_JOBS)
        scars = json.loads((score.HERE / 'scars.json').read_text(encoding='utf-8'))
        scar = next(row for row in scars['scars'] if row['id'] == 'agent-os-10')
        scar['hidden_test_spec'] += ' Require an extra check.'
        changed = scar_compiler.compile_scars(scars)
        result = score.judge(CONTRACT, changed, pairs)
        self.assertEqual(result['verdict'], 'UNPROVEN')
        self.assertEqual(result['jobs_completed'], 39)
        self.assertIn('agent-os-10: test_bundle_sha256 does not match frozen hidden tests', result['gaps'])

    def test_cli_from_an_unrelated_directory_with_offline_fixture(self):
        code, empty = self.run_cli([])
        self.assertEqual((code, empty['verdict'], empty['jobs_completed']), (1, 'UNPROVEN', 0))
        code, published = self.run_cli()
        self.assertEqual((code, published['verdict'], published['jobs_completed']), (1, 'DOES_NOT_BEAT_STOCK', 40))
        code, paired = self.run_cli(make_run(jobs=LIVE_JOBS))
        self.assertEqual((code, paired['jobs_completed'], paired['gaps']), (0, 40, []))

    def test_planted_missing_object_fails_to_unproven(self):
        full = make_run(jobs=LIVE_JOBS)
        missing_base = LIVE_JOBS[10]['base']
        res = score.judge(
            CONTRACT,
            LIVE_JOBS,
            full,
            check_object=lambda repo, sha: sha != missing_base,
        )
        self.assertEqual(res['verdict'], 'UNPROVEN')
        self.assertTrue(any('missing or unreachable' in g for g in res['gaps']), res['gaps'])

        # Row-level unverified base object flag also fails closed.
        flagged = [{**full[0], 'base_object_verified': False}, *full[1:]]
        self.assertEqual(self.verdict(flagged, jobs=LIVE_JOBS), 'UNPROVEN')

    def test_planted_changed_test_bundle_fails_to_unproven(self):
        full = make_run()
        changed_ours = [{**full[0], 'test_bundle_sha256': 'f' * 64}, *full[1:]]
        res_one = score.judge(CONTRACT, JOBS, changed_ours)
        self.assertEqual(res_one['verdict'], 'UNPROVEN')
        self.assertTrue(any('test_bundle_sha256' in g for g in res_one['gaps']))

        # Even if both arms share a tampered test bundle hash, it does not match the frozen job hash.
        changed_both = [
            {**full[0], 'test_bundle_sha256': 'f' * 64},
            {**full[1], 'test_bundle_sha256': 'f' * 64},
            *full[2:],
        ]
        self.assertEqual(self.verdict(changed_both), 'UNPROVEN')

    def test_planted_mismatched_base_suite_or_checkout_fails_to_unproven(self):
        full = make_run()
        # Mismatched base_sha on one arm and on both arms against frozen job
        bad_base_one = [{**full[0], 'base_sha': 'e' * 40}, *full[1:]]
        bad_base_both = [{**full[0], 'base_sha': 'e' * 40}, {**full[1], 'base_sha': 'e' * 40}, *full[2:]]
        # Mismatched suite_id
        bad_suite = [{**full[0], 'suite_id': 'siso.eval-suite/1'}, *full[1:]]
        # Mismatched checkout_sha256 between arms
        bad_checkout = [{**full[0], 'checkout_sha256': 'd' * 64}, *full[1:]]
        # Missing attribution field
        missing_checkout = [{k: v for k, v in full[0].items() if k != 'checkout_sha256'}, *full[1:]]
        for label, broken in (
            ('bad_base_one', bad_base_one),
            ('bad_base_both', bad_base_both),
            ('bad_suite', bad_suite),
            ('bad_checkout', bad_checkout),
            ('missing_checkout', missing_checkout),
        ):
            with self.subTest(label=label):
                self.assertEqual(self.verdict(broken), 'UNPROVEN')

    def test_planted_duplicate_arm_and_79_rows_fail_to_unproven(self):
        full = make_run()
        # Exactly 79 rows -> 39 complete pairs -> UNPROVEN
        seventy_nine = full[:-1]
        self.assertEqual(len(seventy_nine), 79)
        res_79 = score.judge(CONTRACT, JOBS, seventy_nine)
        self.assertEqual(res_79['verdict'], 'UNPROVEN')
        self.assertEqual(res_79['measured_runs'], 79)
        self.assertEqual(res_79['jobs_completed'], 39)

        # Duplicate arm (81 rows) -> UNPROVEN
        dup_81 = full + full[:1]
        self.assertEqual(self.verdict(dup_81), 'UNPROVEN')

        # Duplicate arm with 80 rows total (replacing job-39 stock with duplicate job-00 ours) -> UNPROVEN
        dup_80 = full[:-1] + [full[0]]
        self.assertEqual(len(dup_80), 80)
        res_dup80 = score.judge(CONTRACT, JOBS, dup_80)
        self.assertEqual(res_dup80['verdict'], 'UNPROVEN')
        self.assertTrue(any('two results' in g for g in res_dup80['gaps']))

    def test_anything_missing_or_malformed_is_unproven(self):
        full = make_run()
        for broken in (
            [],
            [{**full[0], 'model': 'bigger'}, *full[1:]],
            [{**full[0], 'effort': 'high'}, *full[1:]],
            [{**full[0], 'cost': 0}, *full[1:]],
            [{**full[0], 'cost': float('nan')}, *full[1:]],
            [{**full[0], 'arm': 'other'}, *full[1:]],
            [{**full[0], 'job': 'job-99'}, *full[1:]],
            ['not-an-object', *full[1:]],
        ):
            self.assertEqual(self.verdict(broken), 'UNPROVEN')
        self.assertEqual(self.verdict(full, JOBS[:39]), 'UNPROVEN')
        self.assertEqual(self.verdict(full, [{**JOBS[0], 'base': 'main'}, *JOBS[1:]]), 'UNPROVEN')


class PublishedResult(unittest.TestCase):
    """The words in contract.json are only what the scorer says about the committed rows."""

    def test_contract_result_is_the_scorers_answer(self):
        answer = score.judge(CONTRACT, LIVE_JOBS, score.rows(score.HERE / CONTRACT['results_file']))
        self.assertEqual(CONTRACT['status'], 'measured')
        self.assertEqual(answer['gaps'], [])
        for key in ('verdict', 'cheaper_by', 'arms'):
            self.assertEqual(CONTRACT['result'][key], answer[key])
        self.assertEqual({(row['model'], row['effort']) for row in score.rows(score.HERE / CONTRACT['results_file'])},
                         {(CONTRACT['result']['model'], CONTRACT['result']['effort'])})

    def test_the_other_readings_are_worked_out_from_the_rows(self):
        rows = score.rows(score.HERE / CONTRACT['results_file'])
        cost = {arm: sum(row['cost'] for row in rows if row['arm'] == arm) for arm in CONTRACT['arms']}
        again = CONTRACT['result']['reruns'][0]
        self.assertEqual((again['job'], again['arm']), ('agency-os-04', 'stock'))
        kept = next(row['cost'] for row in rows if (row['job'], row['arm']) == (again['job'], again['arm']))
        # Both arms passed all 40, so the price gap is the cost gap.
        both = round(1 - cost['ours'] / (cost['stock'] + again['cost']), 4)
        first = round(1 - cost['ours'] / (cost['stock'] + again['cost'] - kept), 4)
        self.assertEqual([reading['cheaper_by'] for reading in CONTRACT['result']['other_readings']], [both, first])
        text = (score.HERE / 'README.md').read_text(encoding='utf-8')
        for gap in (CONTRACT['result']['cheaper_by'], both, first):
            self.assertIn(f'{-gap:.1%} more', ' '.join(text.split()))

    def test_a_results_file_that_is_not_a_name_is_no_run(self):
        with tempfile.TemporaryDirectory() as folder, unittest.mock.patch.object(score, 'HERE', Path(folder)), \
                unittest.mock.patch('builtins.print') as shown:
            (Path(folder) / 'contract.json').write_text(json.dumps({**CONTRACT, 'results_file': 7}), encoding='utf-8')
            (Path(folder) / CONTRACT['jobs_file']).write_text(''.join(json.dumps(job) + '\n' for job in LIVE_JOBS), encoding='utf-8')
            self.assertEqual(score.main([]), 1)
        answer = json.loads(shown.call_args.args[0])
        self.assertEqual((answer['verdict'], answer['status']), ('UNPROVEN', 'not_run'))

    def test_published_rows_hold_only_public_fields(self):
        for row in score.rows(score.HERE / CONTRACT['results_file']):
            self.assertEqual(set(row), score.ROW_KEYS)


if __name__ == '__main__':
    unittest.main()
