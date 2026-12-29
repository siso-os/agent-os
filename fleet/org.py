#!/usr/bin/env python3
"""siso-org: who owns this? One standing owner for every domain, repo and path, checked before any answer.

    siso-org check                          every problem, one a line; exit 1 if there is one
    siso-org who agent-os                   owner of a repo: OWNER/REPO, or its short name when only one repo has it
    siso-org who agent-os/docs/x.md         owner of a path in it
    siso-org roster                         every owner, its host, domains and claims

The registry is --org FILE, else $SISO_FLEET_ORG, else the made-up example next to this file (it says so). Its shape is
org.schema.json. A claim is `**` (the whole repo), a file, or a folder with everything under it. `except` cuts out what
another owner holds. Capitals do not count. `who` and `roster` refuse to answer from a registry that fails `check`.
"""
import argparse
import json
import os
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
EXAMPLE = HERE / 'org.example.json'
TYPES = {'object': dict, 'array': list, 'string': str}


def misfits(value, rule, at='org'):
    """The part of JSON Schema that org.schema.json uses, so the schema file is the only place the shape is written."""
    kind = TYPES.get(rule.get('type'))
    if kind and not isinstance(value, kind):
        yield f"{at} must be {rule['type']}"
        return
    if 'enum' in rule and value not in rule['enum']:
        yield f"{at} must be one of {rule['enum']}"
    if 'pattern' in rule and ('\n' in value or not re.search(rule['pattern'], value)):
        yield f'{at} has a value that does not fit: {value!r}'
    if kind is dict:
        yield from (f'{at} has no {name}' for name in rule.get('required', ()) if name not in value)
        for name, inner in value.items():
            if name in rule['properties']:
                yield from misfits(inner, rule['properties'][name], f'{at}.{name}')
            else:
                yield f'{at} has an unknown field, {name}'
    if kind is list:
        if len(value) < rule.get('minItems', 0):
            yield f'{at} is empty'
        if rule.get('uniqueItems') and len({str(item).lower() for item in value}) != len(value):
            yield f'{at} names something twice'
        for i, item in enumerate(value):
            yield from misfits(item, rule['items'], f'{at}[{i}]')


def parts(path):
    """A claim as folder names: `**` is (), and `a/b/**` is the same claim as `a/b`."""
    return tuple(part for part in path.lower().split('/') if part != '**')


def under(path, folder):
    return path[:len(folder)] == folder


def covers(claim, path):
    return under(path, claim['at']) and not any(under(path, cut) for cut in claim['cuts'])


def claims_of(org):
    return [{'owner': owner['id'], 'repo': claim['repo'].lower(), 'path': claim['path'], 'at': parts(claim['path']),
             'cuts': [parts(cut) for cut in claim.get('except', ())]} for owner in org['owners'] for claim in owner['claims']]


def doubles(names):
    return sorted({name for name in names if names.count(name) > 1})


def problems(org):
    """Every reason this registry cannot say who owns what. Nothing here means every path in every repo has exactly one owner."""
    shape = list(misfits(org, json.loads((HERE / 'org.schema.json').read_text())))
    if shape:
        return shape
    found = [f'owner {name} is listed twice' for name in doubles([owner['id'] for owner in org['owners']])]
    held = [(domain, owner['id']) for owner in org['owners'] for domain in owner['domains']]
    for domain in org['domains']:
        who = [name for held_domain, name in held if held_domain == domain]
        if len(who) != 1:
            found.append(f"domain {domain} has {'two standing owners: ' + ', '.join(who) if who else 'no owner'}")
    found += [f'{name} owns {domain}, which is not in domains' for domain, name in held if domain not in org['domains']]
    found += [f"{owner['id']} runs on {owner['host']}, which is not in hosts" for owner in org['owners'] if owner['host'] not in org['hosts']]

    claims, repos = claims_of(org), {repo.lower(): repo for repo in org['repos']}
    found += [f"{c['owner']} claims {c['repo']}, which is not in repos" for c in claims if c['repo'] not in repos]
    for c in claims:
        for cut in c['cuts']:
            if not under(cut, c['at']) or cut == c['at']:
                found.append(f"{c['owner']} cuts {'/'.join(cut)} out of {c['repo']} {c['path']}, which does not hold it")
    for i, a in enumerate(claims):
        for b in claims[i + 1:]:
            if a['repo'] != b['repo'] or not (under(a['at'], b['at']) or under(b['at'], a['at'])):
                continue
            inner = max(a['at'], b['at'], key=len)   # one holds the other, so what both cover starts here
            if covers(a, inner) and covers(b, inner):
                found.append(f"{a['owner']} and {b['owner']} both claim {repos.get(a['repo'], a['repo'])} {'/'.join(inner) or '**'}")
    for key, repo in repos.items():
        mine = [c for c in claims if c['repo'] == key]
        # Covered at the root and at every cut means covered everywhere: a path loses its owner only at a cut.
        for spot in [()] + sorted({cut for c in mine for cut in c['cuts']}):
            if not any(covers(c, spot) for c in mine):
                found.append(f"{repo} {'/'.join(spot) or '(what nobody claims by name)'} has no owner")
    return found


def find(org, asked):
    """(repo, path parts) for OWNER/REPO[/path] or REPO[/path]; ValueError when no repo, or more than one, fits."""
    asked = asked.strip().strip('/')
    if any(part in ('', '.', '..') or any(ch in part for ch in '*?[]\\') for part in asked.split('/')):
        raise ValueError(f'{asked!r} is not a repo or a plain path in one')
    hits = [(repo, asked[len(name):]) for repo in org['repos'] for name in (repo, repo.split('/')[1])
            if (asked.lower() + '/').startswith(name.lower() + '/')]
    full = [hit for hit in hits if (asked.lower() + '/').startswith(hit[0].lower() + '/')]
    hits = full or hits
    if len({repo for repo, _ in hits}) != 1:
        raise ValueError(f"{asked} fits {', '.join(repo for repo, _ in hits) or 'no repo in the registry'}")
    return hits[0][0], parts(hits[0][1].strip('/')) if hits[0][1].strip('/') else ()


def who(org, asked):
    repo, path = find(org, asked)
    mine = [c for c in claims_of(org) if c['repo'] == repo.lower()]
    owner = next(c['owner'] for c in mine if covers(c, path))
    row = next(o for o in org['owners'] if o['id'] == owner)
    inside = [{'path': c['path'], 'owner': c['owner']} for c in mine if c['owner'] != owner and under(c['at'], path)]
    return {'repo': repo, 'path': '/'.join(path) or '**', 'owner': owner, 'host': row['host'], 'held_by_others': inside}


def main(argv=None):
    parser = argparse.ArgumentParser(prog='siso-org', description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--org', type=Path, help='the registry file')
    parser.add_argument('--json', action='store_true')
    verbs = parser.add_subparsers(dest='verb', required=True)
    verbs.add_parser('check')
    verbs.add_parser('who').add_argument('asked', metavar='repo-or-path')
    verbs.add_parser('roster')
    args = parser.parse_args(argv)
    path = args.org or Path(os.environ.get('SISO_FLEET_ORG') or EXAMPLE)
    if not args.org and not os.environ.get('SISO_FLEET_ORG'):
        print('siso-org: no --org or SISO_FLEET_ORG, so this is the made-up example', file=sys.stderr)
    try:
        org = json.loads(path.read_text())
    except (OSError, ValueError) as error:
        print(f'siso-org: cannot read the registry: {error}', file=sys.stderr)
        return 2
    found = problems(org)
    if found or args.verb == 'check':
        if args.json:
            print(json.dumps({'ok': not found, 'problems': found}))
        else:
            print('\n'.join(found) or f"siso-org: {len(org['owners'])} owners, {len(org['domains'])} domains, {len(org['repos'])} repos, no problems",
                  file=sys.stderr if found and args.verb != 'check' else sys.stdout)
        return int(bool(found))
    if args.verb == 'roster':
        if args.json:
            print(json.dumps(org['owners']))
        for owner in () if args.json else org['owners']:
            print(f"{owner['id']}  on {owner['host']}  domains: {', '.join(owner['domains'])}")
            for claim in owner['claims']:
                cuts = f"  except {', '.join(claim['except'])}" if claim.get('except') else ''
                print(f"    {claim['repo']}  {claim['path']}{cuts}")
        return 0
    try:
        answer = who(org, args.asked)
    except ValueError as error:
        print(f'siso-org: {error}', file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(answer))
    else:
        print(f"{answer['owner']}  on {answer['host']}  ({answer['repo']} {answer['path']})")
        for row in answer['held_by_others']:
            print(f"    except {row['path']}: {row['owner']}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
