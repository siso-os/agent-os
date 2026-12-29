"""check-repo catches each kind of planted damage, agent-os routes every part, and emit-site-facts is deterministic."""
import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

BIN = Path(__file__).resolve().parents[1]
REPO = BIN.parent
sys.path.insert(0, str(BIN))


def load(name):
    loader = importlib.machinery.SourceFileLoader(name.replace('-', '_').removesuffix('.py'), str(BIN / name))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


check, agent_os, emit_facts = load('check-repo.py'), load('agent-os'), load('emit-site-facts.py')
SHA = 'a' * 40
GOOD = {
    'site-facts.json': '{}', 'ECOSYSTEM.json': '{}',
    'bedrock-ci.json': '{}', 'wiring-gate.config.json': '{}',
    'README.md': '', 'AGENTS.md': '', 'LICENSE': 'MIT', 'layers.json': (REPO / 'layers.json').read_text(),
    'SOURCES.json': json.dumps({
        'sources': [{'name': 'f', 'path': 'fleet', 'commit': SHA, 'date': '2026-12-26', 'license': 'MIT'},
                    {'name': 'h', 'path': 'runtime/hooks', 'commit': SHA, 'date': '2026-12-26', 'license': 'MIT'}],
        'original': [{'path': 'work/evals'}],
        'external': [{'name': 't', 'commit': SHA, 'date': '2026-12-26', 'license': 'MIT', 'vendored': False}]}),
    'fleet/LICENSE': 'MIT', 'fleet/tools/control_plane/leases.py': 'x = 1\n', 'runtime/hooks/LICENSE': 'MIT',
    'runtime/hooks/hooks.manifest.json': '{}\n',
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

    def test_generated_files_and_ci_contracts_are_required(self):
        for name in ('site-facts.json', 'ECOSYSTEM.json', 'bedrock-ci.json', 'wiring-gate.config.json'):
            self.assertCaught({name: None}, 'layout')

    def test_only_ci_benchmark_metadata_is_outside_the_six_layers(self):
        baseline = {'.siso/ci-bench.baseline.json': '{}'}
        self.assertEqual(self.found(files=baseline), [])
        self.assertCaught({**baseline, '.siso/other.json': '{}'}, 'layout')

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

    def test_a_second_hooks_manifest(self):
        self.assertCaught({'fleet/kit/hooks/hooks.manifest.json': '{}\n'}, 'copies')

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

    def test_native_manifest_real_repo_passes_and_classifies_external_crates(self):
        manifest_path = REPO / 'fleet' / 'native' / 'native.manifest.json'
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        by_id = {entry['id']: entry for entry in manifest['tools']}

        # Real local Cargo crate exists and stays local
        room = by_id['siso-room-fast']
        self.assertEqual(room.get('availability'), 'local')
        self.assertFalse(room.get('external', False))
        self.assertEqual(room.get('src'), 'rust/siso-room-fast/Cargo.toml')
        self.assertTrue((REPO / 'fleet' / room['src']).is_file())

        # Crates outside this public repo are classified honestly as external with no bogus local src
        for ext_id in ('siso-codegraphd', 'siso-history'):
            entry = by_id[ext_id]
            self.assertEqual(entry.get('availability'), 'external', ext_id)
            self.assertTrue(entry.get('external'), ext_id)
            self.assertNotIn('src', entry, ext_id)

        # Deterministic native_manifest check passes cleanly on the real repository
        files = check.files_of(REPO)
        self.assertEqual(list(check.native_manifest(REPO, files, {})), [])

    def test_native_manifest_rejects_missing_local_cargo_manifest_and_bogus_external_src(self):
        # Valid local Cargo crate + honest external entry pass cleanly
        good_manifest = json.dumps({
            'schema_version': 1,
            'tools': [
                {'id': 'local-crate', 'availability': 'local', 'lang': 'cargo', 'src': 'rust/local-crate/Cargo.toml'},
                {'id': 'ext-crate', 'availability': 'external', 'external': True, 'lang': 'cargo'},
            ],
        })
        self.assertEqual(
            self.found(files={
                'fleet/native/native.manifest.json': good_manifest,
                'fleet/rust/local-crate/Cargo.toml': '[package]\nname = "local-crate"\nversion = "0.1.0"\n',
            }),
            [],
        )

        # Planted missing local Cargo manifest fails closed
        missing_cargo = json.dumps({
            'schema_version': 1,
            'tools': [
                {'id': 'ghost-crate', 'availability': 'local', 'lang': 'cargo', 'src': 'rust/ghost-crate/Cargo.toml'},
            ],
        })
        self.assertCaught({'fleet/native/native.manifest.json': missing_cargo}, 'native')

        # Planted missing local C11 source fails closed
        missing_c = json.dumps({
            'schema_version': 1,
            'tools': [
                {'id': 'ghost-c', 'availability': 'local', 'lang': 'c11', 'src': 'native/ghost.c'},
            ],
        })
        self.assertCaught({'fleet/native/native.manifest.json': missing_c}, 'native')

        # Planted external entry that still claims a local src fails closed
        bogus_external = json.dumps({
            'schema_version': 1,
            'tools': [
                {'id': 'ext-with-src', 'availability': 'external', 'external': True, 'lang': 'cargo', 'src': 'rust/ghost/Cargo.toml'},
            ],
        })
        self.assertCaught({'fleet/native/native.manifest.json': bogus_external}, 'native')


class AgentOs(unittest.TestCase):
    def test_every_part_is_there(self):
        for name, (command, _) in agent_os.PARTS.items():
            self.assertTrue((REPO / command[-1]).is_file(), name)

    def test_required_unified_verbs_smoke(self):
        for verb in ('status', 'ship', 'tasks', 'hooks', 'check', 'facts'):
            self.assertIn(verb, agent_os.PARTS)

        status = subprocess.run([str(BIN / 'agent-os'), 'status'], capture_output=True, text=True)
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn('PENDING (0/40 run yet)', status.stdout)

        facts = subprocess.run([str(BIN / 'agent-os'), 'facts', '--check-tree'], capture_output=True, text=True)
        self.assertEqual(facts.returncode, 0, facts.stderr)
        self.assertIn('site-facts: OK', facts.stdout)

        check_run = subprocess.run([str(BIN / 'agent-os'), 'check'], capture_output=True, text=True)
        self.assertEqual(check_run.returncode, 0, check_run.stderr)

        hooks_help = subprocess.run([str(BIN / 'agent-os'), 'hooks', '--help'], capture_output=True, text=True)
        self.assertEqual(hooks_help.returncode, 0, hooks_help.stderr)
        self.assertIn('siso-hooks', hooks_help.stdout)

        tasks_help = subprocess.run([str(BIN / 'agent-os'), 'tasks', '--help'], capture_output=True, text=True)
        self.assertEqual(tasks_help.returncode, 0, tasks_help.stderr)
        self.assertIn('task-os:', tasks_help.stdout)

    def test_the_pointers_reach_the_lander(self):
        for command in (['ship'], ['siso-lander'], ['agent-os', 'ship'], ['agent-os', 'lander']):
            done = subprocess.run([str(BIN / command[0]), *command[1:], '--help'], capture_output=True, text=True)
            self.assertEqual((done.returncode, done.stdout[:6]), (0, 'usage:'), done.stderr)

    def test_siso_org_reaches_the_registry(self):
        done = subprocess.run([str(BIN / 'siso-org'), 'who', 'example-org/bedrock'], capture_output=True, text=True,
                              env={k: v for k, v in os.environ.items() if k != 'SISO_FLEET_ORG'})
        self.assertEqual((done.returncode, done.stdout.split()[0]), (0, 'bedrock-owner'), done.stderr)
        self.assertIn('made-up example', done.stderr)

    def test_an_unknown_part_is_refused(self):
        self.assertEqual(subprocess.run([str(BIN / 'agent-os'), 'nope'], capture_output=True).returncode, 2)


class SiteFacts(unittest.TestCase):
    def test_emit_site_facts_schema_receipts_and_speed(self):
        t0 = time.monotonic()
        facts = emit_facts.collect_facts(REPO)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 2.0, f'emit-site-facts took {elapsed:.2f}s (> 2.0s budget)')

        self.assertEqual(facts['schema'], 'siso.site-facts/1')
        self.assertEqual(facts['repo'], 'siso-os/agent-os')
        self.assertEqual(facts['evals_status'], 'PENDING')
        self.assertEqual(facts['ships_to_clients'], False)
        self.assertEqual(len(facts['top_level_folders']), 6)

        counts = facts['counts']
        self.assertGreater(counts['tracked_files'], 100)
        self.assertGreater(counts['test_files'], 50)
        self.assertEqual(counts['hooks'], 25)
        self.assertEqual(counts['hook_profiles'], 2)

        tf = facts['receipts']['transcript_forensics']
        self.assertEqual(tf['transcripts'], 700)
        self.assertEqual(tf['model_calls'], 219630)
        self.assertEqual(tf['verify_land_wait_pct'], 51.8)
        self.assertEqual(tf['github_polling_pct'], 18.4)
        self.assertEqual(tf['github_polling_calls'], 74392)

        cg = facts['receipts']['codegraphd']
        self.assertEqual(cg['index_seconds'], 2.44)
        self.assertEqual(cg['find_ms'], 1.1)

        ev = facts['receipts']['evals']
        self.assertEqual(ev['status'], 'PENDING')
        self.assertEqual(ev['summary'], 'PENDING (0/40 run yet)')

    def test_checker_rejects_a_non_git_directory(self):
        with tempfile.TemporaryDirectory() as folder:
            run = subprocess.run([sys.executable, str(BIN / 'emit-site-facts.py'), '--root', folder, '--check'],
                                 capture_output=True, text=True)
            self.assertEqual(run.returncode, 2)
            self.assertIn('git-input', run.stderr)


if __name__ == '__main__':
    unittest.main()
