#!/usr/bin/env python3
"""Can this machine delete its own copy of the kit? Compares it with Agent OS byte for byte. Deletes nothing.

    parity_check.py HOST_KIT_DIR [--canonical AGENT_OS_CHECKOUT]

HOST_KIT_DIR holds hooks/ and bin/. Files are matched by the path under those folders:

    only_in_host     Agent OS has no such file
    diverged_hash    Agent OS has it with other bytes or another executable bit
    still_needed     the same, but a file that has to stay names it, so deleting it could break that file
    ready_to_retire  the same, and nothing that stays names it: safe to delete once the release is installed

`cutover_ready` is true only when every host file is ready. A checkout with uncommitted changes in the compared folders is
refused: a release is a commit. Exit 0 ready to cut over, 1 not yet, 2 could not compare.
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

HOMES = {'hooks': ('runtime/hooks/hooks',), 'bin': ('runtime/hooks/bin', 'bin', 'fleet/bin')}
SKIP = {'__pycache__', 'node_modules', '.git'}


class CannotCompare(RuntimeError):
    pass


def walk(top):
    """{path under top: file}. An unreadable folder stops the run: a file nobody saw must not look like no file."""
    def stop(error):
        raise CannotCompare(f'cannot read {error.filename}: {error.strerror}')
    found = {}
    for folder, names, files in os.walk(top, onerror=stop):
        for name in [n for n in names if (Path(folder) / n).is_symlink()]:
            raise CannotCompare(f'{Path(folder) / name} links to a folder; compare what it points to')
        names[:] = sorted(set(names) - SKIP)
        found.update({(Path(folder) / name).relative_to(top).as_posix(): Path(folder) / name for name in files})
    return found


def seal(path):
    """What makes two files the same: the bytes and whether they run."""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest(), os.access(path, os.X_OK)
    except OSError as error:
        raise CannotCompare(f'cannot read {path}: {error.strerror}') from error


def commit_of(root):
    """The commit being compared, or None for an unpacked release, which has no git."""
    if not (root / '.git').exists():
        return None
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}

    def git(*args):
        done = subprocess.run(['git', '-C', str(root), *args], capture_output=True, text=True, env=env)
        if done.returncode:
            raise CannotCompare(f'git {args[0]}: {done.stderr.strip()[:200]}')
        return done.stdout.strip()
    homes = [home for each in HOMES.values() for home in each if (root / home).is_dir()]
    if git('status', '--porcelain', '--untracked-files=all', '--', *homes):
        raise CannotCompare(f'{root} has uncommitted changes in {", ".join(homes)}')
    return git('rev-parse', 'HEAD')


def names(text, path):
    """Does this text name that file? By its file name or, for an import without an ending, its stem in quotes."""
    name, stem = re.escape(path.name), re.escape(path.stem)
    return bool(re.search(rf'(?<![\w.-]){name}(?![\w-])|[/"\']{stem}["\']|\bimport\s+{stem}\b|\bfrom\s+{stem}\b', text))


def compare(host, canonical):
    host, canonical = Path(host).resolve(), Path(canonical).resolve()
    if host == canonical or canonical in host.parents and any(host.is_relative_to(canonical / h) for each in HOMES.values() for h in each):
        raise CannotCompare('the host kit is the canonical copy itself')
    commit = commit_of(canonical)
    if not walk(canonical / HOMES['hooks'][0]):
        raise CannotCompare(f'{canonical} has no hooks, so it is not an Agent OS checkout')
    only, diverged, same, files = [], [], {}, {}
    for kind, homes in HOMES.items():
        for name, path in sorted(walk(host / kind).items() if (host / kind).is_dir() else ()):
            key, mine = f'{kind}/{name}', seal(path)
            files[key] = path
            theirs = {f'{home}/{name}': seal(canonical / home / name) for home in homes if (canonical / home / name).is_file()}
            if not theirs:
                only.append({'path': key, 'sha256': mine[0]})
            elif mine not in theirs.values():
                diverged.append({'path': key, 'sha256': mine[0], 'executable': mine[1], 'canonical': [
                    {'path': where, 'sha256': seen[0], 'executable': seen[1]} for where, seen in theirs.items()]})
            else:
                same[key] = {'path': key, 'sha256': mine[0], 'canonical': next(w for w, seen in theirs.items() if seen == mine)}
    if not files:
        raise CannotCompare(f'{host} has no file under hooks/ or bin/')
    needed, look = {}, [row['path'] for row in only + diverged]
    while look:   # a file that stays keeps what it names, and that keeps what it names
        by = look.pop()
        text = files[by].read_text(errors='replace')
        for key in same:
            if key not in needed and names(text, files[key]):
                needed[key] = by
                look.append(key)
    ready = [row for key, row in same.items() if key not in needed]
    return {'schema': 'siso.kit-parity/1', 'canonical_commit': commit, 'cutover_ready': len(ready) == len(files),
            'only_in_host': only, 'diverged_hash': diverged,
            'still_needed': [{**same[key], 'needed_by': by} for key, by in sorted(needed.items())], 'ready_to_retire': ready}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('host', type=Path)
    parser.add_argument('--canonical', type=Path, default=Path(__file__).resolve().parents[2])
    args = parser.parse_args(argv)
    try:
        result = compare(args.host, args.canonical)
    except CannotCompare as error:
        print(f'parity-check: {error}', file=sys.stderr)
        return 2
    print(json.dumps(result, indent=1))
    return int(not result['cutover_ready'])


if __name__ == '__main__':
    sys.exit(main())
