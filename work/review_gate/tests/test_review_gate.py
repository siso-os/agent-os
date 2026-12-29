#!/usr/bin/env python3
"""The review gate against real git repos: every way a review can be worth nothing is refused."""
import contextlib
import io
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import gate  # noqa: E402

NOW = datetime(2026, 1, 2, tzinfo=timezone.utc)


class Families(unittest.TestCase):
    def test_who_made_it(self):
        for model, maker in (('claude-opus-5-6', 'anthropic'), ('opus[1m]', 'anthropic'), ('Claude Opus 5.6', 'anthropic'),
                             ('gpt-6.3-astra', 'openai'), ('codex', 'openai'), ('gemini-4-neon', 'google'),
                             ('claude-gpt-5-6-terra', 'openai'), ('gpt-gemini', None), ('inherit', None), ('solar', None),
                             ('', None), (None, None), (7, None)):
            with self.subTest(model):
                self.assertEqual(gate.family(model), maker)


def receipt(head, **changes):
    row = {'schema': gate.SCHEMA, 'head_sha': head, 'builder_model': 'claude-opus-5-6', 'reviewer_model': 'gemini-4-neon',
           'verdict': 'accept', 'open_findings': 0, 'reviewed_at': '2026-01-01T12:00:00Z', **changes}
    return {k: v for k, v in row.items() if v != 'GONE'}


class Receipts(unittest.TestCase):
    TREE = {'head': 'b' * 40, 'dirty': 0, 'commits': 1, 'coauthors': ['Claude Opus 5.6']}

    def judge(self, **changes):
        return ' | '.join(gate.problems(receipt('b' * 40, **changes), self.TREE, NOW))

    def test_another_family_is_accepted(self):
        for reviewer in ('gemini-4-neon', 'gpt-6.3-astra'):
            self.assertEqual(self.judge(reviewer_model=reviewer), '')

    def test_every_worthless_receipt_is_refused_for_its_own_reason(self):
        for why, changes in (
                ('reviewed its own work', {'reviewer_model': 'claude-sonnet-5-6'}), ("reviewer's model", {'reviewer_model': 'inherit'}),
                ("builder's model", {'builder_model': None}), ('name anthropic as an author', {'builder_model': 'gemini-4-neon', 'reviewer_model': 'opus'}),
                ('HEAD is', {'head_sha': 'a' * 40}), ('full lowercase', {'head_sha': 'abc'}), ('verdict', {'verdict': 'reject'}),
                ('open_findings', {'open_findings': 2}), ('open_findings', {'open_findings': False}), ('hours old', {'reviewed_at': '2025-12-31T23:59:59Z'}),
                ('future', {'reviewed_at': '2026-01-02T01:00:00Z'}), ('not a UTC time', {'reviewed_at': 'today'}),
                ('has no verdict', {'verdict': 'GONE'}), ('unknown field', {'note': 'x'}), ('not a siso.review-receipt/1', {'schema': 'other/1'})):
            with self.subTest(changes):
                self.assertIn(why, self.judge(**changes))
        self.assertIn('not a siso.review-receipt/1', gate.problems([], self.TREE, NOW)[0])


class Gate(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.top = Path(folder.name)
        self.repo = self.top / 'repo'
        self.repo.mkdir()
        self.git('init', '-q', '-b', 'main')
        self.commit('first')
        self.git('switch', '-q', '-c', 'work')
        self.commit('change\n\nCo-Authored-By: Claude Opus 5.6 <noreply@example.com>')

    def git(self, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
        return subprocess.run(['git', '-c', 'user.name=dev', '-c', 'user.email=dev@example.com', '-c', 'commit.gpgsign=false', *args],
                              cwd=self.repo, env=env, check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, message):
        (self.repo / 'file').write_text(message)
        self.git('add', 'file')
        self.git('commit', '-q', '-m', message)

    def judge(self, base='main', text=None, **changes):
        path, out = self.top / 'receipt.json', io.StringIO()
        path.write_text(json.dumps(receipt(self.git('rev-parse', 'HEAD'), **changes)) if text is None else text)
        with contextlib.redirect_stdout(out):
            code = gate.main([str(path), '--repo', str(self.repo), '--base', base], now=NOW)
        answer = json.loads(out.getvalue())
        self.assertEqual(answer['accepted'], code == 0)
        return ' | '.join(answer['problems'])

    def test_the_whole_command_accepts_refuses_and_reads_the_commits_authors(self):
        self.assertEqual(self.judge(), '')
        self.assertIn('name anthropic as an author', self.judge(builder_model='gemini-4-neon', reviewer_model='claude-opus-5-6'))
        self.assertIn('could not check', self.judge(text='{half'))

    def test_a_commit_after_the_review_and_a_dirty_tree_are_refused(self):
        reviewed = self.git('rev-parse', 'HEAD')
        (self.repo / 'new').write_text('x')
        self.assertIn('1 changed or untracked', self.judge())
        (self.repo / 'new').unlink()
        (self.repo / 'file').write_text('edited')
        self.assertIn('1 changed or untracked', self.judge())
        self.commit('after the review')
        self.assertIn('HEAD is', self.judge(head_sha=reviewed))

    def test_an_unknown_base_or_no_repo_or_no_change_is_refused(self):
        self.assertIn('could not check', self.judge(base='nowhere'))
        with self.assertRaises(ValueError):
            gate.worktree(self.repo, '--all')
        self.assertIn('nothing to accept', self.judge(base='work'))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(gate.main(['missing.json', '--repo', str(self.top)], now=NOW), 1)

    def test_multi_family_coauthor_and_modern_model_names_and_iso8601(self):
        self.assertEqual(gate.family('o3-mini'), 'openai')
        self.assertEqual(gate.family('gemini-helium'), 'google')
        self.assertEqual(gate.author_families('Claude Opus + Gemini Neon <ai@example.com>'), {'anthropic', 'google'})
        iso_ms = NOW.strftime('%Y-%m-%dT%H:%M:%S.123Z')
        self.assertEqual(self.judge(reviewer_model='o3-mini', reviewed_at=iso_ms), '')


if __name__ == '__main__':
    unittest.main()
