#!/usr/bin/env python3
"""Whose turn is it to land? One change (or one train of changes) per repo checks and lands at a time. No model is called.

When every green change checks and lands at once, each landing makes all the others start over. Here only the front of the
line works: the longest wait goes first, a change already proven on today's main lands without another check, and up to
--train changes are proven by one check of all of them together.

    landing_turn.py request OWNER/REPO PR HEAD             join the line (the same head again keeps its place)
    landing_turn.py next    OWNER/REPO --base SHA --by ID  what ID must do now: land, check, wait or idle
    landing_turn.py proof   OWNER/REPO --base SHA --heads SHA[,SHA] pass|fail
    landing_turn.py landed  OWNER/REPO PR HEAD --new-base SHA --parent SHA
    landing_turn.py drop    OWNER/REPO PR                  leave the line
    landing_turn.py status  OWNER/REPO

`check` means: test main plus the named heads, merged in that order, and report it with `proof`. `land` means: merge them in
that order, each only at its exact head, and report each one with `landed`. Every answer is one JSON object on stdout.
Exit 0 answered, 2 refused.
"""
import argparse
import json
import re
import sys
import time
from pathlib import Path

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from lander.config import STATE_DIR  # noqa: E402
from lander.store import Store, StoreError  # noqa: E402

FILE = 'landing-turns.json'
SHA = re.compile(r'[0-9a-f]{40}')
REPO = re.compile(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+')
TURN_FOR = 45 * 60   # seconds one runner may hold a turn; after that the runner is taken for dead
MAX_TRAIN = 4        # changes proven by one check
MAX_SKEW = 60        # tolerate small backward NTP steps without handing out a second turn


class Refused(RuntimeError):
    pass


def sha(value):
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise Refused(f'{value!r} is not a full lowercase commit id')
    return value


def new_line():
    return {'tickets': [], 'proofs': [], 'turn': None}


def request(line, pr, head, now, again=False):
    """Join the line. A new commit is a new wait, so it goes to the back. `again` forgets that this head failed (a flake)."""
    if pr < 1:
        raise Refused(f'pr must be 1 or more, got {pr!r}')
    sha(head)
    if any(t['head'] == head and t['pr'] != pr for t in line['tickets']):
        raise Refused(f'head {head[:12]} is already queued under another PR')
    if again:
        line['proofs'] = [p for p in line['proofs'] if p['passed'] or head not in p['heads']]
    if not any(t['pr'] == pr and t['head'] == head for t in line['tickets']):
        line['tickets'] = [t for t in line['tickets'] if t['pr'] != pr] + [{'pr': pr, 'head': head, 'at': now}]


def drop(line, pr, head=None):
    line['tickets'] = [t for t in line['tickets'] if not (t['pr'] == pr and (head is None or t['head'] == head))]


def verdict(line, base, heads):
    """True, False or None (never checked) for exactly these heads on exactly this base."""
    return next((p['passed'] for p in line['proofs'] if p['base'] == base and p['heads'] == heads), None)


def red(line, head):
    """A head that failed alone is its author's to fix. Main moving does not make it worth another check."""
    return any(p['heads'] == [head] and not p['passed'] for p in line['proofs'])


def waiting(line):
    """Longest wait first; the PR number settles a tie, so two machines give the same order."""
    return sorted((t for t in line['tickets'] if not red(line, t['head'])), key=lambda t: (t['at'], t['pr']))


def plan(line, base, train=MAX_TRAIN):
    """(action, cars, why) for whoever holds the turn. Pure: the same line and base always give the same answer."""
    ready = waiting(line)
    if not ready:
        return 'idle', [], 'nothing green or unchecked is in line'
    heads = [t['head'] for t in ready]
    limit = min(train, len(heads))
    for size in range(limit, 0, -1):
        if verdict(line, base, heads[:size]):
            return 'land', ready[:size], 'already proven on this exact base, so nothing is checked again'
    # A train that failed holds a bad car: check its front half, never the same train again or a longer one.
    for size in range(len(heads), 1, -1):
        if verdict(line, base, heads[:size]) is False:
            limit = min(limit, size // 2)
    return 'check', ready[:limit], 'one check for all of these together' if limit > 1 else 'not proven on this base'


def live(line, base, now, turn_for):
    """The turn somebody holds, while it still makes sense: same base, same front of the line, and not too old."""
    turn = line['turn']
    if not turn or turn['base'] != base or not 0 <= now - turn['at'] < turn_for:
        return None
    ready = waiting(line)
    return turn if ready[:len(turn['cars'])] == turn['cars'] else None


def take(line, base, by, now, train=MAX_TRAIN, turn_for=TURN_FOR):
    """Give `by` the turn, or say who has it. Asking again while holding it gives the same answer, so a runner can restart."""
    sha(base)
    turn = live(line, base, now, turn_for)
    if turn and turn['by'] != by:
        return {'action': 'wait', 'why': f"{turn['by']} holds the turn ({turn['action']})", 'cars': turn['cars'], 'base': base}
    if turn:
        return {'action': turn['action'], 'why': 'you hold this turn already', 'cars': turn['cars'], 'base': base}
    action, cars, why = plan(line, base, train)
    line['turn'] = {'action': action, 'cars': cars, 'base': base, 'by': by, 'at': now} if cars else None
    return {'action': action, 'why': why, 'cars': cars, 'base': base}


def prove(line, base, heads, passed):
    """Record one check. It counts only for these heads in this order on this base."""
    sha(base)
    if not heads or len(set(heads)) != len(heads):
        raise Refused('a proof needs one or more different heads')
    heads = [sha(head) for head in heads]
    # A passing single-head proof clears stale prior failing single-head proofs on older bases.
    line['proofs'] = [
        p for p in line['proofs']
        if (p['base'], p['heads']) != (base, heads)
        and not (passed and len(heads) == 1 and not p['passed'] and p['heads'] == heads)
    ]
    line['proofs'].append({'base': base, 'heads': heads, 'passed': bool(passed)})
    turn = line['turn']
    if turn and turn['action'] == 'check' and turn['base'] == base and [c['head'] for c in turn['cars']] == heads:
        line['turn'] = None


def landed(line, pr, head, new_base, parent, now=None):
    """One change is on main. The rest of its train stays proven only if main moved by that change and nothing else."""
    sha(head), sha(new_base), sha(parent)
    if new_base == parent:
        raise Refused('new_base must differ from parent')
    # Idempotent retry guard: if this exact landing was already applied, do not wipe carried proofs or live turn.
    last = line.get('last_landed')
    if last == {'pr': pr, 'head': head, 'new_base': new_base, 'parent': parent}:
        return
    carried = [{'base': new_base, 'heads': p['heads'][1:], 'passed': True} for p in line['proofs']
               if p['passed'] and p['base'] == parent and p['heads'][0] == head and p['heads'][1:]]
    drop(line, pr, head=head)
    left = {t['head'] for t in line['tickets']}
    line['proofs'] = carried + [p for p in line['proofs'] if not p['passed'] and len(p['heads']) == 1 and p['heads'][0] in left]
    line['last_landed'] = {'pr': pr, 'head': head, 'new_base': new_base, 'parent': parent}
    turn = line['turn']
    if turn and turn['action'] == 'land' and turn['base'] == parent and turn['cars'][0]['head'] == head and turn['cars'][1:]:
        updated = {**turn, 'base': new_base, 'cars': turn['cars'][1:]}
        if now is not None:
            updated['at'] = now
        line['turn'] = updated
    else:
        line['turn'] = None


def status(line):
    return {'line': [{'place': i, **t} for i, t in enumerate(waiting(line), 1)],
            'red': [t for t in line['tickets'] if red(line, t['head'])], 'turn': line['turn']}


def parser():
    top = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    top.add_argument('--state-dir', default=STATE_DIR)
    verbs = top.add_subparsers(dest='verb', required=True)
    add = {name: verbs.add_parser(name) for name in ('request', 'next', 'proof', 'landed', 'drop', 'status')}
    for verb in add.values():
        verb.add_argument('repo')
    for name in ('request', 'landed', 'drop'):
        add[name].add_argument('pr', type=int)
    for name in ('request', 'landed'):
        add[name].add_argument('head')
    add['request'].add_argument('--again', action='store_true', help='forget that this head failed')
    for name in ('next', 'proof'):
        add[name].add_argument('--base', required=True, help='the commit main is on now')
    add['next'].add_argument('--by', required=True, help='who takes the turn; use the same name after a restart')
    add['next'].add_argument('--train', type=int, default=MAX_TRAIN)
    add['proof'].add_argument('--heads', required=True)
    add['proof'].add_argument('result', choices=('pass', 'fail'))
    add['landed'].add_argument('--new-base', required=True)
    add['landed'].add_argument('--parent', required=True, help="the new commit's first parent")
    return top


def run(args, now):
    if not REPO.fullmatch(args.repo) or any(seg in ('.', '..') for seg in args.repo.split('/')):
        raise Refused(f'{args.repo!r} is not OWNER/REPO')
    store = Store(args.state_dir)
    with store.lock('landing-turns'):
        lines = store.read_json(FILE, {})
        if not isinstance(lines, dict):
            raise StoreError(f'{FILE} must hold a JSON object')
        line = lines.setdefault(args.repo.lower(), new_line())
        answer = None
        if args.verb == 'request':
            request(line, args.pr, args.head, now, args.again)
        elif args.verb == 'next':
            if args.train < 1:
                raise Refused('--train must be 1 or more')
            answer = take(line, args.base, args.by, now, args.train)
        elif args.verb == 'proof':
            prove(line, args.base, args.heads.split(','), args.result == 'pass')
        elif args.verb == 'landed':
            landed(line, args.pr, args.head, args.new_base, args.parent, now=now)
        elif args.verb == 'drop':
            drop(line, args.pr)
        if args.verb != 'status':
            store.write(FILE, json.dumps(lines, indent=1, sort_keys=True) + '\n')
        return answer or status(line)


def main(argv=None, now=time.time):
    args = parser().parse_args(argv)
    try:
        print(json.dumps(run(args, int(now())), sort_keys=True))
    except (Refused, StoreError) as error:
        print(f'landing-turn: {error}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())
