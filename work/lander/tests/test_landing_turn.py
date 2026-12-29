#!/usr/bin/env python3
"""The landing line: who goes first, what is checked again, and what a whole queue costs."""
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import landing_turn as lt  # noqa: E402

REPO = 'example-org/app'
T0 = 1_800_000_000


def h(n):
    return f'{n:040x}'


BASE, OTHER = h(0xba5e), h(0x07e5)


def line_of(*prs):
    line = lt.new_line()
    for i, pr in enumerate(prs):
        lt.request(line, pr, h(pr), T0 + i)
    return line


def cars(answer):
    return [car['pr'] for car in answer['cars']]


class Order(unittest.TestCase):
    def test_the_longest_wait_goes_first_and_the_number_settles_a_tie(self):
        line = lt.new_line()
        for pr, at in ((9, 5), (4, 5), (7, 1)):
            lt.request(line, pr, h(pr), T0 + at)
        self.assertEqual([t['pr'] for t in lt.waiting(line)], [7, 4, 9])

    def test_the_same_head_keeps_its_place_and_a_new_one_goes_to_the_back(self):
        line = line_of(1, 2)
        lt.request(line, 1, h(1), T0 + 50)
        self.assertEqual([t['pr'] for t in lt.waiting(line)], [1, 2])
        lt.request(line, 1, h(11), T0 + 60)
        self.assertEqual([(t['pr'], t['head']) for t in lt.waiting(line)], [(2, h(2)), (1, h(11))])

    def test_one_turn_per_repo_and_the_holder_may_ask_again(self):
        line = line_of(1, 2)
        first = lt.take(line, BASE, 'a', T0 + 9, train=1)
        self.assertEqual((first['action'], cars(first)), ('check', [1]))
        self.assertEqual(lt.take(line, BASE, 'b', T0 + 10, train=1)['action'], 'wait')
        again = lt.take(line, BASE, 'a', T0 + 11, train=1)
        self.assertEqual((again['action'], cars(again)), ('check', [1]))

    def test_late_arrivals_do_not_restart_a_running_check(self):
        line = line_of(1)
        lt.take(line, BASE, 'a', T0 + 1)
        lt.request(line, 2, h(2), T0 + 2)
        self.assertEqual(lt.take(line, BASE, 'b', T0 + 3)['action'], 'wait')

    def test_a_dead_runner_a_moved_main_and_a_dropped_change_free_the_turn(self):
        for name, base, later, change in (
                ('dead', BASE, lt.TURN_FOR + 1, lambda line: None), ('moved', OTHER, 5, lambda line: None),
                ('dropped', BASE, 5, lambda line: lt.drop(line, 1)), ('clock went back', BASE, -5, lambda line: None)):
            with self.subTest(name):
                line = line_of(1, 2)
                lt.take(line, BASE, 'a', T0 + 1, train=1)
                change(line)
                self.assertEqual(lt.take(line, base, 'b', T0 + 1 + later, train=1)['action'], 'check')


class Proofs(unittest.TestCase):
    def test_a_change_proven_on_this_base_lands_without_a_check(self):
        line = line_of(1)
        lt.prove(line, BASE, [h(1)], True)
        self.assertEqual(lt.take(line, BASE, 'a', T0 + 1)['action'], 'land')

    def test_a_proof_on_another_base_or_in_another_order_does_not_count(self):
        line = line_of(1, 2)
        lt.prove(line, OTHER, [h(1), h(2)], True)
        lt.prove(line, BASE, [h(2), h(1)], True)
        self.assertEqual(lt.take(line, BASE, 'a', T0 + 1)['action'], 'check')

    def test_a_failed_train_is_halved_down_to_the_bad_change_which_leaves_the_line(self):
        line, seen = line_of(1, 2, 3, 4), []
        lt.request(line, 5, h(5), T0 + 9)
        for _ in range(3):
            answer = lt.take(line, BASE, 'a', T0 + 10)
            seen.append(cars(answer))
            lt.prove(line, BASE, [c['head'] for c in answer['cars']], False)
        self.assertEqual(seen, [[1, 2, 3, 4], [1, 2], [1]])
        self.assertEqual([t['pr'] for t in lt.status(line)['red']], [1])
        self.assertNotIn(1, cars(lt.take(line, OTHER, 'a', T0 + 11)))
        lt.request(line, 1, h(1), T0 + 12, again=True)
        self.assertEqual(lt.status(line)['red'], [])

    def test_the_rest_of_a_train_stays_proven_only_when_main_moved_by_its_own_change(self):
        for parent, action in ((BASE, 'land'), (OTHER, 'check')):
            with self.subTest(action):
                line, new = line_of(1, 2), h(0xaaa)
                lt.prove(line, BASE, [h(1), h(2)], True)
                self.assertEqual(cars(lt.take(line, BASE, 'a', T0 + 1)), [1, 2])
                lt.landed(line, 1, h(1), new, parent)
                self.assertEqual(lt.take(line, new, 'b', T0 + 2)['action'], 'wait' if action == 'land' else 'check')
                if action == 'land':
                    self.assertEqual(cars(lt.take(line, new, 'a', T0 + 2)), [2])

    def test_twelve_changes_cost_three_checks_and_never_land_unproven(self):
        """Every one rechecking after every landing would be 12 + 11 + ... + 1 = 78 checks."""
        line, base, checks, order = line_of(*range(1, 13)), BASE, 0, []
        for tick in range(100):
            answer = lt.take(line, base, 'a', T0 + 100 + tick)
            if answer['action'] == 'idle':
                break
            heads = [c['head'] for c in answer['cars']]
            if answer['action'] == 'check':
                checks += 1
                lt.prove(line, base, heads, True)
            else:
                self.assertTrue(lt.verdict(line, base, heads))
                new = h(0xc000 + len(order))
                lt.landed(line, answer['cars'][0]['pr'], heads[0], new, base)
                order.append(answer['cars'][0]['pr'])
                base = new
        self.assertEqual((order, checks), (list(range(1, 13)), 3))


class Commands(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.state = folder.name

    def call(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = lt.main(['--state-dir', self.state, *args], now=lambda: T0)
        return code, json.loads(out.getvalue() or 'null'), err.getvalue()

    def test_a_change_goes_all_the_way_and_repos_do_not_wait_for_each_other(self):
        self.call('request', REPO, '1', h(1))
        self.call('request', 'example-org/site', '1', h(5))
        self.assertEqual(self.call('next', REPO, '--base', BASE, '--by', 'a')[1]['action'], 'check')
        self.assertEqual(self.call('next', 'Example-Org/Site', '--base', BASE, '--by', 'b')[1]['action'], 'check')
        self.call('proof', REPO, '--base', BASE, '--heads', h(1), 'pass')
        self.assertEqual(self.call('next', REPO, '--base', BASE, '--by', 'b')[1]['action'], 'land')
        self.assertEqual(self.call('landed', REPO, '1', h(1), '--new-base', OTHER, '--parent', BASE)[1]['line'], [])
        self.assertEqual(self.call('next', REPO, '--base', OTHER, '--by', 'b')[1]['action'], 'idle')

    def test_bad_input_and_a_broken_file_are_refused_and_left_alone(self):
        for args in (('request', REPO, '1', 'abc'), ('request', 'app', '1', h(1)), ('next', REPO, '--base', 'main', '--by', 'a'),
                     ('next', REPO, '--base', BASE, '--by', 'a', '--train', '0'), ('proof', REPO, '--base', BASE, '--heads', f'{h(1)},{h(1)}', 'pass')):
            with self.subTest(args):
                self.assertEqual(self.call(*args)[0], 2)
        path = Path(self.state) / lt.FILE
        path.write_text('{half')
        self.assertEqual(self.call('request', REPO, '1', h(1))[0], 2)
        self.assertEqual(path.read_text(), '{half')


if __name__ == '__main__':
    unittest.main()
