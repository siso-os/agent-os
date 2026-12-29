"""Tests for bin/ci-yesterday.py. Run: python3 -m unittest discover -s bin/tests -p test_ci_yesterday.py"""
import contextlib, importlib.util, io, json, os, tempfile, unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

spec = importlib.util.spec_from_file_location('ci_yesterday', Path(__file__).resolve().parents[1] / 'ci-yesterday.py')
cy = importlib.util.module_from_spec(spec)
with mock.patch.dict(os.environ, SISO_OVERLAY=str(Path(__file__).resolve().parent / 'fixtures/overlay')):   # its own repos, not the fleet's
    spec.loader.exec_module(cy)
DAY = '2026-12-22'


def run(i, conclusion, start, end):
    at = lambda m: f'{DAY}T10:{m:02d}:00Z'
    r = {'id': i, 'name': 'ci', 'head_sha': str(i), 'event': 'pull_request', 'status': 'completed', 'conclusion': conclusion,
         'created_at': at(start), 'updated_at': at(end)}
    job = {'name': 'test', 'conclusion': conclusion, 'created_at': at(start), 'completed_at': at(end), 'runner_name': 'box-1',
           'steps': [{'name': 'npm test', 'conclusion': 'success', 'started_at': at(start + 2), 'completed_at': at(end)}]}
    return r, [job]


class Day(unittest.TestCase):
    def setUp(self):
        self.ci, two = cy.tool('ci-profile'), [run(1, 'success', 0, 32), run(2, 'cancelled', 0, 12)]
        self.asked = []

        def fetch(repo, days, sample):
            self.asked.append((repo, days))
            if repo.endswith('hosts'):
                raise RuntimeError('HTTP 502')
            return [r for r, _ in two], {r['id']: j for r, j in two}, 0, {'capped': []}
        self.ci.fetch = fetch
        self.ci.gh = lambda *a: '[{"number": 7, "title": "tests: half the time"}]'
        self.ship = SimpleNamespace(measure=lambda repo, ci, days: {days[0]: {'landed': 3, 'ready_mins': [4.0, 9.0, 60.0]}})

    def test_hours_waste_wait_and_landings_come_from_the_two_counters(self):
        got = cy.one('example-org/app', DAY, self.ci, self.ship)
        self.assertEqual(self.asked, [('example-org/app', [DAY])])
        self.assertEqual((got['runner_h'], got['thrown_away'], got['wait_min'], got['landed'], got['ready_min']), (0.7, .25, 2.0, 3, 9.0))

    def test_a_repo_that_cannot_be_read_says_why_and_the_rest_is_kept(self):
        with tempfile.TemporaryDirectory() as d:
            real, cy.BOX, cy.OUT, cy.tool = (cy.BOX, cy.OUT, cy.tool), Path(d) / 'none', Path(d), lambda n: self.ci if n == 'ci-profile' else self.ship
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(cy.main([]), 0)
                    self.assertEqual(cy.main(['2020-01-01']), 0)
            finally:
                cy.BOX, cy.OUT, cy.tool = real
            newest = json.loads((Path(d) / 'newest.json').read_text())
            self.assertEqual(newest['repos']['example-org/siso-hosts'], {'error': 'RuntimeError: HTTP 502'})
            self.assertEqual(newest['repos']['example-org/app']['runs'], 2)
            self.assertEqual(newest['dearest'], [{'check': 'test', 'repo': cy.BEDROCK, 'machine_s': 2400, 'on_it': []}])
            self.assertNotEqual(newest['day'], '2020-01-01')   # a day asked for by hand never replaces the newest
            self.assertTrue((Path(d) / '2020-01-01.json').exists())

    def test_the_ten_dearest_come_from_both_repos_with_the_pull_request_that_names_each(self):
        at = lambda day: int(cy.D.fromisoformat(f'{day}T23:59:59+00:00').timestamp())
        lines = [json.dumps({'at': at(DAY), 'parts': {'gates': 30, 'knip': 5}}), json.dumps({'at': at(DAY), 'seconds': 9}),
                 json.dumps({'at': at(DAY), 'parts': {'gates': 12}}), json.dumps({'at': at(DAY) + 1, 'parts': {'gates': 900}})]
        acme = cy.on_the_box(lines, DAY)
        self.assertEqual(acme, {'gates': 42, 'knip': 5}, 'one day, summed')
        many = {f'x{i}': i for i in range(6, 16)}
        got = cy.dearest({cy.BOX_REPO: acme, cy.BEDROCK: many}, {cy.BOX_REPO: [(3, 'gates-T3 is new'), (4, 'Gates: one program')], cy.BEDROCK: [(5, 'gates'), (6, 'x15')]})
        self.assertEqual([r['machine_s'] for r in got], [42, *range(15, 6, -1)])
        self.assertEqual([r['on_it'] for r in got[:3]], [[4], [6], []])


class Overlay(unittest.TestCase):
    def _load(self, overlay):
        sp = importlib.util.spec_from_file_location('ci_yesterday_overlay', Path(__file__).resolve().parents[1] / 'ci-yesterday.py')
        mod = importlib.util.module_from_spec(sp)
        with mock.patch.dict(os.environ, SISO_OVERLAY=str(overlay)):
            sp.loader.exec_module(mod)
        return mod

    def test_overlay_absent_preserves_neutral_defaults(self):
        mod = self._load('0')
        self.assertEqual(mod.BEDROCK, 'siso-os/siso-ecosystem')
        self.assertIsNone(mod.BOX_REPO)
        self.assertEqual(mod.HOSTS_REPO, 'example-org/siso-hosts')
        self.assertEqual(mod.REPOS, ['siso-os/siso-ecosystem', 'example-org/siso-hosts'])

    def test_overlay_overrides_repos_and_hosts_repo(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = {'repos': ['acme-test/app', 'acme-test/app-v3'], 'box_repo': 'acme-test/app-v3', 'hosts_repo': 'acme-test/hosts'}
            (Path(d) / 'bin-ci-yesterday.json').write_text(json.dumps(cfg), encoding='utf-8')
            mod = self._load(d)
        self.assertEqual(mod.BOX_REPO, 'acme-test/app-v3')
        self.assertEqual(mod.HOSTS_REPO, 'acme-test/hosts')
        self.assertEqual(mod.REPOS, ['acme-test/app', 'acme-test/app-v3', 'siso-os/siso-ecosystem', 'acme-test/hosts'])
        self.assertNotIn('example-org/siso-hosts', mod.REPOS)

    def test_overlay_hosts_repo_inside_repos_or_disabled(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / 'bin-ci-yesterday.json').write_text(
                json.dumps({'repos': ['acme-test/app', 'acme-test/siso-hosts']}), encoding='utf-8')
            mod = self._load(d)
        self.assertEqual(mod.HOSTS_REPO, 'acme-test/siso-hosts')
        self.assertEqual(mod.REPOS, ['acme-test/app', 'acme-test/siso-hosts', 'siso-os/siso-ecosystem'])
        self.assertNotIn('example-org/siso-hosts', mod.REPOS)

        with tempfile.TemporaryDirectory() as d:
            (Path(d) / 'bin-ci-yesterday.json').write_text(
                json.dumps({'repos': ['acme-test/app'], 'hosts_repo': None}), encoding='utf-8')
            mod = self._load(d)
        self.assertIsNone(mod.HOSTS_REPO)
        self.assertEqual(mod.REPOS, ['acme-test/app', 'siso-os/siso-ecosystem'])


if __name__ == '__main__':
    unittest.main()
