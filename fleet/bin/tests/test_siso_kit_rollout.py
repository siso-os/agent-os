"""Workflow rollout across two unrelated, locally served Git histories."""
import importlib.machinery
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

loader = importlib.machinery.SourceFileLoader('siso_kit_rollout', str(Path(__file__).resolve().parents[1] / 'siso-kit-rollout'))
kr = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(kr)

SOURCE = 'siso-os/siso-ecosystem'
TARGET = 'siso-os/bedrock'
CONSUMER = 'test/canary'
WORKFLOW = '.github/workflows/basics.yml'


def git(where, *args):
    return kr.run('git', '-c', 'user.name=test', '-c', 'user.email=test@example.com', *args, cwd=where).strip()


class ProviderRelease(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.hub = root / 'hub'
        self.enterContext(mock.patch.object(kr, 'WORK', root / 'work'))
        # Use the production URL construction, clone, fetch, and push code without reaching GitHub.
        self.enterContext(mock.patch.dict(os.environ, {
            'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull,
            'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': f'url.{self.hub.as_uri()}/.insteadOf',
            'GIT_CONFIG_VALUE_0': 'https://github.com/', 'GIT_ALLOW_PROTOCOL': 'file',
        }))
        self.world = kr.World(SOURCE)
        self.old = self.release(SOURCE, 'v3.4.0')
        self.latest = self.release(SOURCE, 'v3.4.1')
        self.new = self.release(TARGET, 'v1.0.0')
        self.world.clone(self.world.engine, self.world.engine_url)
        self.config = {'repo': CONSUMER, 'required': ['verify'], 'engine': TARGET,
                       'engine_migration': {'from': {'engine': SOURCE, 'sha': self.old, 'tag': 'v3.4.0'},
                                            'to': {'sha': self.new, 'tag': 'v1.0.0'}}}
        self.consumer = self.hub / (CONSUMER + '.git')
        self.checkout = kr.WORK / CONSUMER.replace('/', '__')
        self.calls(f'{SOURCE}/{WORKFLOW}@{self.old} # v3.4.0')

    def release(self, provider, tag):
        repo = self.hub / (provider + '.git')
        (repo / WORKFLOW).parent.mkdir(parents=True, exist_ok=True)
        git(repo, 'init', '-q', '-b', 'main')
        (repo / WORKFLOW).write_text(f'name: {provider} {tag}\non: workflow_call\n')
        git(repo, 'add', '.')
        git(repo, 'commit', '-qm', tag)
        git(repo, 'tag', tag)
        return git(repo, 'rev-parse', 'HEAD')

    def calls(self, *uses):
        (self.consumer / WORKFLOW).parent.mkdir(parents=True, exist_ok=True)
        git(self.consumer, 'init', '-q', '-b', 'main')
        text = 'jobs:\n' + ''.join(f'  job{i}:\n    uses: {call}\n' for i, call in enumerate(uses))
        (self.consumer / WORKFLOW).write_text(text)
        git(self.consumer, 'add', '.')
        git(self.consumer, 'commit', '-qm', 'consumer')
        return text

    def advance(self, conf):
        row = {'step': 'todo'}
        with mock.patch.object(self.world, 'open', return_value=17) as opened:
            kr.advance(self.world, {'sha': self.latest, 'tag': 'v3.4.1'}, conf, row)
        return row, opened

    def test_default_provider_keeps_its_own_release_order(self):
        self.assertEqual(self.world.name, SOURCE)
        row, opened = self.advance({'repo': CONSUMER, 'required': ['verify']})
        self.assertEqual(row['step'], 'waiting')
        self.assertEqual(opened.call_args.args[1], 'v3.4.1')
        self.assertIn(f'{SOURCE}/{WORKFLOW}@{self.latest} # v3.4.1', (self.checkout / WORKFLOW).read_text())
        self.assertEqual(self.world.repin(self.checkout, self.old), {'ok': True, 'reason': 'UP_TO_DATE'})

    def test_mapped_release_uses_separate_histories_and_records_both_full_pins(self):
        unrelated = f'other/tools/{WORKFLOW}@{self.old}'
        original = self.calls(f'{SOURCE}/{WORKFLOW}@{self.old} # v3.4.0', unrelated)
        with self.assertRaises(kr.Failed):
            git(self.world.engine, 'cat-file', '-e', self.new)
        row, opened = self.advance(self.config)
        self.assertEqual(row['step'], 'waiting')
        self.assertEqual(opened.call_args.args[1], 'v1.0.0')
        self.assertEqual(row['rollback'], [{'file': WORKFLOW, 'workflow': WORKFLOW,
                                            'old_provider': SOURCE, 'old_sha': self.old,
                                            'new_provider': TARGET, 'new_sha': self.new}])
        self.assertEqual(opened.call_args.args[2]['rollback'], row['rollback'])
        expected = original.replace(f'{SOURCE}/{WORKFLOW}@{self.old} # v3.4.0', f'{TARGET}/{WORKFLOW}@{self.new} # v1.0.0')
        self.assertEqual(git(self.consumer, 'show', f"{row['branch']}:{WORKFLOW}"), expected.strip())
        self.assertEqual(git(self.checkout, 'status', '--porcelain'), '')
        git(self.consumer, 'merge', '--ff-only', row['branch'])
        again, opened = self.advance(self.config)
        self.assertEqual(again['step'], 'done')
        opened.assert_not_called()

    def assert_refused(self, conf):
        with mock.patch.object(self.world, 'push') as push:
            row, opened = self.advance(conf)
        self.assertEqual(row['step'], 'held', row)
        push.assert_not_called()
        opened.assert_not_called()
        if self.checkout.exists():
            self.assertEqual(git(self.checkout, 'status', '--porcelain'), '')
            self.assertEqual(git(self.checkout, 'rev-parse', 'HEAD'), git(self.consumer, 'rev-parse', 'HEAD'))

    def test_unmapped_and_mismatched_releases_fail_before_any_write(self):
        migration = self.config['engine_migration']
        self.assert_refused({k: v for k, v in self.config.items() if k != 'engine_migration'})
        for side, change in [('from', {'engine': TARGET}), ('from', {'sha': self.latest}),
                             ('from', {'tag': 'v3.4.1'}), ('to', {'sha': self.latest}),
                             ('to', {'sha': self.new[:7]}), ('to', {'tag': 'v9.9.9'})]:
            with self.subTest(side=side, change=change):
                bad = {**migration, side: {**migration[side], **change}}
                self.assert_refused({**self.config, 'engine_migration': bad})

    def test_one_unmapped_workflow_or_a_missing_target_blocks_the_entire_migration(self):
        for other in [f'{SOURCE}/{WORKFLOW}@{self.latest}', f'{SOURCE}/{WORKFLOW}@main',
                      f'{SOURCE}/.github/workflows/absent.yml@{self.old}']:
            with self.subTest(other=other):
                self.calls(f'{SOURCE}/{WORKFLOW}@{self.old}', other)
                self.assert_refused(self.config)

    def test_a_target_tag_off_its_own_main_is_refused(self):
        git(self.hub / (TARGET + '.git'), 'checkout', '-qb', 'side')
        side = self.release(TARGET, 'v1.0.1')
        self.config['engine_migration']['to'] = {'tag': 'v1.0.1', 'sha': side}
        self.assert_refused(self.config)

    def test_a_completed_migration_keeps_rollback_and_does_not_certify_the_default_provider(self):
        state = kr.WORK / 'state'
        config = kr.WORK / 'config.json'
        config.write_text(json.dumps({'engine': SOURCE, 'repos': [self.config]}))
        self.enterContext(mock.patch.object(kr, 'CONFIG', config))
        self.enterContext(mock.patch.object(kr, 'STATE', state))
        self.enterContext(mock.patch.object(kr, 'World', return_value=self.world))
        queue = self.enterContext(mock.patch.object(kr, 'Beside'))
        queue.return_value.__enter__.return_value.state = {'error': ''}
        for name, result in {
            'latest': ('v3.4.1', self.latest), 'prepare': kr.now(), 'open': 17,
            'pull': {'state': 'MERGED', 'merge': 'merged'},
            'commit': [{'name': 'verify', 'conclusion': 'SUCCESS', 'status': 'COMPLETED', 'startedAt': '1'}],
            'modules': None, 'due': {'due': False}, 'hold': None,
        }.items():
            self.enterContext(mock.patch.object(self.world, name, return_value=result))
        with mock.patch('builtins.print'):
            self.assertEqual(kr.do_tick(), 0)
        event = json.loads((state / 'history.jsonl').read_text())
        self.assertEqual((event['step'], event['engine'], event['tag']), ('done', TARGET, 'v1.0.0'))
        self.assertEqual(event['rollback'][0]['old_sha'], self.old)
        self.assertEqual(event['rollback'][0]['new_sha'], self.new)
        with mock.patch.object(kr.pins, 'tick', return_value=[]) as pins:
            kr.rest(self.world, {'engine': SOURCE, 'repos': [], 'pins': [{'repo': 'test/client'}]},
                    {'repos': {}}, lambda s: None)
        self.assertEqual(pins.call_args.args[3], [])


class HeldConsumers(unittest.TestCase):
    def test_findings_are_reported_to_the_owner_and_block_automatic_merge(self):
        world = mock.Mock()
        world.deliver.return_value = {"ok": True, "branch": "upgrade", "findings": 1,
                                      "first": [{"rule": "check", "file": "app.py", "message": "missing.", "fix": "add it"}]}
        for merge, step in [(True, "held"), (False, "owner")]:
            row = {"step": "todo"}
            kr.advance(world, {"sha": "a" * 40, "tag": "v1.0.0"},
                       {"repo": CONSUMER, "required": ["verify"], "merge": merge}, row)
            self.assertEqual(row["step"], step)
            self.assertIn("check in app.py: missing. Fix: add it", row["why"])
        world.open.assert_called_once()
        world.land.assert_not_called()


    def test_live_archive_check_is_batched_and_does_not_trust_an_incomplete_answer(self):
        config = {'repos': [{'repo': 'test/retired'}, {'repo': 'test/active'}, {'repo': 'test/held', 'hold': 'pause'}]}
        reply = {'data': {'r0': {'isArchived': False}, 'r1': {'isArchived': True}}}
        known = {}
        with mock.patch.object(kr, 'run', return_value=json.dumps(reply)) as query:
            for _ in range(2):
                conf = kr.rollout_settings(config, known, kr.archive_status)
                plan = list(kr.turns(conf, {'repos': {}, 'stopped': ''}))
                self.assertEqual([r['repo'] for r, _ in plan], ['test/active'])
            query.assert_called_once()
            self.assertNotIn('held', query.call_args.args[-1])
        with mock.patch.object(kr, 'run', return_value='{"data":{"r0":null}}'), self.assertRaises(kr.Failed):
            kr.archive_status(['test/retired'])

    def test_held_and_archived_repos_have_no_turn_even_during_release_replacement(self):
        settings = [{'repo': 'test/held', 'hold': 'pause'}, {'repo': 'test/old', 'archived': True}]
        conf = {'engine': SOURCE, 'repos': [{**r, 'required': ['verify'], 'parts': [['unused']]} for r in settings],
                'pins': settings}
        state = {'repos': {}, 'stopped': ''}
        self.assertEqual(list(kr.turns(conf, state)), [])
        self.assertEqual(state['repos'], {})
        state['repos'] = {r['repo']: {'step': 'owner', 'pr': 1, 'head': 'h'} for r in settings}
        world = mock.Mock()
        world.latest.return_value = ('v3.4.1', 'a' * 40)
        world.due.return_value = {'due': False}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(kr, 'STATE', Path(tmp)), mock.patch.object(kr, 'run') as run:
            next_state = kr.tick(world, conf, state)
        self.assertEqual(next_state['repos'], {})
        for method in (world.pull, world.replace, world.deliver, world.modules, world.parts, world.push, world.land, run):
            method.assert_not_called()

    def test_a_repo_put_on_hold_after_it_stopped_a_release_lets_the_others_go_on(self):
        rows = lambda: {'repos': {'test/a': {'step': 'held', 'why': 'no lock'}, 'test/b': {'step': 'held', 'why': 'no lock'}, 'test/c': {'step': 'todo', 'why': '', 'at': {}}},
                        'tag': 'v3.42.1', 'stopped': 'v3.42.1 stopped: test/a: no lock; test/b: no lock'}
        conf = lambda *held: {'repos': [{'repo': r, 'required': ['x'], **({'hold': 'on purpose'} if r in held else {})} for r in ('test/a', 'test/b', 'test/c')]}
        for held, goes in (((), []), (('test/a', 'test/b'), ['test/c']), (('test/a',), ['test/c'])):
            state = rows()
            kr.let_go(mock.Mock(), conf(*held), state, [])
            self.assertEqual([r['repo'] for r, row in kr.turns(conf(*held), state) if row['step'] == 'todo'], goes, held)
            self.assertEqual(bool(state['stopped']), not held)
        state = rows()
        state['repos']['test/a'] = {'step': 'landed', 'merge': 'm', 'why': ''}
        kr.let_go(mock.Mock(), conf('test/a'), state, [])
        self.assertIn('test/a', state['repos'], 'one whose upgrade is on main is still watched')


class SharedWorkflows(unittest.TestCase):
    """A repo that only calls the engine's workflows, with real git on both sides."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.world, self.where = kr.World('e/e'), Path(tmp.name) / 'repo'
        self.world.engine = Path(tmp.name) / 'engine'
        for d in (self.world.engine, self.where):
            (d / '.github/workflows').mkdir(parents=True)
            self.git(d, 'init', '-q')
        self.shas = []
        for tag in ('v3.2.2', 'v3.2.3', 'v3.2.4'):
            self.git(self.world.engine, 'commit', '-q', '--allow-empty', '-m', tag)
            self.git(self.world.engine, 'tag', tag)
            self.shas.append(self.git(self.world.engine, 'rev-parse', 'HEAD').strip())

    def git(self, d, *args):
        return kr.run('git', '-c', 'user.name=t', '-c', 'user.email=t@localhost.invalid', '-c', 'commit.gpgsign=false', *args, cwd=d)

    def test_repin_updates_sibling_with_ref_under_rewritten_workflow_call_only(self):
        old, release, ahead = self.shas
        yml = (
            "jobs:\n"
            f"  wiring:\n"
            f"    uses: e/e/.github/workflows/ci-fast.yml@{old} # v3.2.2\n"
            "    with:\n"
            "      runs-on: ubuntu-24.04\n"
            f"      ref: {old} # v3.2.2\n"
            f"  other:\n"
            f"    uses: someone/else/.github/workflows/x.yml@{old} # v1\n"
            "    with:\n"
            f"      ref: {old} # v1\n"
            f"  future:\n"
            f"    uses: e/e/.github/workflows/ci-fast.yml@{ahead} # v3.2.4\n"
            "    with:\n"
            f"      ref: {ahead} # v3.2.4\n"
        )
        (self.where / ".github/workflows/basics.yml").write_text(yml)
        self.git(self.where, "add", ".")
        self.git(self.where, "commit", "-q", "--allow-empty", "-m", "with-ref")
        got = self.world.repin(self.where, release)
        self.assertTrue(got["ok"], got)
        after = self.git(self.where, "show", f"{got['branch']}:.github/workflows/basics.yml")
        self.assertIn(f"uses: e/e/.github/workflows/ci-fast.yml@{release} # v3.2.3", after)
        self.assertIn(f"      ref: {release} # v3.2.3", after)
        self.assertIn(f"      ref: {old} # v1", after, "unrelated provider with.ref must stay untouched")
        self.assertIn(f"      ref: {ahead} # v3.2.4", after, "ahead-of-release with.ref must stay untouched")

    def test_why_red_passes_allow_escape_sequences_for_job_logs(self):
        seen = []
        job = {"id": 9, "name": "fast", "conclusion": "failure", "steps": [{"name": "Run checks", "conclusion": "failure"}]}
        def fake_run(*a, **_):
            seen.append(a)
            return "##[group]Run checks\nFAIL x\n" if a[2].endswith("/logs") else kr.json.dumps({"jobs": [job]})
        with mock.patch.object(kr, "run", fake_run):
            kr.World("e/e").why_red(70)
        log_calls = [a for a in seen if len(a) > 2 and a[2].endswith("/logs")]
        self.assertEqual(len(log_calls), 1)
        self.assertIn("--allow-escape-sequences", log_calls[0])


if __name__ == '__main__':
    unittest.main()
