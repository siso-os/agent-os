"""native/mac-agent-job must be invisible to whoever starts it: same input, output, folder, environment, limits, signals and
exit code as running the command directly, in a launchd job of its own, with nothing left behind. Needs a Mac."""
import ctypes, os, resource, signal, subprocess, sys, tempfile, time, unittest
from pathlib import Path

NATIVE = Path(__file__).resolve().parents[2] / "native"
SRC = NATIVE / "mac-agent-job.c"


def until(check, seconds=10):
    end = time.time() + seconds
    while time.time() < end:
        if check():
            return True
        time.sleep(0.05)
    return False


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def name(pid):
    return subprocess.run(["ps", "-o", "comm=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()


@unittest.skipUnless(sys.platform == "darwin", "launchd jobs exist only on a Mac")
class MacAgentJob(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.job = f"{cls.tmp.name}/mac-agent-job"
        cls.app = Path(cls.tmp.name).resolve() / "SISO Agents.app"
        subprocess.run([str(NATIVE / "siso-agents-app"), str(cls.app)], check=True, capture_output=True)
        cls.front = str(cls.app / "Contents/MacOS/SISO Agents")
        cls.build(cls.job, SRC, cls.front)  # a file anyone may read stands in for the access

    @staticmethod
    def build(to, needs, front):
        subprocess.run(["/usr/bin/clang", "-O2", "-Wall", "-Wextra", "-Werror", f'-DNEEDS_ACCESS="{needs}"', f'-DFRONT="{front}"',
                        "-o", to, str(SRC)], check=True)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def sh(self, script, *args, **kw):
        kw.setdefault("timeout", 60)
        return subprocess.run([self.job, "/bin/sh", "-c", script, *args], capture_output=True, **kw)

    def start(self, script):
        f = Path(self.tmp.name, f"pid.{time.time_ns()}")
        p = subprocess.Popen([self.job, "/bin/sh", "-c", f'echo $$ > {f}; {script}'], stdout=subprocess.PIPE)
        self.addCleanup(p.stdout.close)
        self.assertTrue(until(lambda: f.exists() and f.read_text().strip()))
        return p, int(f.read_text())

    def test_input_output_arguments_environment_and_exit_code_pass_through(self):
        blob = os.urandom(3_000_000)
        r = self.sh('cat; printf "%s|%s|%s" "$1" "$ODD" "$PWD" >&2; exit 7', "sh", "two  words 'q' ✓", input=blob,
                    cwd="/private/tmp", env={**os.environ, "ODD": "a\nb=$c <&>"})
        self.assertEqual((r.returncode, r.stdout == blob), (7, True))
        self.assertEqual(r.stderr.decode(), "two  words 'q' ✓|a\nb=$c <&>|/private/tmp")

    def test_it_runs_in_its_own_launchd_job_with_the_starter_limits(self):
        soft = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
        r = self.sh('ulimit -n; umask; ps -o comm= -p $PPID; ps -o pgid= -p $$; echo $$')
        n, mask, parent, group, pid = r.stdout.decode().split()
        now = os.umask(0o22)
        os.umask(now)
        self.assertEqual((n, int(mask, 8)), ("unlimited" if soft == resource.RLIM_INFINITY else str(soft), now))
        self.assertTrue(parent.endswith("mac-agent-job"))
        self.assertEqual(group, pid)  # an agent host stops an agent by its process group

    def test_the_app_that_never_changes_is_the_program_macos_asks_about(self):
        p, pid = self.start("sleep 30")
        self.assertEqual(name(ctypes.CDLL(None).responsibility_get_pid_responsible_for_pid(pid)), self.front)
        p.terminate()
        p.wait(20)

    def test_without_the_app_the_job_is_the_launcher_itself(self):
        job = f"{self.tmp.name}/no-app"
        self.build(job, SRC, "/no/such")
        r = subprocess.run([job, "/bin/sh", "-c", "ps -o ppid= -p $PPID; exit 5"], capture_output=True, text=True, timeout=60)
        self.assertEqual((r.returncode, r.stdout.strip()), (5, "1"))  # launchd started it

    def test_the_app_is_built_once_and_never_replaced(self):
        was = os.stat(self.front)
        r = subprocess.run([str(NATIVE / "siso-agents-app"), str(self.app)], capture_output=True, text=True)
        self.assertEqual((r.returncode, os.stat(self.front)), (0, was), r.stderr)

    def test_the_app_passes_on_signals_and_how_its_command_ended(self):
        p = subprocess.Popen([self.front, "/bin/sh", "-c", 'trap "echo stopping; exit 3" TERM; echo up; while :; do sleep 0.1; done'],
                             stdout=subprocess.PIPE)
        self.assertEqual(p.stdout.readline(), b"up\n")
        p.send_signal(signal.SIGTERM)
        self.assertEqual(p.communicate(timeout=20)[0], b"stopping\n")
        self.assertEqual(p.returncode, 3)
        self.assertEqual(subprocess.run([self.front, "/bin/sh", "-c", "kill -KILL $$"]).returncode, -signal.SIGKILL)
        self.assertEqual(subprocess.run([self.front, "/no/such"], capture_output=True).returncode, 127)

    def test_secrets_reach_no_command_line_or_file(self):
        p, pid = self.start("sleep 30")
        lines = subprocess.run(["ps", "-Ao", "args="], capture_output=True, text=True).stdout.splitlines()
        app, job = sorted(x for x in lines if "--serve /tmp/siso-job." in x and str(p.pid) in x)
        self.assertEqual(app, f"{self.front} {job}")
        self.assertEqual(len(job.split()), 4)  # program, --serve, socket, label
        self.assertFalse(Path(job.split()[2]).parent.exists())
        p.terminate()
        p.wait(20)

    def test_version(self):
        r = subprocess.run([self.job, "--version"], capture_output=True, text=True, timeout=60)
        self.assertEqual((r.returncode, r.stdout), (0, "mac-agent-job 1\n"))

    def test_a_command_that_cannot_run_says_why(self):
        r = subprocess.run([self.job, "/no/such"], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 127)
        self.assertIn("/no/such: No such file", r.stderr)

    def test_signals_reach_the_command_and_a_signal_death_is_reported_as_one(self):
        p, _ = self.start('trap "echo stopping; exit 3" TERM; while :; do sleep 0.1; done')
        p.send_signal(signal.SIGTERM)
        self.assertEqual((p.wait(20), p.stdout.read()), (3, b"stopping\n"))
        self.assertEqual(self.sh("kill -KILL $$").returncode, -signal.SIGKILL)

    def test_killing_the_starter_outright_stops_everything(self):
        p, pid = self.start('trap "" TERM; while :; do sleep 0.1; done')  # ignores TERM, so it needs the KILL
        p.kill()
        p.wait(20)
        self.assertTrue(until(lambda: not alive(pid), 20))

    def test_a_server_left_running_keeps_running_and_no_job_is_left(self):
        out = Path(self.tmp.name, "server")
        self.sh(f'/usr/bin/perl -e \'use POSIX; exit if fork; setsid; open F,">","{out}"; print F $$; close F; '
                'close STDOUT; close STDERR; sleep 60\'')
        self.assertTrue(until(lambda: out.exists() and out.read_text()))
        time.sleep(1)
        self.assertTrue(alive(int(out.read_text())))
        os.kill(int(out.read_text()), signal.SIGKILL)
        jobs = lambda: subprocess.run(["launchctl", "list"], capture_output=True, text=True).stdout
        mine = f"com.siso.agent.{os.getpid()}"
        self.assertNotIn(mine, jobs())

    def test_without_launchd_the_command_still_runs_once_in_place(self):
        odd = Path(self.tmp.name, "a<b")  # a path launchd's file cannot hold, so the job is never started
        odd.mkdir()
        os.link(self.job, odd / "mac-agent-job")
        r = subprocess.run([str(odd / "mac-agent-job"), "/bin/sh", "-c", "echo once; ps -o ppid= -p $$; exit 5"],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual((r.returncode, r.stdout.split()), (5, ["once", str(os.getpid())]))

    def test_without_file_access_the_command_runs_in_place_and_no_job_is_left(self):
        job = f"{self.tmp.name}/no-access"
        self.build(job, "/no/such", self.front)
        r = subprocess.run([job, "/bin/sh", "-c", "echo once; ps -o ppid= -p $$; exit 5"], capture_output=True, text=True, timeout=60)
        self.assertEqual((r.returncode, r.stdout.split()), (5, ["once", str(os.getpid())]))
        jobs = subprocess.run(["launchctl", "list"], capture_output=True, text=True).stdout
        self.assertNotIn(f"com.siso.agent.{os.getpid()}", jobs)

    def test_the_script_builds_it_once_and_survives_a_build_that_fails(self):
        script, cache = str(NATIVE / "mac-agent-job"), Path(self.tmp.name, "cache")
        parent = "exit 4"
        run = lambda c: subprocess.run([script, "/bin/sh", "-c", parent], capture_output=True, text=True, timeout=60,
                                       env={**os.environ, "XDG_CACHE_HOME": str(c)})
        for _ in range(2):  # built, then reused
            r = run(cache)
            self.assertEqual(r.returncode, 4, r.stderr)
            (built,) = (cache / "siso").iterdir()
            built.touch() if _ == 0 else self.assertEqual(built.stat().st_mtime_ns, stamp)
            stamp = built.stat().st_mtime_ns
        cache.with_name("file").write_text("")  # a cache folder that can't be made
        r = run(cache.with_name("file"))
        self.assertEqual(r.returncode, 4, r.stderr)


if __name__ == "__main__":
    unittest.main()
