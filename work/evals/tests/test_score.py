import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import score  # noqa: E402

CONTRACT = json.loads((score.HERE / 'contract.json').read_text())
JOBS = [{'id': f'job-{n:02}', 'repo': 'example/app', 'base': 'a' * 40, 'task': 'fix it', 'hidden_tests_sha256': 'b' * 64}
        for n in range(CONTRACT['jobs'])]


def run(ours=8.0, stock=10.0, ours_fail=0, stock_fail=0):
    return [{'job': job['id'], 'arm': arm, 'model': 'm', 'effort': 'medium', 'cost': cost, 'passed': at >= fail}
            for at, job in enumerate(JOBS) for arm, cost, fail in (('ours', ours, ours_fail), ('stock', stock, stock_fail))]


class Score(unittest.TestCase):
    def verdict(self, results, jobs=JOBS):
        return score.judge(CONTRACT, jobs, results)['verdict']

    def test_the_contract_is_the_one_we_agreed(self):
        self.assertEqual((CONTRACT['jobs'], CONTRACT['min_improvement'], set(CONTRACT['arms'])), (40, 0.20, {'ours', 'stock'}))

    def test_exactly_20_percent_cheaper_wins_and_less_does_not(self):
        self.assertEqual(self.verdict(run(8.0)), 'BEATS_STOCK')
        self.assertEqual(self.verdict(run(8.1)), 'DOES_NOT_BEAT_STOCK')

    def test_cheap_failures_do_not_win(self):
        self.assertEqual(self.verdict(run(ours=1.0, ours_fail=1)), 'DOES_NOT_BEAT_STOCK')

    def test_failed_jobs_still_cost(self):
        answer = score.judge(CONTRACT, JOBS, run(stock_fail=20))
        self.assertEqual(answer['arms']['stock']['cost_per_passed_job'], 20.0)

    def test_an_arm_that_passes_nothing_has_no_price(self):
        self.assertEqual(self.verdict(run(ours_fail=40)), 'DOES_NOT_BEAT_STOCK')
        self.assertEqual(self.verdict(run(stock_fail=40)), 'UNPROVEN')

    def test_anything_missing_is_unproven(self):
        full = run()
        for broken in ([], full[:-1], full + full[:1], [{**full[0], 'model': 'bigger'}, *full[1:]],
                       [{**full[0], 'cost': 0}, *full[1:]], [{**full[0], 'arm': 'other'}, *full[1:]],
                       [{**full[0], 'job': 'job-99'}, *full[1:]]):
            self.assertEqual(self.verdict(broken), 'UNPROVEN')
        self.assertEqual(self.verdict(full, JOBS[:39]), 'UNPROVEN')
        self.assertEqual(self.verdict(full, [{**JOBS[0], 'base': 'main'}, *JOBS[1:]]), 'UNPROVEN')


if __name__ == '__main__':
    unittest.main()
