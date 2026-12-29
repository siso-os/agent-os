"""The scoreboard must not be able to flatter us: a broken command is never a 0, a gain is never typed in,
noise is not a gain, and somebody's half-done work is not measured as if it were main."""
import contextlib
import datetime as dt
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
from tools.control_plane import scoreboard as SB  # noqa: E402

TODAY = dt.datetime(2026, 12, 27, tzinfo=dt.timezone.utc)


def mark(id="A", cmd="echo 1", unit="count", direction="lower_is_better", cwd=".", **more):
    return {"id": id, "title": id, "domain": "tests", "unit": unit, "direction": direction,
            "run": {"repo": "r", "cwd": cwd, "cmd": cmd}, **more}


def run(value, day=1, id="A", host="h", sha=None, **more):
    at = f"2026-12-{day:02d}T00:00:00Z"
    return {"id": id, "value": value, "at": at, "code_at": at, "host": host, "sha": sha or f"s{day}", **more}


def git(where, *args):
    subprocess.run(["git", "-C", str(where), "-c", "user.name=t", "-c", "user.email=test@example.com", *args], check=True, capture_output=True)


class Scoreboard(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo, hub = self.dir / "r", self.dir / "hub"
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repo)], check=True)
        for text, day in (("a\nb\nc\nd\n", "2026-12-01T00:00:00Z"), ("a\n", "2026-12-20T00:00:00Z")):
            (self.repo / "faults").write_text(text)
            git(self.repo, "add", ".")
            os.environ["GIT_COMMITTER_DATE"] = day
            git(self.repo, "commit", "-qm", day)
        del os.environ["GIT_COMMITTER_DATE"]
        subprocess.run(["git", "clone", "-q", "--bare", str(self.repo), str(hub)], check=True)
        git(self.repo, "remote", "add", "origin", str(hub))

    def measure(self, *marks, **more):
        return SB.measure(list(marks), {"r": self.repo}, self.dir, **more)

    def test_reads_the_last_number_of_the_last_line(self):
        self.assertEqual(self.measure(mark(cmd="echo 9; echo '3 of 4: 75.5'"))[0]["value"], 75.5)

    def test_a_broken_command_is_not_a_zero(self):
        for cmd in ("echo 5; exit 1", "echo none", "grep -c nothing /not/here | cat", "sleep 9"):
            said = self.measure(mark(cmd=cmd), limit=0.5)[0]
            self.assertIsNone(said["value"], cmd)
            self.assertTrue(said["error"], cmd)

    def test_measures_main_and_not_the_half_done_work_beside_it(self):
        (self.repo / "faults").write_text("")
        self.assertEqual(self.measure(mark(cmd="grep -c . faults"))[0]["value"], 1)
        self.assertEqual((self.repo / "faults").read_text(), "")
        trees = subprocess.run(["git", "-C", str(self.repo), "worktree", "list"], capture_output=True, text=True).stdout
        self.assertEqual(len(trees.splitlines()), 1)

    def test_a_copy_that_holds_only_some_folders_is_filled_in_first(self):
        (self.repo / "far").mkdir()
        (self.repo / "far/x").write_text("1\n2\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "far")
        git(self.repo, "push", "-q", "origin", "main")
        git(self.repo, "sparse-checkout", "set", "near")
        self.assertFalse((self.repo / "far").exists())
        said = self.measure(mark(cmd="cat x | wc -l", cwd="far"))
        self.assertEqual(said[0]["value"], 2)
        self.assertFalse((self.repo / "far").exists())

    def test_an_earlier_day_is_measured_from_its_own_code(self):
        old = self.measure(mark(cmd="grep -c . faults"), when="2026-12-10")
        now = self.measure(mark(cmd="grep -c . faults"))
        got = SB.standing(mark(), old + now, TODAY)
        self.assertEqual((got["start"], got["now"], got["x"], got["state"]), (4, 1, 4.0, "better"))

    def test_installed_packages_are_lent_to_code_that_asks_for_the_same_ones(self):
        needs = mark(cmd="cat node_modules/n")
        needs["run"]["needs"] = "node_modules"
        self.assertEqual(self.measure(needs, when="2026-12-22"), [])  # nothing is installed here
        for lock in ("one", "two"):
            (self.repo / "package-lock.json").write_text(lock)
            git(self.repo, "add", "package-lock.json")
            os.environ["GIT_COMMITTER_DATE"] = f"2026-12-2{len(lock)}T0{'t' == lock[0]:d}:00:00Z"
            git(self.repo, "commit", "-qm", lock)
        del os.environ["GIT_COMMITTER_DATE"]
        git(self.repo, "push", "-q", "origin", "main")
        (self.repo / "node_modules").mkdir()
        (self.repo / "node_modules/n").write_text("7\n")
        (self.repo / "faults").write_text("half done")
        self.assertEqual(self.measure(needs)[0]["value"], 7)
        self.assertEqual(self.measure(needs, when="2026-12-23T00:30:00Z"), [])  # that day asked for other packages
        self.assertEqual((self.repo / "node_modules/n").read_text(), "7\n")
        sister = self.dir / "sister"
        git(self.repo, "worktree", "add", "-q", "--detach", str(sister), "origin/main")
        self.assertEqual(SB.measure([needs], {"r": sister}, self.dir)[0]["value"], 7)  # borrowed from the first copy
        self.assertFalse((sister / "node_modules").exists())

    def test_to_zero_is_better_but_has_no_multiplier(self):
        got = SB.standing(mark(), [run(5), run(0, 2)], TODAY)
        self.assertEqual((got["state"], got["x"]), ("better", None))

    def test_a_drop_shows_as_worse(self):
        got = SB.standing(mark(direction="higher_is_better"), [run(8), run(4, 2)], TODAY)
        self.assertEqual((got["state"], got["x"]), ("worse", 0.5))

    def test_times_need_one_machine_and_more_than_noise(self):
        ms = mark(unit="ms")
        self.assertEqual(SB.standing(ms, [run(100, host="slow"), run(10, 2, host="fast")], TODAY)["state"], "first number")
        self.assertEqual(SB.standing(ms, [run(100, node="26"), run(150, 2, node="22")], TODAY)["state"], "first number")
        self.assertEqual(SB.standing(ms, [run(100), run(95, 2)], TODAY)["state"], "same")
        self.assertEqual(SB.standing(ms, [run(100), run(50, 2)], TODAY)["state"], "better")

    def test_the_multiplier_is_the_one_the_two_numbers_make(self):
        self.assertIn("20.7 → 179.1, 8.7x worse", SB.show(SB.board([mark()], [run(20.7), run(179.1, 2)])))

    def test_a_failure_today_shows_beside_the_last_good_number(self):
        got = SB.standing(mark(), [run(3), run(None, 2, error="exit 1: gone")], TODAY)
        self.assertEqual((got["now"], got["error"]), (3, "exit 1: gone"))

    def test_a_gain_whose_partner_got_worse_is_marked(self):
        marks = [mark("A", partner="B"), mark("B", direction="higher_is_better")]
        made = SB.board(marks, [run(9), run(1, 2), run(50, id="B"), run(5, 2, id="B")])
        self.assertTrue(made["rows"][0]["look"])
        self.assertIn("look before you believe it", SB.show(made))

    def test_the_installed_copy_stays_clean_and_the_board_reads_both_histories(self):
        (self.dir / "measured.jsonl").write_text(json.dumps(mark(cmd="echo 5")))
        kept = self.dir / "beside/runs.jsonl"
        old, SB.ROOT, os.environ["SISO_SCOREBOARD_RUNS"] = SB.ROOT, self.dir, str(kept)
        self.addCleanup(lambda: (setattr(SB, "ROOT", old), os.environ.pop("SISO_SCOREBOARD_RUNS")))
        (self.dir / "runs.jsonl").write_text(json.dumps(run(10)) + "\n")
        with contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(SB.main(["--dir", str(self.dir), "measure", "--repo", f"r={self.repo}"]), 0)
            SB.main(["--dir", str(self.dir), "board"])
        self.assertEqual(len((self.dir / "runs.jsonl").read_text().splitlines()), 1)
        self.assertEqual(json.loads(kept.read_text())["value"], 5)
        self.assertIn("10 → 5", said.getvalue())

    def test_wrong_rows_are_refused(self):
        self.assertEqual(len(SB.problems([mark(), mark(), mark("B", partner="C"), {"id": "D"}])), 3)

    def test_our_own_list_is_right_and_the_board_opens(self):
        self.assertEqual(SB.problems(SB.rows(SB.ROOT / "measured.jsonl")), [])
        for say in ([], ["--md"], ["--json"]):
            done = subprocess.run([sys.executable, str(REPO / "bin/siso-leverage"), "board", *say], capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stderr)
        self.assertGreater(json.loads(done.stdout)["benchmarks"], 0)


if __name__ == "__main__":
    unittest.main()
