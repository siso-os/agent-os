#!/usr/bin/env python3
"""bin/ship and bin/siso-lander against real git repos, real files and a GitHub that keeps GitHub's rules in memory."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

BIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BIN))

from lander import budget, config, github, packet, reconcile, store, submit  # noqa: E402

T0 = 1_800_000_000
SHA = {name: name * 40 for name in 'abcdef'}
REPO = 'acme/app'


class FakeGitHub:
    """One repo's pull requests. A merge needs the exact head, as --match-head-commit does."""

    def __init__(self):
        self.calls, self.prs, self.log, self.rules = 0, {}, [], ['test']
        self.job_logs, self.commits = {}, {}
        self.before_merge = lambda pr: None

    def asked(self, *what):
        self.calls += 1
        self.log.append(what)

    def names(self):
        return [what[0] for what in self.log]

    def open(self, number, head, **more):
        self.prs[number] = {'number': number, 'url': f'https://github.com/{REPO}/pull/{number}', 'state': 'OPEN',
                            'isDraft': False, 'headRefOid': head, 'baseRefName': 'main', 'mergeable': 'MERGEABLE',
                            'mergeStateStatus': 'CLEAN', 'mergedAt': None, 'mergeCommit': None,
                            'statusCheckRollup': [check('test', 'SUCCESS')], 'body': '', **more}
        return self.prs[number]

    def view(self, repo, pr):
        self.asked('view', pr)
        return json.loads(json.dumps(self.prs[pr]))

    def required(self, repo, base):
        self.asked('required', base)
        return self.rules

    def parents(self, repo, sha):
        self.asked('parents', sha)
        return self.commits[sha]

    def job_log(self, repo, url):
        self.asked('job_log', url)
        return self.job_logs.get(url)

    def merge(self, repo, pr, sha):
        self.asked('merge', pr, sha)
        row = self.prs[pr]
        self.before_merge(row)
        if row['headRefOid'] != sha:
            raise github.GitHubError('gh pr merge: Head branch was modified. Review and try the merge again.')
        row.update(state='MERGED', mergedAt='2027-01-15T08:10:00Z', mergeCommit={'oid': SHA['f']})

    def update_branch(self, repo, pr, sha):
        self.asked('update_branch', pr, sha)

    def find_pr(self, repo, branch):
        self.asked('find_pr', branch)
        return next((row for row in self.prs.values() if row['state'] == 'OPEN'), None)

    def create_pr(self, repo, branch, base, title, body):
        self.asked('create_pr', branch)
        return self.open(7, 'unread', body=body)

    def edit_pr(self, repo, pr, title, body):
        self.asked('edit_pr', pr)
        self.prs[pr]['body'] = body


def check(name, result, *, done=True, at='2027-01-15T08:00:00Z', url=''):
    return {'name': name, 'workflowName': 'ci', 'status': 'COMPLETED' if done else 'IN_PROGRESS',
            'conclusion': result, 'startedAt': at, 'detailsUrl': url}


class StateCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name).resolve()
        self.state = self.tmp / 'state'
        self.clock = T0
        self.hub = FakeGitHub()
        self.woken = []


class LanderCase(StateCase):
    def queue(self, head=SHA['a'], pr=7, repo=REPO, **more):
        entry = {'repo': repo, 'pr': pr, 'url': f'https://github.com/{repo}/pull/{pr}', 'branch': 'fix/x', 'base': 'main',
                 'title': 'x', 'paths': ['a.txt'], 'wake_thread': 'thread-1', 'expected_head': head, 'generation': 'g1',
                 'owner_paths': [], 'first_submitted_at': T0, 'submitted_at': T0, 'head_since': T0, 'next_check_at': T0,
                 'backoff': 1, 'passes': 0, 'passes_now': 0, 'updates': 0, 'updates_total': 0, 'refusals': 0,
                 'updating_from': None, 'updated_at': 0, 'moved_to': None, 'wakes': {}, 'last': None, 'github_calls': 0, **more}
        return store.Store(self.state).submit(entry)

    def wake(self, command, thread, text):
        self.woken.append((thread, text))
        return 'sent', ''

    def lander(self, **more):
        """A new process each time: nothing survives between passes except the files."""
        return reconcile.Lander(store.Store(self.state), self.hub, config.Config(self.state),
                                **{'now': lambda: self.clock, 'wake': self.wake, **more})

    def once(self, after=0, **more):
        self.clock += after
        return self.lander(**more).once()['changes']

    def entry(self, pr=7, repo=REPO):
        return store.Store(self.state).queue().get(f'{repo}#{pr}')

    def rows(self):
        return store.Store(self.state).rows()


class Landing(LanderCase):
    def test_green_is_merged_at_the_checked_commit_and_recorded(self):
        self.queue()
        self.hub.open(7, SHA['a'])
        self.assertEqual(self.once()[0]['action'], 'landed')
        self.assertIn(('merge', 7, SHA['a']), self.hub.log)
        self.assertIsNone(self.entry())
        row, = self.rows()
        self.assertEqual((row['outcome'], row['head'], row['merge_sha']), ('landed', SHA['a'], SHA['f']))
        self.assertEqual(row['submit_to_main_sec'], reconcile.epoch('2027-01-15T08:10:00Z') - T0)
        self.assertEqual(row['lander_github_calls'], self.hub.calls)
        self.assertEqual(row['wake_count'], 0)
        self.assertEqual(budget.problems(row), [])
        self.assertEqual(self.woken, [])

    def test_the_real_client_merges_with_the_commit_pinned(self):
        with mock.patch.object(github.subprocess, 'run', return_value=mock.Mock(returncode=0, stdout='')) as run:
            github.GitHub().merge(REPO, 7, SHA['a'])
        self.assertEqual(run.call_args.args[0], ['gh', 'pr', 'merge', '7', '--repo', REPO, '--squash',
                                                 '--match-head-commit', SHA['a'], '--delete-branch'])

    def test_a_push_between_the_look_and_the_merge_is_not_merged(self):
        self.queue()
        self.hub.open(7, SHA['a'])
        self.hub.before_merge = lambda row: row.update(headRefOid=SHA['b'])
        self.assertIn('merge refused', self.once()[0]['why'])
        self.assertEqual(self.hub.prs[7]['state'], 'OPEN')
        self.assertEqual(self.rows(), [])

    def test_a_commit_nobody_shipped_is_never_merged(self):
        self.queue()
        self.hub.open(7, SHA['b'])
        self.assertEqual(self.once()[0]['action'], 'wait')  # bin/ship pushes just before it queues
        self.assertEqual(self.woken, [])
        self.once(after=60)
        self.once(after=300)
        self.assertNotIn('merge', self.hub.names())
        self.assertEqual(len(self.woken), 1)
        self.assertIn('HEAD MOVED', self.woken[0][1])

    def test_a_missing_or_running_or_skipped_required_check_waits(self):
        for rollup in ([], [check('lint', 'SUCCESS')], [check('test', '', done=False)], [check('test', 'SKIPPED')],
                       [check('test', 'SUCCESS'), check('test', '', done=False, at='0001-01-01T00:00:00Z')]):
            with self.subTest(rollup=rollup):
                self.queue()
                self.hub.open(7, SHA['a'], statusCheckRollup=rollup)
                self.assertEqual(self.once(after=30)[0]['action'], 'wait')
        self.assertNotIn('merge', self.hub.names())

    def test_no_check_at_all_is_not_green(self):
        self.hub.rules = []
        self.queue()
        self.hub.open(7, SHA['a'], statusCheckRollup=[])
        self.assertEqual(self.once()[0]['why'], 'waiting for a first check')

    def test_a_newer_pass_replaces_a_cancelled_run(self):
        self.queue()
        self.hub.open(7, SHA['a'], statusCheckRollup=[check('test', 'SUCCESS', at='2027-01-15T08:05:00Z'),
                                                      check('test', 'CANCELLED')])
        self.assertEqual(self.once()[0]['action'], 'landed')

    def test_an_external_repo_is_only_watched(self):
        name = 'example-org/trains'
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / 'config.json').write_text(json.dumps({'repos': {name: {'external': True, 'required': ['test']}}}))
        self.queue(repo=name)
        self.hub.open(7, SHA['a'])
        self.assertEqual(self.once()[0]['why'], 'its own lander merges it')
        self.hub.prs[7]['mergeStateStatus'] = 'BEHIND'
        self.once(after=60)
        self.assertFalse({'merge', 'update_branch'} & set(self.hub.names()))
        self.hub.prs[7].update(state='MERGED', mergedAt='2027-01-15T08:10:00Z', mergeCommit={'oid': SHA['f']})
        self.assertEqual(self.once(after=120)[0]['action'], 'landed')
        self.assertIsNone(self.entry(repo=name))
        self.assertEqual(self.rows()[0]['outcome'], 'landed')

    def test_an_owner_path_waits_for_its_owner(self):
        self.queue(owner_paths=['billing/'])
        self.hub.open(7, SHA['a'])
        self.assertIn('owner of billing/', self.once()[0]['why'])
        self.assertNotIn('merge', self.hub.names())

    def test_closed_leaves_the_queue_without_a_wake(self):
        self.queue()
        self.hub.open(7, SHA['a'], state='CLOSED')
        self.once()
        self.assertIsNone(self.entry())
        self.assertEqual((self.rows()[0]['outcome'], self.woken), ('closed', []))

    def test_dry_run_changes_nothing(self):
        self.queue()
        self.hub.open(7, SHA['a'])
        before = store.Store(self.state).queue()
        self.assertEqual(self.once(dry_run=True)[0]['action'], 'merge')
        self.hub.prs[7]['mergeable'] = 'CONFLICTING'
        self.assertEqual(self.once(dry_run=True)[0]['action'], 'wake')
        self.assertEqual(store.Store(self.state).queue(), before)
        self.assertNotIn('merge', self.hub.names())
        self.assertEqual((self.woken, self.rows(), (self.state / 'outbox').exists()), ([], [], False))


class Behind(LanderCase):
    def test_updates_are_adopted_and_capped(self):
        self.queue()
        self.hub.open(7, SHA['a'], mergeStateStatus='BEHIND')
        self.hub.commits = {SHA['b']: [SHA['a'], SHA['e']], SHA['c']: [SHA['b'], SHA['e']]}
        self.assertEqual(self.once()[0]['action'], 'update')
        self.assertEqual(self.once(after=30)[0]['why'], 'branch update under way')
        self.hub.prs[7]['headRefOid'] = SHA['b']
        self.assertEqual(self.once(after=60)[0]['action'], 'update')
        self.hub.prs[7]['headRefOid'] = SHA['c']
        self.assertIn('after 2 updates', self.once(after=300)[0]['why'])
        self.assertEqual([what for what in self.hub.log if what[0] == 'update_branch'],
                         [('update_branch', 7, SHA['a']), ('update_branch', 7, SHA['b'])])
        self.assertEqual(self.woken, [])
        self.hub.prs[7]['mergeStateStatus'] = 'CLEAN'
        self.once(after=300)
        self.assertIn(('merge', 7, SHA['c']), self.hub.log)
        self.assertEqual(self.rows()[0]['branch_updates'], 2)

    def test_another_push_during_an_update_is_not_adopted(self):
        self.queue()
        self.hub.open(7, SHA['a'], mergeStateStatus='BEHIND')
        self.hub.commits = {SHA['d']: [SHA['a']]}
        self.once()
        self.hub.prs[7].update(headRefOid=SHA['d'], mergeStateStatus='CLEAN')
        self.once(after=30)
        self.once(after=60)
        self.assertNotIn('merge', self.hub.names())
        self.assertIn('HEAD MOVED', self.woken[0][1])


class Waking(LanderCase):
    URL = 'https://github.com/acme/app/actions/runs/1/job/2'

    def red(self, head=SHA['a'], log='src/a.ts:12: error: boom\n'):
        self.hub.open(7, head, statusCheckRollup=[check('test', 'FAILURE', url=self.URL)])
        self.hub.job_logs[self.URL] = log

    def test_red_wakes_once_per_commit_across_restarts(self):
        self.queue()
        self.red()
        for _ in range(5):
            self.once(after=300)
        (thread, text), = self.woken
        self.assertEqual(thread, 'thread-1')
        for part in (f'https://github.com/{REPO}/pull/7', SHA['a'], 'Failing: test', 'src/a.ts:12: error: boom', 'Repro: '):
            self.assertIn(part, text)
        self.assertEqual(self.hub.names().count('job_log'), 1)
        self.queue(head=SHA['b'], generation='g2')
        self.red(SHA['b'])
        self.once(after=300)
        self.once(after=300)
        self.assertEqual(len(self.woken), 2)
        self.assertEqual(self.entry()['wakes'].keys(), {SHA['a'], SHA['b']})

    def test_a_log_with_colour_codes_is_read(self):
        def gh(argv, **_):  # gh prints nothing of such a log unless it is told to
            return subprocess.CompletedProcess(argv, 0, '\x1b[31mboom\x1b[0m' if '--allow-escape-sequences' in argv else '', '')
        with mock.patch.object(github.subprocess, 'run', gh):
            self.assertIn('boom', github.GitHub().job_log(REPO, self.URL))
            self.assertIsNone(github.GitHub().job_log(REPO, 'https://ci.example.org/2'))

    def test_a_rerun_that_passes_still_lands(self):
        self.queue()
        self.red()
        self.once()
        self.hub.prs[7]['statusCheckRollup'] = [check('test', 'SUCCESS')]
        self.once(after=60)
        self.assertEqual((self.rows()[0]['outcome'], self.rows()[0]['wake_count']), ('landed', 1))

    def test_planted_bug_a_huge_log_still_fits_in_40_lines(self):
        """Without the cap, 5,000 distinct errors in each of 30 failing checks would reach the agent whole."""
        self.queue()
        self.red(log=''.join(f'src/f{n}.ts:{n}: error: {"x" * 900}\n' for n in range(5000)))
        self.hub.prs[7]['statusCheckRollup'] = [check(f'job {n}', 'FAILURE', url=self.URL) for n in range(30)]
        self.once()
        lines = self.woken[0][1].splitlines()
        self.assertLessEqual(len(lines), 40)
        self.assertLessEqual(max(map(len, lines)), packet.MAX_WIDTH + 20)
        self.assertTrue(any(line.startswith('Repro: ') for line in lines))
        self.assertIn('more lines in the log', self.woken[0][1])
        self.assertEqual(self.entry()['wakes'][SHA['a']]['lines'], len(lines))

    def test_conflict_wakes_with_the_merge_command(self):
        self.queue()
        self.hub.open(7, SHA['a'], mergeable='CONFLICTING', mergeStateStatus='DIRTY')
        self.once()
        self.once(after=300)
        self.assertEqual(len(self.woken), 1)
        self.assertIn('CONFLICT', self.woken[0][1])
        self.assertIn('git merge origin/main', self.woken[0][1])

    def test_stuck_for_an_hour_wakes_once(self):
        self.queue()
        self.hub.open(7, SHA['a'], statusCheckRollup=[check('test', '', done=False)])
        self.once(after=3599)
        self.assertEqual(self.woken, [])
        self.once(after=60)
        self.once(after=600)
        self.assertEqual(len(self.woken), 1)
        self.assertIn('STUCK', self.woken[0][1])
        self.assertIn('Waits for: waiting for test', self.woken[0][1])

    def test_a_failed_send_is_tried_again_and_then_left_in_the_outbox(self):
        self.queue()
        self.red()
        tries = []
        for _ in range(5):
            self.once(after=300, wake=lambda *a: tries.append(a) or ('failed', 'T3 is down'))
        self.assertEqual(len(tries), reconcile.MAX_SENDS)
        wake = self.entry()['wakes'][SHA['a']]
        self.assertEqual((wake['status'], wake['detail']), ('failed', 'T3 is down'))
        self.assertIn('RED', (self.state / wake['packet']).read_text())

    def test_a_crash_while_sending_never_sends_twice(self):
        self.queue()
        self.red()

        def die(command, thread, text):
            self.woken.append((thread, text))
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            self.once(wake=die)
        self.once(after=300)
        self.assertEqual(len(self.woken), 1)

    def test_without_a_thread_the_packet_waits_in_the_outbox(self):
        self.queue(wake_thread='')
        self.red()
        self.once()
        self.assertEqual(self.woken, [])
        self.assertEqual(len(list((self.state / 'outbox').iterdir())), 1)

    def test_the_real_hook_hands_the_packet_over_on_stdin(self):
        out = self.tmp / 'got'
        command = ['sh', '-c', f'cat > "{out}"; echo "$1" >> "{out}"', 'sh', '{thread}']
        self.assertEqual(reconcile.send(command, 'thread-9', 'hello\n'), ('sent', ''))
        self.assertEqual(out.read_text(), 'hello\nthread-9\n')
        self.assertEqual(reconcile.send(['sh', '-c', 'echo no >&2; exit 1'], 't', ''), ('failed', 'no'))
        self.assertEqual(reconcile.send(['/no/such/tool'], 't', '')[0], 'failed')


class Distilling(unittest.TestCase):
    def test_noise_goes_and_places_stay(self):
        log = ('2026-12-26T10:29:18.1Z ##[group]Run tests\n'
               '2026-12-26T10:29:18.1Z \x1b[36;1mecho "error: this is the script, not its output"\x1b[0m\n'
               '2026-12-26T10:29:18.2Z ✔ a failed login is refused (3 ms)\n'
               '2026-12-26T10:29:18.2Z ℹ fail 0\n'
               '2026-12-26T10:29:18.3Z \x1b[31msrc/a.ts(12,5): error TS2322: no\x1b[0m\n'
               '2026-12-26T10:29:18.4Z   File "bin/x.py", line 41, in go\n'
               '2026-12-26T10:29:18.4Z     raise ValueError("bad")\n'
               '2026-12-26T10:29:18.4Z ValueError: bad\n'
               '2026-12-26T10:29:18.5Z ##[error]Process completed with exit code 1.\n')
        self.assertEqual(packet.distil(log), ['src/a.ts(12,5): error TS2322: no', 'bin/x.py:41: raise ValueError("bad")',
                                              'ValueError: bad'])

    def test_a_long_line_does_not_stall_the_lander(self):
        began = time.process_time()
        packet.distil('x' * 200_000 + '\n' + 'error ' + 'a/' * 50_000)
        self.assertLess(time.process_time() - began, 2)

    def test_a_one_line_json_verdict_keeps_the_file_at_its_end(self):
        """From a real red run, 26 Dec 2026: cutting the line at its start dropped the only file it names."""
        line = json.dumps({'verdict': 'FAIL', 'gates': {f'gate-{n}': 'PASS' for n in range(20)},
                           'found': ['packages/kit/gate.mjs:251: argv used as typed']})
        kept, = packet.distil(line)
        self.assertIn('packages/kit/gate.mjs:251: argv used', kept)
        self.assertLessEqual(len(kept), packet.MAX_WIDTH)


class Durability(LanderCase):
    def test_looks_back_off_and_a_change_not_due_costs_nothing(self):
        self.queue()
        self.hub.open(7, SHA['a'], statusCheckRollup=[check('test', '', done=False)])
        gaps = []
        for _ in range(4):
            self.clock = max(self.clock, self.entry()['next_check_at'])
            self.once()
            gaps.append(self.entry()['next_check_at'] - self.clock)
        self.assertEqual(gaps, [60, 120, 300, 300])
        calls = self.hub.calls
        self.assertEqual(self.once(after=299), [])
        self.assertEqual(self.hub.calls, calls)

    def test_a_change_is_parked_after_its_last_look(self):
        self.queue(passes_now=reconcile.MAX_PASSES - 1)
        self.hub.open(7, SHA['a'], statusCheckRollup=[check('test', '', done=False)])
        self.once()
        self.assertIsNone(self.entry()['next_check_at'])
        self.assertIn('parked', self.woken[0][1])
        self.assertEqual(self.once(after=99999), [])

    def test_a_rate_limit_ends_the_pass_and_waits_longest(self):
        self.queue(pr=7)
        self.queue(pr=8)
        self.hub.view = mock.Mock(side_effect=github.GitHubError('API rate limit exceeded'))
        self.assertEqual(len(self.once()), 1)
        self.assertEqual(self.entry()['next_check_at'] - self.clock, 300)

    def test_one_broken_answer_does_not_stop_the_others(self):
        self.queue(pr=7)
        self.queue(pr=8)
        self.hub.open(8, SHA['a'])
        self.assertEqual([c['action'] for c in self.once()], ['error', 'landed'])

    def test_a_crash_after_the_merge_records_it_once(self):
        self.queue()
        self.hub.open(7, SHA['a'])
        with mock.patch.object(store.Store, '_save', side_effect=OSError('disk full')), self.assertRaises(OSError):
            self.once()
        self.assertIsNotNone(self.entry())
        self.assertEqual(self.once(after=60)[0]['action'], 'landed')
        self.assertIsNone(self.entry())
        self.assertEqual((len(self.rows()), self.hub.names().count('merge')), (1, 1))

    def test_shipping_again_during_a_pass_wins(self):
        self.queue()
        self.hub.open(7, SHA['a'])
        self.hub.before_merge = lambda row: self.queue(head=SHA['b'], generation='g2')
        self.once()
        self.assertEqual((self.entry()['generation'], self.rows()), ('g2', []))
        self.once(after=60)
        self.assertFalse(self.rows()[0]['head_matched'])
        self.assertIn('LEFT OUT', self.woken[0][1])

    def test_an_unreadable_queue_is_refused_and_kept(self):
        self.state.mkdir()
        path = self.state / 'queue.json'
        path.write_text('{"version": 1, "ent')
        with contextlib.redirect_stderr(io.StringIO()) as said:
            self.assertEqual(reconcile.main(['--once', '--state-dir', str(self.state)], github=self.hub), 2)
        self.assertIn('left as it is', said.getvalue())
        with self.assertRaises(store.StoreError):
            self.queue()
        self.assertEqual(path.read_text(), '{"version": 1, "ent')

    def test_a_second_lander_steps_aside(self):
        self.queue()
        with store.Store(self.state).lock('lander'):
            self.assertEqual(self.lander().once(), {'busy': True, 'changes': []})
        self.assertEqual(self.hub.calls, 0)


class Shipping(StateCase):
    def setUp(self):
        super().setUp()
        tools = self.tmp / 'tools'
        tools.mkdir()
        fake = tools / 'gitleaks'
        fake.write_text('#!/bin/sh\nfor a; do case "$a" in --log-opts=*) range=${a#--log-opts=};; esac; last=$a; done\n'
                        '! git -C "$last" log -p "$range" | grep -q PLANTED-KEY\n')
        fake.chmod(0o755)
        env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
        env.update(PATH=f"{tools}:{env['PATH']}", GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_NOSYSTEM='1')
        patch = mock.patch.dict(os.environ, env, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        self.origin, self.work = self.tmp / 'origin.git', self.tmp / 'work'
        subprocess.run(['git', 'init', '-q', '--bare', '-b', 'main', str(self.origin)], check=True)
        subprocess.run(['git', 'init', '-q', '-b', 'main', str(self.work)], check=True)
        for key, value in (('user.name', 'T'), ('user.email', 't@example.invalid'),
                           ('remote.origin.url', f'https://github.com/{REPO}.git'),
                           (f'url.{self.origin}.insteadOf', f'https://github.com/{REPO}.git')):
            self.git('config', key, value)
        (self.work / 'a.txt').write_text('one\n')
        (self.work / 'theirs.txt').write_text('one\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'start')
        self.git('push', '-q', 'origin', 'main')
        self.git('switch', '-qc', 'fix/x')

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.work), *args], check=True, capture_output=True, text=True).stdout.strip()

    def ship(self, paths='a.txt', *more, code=0):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            got = submit.main(['--repo', REPO, '--branch', 'fix/x', '--title', 'Fix x', '--paths', paths,
                               '--state-dir', str(self.state), *more], github=self.hub, now=lambda: T0, cwd=str(self.work))
        self.assertEqual(got, code, err.getvalue())
        return out.getvalue() if code == 0 else err.getvalue()

    def pushed(self):
        return subprocess.run(['git', '-C', str(self.origin), 'rev-parse', '-q', '--verify', 'fix/x'],
                              capture_output=True, text=True).stdout.strip()

    def test_ship_submits_and_exits_without_asking_about_checks(self):
        (self.work / 'a.txt').write_text('two\n')
        (self.work / 'new.txt').write_text('new\n')
        (self.work / 'theirs.txt').write_text('staged by someone else\n')
        self.git('add', 'theirs.txt')
        out = self.ship('a.txt,new.txt', '--wake-thread', 'thread-1')
        self.assertEqual(len(out.splitlines()), 3)
        self.assertIn('NO LANDER HAS RUN HERE', out)
        self.assertEqual(self.hub.names(), ['find_pr', 'create_pr'])
        self.assertEqual(self.git('show', '--name-only', '--format=', 'HEAD').split(), ['a.txt', 'new.txt'])
        self.assertEqual(self.git('diff', '--cached', '--name-only'), 'theirs.txt')
        entry = store.Store(self.state).queue()[f'{REPO}#7']
        self.assertEqual((entry['expected_head'], entry['wake_thread']), (self.pushed(), 'thread-1'))
        footer = json.loads(submit.FOOTER.search(self.hub.prs[7]['body']).group().split('siso-ship-v2 ')[1][:-4])
        self.assertEqual((footer['head'], footer['paths']), (self.pushed(), ['a.txt', 'new.txt']))

    def test_ship_then_lander_reaches_main_with_no_agent_in_between(self):
        (self.work / 'a.txt').write_text('two\n')
        self.ship()
        self.hub.prs[7]['headRefOid'] = self.pushed()
        reconcile.Lander(store.Store(self.state), self.hub, config.Config(self.state), now=lambda: T0 + 30).once()
        self.assertIn(('merge', 7, self.pushed()), self.hub.log)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            submit.main(['status', '--json', '--state-dir', str(self.state)], github=None, now=lambda: T0 + 40)
        told = json.loads(out.getvalue())
        self.assertEqual((told['queue'], told['landed']['landed'], told['lander_seen_sec']), ([], 1, 10))

    def test_shipping_again_updates_the_same_pr_and_keeps_its_history(self):
        (self.work / 'a.txt').write_text('two\n')
        self.ship('a.txt', '--body-file', self.text('why\n'))
        (self.work / 'b.txt').write_text('fix\n')
        self.ship('b.txt')  # a.txt was named the first time
        self.assertEqual(self.hub.names(), ['find_pr', 'create_pr', 'find_pr', 'edit_pr'])
        body = self.hub.prs[7]['body']
        self.assertTrue(body.startswith('why\n'))
        self.assertEqual(body.count('siso-ship-v2'), 1)
        entry = store.Store(self.state).queue()[f'{REPO}#7']
        self.assertEqual((entry['paths'], entry['expected_head']), (['a.txt', 'b.txt'], self.pushed()))

    def text(self, words):
        path = self.tmp / 'body.md'
        path.write_text(words)
        return str(path)

    def test_dry_run_commits_pushes_and_queues_nothing(self):
        (self.work / 'a.txt').write_text('two\n')
        head = self.git('rev-parse', 'HEAD')
        self.assertIn('Would commit 1 file(s): a.txt', self.ship('a.txt', '--dry-run'))
        self.assertEqual((self.git('rev-parse', 'HEAD'), self.pushed(), self.hub.calls), (head, '', 0))
        self.assertFalse((self.state / 'queue.json').exists())

    def test_refusals_leave_github_alone(self):
        (self.work / 'dir').mkdir()
        (self.work / 'dir/stray.txt').write_text('someone else\n')
        cases = {'dir': 'untracked files in a named folder: dir/stray.txt', 'nope.txt': 'no such file',
                 '../x': 'inside the repo', '/etc/hosts': 'inside the repo', '.': 'inside the repo', 'a.txt': 'nothing to ship'}
        for paths, why in cases.items():
            with self.subTest(paths=paths):
                self.assertIn(why, self.ship(paths, code=1))
        self.assertIn("origin is not other/repo", self.ship('a.txt', '--repo', 'other/repo', code=1))
        self.assertIn('is the base branch', self.ship('a.txt', '--branch', 'main', code=1))
        self.assertIn('is on fix/x, not', self.ship('a.txt', '--branch', 'fix/y', code=1))
        self.assertEqual((self.pushed(), self.hub.calls), ('', 0))

    def test_a_commit_already_on_the_branch_must_be_named(self):
        (self.work / 'theirs.txt').write_text('two\n')
        self.git('commit', '-qam', 'not mine')
        (self.work / 'a.txt').write_text('two\n')
        head = self.git('rev-parse', 'HEAD')
        self.assertIn('did not name: theirs.txt', self.ship(code=1))
        self.assertEqual((self.git('rev-parse', 'HEAD'), self.pushed()), (head, ''))

    def test_a_file_added_by_a_commit_hook_is_not_pushed(self):
        hook = self.work / '.git/hooks/pre-commit'
        hook.write_text('#!/bin/sh\necho x > extra.txt\ngit add extra.txt\n')
        hook.chmod(0o755)
        (self.work / 'a.txt').write_text('two\n')
        self.assertIn('picked up files you did not name: extra.txt', self.ship(code=1))
        self.assertEqual(self.pushed(), '')

    def test_secrets_are_not_pushed(self):
        (self.work / 'a.txt').write_text('PLANTED-KEY\n')
        self.assertIn('gitleaks found a secret', self.ship(code=1))
        (self.work / 'a.txt').write_text('two\n')
        self.git('commit', '-qa', '--amend', '-m', 'Fix x')
        (self.work / '.env').write_text('X=1\n')
        self.assertIn('private-guard: REFUSED', self.ship('a.txt,.env', code=1))
        self.assertEqual((self.pushed(), self.hub.calls), ('', 0))

    def test_owner_paths_are_held_for_their_owner(self):
        self.state.mkdir()
        (self.state / 'config.json').write_text(json.dumps({'repos': {REPO: {'owner_paths': ['billing/']}}}))
        (self.work / 'billing').mkdir()
        (self.work / 'billing/x.md').write_text('x\n')
        self.assertIn('the owner of billing/ merges it', self.ship('billing/x.md'))

    def test_a_file_name_cannot_end_the_footer(self):
        entry = {'branch': 'b', 'base': 'main', 'expected_head': SHA['a'], 'paths': ['x --> y'], 'wake_thread': ''}
        body = submit.body_with_footer(submit.body_with_footer('why', entry), entry)
        self.assertEqual((body.count('-->'), body.count('siso-ship-v2')), (1, 1))


class Budget(StateCase):
    def transcript(self, tokens, *commands):
        rows = [{'message': {'content': [{'type': 'tool_use', 'id': str(n), 'name': 'Bash', 'input': {'command': command}}],
                             'usage': {'input_tokens': 5, 'cache_read_input_tokens': tokens - 5}}}
                for n, command in enumerate(commands or ['ls'])]
        rows.append({'isSidechain': True, 'message': {'content': [], 'usage': {'input_tokens': 999_999}}})
        path = self.tmp / 'chat.jsonl'
        path.write_text(''.join(json.dumps(row) + '\n' for row in rows) + '{"cut sh')
        return path

    def test_a_worker_hands_over_at_120k(self):
        for tokens, level in ((99_999, 'ok'), (100_000, 'soft'), (119_999, 'soft'), (120_000, 'hard')):
            got = budget.handoff(self.transcript(tokens), session_kind='worker')
            self.assertEqual((got['tokens'], got['level'], got['handoff']), (tokens, level, level == 'hard'))
        done = self.command('--session-kind', 'worker', str(self.transcript(150_000)))
        self.assertEqual((done.returncode, json.loads(done.stdout)['handoff']), (3, True))

    def command(self, *args):
        return subprocess.run([sys.executable, str(BIN / 'lander/budget.py'), *args], capture_output=True, text=True)

    def test_an_interactive_session_is_never_told_to_stop(self):
        for tokens in (100_000, 120_000, 900_000):
            got = budget.handoff(self.transcript(tokens), session_kind='interactive')
            self.assertEqual((got['tokens'], got['level'], got['handoff'], got['action']), (tokens, 'exempt', False, 'continue'))
        done = self.command('--session-kind', 'interactive', str(self.transcript(900_000)))
        self.assertEqual((done.returncode, json.loads(done.stdout)['handoff']), (0, False))

    def test_the_session_kind_is_never_guessed(self):
        self.assertEqual(self.command(str(self.transcript(10))).returncode, 2)
        with self.assertRaises(ValueError):
            budget.handoff(self.transcript(10), session_kind='chief')

    def test_codex_and_unknown_transcripts(self):
        path = self.tmp / 'codex.jsonl'
        path.write_text(json.dumps({'payload': {'type': 'token_count',
                                                'info': {'last_token_usage': {'total_tokens': 130_000}}}}) + '\n')
        self.assertEqual(budget.handoff(path, 'worker')['level'], 'hard')
        path.write_text('x' * 4000)
        got = budget.handoff(path, 'worker')
        self.assertEqual((got['tokens'], got['source']), (1000, 'estimated'))

    def test_only_github_questions_count_as_polling(self):
        path = self.transcript(10, 'gh pr checks 7 --watch', 'gh pr view 7', 'gh run list', 'gh pr create -t x', 'git status',
                               'gh api repos/a/b/actions/runs')
        self.assertEqual(budget.handoff(path, 'worker')['polling_calls'], 4)

    def test_the_metrics_schema_catches_a_bad_row(self):
        good = {'polling_calls_per_land': None, 'submit_to_main_sec': 60, 'wake_count': 1, 'failure_packet_lines': 40}
        self.assertEqual(budget.problems(good), [])
        self.assertIn('over the cap', budget.problems({**good, 'failure_packet_lines': 41})[0])
        self.assertIn('missing', budget.problems({'wake_count': 1})[0])
        rows = [{**good, 'outcome': 'landed', 'submit_to_main_sec': n} for n in range(1, 11)]
        self.assertEqual(budget.benchmark(rows)['submit_to_main_sec'], {'median': 5.5, 'p90': 9})


class Commands(StateCase):
    def test_both_commands_start(self):
        state = ['--state-dir', str(self.state)]
        for command in (['ship', 'status', '--json', *state], ['siso-lander', '--once', '--json', *state]):
            done = subprocess.run([sys.executable, str(BIN / command[0]), *command[1:]], capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stderr)
            json.loads(done.stdout)
            self.assertTrue(os.access(BIN / command[0], os.X_OK))


def load_tests(loader, tests, _pattern):
    """CI names this file only, so it also runs the landing line's tests and the review gate's."""
    work = Path(__file__).resolve().parents[2]
    for path in (work / 'lander/tests/test_landing_turn.py', work / 'review_gate/tests/test_review_gate.py'):
        spec = importlib.util.spec_from_file_location(path.stem, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        tests.addTests(loader.loadTestsFromModule(module))
    return tests


if __name__ == '__main__':
    unittest.main()
