"""One pass over the queue: look at each change that is due, take at most one step, and say when to look again.

Nothing here calls a model. An agent hears from it only through `wake`, once per commit.
"""
import argparse
import json
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone

from . import budget, packet
from .config import STATE_DIR, Config
from .github import GitHub, GitHubError
from .store import Store, StoreError, key_of

BACKOFF = (30, 60, 120, 300)   # seconds to the next look; back to the start only when the commit changes
STUCK = 60 * 60                # seconds on one commit before its agent hears that it hangs
MAX_UPDATES = 2                # branch updates per submission: a busy main must not restart CI for ever
UPDATE_WAIT = 10 * 60          # seconds GitHub gets to carry out an update before we ask again
MAX_PASSES = 200               # looks per submission, about 16 hours; then the change is parked
MAX_LOGS = 3                   # job logs read for one packet
MAX_REFUSALS = 3               # merges GitHub may refuse before the agent hears
MAX_SENDS = 3
RULES_FOR = 60 * 60            # seconds a repo's required checks are remembered
PASSED = {'SUCCESS', 'SKIPPED', 'NEUTRAL'}
MERGEABLE = {'CLEAN', 'HAS_HOOKS', 'UNSTABLE'}


def epoch(stamp):
    return int(datetime.strptime(stamp, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc).timestamp())


def started(run):
    at = run.get('startedAt') or ''
    return at if at > '0002' else '9999'  # GitHub dates a queued run 0001-01-01: it is the newest, not the oldest


def checks_of(view):
    """The newest run of every check on the head: [(name, 'passed' | 'failed' | 'pending', result, url)]."""
    newest = {}
    for run in view['statusCheckRollup'] or []:
        name = run.get('name') or run['context']
        key = (run.get('workflowName', ''), name)
        if key not in newest or started(run) >= started(newest[key]):
            newest[key] = run
    rows = []
    for (_, name), run in sorted(newest.items()):
        if 'context' in run:
            result, done = run['state'], run['state'] not in ('PENDING', 'EXPECTED')
        else:
            result, done = run['conclusion'], run['status'] == 'COMPLETED'
        rows.append((name, 'pending' if not done else 'passed' if result in PASSED else 'failed',
                     result, run.get('detailsUrl') or run.get('targetUrl') or ''))
    return rows


def send(command, thread, text):
    """('sent' | 'failed' | 'unsure', detail). A timeout may have delivered it, so it counts as unsure."""
    try:
        done = subprocess.run([part.replace('{thread}', thread) for part in command], input=text,
                              capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        return 'unsure', 'no answer in 60 s'
    except OSError as error:
        return 'failed', str(error)
    return ('failed', (done.stderr or done.stdout).strip()[:200]) if done.returncode else ('sent', '')


class Lander:
    def __init__(self, store, github, config, *, now=time.time, wake=send, dry_run=False):
        self.store, self.github, self.config = store, github, config
        self.now, self.wake, self.dry_run = now, wake, dry_run

    def once(self):
        """One pass. Returns what happened to each change that was due."""
        done = []
        with self.store.lock('lander', wait=False) as mine:
            if not mine:
                return {'busy': True, 'changes': done}
            for entry in sorted(self.store.queue().values(), key=lambda e: e['next_check_at'] or 0):
                if entry['next_check_at'] is None or entry['next_check_at'] > self.now():
                    continue
                result, limited = self.look(entry)
                done.append({'change': key_of(entry['repo'], entry['pr']), **result})
                if limited:
                    break
            if not self.dry_run:
                self.store.write('heartbeat.json', json.dumps({'at': int(self.now())}))
        return {'busy': False, 'changes': done}

    def look(self, entry):
        before, limited = self.github.calls, False
        entry['passes'] += 1
        entry['passes_now'] += 1
        try:
            action, why, row = self.step(entry)
        except (GitHubError, KeyError, TypeError, ValueError) as error:  # one odd answer must not stop the others
            action, why, row = 'error', packet.one_line(f'{type(error).__name__}: {error}'), None
            limited = getattr(error, 'rate_limited', False)
            if limited:
                entry['backoff'] = len(BACKOFF) - 1
            self.escalate(entry, why)
        entry['github_calls'] += self.github.calls - before
        entry['last'] = {'action': action, 'why': why, 'at': int(self.now())}
        if row:
            row['lander_github_calls'] = entry['github_calls']
        if entry['passes_now'] >= MAX_PASSES and not row:
            self.escalate(entry, f'{why}; parked after {MAX_PASSES} looks', now=True)
            entry['next_check_at'] = None
        else:
            entry['next_check_at'] = int(self.now()) + BACKOFF[entry['backoff']]
            entry['backoff'] = min(entry['backoff'] + 1, len(BACKOFF) - 1)
        if not self.dry_run:
            self.store.settle(entry, row)
        return {'action': action, 'why': why}, limited

    def step(self, entry):
        """(action, why, metrics row when finished)."""
        repo, pr, head = entry['repo'], entry['pr'], entry['expected_head']
        rules = self.config.repo(repo)
        self.resend(entry)
        view = self.github.view(repo, pr)
        if view['state'] == 'CLOSED':
            return 'closed', 'closed without merging', budget.landing_row(entry, 'closed', None, head=view['headRefOid'])
        if view['headRefOid'] != head and self.is_our_update(entry, view['headRefOid']):
            head = view['headRefOid']
            entry.update(expected_head=head, head_since=int(self.now()), updating_from=None, backoff=0)
        if view['state'] == 'MERGED':
            return self.landed(entry, view)
        if view['headRefOid'] != head:
            return self.moved(entry, view['headRefOid'])
        entry['moved_to'] = None
        if view['baseRefName'] != entry['base']:
            return self.wait(entry, f"the PR now targets {view['baseRefName']}, not {entry['base']}")
        if view['isDraft']:
            return self.wait(entry, 'the PR is a draft')
        if view['mergeable'] == 'CONFLICTING' or view['mergeStateStatus'] == 'DIRTY':
            self.tell(entry, head, 'CONFLICT', [f"It conflicts with {entry['base']}, so GitHub cannot merge it."],
                      repro=f"git fetch origin {entry['base']} && git merge origin/{entry['base']}")
            return 'wake', f"conflicts with {entry['base']}", None

        checks = checks_of(view)
        failed = [check for check in checks if check[1] == 'failed']
        if failed:
            self.red(entry, head, failed, rules)
            return 'wake', f"red: {', '.join(name for name, *_ in failed)}", None
        if rules['external']:
            return self.wait(entry, 'its own lander merges it')
        if entry['owner_paths']:
            return self.wait(entry, f"the owner of {', '.join(entry['owner_paths'])} merges it")
        if view['mergeStateStatus'] == 'BEHIND':
            return self.update(entry, head)
        passed = {name for name, state, *_ in checks if state == 'passed'}
        open_checks = [name for name, state, *_ in checks if state == 'pending']
        succeeded = {name for name, _, result, _ in checks if result == 'SUCCESS'}
        open_checks += [name for name in self.required(repo, entry['base'], rules)
                        if name not in succeeded and name not in open_checks]
        if open_checks or not passed:
            return self.wait(entry, f"waiting for {', '.join(open_checks) or 'a first check'}")
        if view['mergeable'] != 'MERGEABLE' or view['mergeStateStatus'] not in MERGEABLE:
            return self.wait(entry, f"green, but GitHub says {view['mergeable']}/{view['mergeStateStatus']}")
        return self.merge(entry, head)

    def merge(self, entry, head):
        if self.dry_run:
            return 'merge', f'would squash-merge {head[:12]}', None
        try:
            self.github.merge(entry['repo'], entry['pr'], head)
        except GitHubError as error:
            if error.rate_limited:
                raise
            # It may have merged and then failed to delete the branch; the next look reads which.
            entry['refusals'] += 1
            return self.wait(entry, f'merge refused: {packet.one_line(error)}', now=entry['refusals'] >= MAX_REFUSALS)
        view = self.github.view(entry['repo'], entry['pr'])
        if view['state'] != 'MERGED':
            return self.wait(entry, 'merge accepted, not on main yet')
        return self.landed(entry, view)

    def landed(self, entry, view):
        merged = view['headRefOid']
        matched = merged == entry['expected_head']
        if not matched and not self.config.repo(entry['repo'])['external']:
            self.tell(entry, entry['expected_head'], 'LEFT OUT',
                      [f'The PR was merged at {merged}, without this commit.', 'Ship this commit on a new branch.'],
                      key=f"left-out:{entry['expected_head']}")
        row = budget.landing_row(entry, 'landed', max(0, epoch(view['mergedAt']) - entry['first_submitted_at']),
                                 head=merged, head_matched=matched, merged_at=view['mergedAt'],
                                 merge_sha=(view['mergeCommit'] or {}).get('oid'))
        return 'landed', f"on {entry['base']}", row

    def update(self, entry, head):
        now = int(self.now())
        if entry['updating_from'] == head and now - entry['updated_at'] < UPDATE_WAIT:
            return self.wait(entry, 'branch update under way')
        if entry['updates'] >= MAX_UPDATES:
            return self.wait(entry, f"behind {entry['base']} after {MAX_UPDATES} updates")
        if self.dry_run:
            return 'update', 'would update the branch', None
        entry['updates'] += 1
        entry['updates_total'] += 1
        entry.update(updating_from=head, updated_at=now)
        self.store.settle(entry)  # before the call: a crash here must not lose the count or the new head's origin
        self.github.update_branch(entry['repo'], entry['pr'], head)
        entry['backoff'] = 0
        return 'update', f"asked GitHub to bring in {entry['base']}", None

    def is_our_update(self, entry, new_head):
        """True when the new head is the merge we asked for: two parents, the first of them the shipped commit."""
        if entry['updating_from'] != entry['expected_head']:
            return False
        parents = self.github.parents(entry['repo'], new_head)
        return len(parents) == 2 and parents[0] == entry['expected_head']

    def moved(self, entry, new_head):
        """Someone pushed past the shipped commit. bin/ship itself does so for a moment, so only a second look counts."""
        if entry['moved_to'] != new_head:
            entry['moved_to'] = new_head
            return 'wait', f'the head moved to {new_head[:12]}', None
        self.tell(entry, new_head, 'HEAD MOVED', [f"Shipped: {entry['expected_head']}",
                                                  'It will not be merged: nobody shipped this commit.'],
                  key=f'moved:{new_head}')  # once shipped, this commit still has its own packet
        return 'wake', 'a commit nobody shipped is on the branch', None

    def required(self, repo, base, rules):
        cache = self.store.read_json('rules.json', {})
        key = f'{repo}@{base}'
        known = cache.get(key)
        if not known or self.now() - known['at'] > RULES_FOR:
            known = cache[key] = {'at': int(self.now()), 'names': self.github.required(repo, base)}
            if not self.dry_run:
                self.store.write('rules.json', json.dumps(cache))
        return sorted({*known['names'], *rules['required']})

    def red(self, entry, head, failed, rules):
        if head in entry['wakes']:
            return
        excerpt, job = [], None
        for name, _, result, url in failed[:MAX_LOGS]:
            try:
                log = self.github.job_log(entry['repo'], url)
            except GitHubError as error:
                log = f'error: could not read the log of {name}: {error}'
            job = job or url
            excerpt += packet.distil(log) if log else [f'{name}: {result} {url}']
        self.tell(entry, head, 'RED', [f'Details: {job}'], failing=[name for name, *_ in failed], excerpt=excerpt,
                  repro=rules['repro'] or f"gh pr checks {entry['pr']} --repo {entry['repo']}")

    def wait(self, entry, why, now=False):
        self.escalate(entry, why, now)
        return 'wait', why, None

    def escalate(self, entry, why, now=False):
        """Tell the agent once that its change hangs: after an hour on one commit, or at once when told to."""
        if now or self.now() - entry['head_since'] >= STUCK:
            minutes = int(self.now() - entry['head_since']) // 60
            self.tell(entry, entry['expected_head'], 'STUCK', [f'{minutes} minutes on this commit.', f'Waits for: {why}'])

    def tell(self, entry, head, kind, facts, key=None, **parts):
        """Send one packet per commit, ever. It is on disk and marked before it goes, so a crash cannot send it twice."""
        key = key or head
        if key in entry['wakes'] or self.dry_run:
            return
        text = packet.build(kind, entry, head, facts, **parts)
        name = f"outbox/{entry['repo'].replace('/', '__')}-{entry['pr']}-{head[:12]}-{kind.lower().replace(' ', '-')}.md"
        self.store.write(name, text)
        entry['wakes'][key] = {'kind': kind, 'at': int(self.now()), 'lines': len(text.splitlines()), 'packet': name,
                               'sends': 0, 'status': 'failed' if entry['wake_thread'] else 'outbox'}
        self.deliver(entry, entry['wakes'][key])

    def resend(self, entry):
        for wake in entry['wakes'].values():
            if wake['status'] == 'failed' and not self.dry_run:
                self.deliver(entry, wake)

    def deliver(self, entry, wake):
        if wake['status'] != 'failed' or wake['sends'] >= MAX_SENDS:
            return
        wake.update(status='unsure', sends=wake['sends'] + 1)
        if not self.store.settle(entry):  # shipped again while we looked: this news is old
            wake['status'] = 'superseded'
            return
        text = (self.store.dir / wake['packet']).read_text()
        wake['status'], wake['detail'] = self.wake(self.config.wake_command, entry['wake_thread'], text)


def main(argv=None, github=None):
    parser = argparse.ArgumentParser(prog='siso-lander', description='Land queued changes with no model. See work/lander/README.md.')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--once', action='store_true', help='one pass, then exit')
    mode.add_argument('--daemon', action='store_true', help='a pass every --interval seconds')
    parser.add_argument('--interval', type=int, default=45)
    parser.add_argument('--dry-run', action='store_true', help='read GitHub and say what it would do; change nothing')
    parser.add_argument('--state-dir', default=str(STATE_DIR))
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    if args.interval < 1:
        parser.error('--interval must be at least 1')

    stop = []
    if args.daemon:
        signal.signal(signal.SIGTERM, lambda *_: stop.append(True))
    try:
        lander = Lander(Store(args.state_dir), github or GitHub(), Config(args.state_dir), dry_run=args.dry_run)
        while True:
            result = lander.once()
            if args.json:
                print(json.dumps(result), flush=True)
            elif result['busy']:
                print('siso-lander: another pass is running', flush=True)
            for change in [] if args.json else result['changes']:
                print(f"{change['change']}: {change['action']}: {change['why']}", flush=True)
            for _ in range(args.interval if args.daemon else 0):
                if stop:
                    break
                time.sleep(1)
            if stop or not args.daemon:
                return 0
    except (StoreError, ValueError) as error:
        print(f'siso-lander: {error}', file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 0
