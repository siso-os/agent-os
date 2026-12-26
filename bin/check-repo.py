#!/usr/bin/env python3
"""Is this repo still what it says it is? Layout, sources, import edges, single copies and private data. Offline, no packages.

    check-repo.py            every problem, one a line; exit 1 if there is one
    check-repo.py --root D   the same for another checkout
"""
import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT_FILES = {'README.md', 'LICENSE', 'AGENTS.md', 'SOURCES.json', 'layers.json', 'ECOSYSTEM.json', 'site-facts.json'}
ROOT_MAY = ROOT_FILES | {'.gitignore'}
LICENSES = {'MIT', 'Apache-2.0', 'BSD-2-Clause', 'BSD-3-Clause', 'ISC', '0BSD'}
CODE = {'.py', '.mjs', '.cjs', '.js', '.ts', '.tsx', '.sh', '.rs', '.c', '.swift'}
RELATIVE = re.compile(r'(?<![\w./*-])(?:\.\./)+[\w.-][\w./-]*')
NAMED = re.compile(r'^\s*(?:from|import)\s+(runtime|fleet|work|_archive)\b', re.M)
ARCHIVED = '_archive'
ARCHIVE = re.compile(rf'^.*\b(?:import|from|require|source|exec|sys\.path|open|spawn)\b.*(?<!\w){ARCHIVED}/.*$', re.M)
JOINED = re.compile(r"""['"`]\s*\+\s*['"`]|['"],\s*['"]""")

# Names that are plainly made up, so a fixture can hold a path or an address.
MADE_UP = 'user|you|me|x|a|u|someone|runner|agent|alice|dev|fixture-person|linuxbrew'
PRIVATE = {
    'home path': re.compile(rf'[/]Users/|/home/(?!(?:{MADE_UP})\b)[a-z][\w.-]*/|[A-Z]:\\+Users\\+(?!(?:{MADE_UP})\b)\w+|/-Users-(?!you\b)\w+', re.I),
    'private host': re.compile(r'\btail[0-9a-f]{6}\b|\b(?!(?:example|host|tail1234|tail5678)\.)[\w-]+\.ts\.net\b'),
    'private address': re.compile(r'\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b(?<!100\.64\.0\.0)(?<!100\.64\.0\.42)'),
    'key block': re.compile(r'-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----\s*[A-Za-z0-9+/=]{20}'),
    'token': re.compile(r'\b(?:gh[pousr]_[A-Za-z0-9]{36}|github_pat_\w{40}|sk-(?:ant-|proj-|live-)[\w-]{24}|AKIA[0-9A-Z]{16}|xox[baprs]-[\w-]{16}|AIza[\w-]{35})'),
    'email': re.compile(r'\b[\w.%+-]+@(?!(?:[\w-]+\.)*(?:example\.(?:com|org|net)|sisolabs\.space)\b)(?!github\.com|anthropic\.com)'
                        r'(?:[\w-]+\.)+(?!(?:example|invalid|test|png|git)\b)[a-z]{2,12}\b', re.I),
}
JOINED_TOO = ('home path', 'private host', 'private address')  # split in two to pass a scanner is still private
SECRET_FILE = re.compile(r'(?:^|/)(?:\.env(?!.*(?:example|sample|template)$)[^/]*|[^/]+\.(?:pem|p12|pfx|key|keystore)|id_(?:rsa|ed25519))$')


def files_of(root):
    done = subprocess.run(['git', '-C', str(root), 'ls-files', '-z', '--cached', '--others', '--exclude-standard'], capture_output=True, text=True)
    if done.returncode:
        raise SystemExit(f'check-repo: {root} is not a git checkout: {done.stderr.strip()}')
    return sorted(name for name in set(done.stdout.split('\0')) if name and os.path.lexists(root / name))


def layout(root, files, layers):
    allowed = {layer['folder'] for layer in layers['layers']}
    folders = {name.split('/')[0] for name in files if '/' in name} - {'.github'}
    top = {name for name in files if '/' not in name}
    if len(folders) > min(layers['maxTopLevelFolders'], 6):
        yield f'layout: {len(folders)} top-level folders, and 6 is the most'
    yield from (f'layout: {name}/ is not in layers.json' for name in sorted(folders - allowed))
    yield from (f'layout: {name}/ is in layers.json and not here' for name in sorted(allowed - folders))
    yield from (f'layout: {name} is missing' for name in sorted(ROOT_FILES - top))
    yield from (f'layout: {name} does not belong at the root' for name in sorted(top - ROOT_MAY))


def sources(root, files, _):
    listed = json.loads((root / 'SOURCES.json').read_text())
    homes = {'fleet'} | {'/'.join(name.split('/')[:2]) for name in files if name.startswith(('runtime/', 'work/'))}
    known = [row['path'] for row in listed['sources'] + listed['original']]
    yield from (f'sources: {path} is not in SOURCES.json' for path in sorted(homes - set(known)))
    yield from (f'sources: {path} is in SOURCES.json and not here' for path in sorted(set(known) - homes))
    yield from (f'sources: {path} is listed twice' for path in sorted({path for path in known if known.count(path) > 1}))
    for row in listed['sources'] + listed['external']:
        if not re.fullmatch(r'[0-9a-f]{40}', row.get('commit', '')):
            yield f"sources: {row['name']} needs a full commit id"
        if not re.fullmatch(r'\d{4}-\d\d-\d\d', row.get('date', '')):
            yield f"sources: {row['name']} needs a date"
        if row.get('license') not in LICENSES:
            yield f"sources: {row['name']} has licence {row.get('license')!r}, which is not on the list"
        if 'path' in row and f"{row['path']}/LICENSE" not in files:
            yield f"sources: {row['path']}/LICENSE is missing"
        if row.get('vendored') and row in listed['external']:
            yield f"sources: {row['name']} is external, so it is never copied in"


def edges(root, files, layers):
    may = {layer['folder']: {layer['folder'], *layer['mayImport']} for layer in layers['layers']}
    for name in files:
        home, path = name.split('/')[0], root / name
        if path.is_symlink():
            target = os.path.relpath(path.resolve(), root.resolve()).split('/')[0]
            if target not in may.get(home, ()):
                yield f'edges: {name} links to {target}/'
            continue
        if home not in may or home in ('docs', '_archive'):
            continue
        data = path.read_bytes()
        if not (path.suffix in CODE or data.startswith(b'#!')):
            continue
        text = data.decode(errors='replace')
        reached = {}
        for found in RELATIVE.finditer(text):
            target = os.path.normpath(os.path.join(os.path.dirname(name), found.group()))
            top = target.split('/')[0]
            if top in may and top != home and (root / target).exists():
                reached.setdefault(top, text.count('\n', 0, found.start()) + 1)
        for found in NAMED.finditer(text):
            if found.group(1) != home and not (path.parent / f'{found.group(1)}.py').exists():
                reached.setdefault(found.group(1), text.count('\n', 0, found.start(1)) + 1)
        found = ARCHIVE.search(text)
        if found:
            reached.setdefault('_archive', text.count('\n', 0, found.start()) + 1)
        yield from (f'edges: {name}:{line} uses {top}/, and {home}/ may not' for top, line in sorted(reached.items()) if top not in may[home])


def copies(root, files, layers):
    for base, home in layers['singleCopy'].items():
        found = [name for name in files if name.split('/')[-1] == base]
        if found != [home]:
            yield f"copies: {base} belongs only at {home}; found {', '.join(found) or 'none'}"


def private(root, files, _):
    for name in files:
        if name == 'bin/check-repo.py':  # the rules themselves
            continue
        if SECRET_FILE.search(name):
            yield f'private: {name} looks like a secret file'
        path = root / name
        text = os.readlink(path) if path.is_symlink() else path.read_bytes().decode('utf-8', errors='replace')
        joined = JOINED.sub('', text)
        for kind, rule in PRIVATE.items():
            found = rule.search(text)
            if found:  # the value itself is never printed: this log is public
                yield f'private: {name}:{text.count(chr(10), 0, found.start()) + 1} holds a {kind}'
            elif kind in JOINED_TOO and rule.search(joined):
                yield f'private: {name} holds a {kind} split into pieces'


CHECKS = (layout, sources, edges, copies, private)


def problems(root):
    root = Path(root)
    files = files_of(root)
    layers = json.loads((root / 'layers.json').read_text())
    return len(files), [problem for check in CHECKS for problem in check(root, files, layers)]


def main():
    parser = argparse.ArgumentParser(description='Check the layout, sources, import edges, single copies and private data.')
    parser.add_argument('--root', default=Path(__file__).resolve().parents[1])
    root = parser.parse_args().root
    count, found = problems(root)
    # Keep the existing workspace safety checks independent of the tracked inventory.
    check = Path(__file__).with_name('emit-site-facts.py')
    done = subprocess.run([sys.executable, '-B', str(check), '--root', root, '--check'], capture_output=True, text=True)
    if done.returncode:
        found.append('inspection: ' + done.stderr.strip())
    print('\n'.join(found) or f'check-repo: {count} files, {len(CHECKS) + 1} checks, no problems')
    return bool(found)


if __name__ == '__main__':
    sys.exit(main())
