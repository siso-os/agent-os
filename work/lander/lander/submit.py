"""bin/ship: commit the named paths, push, open the PR, queue it for the lander, exit. It never waits for GitHub's checks."""
import argparse
import json
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path, PurePosixPath

from . import budget
from .config import STATE_DIR, Config
from .github import GitHub, GitHubError
from .reconcile import BACKOFF
from .store import Store, StoreError

FOOTER = re.compile(r'\s*<!-- siso-ship-v2 .*? -->', re.S)
ORIGIN = re.compile(r'(?:https://(?:[^/@]*@)?|ssh://git@|git@)github\.com[:/]([\w.-]+/[\w.-]+?)(?:\.git)?/?$')
GUARD = Path(__file__).resolve().parents[1] / 'private-guard'
FOOTER_PATHS = 100


class Refused(RuntimeError):
    pass


class Repo:
    def __init__(self, cwd):
        self.root = cwd
        self.root = self.git('rev-parse', '--show-toplevel').strip()

    def run(self, *args, timeout=120):
        try:
            return subprocess.run(args, cwd=self.root, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired as error:
            raise Refused(f"{' '.join(args[:2])} gave no answer in {timeout} s") from error

    def git(self, *args):
        done = self.run('git', *args)
        if done.returncode:
            raise Refused(f"git {args[0]}: {(done.stderr or done.stdout).strip()[:600]}")
        return done.stdout

    def names(self, *args):
        return {name for name in self.git(*args).split('\0') if name}

    def busy(self):
        """The half-done operation that a commit would get mixed into, or None."""
        for name in ('MERGE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD', 'rebase-merge', 'rebase-apply'):
            if (Path(self.root) / self.git('rev-parse', '--git-path', name).strip()).exists():
                return name

    def changed(self, *paths):
        """{path: two-letter status} of uncommitted changes, untracked files listed one by one."""
        rows = self.git('status', '--porcelain=v1', '-z', '--no-renames', '--untracked-files=all', '--',
                        *[f':(literal){path}' for path in paths])
        return {row[3:]: row[:2] for row in rows.split('\0') if row}


def clean_paths(given):
    paths = [part.strip().rstrip('/') for part in given.split(',') if part.strip()]
    for path in paths:
        if path.startswith('/') or '..' in PurePosixPath(path).parts or PurePosixPath(path) == PurePosixPath('.'):
            raise Refused(f'--paths takes files or folders inside the repo, not {path!r}')
    if not paths:
        raise Refused('--paths is empty')
    return sorted({str(PurePosixPath(path)) for path in paths})


def outside(files, paths):
    return sorted(f for f in files if not any(f == path or f.startswith(path + '/') for path in paths))


def listing(files):
    files = sorted(files)
    return ', '.join(files[:8]) + (f' and {len(files) - 8} more' if len(files) > 8 else '')


def plan(repo, args, paths, earlier):
    """What would be committed: {path: status}. Refuses anything the caller did not name."""
    origin = ORIGIN.match(repo.git('config', '--get', 'remote.origin.url').strip())
    if not origin or origin.group(1).lower() != args.repo.lower():
        raise Refused(f"this checkout's origin is not {args.repo}")
    if args.branch == args.base:
        raise Refused(f'{args.branch} is the base branch; ship from a branch of your own')
    here = repo.git('branch', '--show-current').strip()
    if here != args.branch:
        raise Refused(f"this checkout is on {here or 'a detached HEAD'}, not {args.branch}")
    if repo.busy():
        raise Refused(f'{repo.busy()}: finish or abort that git operation first')
    todo = repo.changed(*paths)
    clash = [path for path, status in todo.items() if 'U' in status or status in ('AA', 'DD')]
    if clash:
        raise Refused(f'unresolved conflict in {listing(clash)}')
    unnamed = [path for path, status in todo.items() if status == '??' and path not in paths]
    if unnamed:
        raise Refused(f'untracked files in a named folder: {listing(unnamed)}. Name each one in --paths, or ignore it')
    unknown = [path for path in paths if path not in todo
               and not repo.names('ls-files', '-z', '--', f':(literal){path}')
               and not any(f.startswith(path + '/') for f in todo) and path not in earlier]
    if unknown:
        raise Refused(f'no such file in git or on disk: {listing(unknown)}')
    return todo


def guard(repo, base, head):
    """The same two scans bin/land runs on what goes out: private file names, then keys in every added line."""
    own = Path(repo.root) / 'bin/private-guard'
    try:
        done = repo.run('sh', str(own if own.is_file() else GUARD), f'{base}..{head}')
        if done.returncode:
            raise Refused(f'{done.stderr.strip()}\nNothing was pushed. The commit is local: take the file out and amend it')
        done = repo.run('gitleaks', 'git', '--no-banner', '--redact', '-l', 'error', f'--log-opts={base}..{head}', repo.root)
    except FileNotFoundError as error:
        raise Refused(f'{error.filename} is not installed, so nothing was scanned or pushed') from error
    if done.returncode:
        raise Refused('gitleaks found a secret in the outgoing commits. Nothing was pushed: amend it out')


def body_with_footer(body, entry):
    paths = entry['paths']
    facts = {'v': 2, 'branch': entry['branch'], 'base': entry['base'], 'head': entry['expected_head'],
             'files': len(paths), 'paths': paths[:FOOTER_PATHS], 'wake': bool(entry['wake_thread'])}
    text = json.dumps(facts, sort_keys=True).replace('--', '\\u002d\\u002d')  # `-->` in a file name would end the comment
    return f"{FOOTER.sub('', body or '').rstrip()}\n\n<!-- siso-ship-v2 {text} -->\n".lstrip()


def ship(args, github, now):
    store, config, repo = Store(args.state_dir), Config(args.state_dir), Repo(args.cwd)
    paths = clean_paths(args.paths)
    if '\n' in args.title or not args.title.strip():
        raise Refused('--title must be one line')
    if args.wake_thread.startswith('-'):
        raise Refused('--wake-thread is not a thread id')
    body = Path(args.body_file).read_text() if args.body_file else None
    earlier = {path for e in store.queue().values() if (e['repo'], e['branch']) == (args.repo, args.branch)
               for path in e['paths']}
    todo = plan(repo, args, paths, earlier)
    others = len(repo.changed('.').keys() - todo.keys())
    if args.dry_run:
        return {'dry_run': True, 'repo': args.repo, 'branch': args.branch, 'base': args.base,
                'commit': sorted(todo), 'left_alone': others}

    remote = f'refs/remotes/origin/{args.base}'
    repo.git('fetch', '--quiet', 'origin', f'+refs/heads/{args.base}:{remote}')
    fork = repo.git('merge-base', remote, 'HEAD').strip()
    extra = outside(repo.names('diff', '-z', '--name-only', '--no-renames', fork, 'HEAD'), {*paths, *earlier})
    if extra:
        raise Refused(f'{args.branch} already carries files you did not name: {listing(extra)}')
    if todo:
        named = [f':(literal){path}' for path in sorted(todo)]
        new = [f':(literal){path}' for path, status in todo.items() if status == '??']
        if new:
            repo.git('add', '--intent-to-add', '--', *new)
        repo.git('commit', '--quiet', '--only', '-m', args.title, '--', *named)  # others' staged work stays staged
    head = repo.git('rev-parse', 'HEAD').strip()
    files = repo.names('diff', '-z', '--name-only', '--no-renames', fork, head)
    if not files:
        raise Refused(f'nothing to ship: {args.branch} is the same as {args.base}')
    extra = outside(files, {*paths, *earlier})  # a commit hook can add files of its own
    if extra:
        raise Refused(f'the commit picked up files you did not name: {listing(extra)}. Nothing was pushed')
    guard(repo, fork, head)
    repo.git('push', '--quiet', 'origin', f'{head}:refs/heads/{args.branch}')

    stamp = int(now())
    owned = config.repo(args.repo)['owner_paths']
    entry = {'repo': args.repo, 'branch': args.branch, 'base': args.base, 'title': args.title, 'paths': sorted(files),
             'wake_thread': args.wake_thread, 'expected_head': head, 'generation': uuid.uuid4().hex,
             'owner_paths': sorted({p for p in owned if any(f.startswith(p) for f in files)}),
             'first_submitted_at': stamp, 'submitted_at': stamp, 'head_since': stamp, 'next_check_at': stamp + BACKOFF[0],
             'backoff': 1, 'passes': 0, 'passes_now': 0, 'updates': 0, 'updates_total': 0, 'refusals': 0,
             'updating_from': None, 'updated_at': 0, 'moved_to': None, 'wakes': {}, 'last': None}
    found = github.find_pr(args.repo, args.branch)
    if found and found['baseRefName'] != args.base:
        raise Refused(f"PR {found['url']} targets {found['baseRefName']}, not {args.base}")
    text = body_with_footer(body if body is not None else found and found['body'], entry)
    if found:
        github.edit_pr(args.repo, found['number'], args.title, text)
    else:
        found = github.create_pr(args.repo, args.branch, args.base, args.title, text)
    entry.update(pr=found['number'], url=found['url'], github_calls=github.calls)
    entry = store.submit(entry)
    return {'dry_run': False, 'repo': args.repo, 'pr': entry['pr'], 'url': entry['url'], 'branch': args.branch,
            'head': head, 'files': len(files), 'left_alone': others, 'owner_paths': entry['owner_paths'],
            'told_before': head in entry['wakes'], 'lander_seen_sec': lander_age(store, now)}


def lander_age(store, now):
    beat = store.read_json('heartbeat.json', None)
    return int(now()) - beat['at'] if beat else None


def lander_line(age):
    if age is None:
        return 'NO LANDER HAS RUN HERE: nothing lands until bin/siso-lander does'
    return f'last lander pass {age} s ago' + (': IT LOOKS STOPPED' if age > 600 else '')


def receipt(result):
    if result['dry_run']:
        files = result['commit']
        return (f"ship: DRY RUN {result['repo']} {result['branch']} -> {result['base']}\n"
                f"Would commit {len(files)} file(s): {listing(files) or 'none, the branch as it is'}\n"
                f"Left alone: {result['left_alone']}. Not scanned, pushed or queued.")
    who = f"the owner of {', '.join(result['owner_paths'])} merges it" if result['owner_paths'] else 'it lands when green'
    news = ('this commit already had its one packet, so a repeat failure sends nothing' if result['told_before']
            else 'you hear only if it needs you')
    return (f"ship: {result['url']} at {result['head'][:12]}, {result['files']} file(s), {result['left_alone']} other change(s) left alone\n"
            f"Queued: {who}; {news}. {lander_line(result['lander_seen_sec'])}\n"
            'Done: do not poll. End this turn.')


def status(argv, now):
    parser = argparse.ArgumentParser(prog='ship status', description='The local queue. Asks GitHub nothing.')
    parser.add_argument('--state-dir', default=str(STATE_DIR))
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    store = Store(args.state_dir)
    entries = sorted(store.queue().values(), key=lambda e: e['first_submitted_at'])
    age = lander_age(store, now)
    if args.json:
        print(json.dumps({'lander_seen_sec': age, 'queue': entries, 'landed': budget.benchmark(store.rows())}))
        return 0
    print(f'ship: {len(entries)} queued; {lander_line(age)}')
    for entry in entries:
        last = entry['last'] or {'action': 'queued', 'why': 'not looked at yet'}
        print(f"{entry['repo']}#{entry['pr']} {entry['branch']}: {last['action']}: {last['why']}")
    return 0


def main(argv=None, github=None, now=time.time, cwd='.'):
    argv = sys.argv[1:] if argv is None else argv
    parser = argparse.ArgumentParser(prog='ship', description='Submit a change and exit. `ship status` shows the queue.')
    for name in ('repo', 'branch', 'title', 'paths'):
        parser.add_argument(f'--{name}', required=True)
    parser.add_argument('--base', default='main')
    parser.add_argument('--body-file')
    parser.add_argument('--wake-thread', default='', help='the T3 thread that hears about a failure')
    parser.add_argument('--state-dir', default=str(STATE_DIR))
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--json', action='store_true')
    try:
        if argv[:1] == ['status']:
            return status(argv[1:], now)
        args = parser.parse_args(argv)
        args.cwd = cwd
        result = ship(args, github or GitHub(), now)
    except (Refused, GitHubError, StoreError, OSError, ValueError) as error:
        if '--json' in argv:
            print(json.dumps({'ok': False, 'error': str(error)}))
        print(f'ship: REFUSED: {error}', file=sys.stderr)
        return 1
    print(json.dumps({'ok': True, **result}) if args.json else receipt(result))
    return 0
