#!/usr/bin/env python3
"""The org registry: one owner for everything, or it says no. Its answer is compared with counting owners path by path."""
import contextlib
import copy
import io
import json
from pathlib import Path
import random
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import org  # noqa: E402

EXAMPLE = json.loads(org.EXAMPLE.read_text())


def owner(name, *claims, domain=None):
    return {'id': name, 'domains': [domain or name], 'host': 'h', 'claims': [
        {'repo': 'example-org/app', 'path': path, **({'except': cuts} if cuts else {})} for path, cuts in claims]}


def org_of(*owners):
    return {'schema': 'siso.fleet-org/1', 'hosts': ['h'], 'domains': [d for o in owners for d in o['domains']],
            'repos': ['example-org/app'], 'owners': list(owners)}


class Check(unittest.TestCase):
    def broken(self, change, why):
        row = copy.deepcopy(EXAMPLE)
        change(row)
        self.assertIn(why, ' | '.join(org.problems(row)))

    def test_the_example_is_sound_and_has_the_six_slots(self):
        self.assertEqual(org.problems(EXAMPLE), [])
        self.assertEqual([o['id'] for o in EXAMPLE['owners']], ['chief-architect', 'bedrock-owner', 'agency-os-owner',
                                                              'agent-os-library-owner', 'client-a-owner', 'client-b-owner'])

    def test_everything_that_must_fail(self):
        app = {'repo': 'example-org/agency-os', 'path': 'src/**'}
        for why, change in (
                ('has no owner', lambda o: o['repos'].append('example-org/new')),
                ('bedrock-owner and agency-os-owner both claim example-org/agency-os src', lambda o: o['owners'][1]['claims'].append(app)),
                ('example-org/agent-os docs/decisions has no owner', lambda o: o['owners'][0]['claims'].pop()),
                ('both claim example-org/agent-os docs/decisions', lambda o: o['owners'][3]['claims'][0].pop('except')),
                ('two standing owners', lambda o: o['owners'][1]['domains'].append('agency-os')),
                ('domain spare has no owner', lambda o: o['domains'].append('spare')),
                ('not in domains', lambda o: o['owners'][1]['domains'].append('other')),
                ('not in hosts', lambda o: o['owners'][1].update(host='elsewhere')),
                ('not in repos', lambda o: o['owners'][1]['claims'].append({'repo': 'example-org/gone', 'path': '**'})),
                ('listed twice', lambda o: o['owners'][1].update(id='chief-architect')),
                ('names something twice', lambda o: o['repos'].append('Example-Org/Bedrock')),
                ('unknown field', lambda o: o.update(extra=1)), ('has no host', lambda o: o['owners'][0].pop('host')),
                ('must be array', lambda o: o.update(owners={})), ('is empty', lambda o: o.update(owners=[]))):
            with self.subTest(why):
                self.broken(change, why)
        for path in ('src/*.py', '/src', '../src', 'a/../b', './a', 'a//b', '', 'a/'):
            with self.subTest(path):
                self.broken(lambda o: o['owners'][1]['claims'].append({'repo': 'example-org/bedrock', 'path': path}), 'does not fit')
        self.assertEqual(org.problems([]), ['org must be object'])

    def test_it_agrees_with_counting_the_owners_of_every_path(self):
        """400 random registries. Sound must mean one owner for each path, and every error must be a real one."""
        spots = ['a', 'b', 'a/x', 'a/y', 'b/x', 'a/x/1']
        every = [(), *map(org.parts, spots), *(org.parts(s) + ('zz',) for s in spots), ('zz',)]
        rng, sound = random.Random(7), 0
        for _ in range(400):
            owners = []
            for i in range(rng.randint(1, 3)):
                path = '**' if i == 0 else rng.choice(spots)
                inside = [s for s in spots if path == '**' or s.startswith(path + '/')]
                owners.append(owner(f'o{i}', (path, rng.sample(inside, min(len(inside), rng.randint(0, 2))))))
            row = org_of(*owners)
            claims = org.claims_of(row)
            one_each = all(sum(org.covers(c, path) for c in claims) == 1 for path in every)
            self.assertEqual(org.problems(row) == [], one_each, row)
            sound += one_each
        self.assertGreater(sound, 20)
        self.assertLess(sound, 380)


class Who(unittest.TestCase):
    def test_repo_path_and_short_name(self):
        for asked, want in (('example-org/agent-os', 'agent-os-library-owner'), ('agent-os', 'agent-os-library-owner'),
                            ('Agent-OS/docs/decisions/x.md', 'chief-architect'), ('agent-os/docs/x.md', 'agent-os-library-owner'),
                            ('agent-os/docs/decisions-old', 'agent-os-library-owner'), ('example-org/bedrock/', 'bedrock-owner')):
            with self.subTest(asked):
                self.assertEqual(org.who(EXAMPLE, asked)['owner'], want)
        self.assertEqual(org.who(EXAMPLE, 'agent-os')['held_by_others'], [{'path': 'docs/decisions/**', 'owner': 'chief-architect'}])

    def test_no_answer_is_better_than_a_guess(self):
        for asked in ('nope', 'agent', 'agent-os/../bedrock', '', 'bedrock//x'):
            with self.subTest(asked), self.assertRaises(ValueError):
                org.who(EXAMPLE, asked)
        two = {**EXAMPLE, 'repos': EXAMPLE['repos'] + ['other-org/bedrock']}
        with self.assertRaises(ValueError):
            org.who(two, 'bedrock')
        with tempfile.TemporaryDirectory() as folder:
            bad = Path(folder) / 'org.json'
            bad.write_text(json.dumps({**EXAMPLE, 'repos': EXAMPLE['repos'] + ['example-org/new']}))
            for args, want in ((['--org', str(bad), 'who', 'bedrock'], 1), (['--org', str(bad), 'roster'], 1), (['--org', str(bad), 'check'], 1),
                               (['--org', folder + '/none', 'check'], 2), (['--org', str(org.EXAMPLE), '--json', 'who', 'bedrock'], 0)):
                with self.subTest(args), contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(org.main(args), want)
                    if want == 1 and args[2] != 'check':
                        self.assertEqual(out.getvalue(), '')

    def test_newline_self_cancel_and_wildcards_are_refused(self):
        bad_nl = {**EXAMPLE, 'hosts': EXAMPLE['hosts'] + ['build-host\n']}
        self.assertTrue(org.problems(bad_nl))
        bad_repo = {**EXAMPLE, 'repos': EXAMPLE['repos'] + ['../..']}
        self.assertTrue(org.problems(bad_repo))
        with self.assertRaises(ValueError):
            org.who(EXAMPLE, 'agent-os/**/docs/x.md')


if __name__ == '__main__':
    unittest.main()
