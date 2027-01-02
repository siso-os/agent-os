"""check-repo catches each kind of planted damage, agent-os routes every part, and emit-site-facts is deterministic."""
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import platform
import shlex
import shutil
import subprocess
import sys
import tarfile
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

        # Real local Cargo crates exist and stay local
        for crate in ('siso-room-fast', 'siso-codegraphd'):
            entry = by_id[crate]
            self.assertEqual(entry.get('availability'), 'local', crate)
            self.assertFalse(entry.get('external', False), crate)
            self.assertEqual(entry.get('src'), f'rust/{crate}/Cargo.toml')
            self.assertTrue((REPO / 'fleet' / entry['src']).is_file(), crate)

        # Crates outside this public repo are classified honestly as external with no bogus local src
        for ext_id in ('siso-history',):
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
        self.assertIn('MEASURED: DOES_NOT_BEAT_STOCK (40/40 validated)', status.stdout)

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

    def test_agent_primitives_cli_wiring_and_planted_faults(self):
        self.assertIn('agent-primitives', agent_os.PARTS)

        top_help = subprocess.run([sys.executable, '-B', str(BIN / 'agent-os'), '--help'], capture_output=True, text=True)
        self.assertEqual(top_help.returncode, 0, top_help.stderr)
        self.assertIn('agent-primitives', top_help.stdout)

        with tempfile.TemporaryDirectory() as folder:
            help_run = subprocess.run(
                [sys.executable, '-B', str(BIN / 'agent-os'), 'agent-primitives', '--help'],
                capture_output=True, text=True, cwd=folder,
            )
            self.assertEqual(help_run.returncode, 0, help_run.stderr)
            for sub in ('cachelint', 'gq023', 'problem-graph', 'trace-verify', 'stop-gate', 'gq-plan'):
                self.assertIn(sub, help_run.stdout)

            clean_md = Path(folder) / 'AGENTS.md'
            clean_md.write_text('# Stable Prefix\nKeep cache hits high.\n', encoding='utf-8')
            ok_run = subprocess.run(
                [sys.executable, '-B', str(BIN / 'agent-os'), 'agent-primitives', 'cachelint', str(clean_md)],
                capture_output=True, text=True, cwd=folder,
            )
            self.assertEqual(ok_run.returncode, 0, ok_run.stderr)
            self.assertTrue(json.loads(ok_run.stdout)['ok'])

            # Planted fault: volatile timestamp inside a prompt builder fails cachelint non-zero.
            bad_prompt = Path(folder) / 'system-prompt.py'
            bad_prompt.write_text(
                'from datetime import datetime\n'
                'SYSTEM_PROMPT = f"Today is {datetime.now().isoformat()}"\n',
                encoding='utf-8',
            )
            bad_run = subprocess.run(
                [sys.executable, '-B', str(BIN / 'agent-os'), 'agent-primitives', 'cachelint', str(bad_prompt)],
                capture_output=True, text=True, cwd=folder,
            )
            self.assertEqual(bad_run.returncode, 1, bad_run.stdout + bad_run.stderr)
            self.assertFalse(json.loads(bad_run.stdout)['ok'])

            # Planted fault: invalid subcommand fails non-zero.
            invalid = subprocess.run(
                [sys.executable, '-B', str(BIN / 'agent-os'), 'agent-primitives', 'not-a-subcommand'],
                capture_output=True, text=True, cwd=folder,
            )
            self.assertNotEqual(invalid.returncode, 0)


class SiteFacts(unittest.TestCase):
    def test_emit_site_facts_schema_receipts_and_speed(self):
        t0 = time.monotonic()
        facts = emit_facts.collect_facts(REPO)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 2.0, f'emit-site-facts took {elapsed:.2f}s (> 2.0s budget)')

        self.assertEqual(facts['schema'], 'siso.site-facts/1')
        self.assertEqual(facts['repo'], 'siso-os/agent-os')
        self.assertEqual(facts['evals_status'], 'MEASURED')
        self.assertEqual(facts['ships_to_clients'], False)
        self.assertEqual(len(facts['top_level_folders']), 6)

        counts = facts['counts']
        self.assertGreater(counts['tracked_files'], 100)
        self.assertGreater(counts['test_files'], 50)
        self.assertEqual(counts['hooks'], 26)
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
        self.assertEqual(ev['status'], 'MEASURED')
        self.assertEqual(ev['summary'], 'MEASURED: DOES_NOT_BEAT_STOCK (40/40 validated)')

    def test_checker_rejects_a_non_git_directory(self):
        with tempfile.TemporaryDirectory() as folder:
            run = subprocess.run([sys.executable, str(BIN / 'emit-site-facts.py'), '--root', folder, '--check'],
                                 capture_output=True, text=True)
            self.assertEqual(run.returncode, 2)
            self.assertIn('git-input', run.stderr)


HOOKS_DIR = REPO / 'runtime/hooks'
SEATS_BIN = HOOKS_DIR / 'bin/siso-seats'

FOLD_PY = '''"""Fold Claude hooks into one fast-dispatch.mjs command per folded event, and unwire cleanly."""
import json
import os
import platform
import re
from pathlib import Path

DISPATCHER = "fast-dispatch"
SCRIPT = f"{DISPATCHER}.mjs"


def rules_of(hooks_dir: Path) -> dict:
    return json.loads((hooks_dir / "dispatch.json").read_text("utf-8"))


def wired_here(rules: dict, host: str | None = None) -> bool:
    return (host or platform.node()).split(".")[0].lower() in [h.lower() for h in rules["hosts"]]


def live(rows: list[dict], rules: dict, env=os.environ) -> list[dict]:
    return [r for r in rows if r["hook"] not in rules["retired"]
            and (r["hook"] not in rules["gated"] or env.get(rules["gated"][r["hook"]]))]


def union(rows: list[dict]) -> str:
    parts = []
    for matcher in (r.get("matcher") or ".*" for r in rows):
        parts.append(f"^(?:{matcher})$" if re.fullmatch(r"[\\w|]+", matcher) else f"(?:{matcher})")
    return "|".join(dict.fromkeys(parts))


def fold(manifest: dict, hooks_dir: Path, fleet_only: bool = False, host: str | None = None, env=os.environ) -> dict:
    rules, claude = rules_of(hooks_dir), manifest["profiles"]["claude"]
    if not wired_here(rules, host):
        return manifest
    events = {}
    for event, rows in claude["events"].items():
        rows = live(rows, rules, env)
        waits = [r for r in rows if not r.get("async")]
        if event in rules["fold"] and waits:
            rows = [r for r in rows if r.get("async")] + [{
                "hook": DISPATCHER, "matcher": union(waits), **({"args": ["fleet"]} if fleet_only else {}),
                "timeout": max(r.get("timeout", 60) for r in waits)}]
        if rows:
            events[event] = rows
    return {**manifest, "hooks": [*manifest["hooks"], {"id": DISPATCHER, "file": SCRIPT}],
            "profiles": {**manifest["profiles"], "claude": {**claude, "events": events}}}


def unwire(events: dict, manifest: dict, kit_hooks: str) -> dict:
    files = {h["id"]: h["file"] for h in manifest["hooks"]}
    want = {(event, files[r["hook"]]) for event, rows in manifest["profiles"]["claude"]["events"].items()
            for r in rows if r["hook"] in files}
    every = {*files.values(), SCRIPT}

    def goes(event: str, line: dict) -> bool:
        found = re.search(re.escape(kit_hooks) + r"/([\\w./-]+)", str(line.get("command", "")))
        return bool(found) and found[1] in every and (event, found[1]) not in want

    out = {}
    for event, groups in events.items():
        kept = [{**g, "hooks": left} for g in groups
                if (left := [line for line in g.get("hooks", []) if not goes(event, line)])]
        if kept:
            out[event] = kept
    return out
'''

FAST_DISPATCH_MJS = '''#!/usr/bin/env node
import fs from 'node:fs';
import { syncBuiltinESMExports } from 'node:module';
import { join } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const ROOT = fileURLToPath(new URL('.', import.meta.url));
const real = {
  read: fs.readFileSync,
  stdin: Object.getOwnPropertyDescriptor(process, 'stdin'),
  stdout: Object.getOwnPropertyDescriptor(process, 'stdout'),
  exit: process.exit,
  argv: process.argv,
};
const EXIT = Symbol('exit');
const oneLine = (e) => String(e?.message ?? e).split('\\n')[0].slice(0, 160);
const matches = (matcher, tool) =>
  !matcher || matcher === '*' ||
  (/^[\\w|, -]+$/.test(matcher) ? matcher.split(/[|,]/).some((m) => m.trim() === tool) : new RegExp(matcher).test(tool));

function passesIf(rule, tool, input) {
  const [, name, glob] = /^([^(]+)\\(([\\s\\S]*)\\)$/.exec(rule ?? '') ?? [];
  if (!name) return true;
  if (name !== tool) return false;
  return new RegExp(`^${glob.split('*').map((s) => s.replace(/[.*+?^${}()|[\\]\\\\]/g, '\\\\$&')).join('[\\\\s\\\\S]*')}$`)
    .test(String(input?.command ?? ''));
}

function rowsFor(event, tool, input, profiles) {
  const manifest = JSON.parse(real.read(join(ROOT, 'hooks.manifest.json'), 'utf8'));
  const rules = JSON.parse(real.read(join(ROOT, 'dispatch.json'), 'utf8'));
  const files = Object.fromEntries(manifest.hooks.map((h) => [h.id, h.file]));
  const rows = new Map();
  for (const profile of profiles) {
    for (const row of manifest.profiles[profile].claude.events[event] ?? []) {
      const gate = rules.gated[row.hook];
      if (row.async || rules.retired[row.hook] || (gate && !process.env[gate]) || !matches(row.matcher, tool) || !passesIf(row.if, tool, input)) continue;
      rows.set([row.hook, ...(row.args ?? [])].join(' '), {
        id: row.hook, file: join(ROOT, files[row.hook]), args: row.args ?? [], wall: rules.walls.includes(row.hook),
      });
    }
  }
  return [...rows.values()].sort((a, b) => b.wall - a.wall);
}

async function run(row, text) {
  let out = '', err = '', over = false;
  const sink = (add) => ({ isTTY: false, on() {}, once() {}, write(s) { if (!over) add(String(s)); return true; } });
  fs.readFileSync = (path, ...rest) => (path !== 0 ? real.read(path, ...rest) : rest[0] ? text : Buffer.from(text));
  syncBuiltinESMExports();
  Object.defineProperty(process, 'stdin', { configurable: true, value: { async *[Symbol.asyncIterator]() { yield text; } } });
  Object.defineProperty(process, 'stdout', { configurable: true, value: sink((s) => { out += s; }) });
  const stderr = process.stderr.write;
  process.stderr.write = (s) => { if (!over) err += s; return true; };
  process.argv = [real.argv[0], fs.realpathSync(row.file), ...row.args];
  process.exit = (code) => { if (!over) process.exitCode = code ?? process.exitCode; over = true; throw EXIT; };
  process.exitCode = 0;
  try { await import(pathToFileURL(process.argv[1]).href); } catch (e) { if (!over) throw e; }
  finally {
    over = true;
    fs.readFileSync = real.read; syncBuiltinESMExports();
    Object.defineProperty(process, 'stdin', real.stdin); Object.defineProperty(process, 'stdout', real.stdout);
    process.stderr.write = stderr; process.argv = real.argv; process.exit = real.exit;
  }
  const code = process.exitCode; process.exitCode = 0;
  if (code === 2) return { deny: err.trim() || `${row.id} refused this call.` };
  if (code) throw new Error(`exit ${code}`);
  return out.trim() ? JSON.parse(out) : null;
}

const refuse = (event, reason) =>
  (event === 'PreToolUse' ? { hookSpecificOutput: { hookEventName: event, permissionDecision: 'deny', permissionDecisionReason: reason } } : null);

async function answer(text) {
  let event = 'PreToolUse', payload;
  try { payload = JSON.parse(text); } catch { return refuse(event, 'fast-dispatch: unreadable input'); }
  try {
    event = payload.hook_event_name ?? event;
    const tool = payload.tool_name ?? '', merged = { hookEventName: event }, said = [], blocks = [];
    for (const row of rowsFor(event, tool, payload.tool_input, real.argv[2] === 'fleet' ? ['fleet'] : ['baseline', 'fleet'])) {
      let got;
      try { got = await run(row, text); } catch (e) {
        if (row.wall) return refuse(event, `fast-dispatch: wall ${row.id} broke (${oneLine(e)})`);
        continue;
      }
      if (!got) continue;
      const own = got.hookSpecificOutput ?? {};
      if (got.deny || own.permissionDecision === 'deny') return refuse(event, got.deny || own.permissionDecisionReason);
      if (got.decision === 'block') { if (event === 'PreToolUse') return refuse(event, got.reason); blocks.push(got.reason); }
      if (own.additionalContext) said.push(own.additionalContext);
      if (own.permissionDecision === 'ask' || (own.permissionDecision && merged.permissionDecision !== 'ask')) {
        Object.assign(merged, { permissionDecision: own.permissionDecision, permissionDecisionReason: own.permissionDecisionReason });
      }
      if (own.updatedInput && !merged.updatedInput) merged.updatedInput = own.updatedInput;
    }
    if (said.length) merged.additionalContext = said.join('\\n\\n');
    const out = {
      ...(blocks.length ? { decision: 'block', reason: blocks.join('\\n\\n') } : {}),
      ...(Object.keys(merged).length > 1 ? { hookSpecificOutput: merged } : {}),
    };
    return Object.keys(out).length ? out : null;
  } catch (e) { return refuse(event, `fast-dispatch broke (${oneLine(e)})`); }
}

const text = real.read(0, 'utf8');
const said = text.trim() ? await answer(text) : null;
if (said) for (let left = Buffer.from(JSON.stringify(said)); left.length;) left = left.subarray(fs.writeSync(1, left));
'''


class SisoSeatsFastDispatch(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix='siso-fast-dispatch-'))
        self.addCleanup(self.clean)
        self.home, self.src = self.dir / 'home', self.dir / 'src'
        for rel, body in {
            'kit/text/core.md': 'core\n',
            'kit/text/machines/laptop.md': 'laptop\n',
            'kit/text/owner.md': 'owner\n',
            'kit/skills/one/SKILL.md': 'one\n',
            'kit/agents/claude/a.md': 'a\n',
            'kit/agents/codex/a.toml': 'a\n',
            'kit/hooks/fold.py': FOLD_PY,
            'kit/hooks/fast-dispatch.mjs': FAST_DISPATCH_MJS,
        }.items():
            (self.src / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.src / rel).write_text(body, encoding='utf-8')
        overlay = self.src / 'factory/overlay'
        overlay.mkdir(parents=True)
        shutil.copy(HOOKS_DIR / 'tests/fixtures/overlay/kit-hooks.json', overlay)
        (self.home / '.claude').mkdir(parents=True)
        self.mine = {'matcher': 'Bash', 'hooks': [{'type': 'command', 'command': 'mine'}]}
        (self.home / '.claude/settings.json').write_text(json.dumps({'hooks': {'PreToolUse': [self.mine]}}), encoding='utf-8')
        for profile in ('.profile', '.zprofile'):
            (self.home / profile).write_text('PATH="$HOME/.local/bin:$PATH"\n', encoding='utf-8')
        self.git('init', '-q', '-b', 'main')

        # Build a pinned archive of this checkout's hooks once for the test.
        tree = self.dir / 'pkg/runtime/hooks'
        shutil.copytree(HOOKS_DIR, tree)
        archive = self.dir / 'hooks.tar.gz'
        with tarfile.open(archive, 'w:gz') as tf:
            tf.add(tree, 'runtime/hooks')
            tf.add(REPO / 'fleet/bin/heavy', 'fleet/bin/heavy')
            tf.add(REPO / 'fleet/bin/siso-remote-offload.mjs', 'fleet/bin/siso-remote-offload.mjs')
        self.lock = {'version': 'v1', 'url': archive.as_uri(), 'sha256': hashlib.sha256(archive.read_bytes()).hexdigest()}

    def clean(self):
        for found, _, _ in os.walk(self.dir):
            os.chmod(found, 0o700)
        shutil.rmtree(self.dir, ignore_errors=True)

    def git(self, *args):
        subprocess.run(
            ['git', '-C', str(self.src), '-c', 'user.name=t', '-c', 'user.email=t@example.invalid',
             '-c', 'core.hooksPath=/dev/null', *args],
            check=True, capture_output=True,
        )

    def commit_dispatch(self, hosts, msg):
        rules = {
            'hosts': hosts,
            'fold': ['PreToolUse', 'PostToolUse'],
            'walls': ['merge-guard', 'safety-guard'],
            'retired': {'context-guard': 'retired', 'continual-learning': 'retired', 'agent-state': 'retired'},
            'gated': {
                'read-dedupe': 'SISO_READ_DEDUPE',
                'session-cache-pin': 'SISO_CACHE_PIN_GUARD',
                'token-budget': 'SISO_TOKEN_BUDGET_FOOTER',
            },
        }
        (self.src / 'kit/hooks/dispatch.json').write_text(json.dumps(rules), encoding='utf-8')
        (self.src / 'kit/agent-os.lock').write_text(json.dumps(self.lock), encoding='utf-8')
        self.git('add', '-A')
        self.git('commit', '-q', '-m', msg)

    def clean_env(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith(('T3CODE_', 'CLAUDE', 'CODEX', 'SISO_'))}
        env.update({'HOME': str(self.home), 'SISO_STATE_HOME': str(self.dir / 'state'), 'CLAUDE_PID': '1'})
        return env

    def seats(self, *args):
        return subprocess.run(
            [sys.executable, str(SEATS_BIN), *args, '--home', str(self.home), '--source', str(self.src), '--machine', 'laptop'],
            capture_output=True, text=True, env=self.clean_env(), timeout=300, cwd=self.dir,
        )

    def test_fold_module_absent_keeps_composed_manifest(self):
        loader = importlib.machinery.SourceFileLoader('siso_seats_mod', str(SEATS_BIN))
        mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(mod)
        self.assertIsNone(mod.fold_module(HOOKS_DIR))
        manifest = mod.read_manifest(HOOKS_DIR / 'hooks.manifest.json', fleet_only=False)
        self.assertEqual(len(manifest['profiles']['claude']['events']['PreToolUse']), 12)

    def test_installer_wires_dispatcher_refuses_force_push_silent_on_clean_and_unwires(self):
        # 1. Host not in dispatch.json -> unfolded wiring (all 12 PreToolUse kit lines + user's own hook).
        self.commit_dispatch(['other-host'], 'unfolded')
        for cmd in (('install',), ('update',), ('status',)):
            ran = self.seats(*cmd)
            self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
        unfolded = json.loads((self.home / '.claude/settings.json').read_text(encoding='utf-8'))['hooks']
        self.assertEqual(unfolded['PreToolUse'][0], self.mine)
        self.assertEqual(len(unfolded['PreToolUse']), 13)

        # 2. Enable this host -> PreToolUse shrinks from 12 kit lines to 1 fast-dispatch.mjs line, retired hooks gone.
        this_host = platform.node().split('.')[0]
        self.commit_dispatch([this_host], 'folded')
        for cmd in (('update',), ('update',), ('status',)):
            ran = self.seats(*cmd)
            self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
        folded = json.loads((self.home / '.claude/settings.json').read_text(encoding='utf-8'))['hooks']
        self.assertEqual(folded['PreToolUse'][0], self.mine)
        self.assertEqual(len(folded['PreToolUse']), 2)
        dispatch_cmd = folded['PreToolUse'][1]['hooks'][0]['command']
        self.assertIn('fast-dispatch.mjs', dispatch_cmd)
        blob = json.dumps(folded)
        for dropped in ('context-guard', 'continual-learning', 'agent-state', 'read-dedupe', 'session-cache-pin', 'token-budget'):
            self.assertNotIn(dropped, blob)
        # Release folder stays read-only with no __pycache__ written next to fold.py.
        self.assertFalse((self.home / '.siso/kit/current/hooks/__pycache__').exists())

        # 3. Run the actual wired dispatcher command on a forced push and on clean calls.
        work = self.dir / 'work'
        work.mkdir()
        (work / 'notes.md').write_text('hello\n', encoding='utf-8')
        big = self.dir / 'transcript.jsonl'
        big.write_text((json.dumps({'type': 'user', 'message': {'content': 'x' * 100_000}}) + '\n') * 45, encoding='utf-8')
        argv = shlex.split(dispatch_cmd)

        def call_dispatcher(payload, cmd_argv=argv):
            text = json.dumps({'hook_event_name': 'PreToolUse', 'session_id': 't', 'cwd': str(work),
                               'transcript_path': str(big), **payload})
            ran = subprocess.run(cmd_argv, input=text, capture_output=True, text=True, env=self.clean_env(), cwd=work, timeout=60)
            self.assertEqual(ran.returncode, 0, ran.stderr)
            return ran

        forced = call_dispatcher({'tool_name': 'Bash', 'tool_input': {'command': 'git push --force origin main'}})
        decision = json.loads(forced.stdout)['hookSpecificOutput']
        self.assertEqual(decision['permissionDecision'], 'deny')

        for clean_call in (
            {'tool_name': 'Bash', 'tool_input': {'command': 'mkdir -p out'}},
            {'tool_name': 'Read', 'tool_input': {'file_path': str(work / 'notes.md')}},
            {'hook_event_name': 'PostToolUse', 'tool_name': 'Bash', 'tool_input': {'command': 'ls'}, 'tool_response': {'stdout': ''}},
        ):
            clean = call_dispatcher(clean_call)
            self.assertEqual((clean.stdout, clean.stderr), ('', ''), clean_call)

        # 4. --fleet-only wires `fast-dispatch.mjs 'fleet'` and still enforces walls.
        fleet_only = self.seats('update', '--fleet-only')
        self.assertEqual(fleet_only.returncode, 0, fleet_only.stdout + fleet_only.stderr)
        fleet_cmd = json.loads((self.home / '.claude/settings.json').read_text(encoding='utf-8'))['hooks']['PreToolUse'][1]['hooks'][0]['command']
        self.assertIn("'fleet'", fleet_cmd)
        fleet_forced = call_dispatcher({'tool_name': 'Bash', 'tool_input': {'command': 'git push --force origin main'}},
                                       cmd_argv=shlex.split(fleet_cmd))
        self.assertEqual(json.loads(fleet_forced.stdout)['hookSpecificOutput']['permissionDecision'], 'deny')

        # 5. Rolling back to the unfolded release unwires fast-dispatch.mjs and restores all 13 PreToolUse lines whole.
        for cmd in (('back',), ('status',)):
            ran = self.seats(*cmd)
            self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
        restored = json.loads((self.home / '.claude/settings.json').read_text(encoding='utf-8'))['hooks']
        self.assertNotIn('fast-dispatch.mjs', json.dumps(restored))
        self.assertEqual(restored['PreToolUse'][0], self.mine)
        self.assertEqual(len(restored['PreToolUse']), 13)
        self.assertEqual(
            {e: sorted(map(json.dumps, g)) for e, g in restored.items()},
            {e: sorted(map(json.dumps, g)) for e, g in unfolded.items()},
        )


if __name__ == '__main__':
    unittest.main()
