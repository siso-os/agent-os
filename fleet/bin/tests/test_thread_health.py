#!/usr/bin/env python3
"""thread_health: each thing it must flag, right at its limit, and everything it must refuse to guess."""
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import thread_health as th  # noqa: E402

NOW = '2026-01-01T12:00:00Z'


def thread(name='t1', **more):
    return {'threadId': name, 'status': 'running', 'updatedAt': '2026-01-01T11:59:00.000Z', 'usedTokens': 10, 'itemCount': 10,
            'pendingRequestCount': 0, 'delegatedFrom': None, 'settledAt': None, **more}


def lease(name, owner, *paths, **more):
    return {'id': name, 'owner': owner, 'repo': 'example-org/app', 'paths': list(paths), 'expires_at_iso': '2026-01-01T13:00:00Z', **more}


def run(threads=(), leases=()):
    return th.analyze({'now': NOW, 'threads': list(threads), 'leases': list(leases)})


def kinds(result):
    return [row['kind'] for row in result['findings']]


class Threads(unittest.TestCase):
    def test_size_is_flagged_only_past_the_limit_and_only_when_not_compacted(self):
        for more, want in (({'usedTokens': 350_000, 'itemCount': 4_000}, []), ({'usedTokens': 350_001}, ['uncompacted']),
                           ({'itemCount': 4_001}, ['uncompacted']),
                           ({'usedTokens': 900_000, 'compactedAt': '2026-01-01T11:59:30Z'}, []),
                           ({'usedTokens': 900_000, 'compactedAt': '2026-01-01T11:00:00Z'}, ['uncompacted']),
                           ({'usedTokens': 900_000, 'status': 'completed', 'settledAt': NOW}, [])):
            with self.subTest(more):
                self.assertEqual(kinds(run([thread(**more)])), want)
        nested = thread(tokenUsage={'usedTokens': 400_000})
        del nested['usedTokens']
        self.assertEqual(kinds(run([nested])), ['uncompacted'])

    def test_a_child_that_waits_or_went_silent_is_frozen(self):
        child = {'delegatedFrom': {'threadId': 'lead'}}
        for more, want in (({**child, 'pendingRequestCount': 1}, 1), ({**child, 'updatedAt': '2026-01-01T11:29:00Z'}, 1),
                           ({**child, 'updatedAt': '2026-01-01T11:30:00Z'}, 0), ({'updatedAt': '2026-01-01T01:00:00Z'}, 0),
                           ({**child, 'updatedAt': '2026-01-01T01:00:00Z', 'status': 'completed'}, 0), ({'pendingRequestCount': 1}, 0)):
            with self.subTest(more):
                self.assertEqual(kinds(run([thread(**more)])), ['frozen_child'] * want)

    def test_two_active_owners_of_one_domain(self):
        pair = [thread('a', standingOwnerOf=['Bedrock']), thread('b', standingOwnerOf=['bedrock'])]
        self.assertEqual(run(pair)['findings'][0]['threads'], ['a', 'b'])
        self.assertEqual(kinds(run([pair[0], {**pair[1], 'status': 'completed'}])), [])

    def test_what_was_not_reported_is_said(self):
        row = {'threadId': 'x', 'status': 'running', 'delegatedFrom': {'threadId': 'lead'}}
        self.assertEqual(run([row])['unmeasured'], [{'thread': 'x', 'missing': ['tokens', 'items', 'pending', 'silent']}])


class Leases(unittest.TestCase):
    def test_two_owners_on_one_path(self):
        a = lease('1', 'ann', 'src/**')
        self.assertEqual(kinds(run(leases=[a, lease('2', 'bob', 'src/a.py')])), ['lease_overlap'])
        for other in (lease('2', 'ann', 'src/a.py'), lease('2', 'bob', 'docs/**'), lease('2', 'bob', 'src/a.py', repo='example-org/site'),
                      lease('2', 'bob', 'src/a.py', expires_at_iso='2026-01-01T11:00:00Z')):
            with self.subTest(other):
                self.assertEqual(kinds(run(leases=[a, other])), [])


class Refusals(unittest.TestCase):
    def test_a_snapshot_it_cannot_trust_is_refused(self):
        for bad in ([], {}, {'now': NOW, 'threads': []}, {'now': 'soon', 'threads': [], 'leases': []}, {'now': '2026-01-01T00:00:00', 'threads': [], 'leases': []},
                    *({'now': NOW, 'threads': [row], 'leases': []} for row in (
                        {}, thread(status='odd'), thread(usedTokens='9'), thread(itemCount=-1), thread(pendingRequestCount=True), thread(updatedAt='x'))),
                    {'now': NOW, 'threads': [thread(), thread()], 'leases': []}, {'now': NOW, 'threads': [], 'leases': [{'id': '1'}]}):
            with self.subTest(bad), self.assertRaises(th.BadSnapshot):
                th.analyze(bad)

    def test_exit_codes(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 's.json'
            for text, want in ((json.dumps({'now': NOW, 'threads': [thread()], 'leases': []}), 0),
                               (json.dumps({'now': NOW, 'threads': [thread(itemCount=5000)], 'leases': []}), 1), ('{half', 2)):
                path.write_text(text)
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(th.main([str(path)]), want)

    def test_repo_alias_overlap_idle_duplicate_owner_and_null_used_tokens(self):
        snap = {
            'now': '2026-12-29T12:00:00Z',
            'threads': [
                {'threadId': 'o1', 'status': 'idle', 'usedTokens': None, 'tokenUsage': {'usedTokens': 400000}, 'itemCount': 10, 'standingOwnerOf': ['bedrock']},
                {'threadId': 'o2', 'status': 'idle', 'usedTokens': 100, 'itemCount': 10, 'standingOwnerOf': ['bedrock']},
            ],
            'leases': [
                {'id': 'l1', 'owner': 'a', 'repo': 'agent-os', 'paths': ['fleet/**'], 'expires_at_iso': '2026-12-29T13:00:00Z'},
                {'id': 'l2', 'owner': 'b', 'repo': 'siso-os/agent-os', 'paths': ['fleet/org.py'], 'expires_at_iso': '2026-12-29T13:00:00Z'},
            ],
        }
        kinds = {f['kind'] for f in th.analyze(snap)['findings']}
        self.assertEqual(kinds, {'uncompacted', 'duplicate_owner', 'lease_overlap'})


if __name__ == '__main__':
    unittest.main()
