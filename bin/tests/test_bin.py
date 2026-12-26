"""check-repo catches each kind of planted damage, and every part agent-os names is there to start."""
import importlib.machinery
import importlib.util
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

BIN = Path(__file__).resolve().parents[1]


def load(name):
    loader = importlib.machinery.SourceFileLoader(name.replace('-', '_').removesuffix('.py'), str(BIN / name))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


check, agent_os = load('check-repo.py'), load('agent-os')
SHA = 'a' * 40
GOOD = {
    'README.md': '', 'AGENTS.md': '', 'LICENSE': 'MIT', 'layers.json': (BIN.parent / 'layers.json').read_text(),
    'SOURCES.json': json.dumps({
        'sources': [{'name': 'f', 'path': 'fleet', 'commit': SHA, 'date': '2026-12-26', 'license': 'MIT'},
                    {'name': 'h', 'path': 'runtime/hooks', 'commit': SHA, 'date': '2026-12-26', 'license': 'MIT'}],
        'original': [{'path': 'work/evals'}],
        'external': [{'name': 't', 'commit': SHA, 'date': '2026-12-26', 'license': 'MIT', 'vendored': False}]}),
    'fleet/LICENSE': 'MIT', 'fleet/tools/control_plane/leases.py': 'x = 1\n', 'runtime/hooks/LICENSE': 'MIT',
    'runtime/hooks/a.mjs': "import './b.mjs';\n", 'runtime/hooks/b.mjs': '', 'work/evals/s.py': "P = '../../fleet/LICENSE'\n",
    'bin/run': "#!/bin/sh\nexec ../work/evals/s.py\n", 'docs/a.md': '', '_archive/README.md': '',
}


class CheckRepo(unittest.TestCase):
    def found(self, **changes):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for name, text in {**GOOD, **changes.get('files', {})}.items():
                if text is None:
                    continue
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(text)
            subprocess.run(['git', 'init', '-q', folder], check=True)
            return check.problems(root)[1]

    def assertCaught(self, files, kind):
        found = self.found(files=files)
        self.assertTrue(any(line.startswith(f'{kind}: ') for line in found), found)

    def test_a_sound_repo_has_no_problems(self):
        self.assertEqual(self.found(), [])

    def test_layout(self):
        for files in ({'extra/a.md': ''}, {'NOTES.md': ''}, {'README.md': None}, {'docs/a.md': None}):
            self.assertCaught(files, 'layout')

    def test_sources(self):
        listed = json.loads(GOOD['SOURCES.json'])
        for key, bad in (('commit', 'abc1234'), ('license', 'GPL-3.0'), ('date', ''), ('path', 'runtime/gone')):
            row = {**listed['sources'][1], key: bad}
            self.assertCaught({'SOURCES.json': json.dumps({**listed, 'sources': [listed['sources'][0], row]})}, 'sources')
        self.assertCaught({'work/new/a.py': ''}, 'sources')
        self.assertCaught({'fleet/LICENSE': None, 'fleet/a.md': ''}, 'sources')

    def test_edges(self):
        for files in ({'runtime/hooks/a.mjs': "import '../../fleet/LICENSE';\n"}, {'fleet/a.py': "P = '../work/evals/s.py'\n"},
                      {'runtime/hooks/a.py': 'from fleet.tools import x\n'}, {'work/evals/s.py': f'from {check.ARCHIVED} import x\n'},
                      {'bin/run': f'#!/bin/sh\nexec ../{check.ARCHIVED}/README.md\n'}, {'fleet/a.mjs': f"import '/x/{check.ARCHIVED}/y.mjs';\n"}):
            self.assertCaught(files, 'edges')

    def test_a_second_leases_file(self):
        self.assertCaught({'work/evals/leases.py': ''}, 'copies')

    def test_private(self):
        # Built from pieces the scanner does not join, so this file stays clean itself.
        planted = ['/Use%s/jo/x' % 'rs', '/home/%s/x' % 'realname', '100.%d.1.2' % 101, 'tail%s' % 'abc123', 'box.realnet.%s.net' % 'ts',
                   'gh%s_' % 'p' + 'A1' * 18, 'sk-%s-' % 'ant' + 'b' * 30, 'jo@%s.com' % 'realcompany', "'/Use%s' + '/jo/x'" % 'rs',
                   '-----BEGIN %s KEY-----\n' % 'PRIVATE' + 'M' * 30]
        for text in planted:
            self.assertCaught({'docs/a.md': text}, 'private')
        self.assertCaught({'docs/server.%s' % 'pem': ''}, 'private')

    def test_the_log_never_repeats_what_it_found(self):
        self.assertNotIn('realname', '\n'.join(self.found(files={'docs/a.md': '/home/%s/x' % 'realname'})))


class AgentOs(unittest.TestCase):
    def test_every_part_is_there(self):
        for name, (command, _) in agent_os.PARTS.items():
            self.assertTrue((BIN.parent / command[-1]).is_file(), name)

    def test_the_pointers_reach_the_lander(self):
        for command in (['ship'], ['siso-lander'], ['agent-os', 'ship'], ['agent-os', 'lander']):
            done = subprocess.run([str(BIN / command[0]), *command[1:], '--help'], capture_output=True, text=True)
            self.assertEqual((done.returncode, done.stdout[:6]), (0, 'usage:'), done.stderr)

    def test_an_unknown_part_is_refused(self):
        self.assertEqual(subprocess.run([str(BIN / 'agent-os'), 'nope'], capture_output=True).returncode, 2)


if __name__ == '__main__':
    unittest.main()
