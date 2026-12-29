"""A suite forked from ci-suite's zygote must find what a new Python would find, end as it would end, and leave nothing for the next."""
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

CI_RUN = Path(__file__).resolve().parents[1] / "ci-run"
CASE = "import unittest\nclass T(unittest.TestCase):\n    def test_x(self):\n        %s\nif __name__ == '__main__':\n    unittest.main()\n"
LOOK = """import atexit, json, os, signal, sys, tempfile, threading
        fds = [os.readlink('/proc/self/fd/' + f) for f in os.listdir('/proc/self/fd') if int(f) > 2 and os.path.exists('/proc/self/fd/' + f)] if os.path.isdir('/proc/self/fd') else []
        env = {k: v.replace(os.environ['TMPDIR'], 'T') for k, v in os.environ.items()}
        seen = dict(argv=sys.argv, cwd=os.getcwd(), path=sys.path, env=env, fds=fds, main=sys.modules['__main__'].__file__, name=__name__,
                    enc=[(f.encoding, f.errors, f.line_buffering, f.fileno(), f.isatty()) for f in (sys.stdout, sys.stderr)],
                    signals=[str(signal.getsignal(s)) for s in (signal.SIGINT, signal.SIGCHLD, signal.SIGTERM)], threads=threading.active_count(),
                    tmp=tempfile.gettempdir() == os.environ['TMPDIR'], bytecode=sys.dont_write_bytecode, control='control_plane' in sys.modules,
                    left=[os.environ.get('LEFT'), 'planted' in sys.modules, hasattr(json, 'left')], wakeup=signal.set_wakeup_fd(-1))
        open(os.environ['LOOK_AT'], 'w').write(json.dumps(seen))
        os.environ['LEFT'] = '1'; sys.modules['planted'] = json; json.left = 1; os.chdir('/')"""


@unittest.skipUnless(hasattr(os, "fork") and sys.platform != "darwin", "ci-run forks no suite here")
class Zygote(unittest.TestCase):
    def setUp(self):
        loader = importlib.machinery.SourceFileLoader("ci_run_zygote", str(CI_RUN))
        self.ci = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        path = list(sys.path)
        loader.exec_module(self.ci)
        sys.path[:] = path
        self.ci.SH_SUITES, self.ci.NODE_SUITES, self.ci.PY_SCRIPTS = [], {}, []
        self.root = Path(tempfile.mkdtemp(prefix="zygote-")).resolve()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        (self.root / "bin/tests").mkdir(parents=True)
        self.addCleanup(os.chdir, os.getcwd())
        self.started, real = [], self.ci.Forked
        self.ci.Forked = lambda z, cmd, *a: (self.started.append(os.path.basename(cmd[-1])), real(z, cmd, *a))[1]

    def suite(self, name, body, whole=None):
        (self.root / f"bin/tests/test_{name}.py").write_text(whole or CASE % body)

    def run_ci(self, *args, **env):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"SISO_OVERLAY": "0", **env}):
            for k in ("GITHUB_ACTIONS", "CI_RUN_SHARD", *(() if "SISO_PY_ZYGOTE" in env else ("SISO_PY_ZYGOTE",))):
                os.environ.pop(k, None)
            rc = self.ci.main(["--root", str(self.root), "--jobs", "2", *args], out=out)
        return rc, out.getvalue()

    def test_a_forked_suite_finds_what_a_new_python_finds_and_nothing_of_the_one_before(self):
        for n in "ab":
            self.suite(n, LOOK.replace("os.environ['LOOK_AT']", f"os.environ['LOOK_AT'] + '{n}'"))
        looks = {}
        for how in ("--no-zygote", "--jobs=1"):   # one at a time, so that b comes after a has made its mess
            rc, out = self.run_ci(how, "--jobs", "1", LOOK_AT=str(self.root / "look"))
            self.assertEqual(rc, 0, out)
            looks[how] = [json.loads((self.root / f"look{n}").read_text()) for n in "ab"]
        self.assertEqual(self.started, ["test_a.py", "test_b.py"])
        self.assertEqual(*looks.values())
        self.assertEqual(looks["--jobs=1"][1]["left"], [None, False, False])

    def test_every_way_to_end_gives_the_same_verdict(self):
        ends = {"ok": ("pass", 0), "fails": ("self.fail('no')", 1), "exits": ("import os; os._exit(3)", 3),
                "killed": ("import os; os.kill(os.getpid(), 9)", -9), "says": ("import sys; sys.exit('why')", None),
                "late": ("import atexit; atexit.register(print, 'at the end')", 0),
                "thread": ("import threading, time; threading.Thread(target=lambda: (time.sleep(.2), print('waited for'))).start()", 0)}
        for name, (body, _) in ends.items():
            self.suite(name, body)
        self.suite("none", "", "import unittest\nif __name__ == '__main__':\n    unittest.main()\n")
        self.suite("noload", "", "import nowhere_to_be_found, unittest\nunittest.main()\n")
        self.suite("skips", "", "import unittest\nraise unittest.SkipTest('not here')\nunittest.main()\n")
        verdicts = {}
        for how in ("--no-zygote", "--fresh"):
            rc, out = self.run_ci(how)
            self.assertEqual(rc, 1)
            verdicts[how] = sorted(line for line in out.splitlines() if line.startswith("FAILED"))
            for said in ("at the end", "waited for", "No module named 'nowhere_to_be_found'"):
                self.assertIn(said, out)
        self.assertEqual(len(self.started), 10)
        self.assertEqual(*verdicts.values())
        for name in ("fails", "exits", "killed", "noload", *(["none"] if sys.version_info >= (3, 12) else [])):
            self.assertIn(f"FAILED: test_{name}.py", verdicts["--fresh"])
        zygote = self.ci.Zygote(self.root)
        self.addCleanup(zygote.close)
        for name, (_, code) in ends.items():
            with self.subTest(name), self.ci.Forked(zygote, ["python3", self.ci.SUITE, f"bin/tests/test_{name}.py"], str(self.root), dict(os.environ)) as p:
                p.stdout.read()
                if code is not None:
                    self.assertEqual(p.wait(), code)

    def test_it_can_be_turned_off_and_a_followed_suite_always_starts_afresh(self):
        for n in "ab":
            self.suite(n, "pass")
        for args, env in ((["--no-zygote"], {}), ([], {"SISO_PY_ZYGOTE": "0"})):
            self.assertEqual(self.run_ci(*args, **env)[0], 0)
        self.assertEqual(self.started, [])
        job = self.ci.plan(self.root)[1]
        self.assertTrue(self.ci.can_fork(job))
        for change in ({"tracer": "/x/ftrace"}, {"env": {"A": "1"}}, {"cmd": ["python3", "tools/x.py"]}):
            with mock.patch.multiple(job, **change):
                self.assertFalse(self.ci.can_fork(job), change)

    def test_without_a_zygote_that_answers_the_suites_still_run(self):
        for n in "ab":
            self.suite(n, "print('ran')")
        real = self.ci.Zygote
        def dead(root):
            z = real(root)
            z.proc.kill()
            z.proc.wait()
            return z
        with mock.patch.object(self.ci, "Zygote", dead):
            rc, out = self.run_ci()
        self.assertEqual((rc, out.count("ran\n"), len(self.started)), (0, 2, 2), out)


if __name__ == "__main__":
    unittest.main()
