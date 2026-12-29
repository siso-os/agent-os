#!/usr/bin/env python3
"""Which agent threads need somebody? Reads one JSON snapshot and changes nothing.

    thread_health.py SNAPSHOT.json [--now 2026-01-01T00:00:00Z]        `-` reads stdin

    {"now": "...", "threads": [...], "leases": [...]}

A thread uses T3's own names: threadId, status, updatedAt, itemCount, usedTokens (or tokenUsage.usedTokens),
pendingRequestCount, delegatedFrom, settledAt, and compactedAt. Add standingOwnerOf: ["domain"] for a standing owner.
A lease is a row of `siso-lease-plane --json list`: id, owner, repo, paths, expires_at_iso.

    uncompacted      over 350,000 tokens or 4,000 items, and not compacted since it last moved
    frozen_child     a delegated thread waiting on a request, or active and silent for more than 30 minutes
    lease_overlap    two owners hold leases on the same path of one repo
    duplicate_owner  two active threads both own one domain

What a thread did not report is listed under `unmeasured`, never counted as healthy. To read a live T3 database instead,
use bin/t3-fleet-audit. Exit 0 nothing found, 1 findings, 2 the snapshot cannot be read.
"""
import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / 'tools'))
from control_plane.leases import overlapping_paths  # noqa: E402

MAX_TOKENS = 350_000
MAX_ITEMS = 4_000
STALE_MIN = 30
ACTIVE = {'queued', 'preparing', 'starting', 'running', 'waiting'}
KNOWN = ACTIVE | {'idle', 'completed', 'interrupted', 'failed', 'cancelled', 'rolled_back'}


class BadSnapshot(ValueError):
    pass


def when(value, what):
    """A time with its zone. T3 writes milliseconds, the lease plane whole seconds."""
    try:
        at = datetime.fromisoformat(re.sub(r'Z$', '+00:00', value))
    except (TypeError, ValueError):
        raise BadSnapshot(f'{what} is not a time: {value!r}') from None
    if at.tzinfo is None:
        raise BadSnapshot(f'{what} has no time zone: {value!r}')
    return at


def count(row, name, what):
    value = row.get(name)
    if value is not None and (type(value) is not int or value < 0):
        raise BadSnapshot(f'{what}.{name} is not a count: {value!r}')
    return value


def rows(snapshot, name, key):
    listed = snapshot.get(name)
    if not isinstance(listed, list) or not all(isinstance(row, dict) and isinstance(row.get(key), str) and row[key] for row in listed):
        raise BadSnapshot(f'{name} must be a list of objects that each have {key}')
    return listed


def threads_of(snapshot, now):
    seen = set()
    for row in rows(snapshot, 'threads', 'threadId'):
        name = row['threadId']
        if name in seen:
            raise BadSnapshot(f'thread {name} is listed twice')
        seen.add(name)
        if row.get('status') not in KNOWN:
            raise BadSnapshot(f"{name} has an unknown status: {row.get('status')!r}")
        used = row if 'usedTokens' in row else row.get('tokenUsage') or {}
        owns = row.get('standingOwnerOf') or []
        if not isinstance(used, dict) or not isinstance(owns, list) or not all(isinstance(domain, str) for domain in owns):
            raise BadSnapshot(f'{name} has a tokenUsage or standingOwnerOf of the wrong shape')
        moved = when(row['updatedAt'], f'{name}.updatedAt') if row.get('updatedAt') else None
        compacted = when(row['compactedAt'], f'{name}.compactedAt') if row.get('compactedAt') else None
        yield {'id': name, 'active': row['status'] in ACTIVE, 'settled': bool(row.get('settledAt')), 'child': bool(row.get('delegatedFrom')),
               'tokens': count(used, 'usedTokens', name), 'items': count(row, 'itemCount', name),
               'pending': count(row, 'pendingRequestCount', name), 'owns': {domain.lower() for domain in owns},
               'silent': None if moved is None else (now - moved).total_seconds() / 60,
               'compacted': bool(compacted and moved and compacted >= moved)}


def leases_of(snapshot, now):
    for row in rows(snapshot, 'leases', 'id'):
        if not all(isinstance(row.get(name), str) and row[name] for name in ('owner', 'repo')) \
                or not isinstance(row.get('paths'), list) or not all(isinstance(path, str) for path in row['paths']):
            raise BadSnapshot(f"lease {row['id']} needs an owner, a repo and paths")
        if not row.get('expires_at_iso') or when(row['expires_at_iso'], f"lease {row['id']}") > now:
            yield row


def analyze(snapshot, now=None):
    """{'ok', 'findings', 'unmeasured'}. Pure: the snapshot's own clock is used unless one is given."""
    if not isinstance(snapshot, dict):
        raise BadSnapshot('the snapshot is not an object')
    now = now or when(snapshot.get('now'), 'now')
    threads, leases = list(threads_of(snapshot, now)), list(leases_of(snapshot, now))
    found, unmeasured = [], []
    for t in threads:
        if t['settled'] and not t['active']:
            continue
        blind = [name for name in ('tokens', 'items') if t[name] is None]
        over = [f"{t[name]:,} {name}" for name, most in (('tokens', MAX_TOKENS), ('items', MAX_ITEMS)) if (t[name] or 0) > most]
        if over and not t['compacted']:
            found.append({'kind': 'uncompacted', 'threads': [t['id']], 'why': ' and '.join(over)})
        if t['child']:
            blind += [name for name in ('pending',) + (('silent',) if t['active'] else ()) if t[name] is None]
            why = [f"{t['pending']} requests wait for an answer"] if t['pending'] else []
            if t['active'] and (t['silent'] or 0) > STALE_MIN:
                why.append(f"no progress for {t['silent']:.0f} minutes")
            if why:
                found.append({'kind': 'frozen_child', 'threads': [t['id']], 'why': ' and '.join(why)})
        if blind:
            unmeasured.append({'thread': t['id'], 'missing': blind})
    for i, a in enumerate(leases):
        for b in leases[i + 1:]:
            if a['owner'] != b['owner'] and a['repo'].lower() == b['repo'].lower():
                both = overlapping_paths(tuple(a['paths']), tuple(b['paths']))
                if both:
                    found.append({'kind': 'lease_overlap', 'leases': [a['id'], b['id']], 'why': f"{a['owner']} and {b['owner']} both hold "
                                  f"{a['repo']}: {'; '.join(' / '.join(pair) for pair in both[:5])}"})
    for domain in sorted({domain for t in threads for domain in t['owns']}):
        owners = sorted(t['id'] for t in threads if domain in t['owns'] and t['active'])
        if len(owners) > 1:
            found.append({'kind': 'duplicate_owner', 'threads': owners, 'why': f'{len(owners)} active threads own {domain}'})
    return {'ok': not found, 'findings': found, 'unmeasured': unmeasured, 'checked': {'threads': len(threads), 'leases': len(leases)}}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('snapshot')
    parser.add_argument('--now', help="use this time, not the snapshot's own")
    args = parser.parse_args(argv)
    try:
        text = sys.stdin.read() if args.snapshot == '-' else Path(args.snapshot).read_text()
        result = analyze(json.loads(text), when(args.now, '--now') if args.now else None)
    except (OSError, ValueError) as error:
        print(f'thread-health: {error}', file=sys.stderr)
        return 2
    print(json.dumps(result, indent=1))
    return int(not result['ok'])


if __name__ == '__main__':
    sys.exit(main())
