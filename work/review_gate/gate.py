#!/usr/bin/env python3
"""May this commit be accepted? Only when another maker's model reviewed exactly this commit. Offline; no model is called.

    gate.py RECEIPT.json [--repo DIR] [--base origin/main] [--max-age-hours 24]

A model family misses the same things in its own work, so Claude may not pass Claude's change. The receipt:

    {"schema": "siso.review-receipt/1", "head_sha": "<40 hex>", "builder_model": "claude-opus-5-6",
     "reviewer_model": "gemini-4-neon", "verdict": "accept", "open_findings": 0, "reviewed_at": "2026-01-01T00:00:00Z"}

Refused: the same family, a model nobody here can place, a commit other than HEAD, uncommitted or untracked files, a verdict
other than accept, open findings, an old or future review, a reviewer whose family is named in the commits' own
Co-Authored-By lines, and anything that cannot be read. Exit 0 accepted, 1 refused with every reason.

The receipt is not signed. The gate stops mistakes and rubber stamps, not somebody who writes a false receipt.
"""
import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCHEMA = 'siso.review-receipt/1'
FIELDS = {'schema', 'head_sha', 'builder_model', 'reviewer_model', 'verdict', 'open_findings', 'reviewed_at'}
FAMILIES = {   # whole words of a model's name -> who made it
    'anthropic': {'anthropic', 'claude', 'opus', 'sonnet', 'haiku', 'fable'},
    'openai': {'openai', 'gpt', 'codex', 'astra', 'luna', 'sol', 'terra'},
    'google': {'google', 'gemini', 'neon', 'gemma'},
}
VENDOR_DOORS = {'claude', 'codex'}   # also names of programs that can run another maker's model
SKEW = timedelta(minutes=5)          # how far ahead a reviewer's clock may be
COAUTHOR = re.compile(r'^co-authored-by:\s*([^<\n]+)', re.I | re.M)


def family(model):
    """Who made this model, or None when the name does not say. `claude-gpt-5-6` is OpenAI's model behind Claude's door."""
    words = set(re.findall(r'[a-z]+', model.lower())) if isinstance(model, str) else set()
    for named in (words - VENDOR_DOORS, words):
        makers = {maker for maker, names in FAMILIES.items() if names & named}
        if makers:
            return makers.pop() if len(makers) == 1 else None
    return None


def git(repo, *args):
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    done = subprocess.run(['git', '-C', str(repo), *args], capture_output=True, text=True, env=env, timeout=60)
    if done.returncode:
        raise ValueError(f"git {args[0]} failed: {done.stderr.strip()[:200]}")
    return done.stdout


def worktree(repo, base):
    """HEAD and the changed files from one git call, so they describe the same moment, and who the commits say wrote them."""
    head, dirty = None, []
    for line in git(repo, 'status', '--porcelain=v2', '--branch', '--untracked-files=all', '--ignore-submodules=none').splitlines():
        if line.startswith('# branch.oid '):
            head = line.split()[-1]
        elif not line.startswith('#'):
            dirty.append(line)
    commits = git(repo, 'log', '--format=%B%x00', f'{base}..{head}', '--')
    return {'head': head, 'dirty': len(dirty), 'commits': commits.count('\0'),
            'coauthors': sorted({name.strip() for name in COAUTHOR.findall(commits)})}


def problems(receipt, tree, now, max_age=timedelta(hours=24)):
    """Every reason to refuse. Pure: an empty list is the only yes."""
    if not isinstance(receipt, dict) or receipt.get('schema') != SCHEMA:
        return [f'the receipt is not a {SCHEMA} object']
    found = [f'the receipt has no {name}' for name in sorted(FIELDS - set(receipt))]
    found += [f'the receipt has an unknown field, {name}' for name in sorted(set(receipt) - FIELDS)]
    if found:
        return found
    builder, reviewer = family(receipt['builder_model']), family(receipt['reviewer_model'])
    for role, maker in (('builder', builder), ('reviewer', reviewer)):
        if maker is None:
            found.append(f"cannot tell who made the {role}'s model, {receipt[f'{role}_model']!r}")
    if builder and builder == reviewer:
        found.append(f'{builder} reviewed its own work: the reviewer must come from another family')
    if reviewer and any(family(name) == reviewer for name in tree['coauthors']):
        found.append(f'the commits name {reviewer} as an author, so {reviewer} may not review them')
    if receipt['verdict'] != 'accept':
        found.append(f"the verdict is {receipt['verdict']!r}, not 'accept'")
    if type(receipt['open_findings']) is not int or receipt['open_findings'] != 0:
        found.append(f"open_findings is {receipt['open_findings']!r}, not 0")
    if not re.fullmatch(r'[0-9a-f]{40}', str(receipt['head_sha'])):
        found.append('head_sha is not a full lowercase commit id')
    elif receipt['head_sha'] != tree['head']:
        found.append(f"the review is of {receipt['head_sha'][:12]}, and HEAD is {str(tree['head'])[:12]}")
    if tree['dirty']:
        found.append(f"{tree['dirty']} changed or untracked files are not in the reviewed commit")
    if not tree['commits']:
        found.append('HEAD adds no commit to the base, so there is nothing to accept')
    try:
        age = now - datetime.strptime(receipt['reviewed_at'], '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)
        if age > max_age:
            found.append(f'the review is {age.total_seconds() / 3600:.1f} hours old')
        elif age < -SKEW:
            found.append('the review is dated in the future')
    except (TypeError, ValueError):
        found.append('reviewed_at is not a UTC time like 2026-01-01T00:00:00Z')
    return found


def main(argv=None, now=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('receipt', type=Path)
    parser.add_argument('--repo', type=Path, default=Path('.'))
    parser.add_argument('--base', default='origin/main')
    parser.add_argument('--max-age-hours', type=float, default=24)
    args = parser.parse_args(argv)
    head = None
    try:
        tree = worktree(args.repo, args.base)
        head = tree['head']
        found = problems(json.loads(args.receipt.read_text()), tree, now or datetime.now(timezone.utc),
                         timedelta(hours=args.max_age_hours))
    except (OSError, ValueError, OverflowError, subprocess.SubprocessError) as error:
        found = [f'could not check: {error}']
    print(json.dumps({'accepted': not found, 'head': head, 'problems': found}, sort_keys=True))
    return int(bool(found))


if __name__ == '__main__':
    sys.exit(main())
