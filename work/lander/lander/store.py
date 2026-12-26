"""The durable queue and its neighbours: one folder, plain JSON, no server.

queue.json      changes on their way to main       metrics.jsonl   one row per finished change
outbox/         every failure packet, as sent      heartbeat.json  when the lander last ran
"""
import contextlib
import fcntl
import json
import os
import tempfile
from pathlib import Path


class StoreError(RuntimeError):
    pass


def key_of(repo, pr):
    return f'{repo}#{pr}'


class Store:
    def __init__(self, state_dir):
        self.dir = Path(state_dir)
        self.queue_path = self.dir / 'queue.json'
        self.metrics_path = self.dir / 'metrics.jsonl'

    @contextlib.contextmanager
    def lock(self, name='queue', wait=True):
        """Yield True while holding the lock; with wait=False, yield False when another process has it."""
        self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(self.dir / f'{name}.lock', 'w') as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
            except BlockingIOError:
                yield False
                return
            yield True

    def write(self, name, text):
        """Replace a file whole: a crash leaves the old one or the new one, never half of either."""
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f'.{path.name}.')
        try:
            with os.fdopen(fd, 'w') as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
        except BaseException:
            os.unlink(tmp)
            raise
        return path

    def read_json(self, name, default):
        try:
            return json.loads((self.dir / name).read_text())
        except FileNotFoundError:
            return default
        except ValueError as error:
            raise StoreError(f'{self.dir / name} is not readable JSON ({error}); left as it is') from error

    def queue(self):
        return self.read_json('queue.json', {'version': 1, 'entries': {}})['entries']

    def _save(self, entries):
        self.write('queue.json', json.dumps({'version': 1, 'entries': entries}, indent=1, sort_keys=True) + '\n')

    def submit(self, entry):
        """Add a change, or replace it when shipped again. What was already spent and sent on it is kept."""
        with self.lock():
            entries = self.queue()
            key = key_of(entry['repo'], entry['pr'])
            old = entries.get(key)
            if old:
                entry = {**entry, 'paths': sorted({*old['paths'], *entry['paths']}),
                         **{k: old[k] for k in ('first_submitted_at', 'wakes', 'github_calls', 'passes', 'updates_total')}}
            entries[key] = entry
            self._save(entries)
            return entry

    def settle(self, entry, row=None):
        """Save what the lander learned about one change; with a metrics row, the change is finished and leaves.

        False when the change was shipped again meanwhile: the newer submission stays, plus what was spent and sent.
        """
        key = key_of(entry['repo'], entry['pr'])
        with self.lock():
            entries = self.queue()
            current = entries.get(key)
            if current is None:
                return False
            same = current['generation'] == entry['generation']
            if not same:
                current.update({k: entry[k] for k in ('wakes', 'github_calls', 'passes', 'updates_total')})
            elif row:
                self._append_once(row)
                del entries[key]
            else:
                entries[key] = entry
            self._save(entries)
            return same

    def rows(self):
        try:
            lines = self.metrics_path.read_text().splitlines()
        except FileNotFoundError:
            return []
        rows = []
        for line in lines:
            with contextlib.suppress(ValueError):  # a crash can cut the last row short
                rows.append(json.loads(line))
        return rows

    def _append_once(self, row):
        """A crash between the row and the queue replays the row; its id keeps it single."""
        if any(r.get('id') == row['id'] for r in self.rows()):
            return
        with open(self.metrics_path, 'a+b') as handle:
            if handle.tell():
                handle.seek(-1, os.SEEK_END)
                if handle.read(1) != b'\n':
                    handle.write(b'\n')
            handle.write((json.dumps(row, sort_keys=True) + '\n').encode())
            handle.flush()
            os.fsync(handle.fileno())
