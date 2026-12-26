"""Per-repo landing rules, from the state dir's config.json. A repo it does not name gets DEFAULT."""
import json
from pathlib import Path

STATE_DIR = Path.home() / '.local/state/siso-lander'
WAKE_COMMAND = ['t3', 'thread', 'send', '{thread}', '-']  # the packet goes in on stdin
DEFAULT = {
    'external': False,    # another lander merges this repo; we only watch and record
    'required': [],       # checks that must pass, on top of what GitHub's own rules name
    'owner_paths': [],    # a change under these waits for the path's owner to merge it
    'repro': None,        # the command that repeats a failure; None: read the job's log
}


class Config:
    def __init__(self, state_dir):
        path = Path(state_dir) / 'config.json'
        extra = json.loads(path.read_text()) if path.exists() else {}
        self.repos = extra.get('repos', {})
        self.wake_command = extra.get('wake_command', WAKE_COMMAND)

    def repo(self, name):
        return {**DEFAULT, **self.repos.get(name, {})}
