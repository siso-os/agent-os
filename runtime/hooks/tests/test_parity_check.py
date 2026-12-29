"""parity_check against made-up kits: what may be deleted, what may not, and when it must not say."""
import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HOOKS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HOOKS))

import parity_check as pc  # noqa: E402


class Parity(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.host, self.ours = Path(folder.name) / 'host', Path(folder.name) / 'ours'
        self.put(self.ours / 'runtime/hooks/hooks', {'guard.mjs': "import './lib/common.mjs'", 'lib/common.mjs': 'shared'})
        self.put(self.ours / 'runtime/hooks/bin', {'seats': 'seats'}, run=True)
        self.put(self.ours / 'fleet/bin', {'room': 'room'}, run=True)

    def put(self, top, files, run=False):
        for name, text in files.items():
            path = top / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
            path.chmod(0o755 if run else 0o644)

    def groups(self):
        result = pc.compare(self.host, self.ours)
        return result['cutover_ready'], {k: [r['path'] for r in result[k]] for k in ('only_in_host', 'diverged_hash', 'still_needed', 'ready_to_retire') if result[k]}

    def test_an_equal_kit_can_go(self):
        self.put(self.host / 'hooks', {'guard.mjs': "import './lib/common.mjs'", 'lib/common.mjs': 'shared'})
        self.put(self.host / 'bin', {'seats': 'seats', 'room': 'room'}, run=True)
        self.assertEqual(self.groups(), (True, {'ready_to_retire': ['hooks/guard.mjs', 'hooks/lib/common.mjs', 'bin/room', 'bin/seats']}))

    def test_other_bytes_another_mode_and_an_unknown_file_stay(self):
        self.put(self.host / 'hooks', {'guard.mjs': 'edited', 'own.mjs': 'mine'})
        self.put(self.host / 'bin', {'seats': 'seats'})   # not executable here
        self.assertEqual(self.groups(), (False, {'only_in_host': ['hooks/own.mjs'], 'diverged_hash': ['hooks/guard.mjs', 'bin/seats']}))

    def test_an_equal_file_that_a_staying_file_uses_is_not_deleted(self):
        self.put(self.host / 'hooks', {'own.mjs': "import './guard.mjs'", 'guard.mjs': "import './lib/common.mjs'", 'lib/common.mjs': 'shared'})
        self.put(self.host / 'bin', {'seats': 'seats'}, run=True)
        self.assertEqual(self.groups(), (False, {'only_in_host': ['hooks/own.mjs'], 'still_needed': ['hooks/guard.mjs', 'hooks/lib/common.mjs'],
                                                 'ready_to_retire': ['bin/seats']}))

    def test_nothing_to_compare_is_not_a_yes(self):
        self.host.mkdir()
        for host, ours in ((self.host, self.ours), (self.host / 'none', self.ours), (self.ours, self.ours), (self.host, self.host)):
            with self.subTest(host=host, ours=ours), self.assertRaises(pc.CannotCompare):
                pc.compare(host, ours)
        self.put(self.host / 'hooks', {'guard.mjs': 'x'})
        (self.host / 'bin').symlink_to(self.ours / 'fleet/bin')
        (self.host / 'hooks/linked').symlink_to(self.ours / 'fleet')
        with self.assertRaises(pc.CannotCompare):
            pc.compare(self.host, self.ours)

    def test_a_dirty_checkout_is_refused_and_a_clean_one_names_its_commit(self):
        env = {**{k: v for k, v in os.environ.items() if not k.startswith('GIT_')}, 'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1'}

        def git(*args):
            return subprocess.run(['git', '-c', 'user.name=dev', '-c', 'user.email=dev@example.com', *args], cwd=self.ours, env=env,
                                  check=True, capture_output=True, text=True).stdout.strip()
        git('init', '-q'), git('add', '.'), git('commit', '-q', '-m', 'x')
        self.put(self.host / 'hooks', {'lib/common.mjs': 'shared'})
        self.assertEqual(pc.compare(self.host, self.ours)['canonical_commit'], git('rev-parse', 'HEAD'))
        (self.ours / 'fleet/bin/room').write_text('edited')
        with self.assertRaises(pc.CannotCompare):
            pc.compare(self.host, self.ours)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(pc.main([str(self.host), '--canonical', str(self.ours)]), 2)

    def test_canonical_parent_and_file_symlinks_are_refused(self):
        with self.assertRaises(pc.CannotCompare):
            pc.compare(self.ours / 'runtime' / 'hooks', self.ours)
        (self.host / 'hooks').mkdir(parents=True, exist_ok=True)
        target = next((self.ours / 'runtime' / 'hooks' / 'hooks').iterdir())
        link = self.host / 'hooks' / 'link.mjs'
        link.symlink_to(target)
        with self.assertRaises(pc.CannotCompare):
            pc.compare(self.host, self.ours)


if __name__ == '__main__':
    unittest.main()
