"""laptop-cap-park moves big idle entries out of memory; what is small, fresh, in use or linked stays, and no path breaks."""
import os, subprocess, sys, tempfile, time, unittest

PARK = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "laptop-cap-park")


@unittest.skipUnless(sys.platform == "linux", "reads /proc")
class Park(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.addCleanup(self.d.cleanup)
        self.src, self.dst = os.path.join(self.d.name, "tmp"), os.path.join(self.d.name, "disk")
        os.mkdir(self.src)

    def entry(self, name, kb=200):
        os.makedirs(os.path.join(self.src, name, "in"))
        with open(os.path.join(self.src, name, "in", "file"), "wb") as f: f.write(os.urandom(kb * 1024))

    def run_park(self, *args, idle="0.001", expire="24", max_mb="1536", cwd=None):
        time.sleep(.1)
        env = dict(os.environ, LAPTOP_CAP_PARK_FROM=self.src, LAPTOP_CAP_PARK_TO=self.dst, LAPTOP_CAP_PARK_MIN_MB="0.1", LAPTOP_CAP_PARK_IDLE_MIN=idle, LAPTOP_CAP_PARK_EXPIRE_HOURS=expire, LAPTOP_CAP_PARK_MAX_MB=max_mb)
        p = subprocess.run([sys.executable, PARK, *args], capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout

    def linked(self, name): return os.path.islink(os.path.join(self.src, name))

    def test_a_big_idle_entry_moves_and_its_path_still_works(self):
        self.entry("big"); self.entry("small", 4)
        before = open(os.path.join(self.src, "big/in/file"), "rb").read()
        self.assertIn("would move", self.run_park()); self.assertFalse(self.linked("big"))
        self.run_park("--go")
        self.assertTrue(self.linked("big")); self.assertFalse(self.linked("small"))
        self.assertEqual(open(os.path.join(self.src, "big/in/file"), "rb").read(), before)
        self.assertEqual(sorted(os.listdir(self.src)), ["big", "small"])

    def test_a_single_file_moves_too(self):
        with open(os.path.join(self.src, "one.json"), "wb") as f: f.write(b"x" * 300_000)
        self.assertNotIn("left", self.run_park("--go")); self.assertTrue(self.linked("one.json"))
        self.assertEqual(os.path.getsize(os.path.join(self.src, "one.json")), 300_000)

    def test_a_fresh_entry_and_one_in_use_stay(self):
        self.entry("fresh"); self.run_park("--go", idle="5"); self.assertFalse(self.linked("fresh"))
        job = subprocess.Popen(["sleep", "30"], cwd=os.path.join(self.src, "fresh", "in"))
        try: self.run_park("--go"); self.assertFalse(self.linked("fresh"))
        finally: job.kill(); job.wait()
        self.run_park("--go"); self.assertTrue(self.linked("fresh"))

    def aged_copy(self):
        self.entry("tree")
        self.run_park("--go")
        old = time.time() - 25 * 3600
        # Simulate relatime refreshing access times without a write.
        for base, name in [(self.src, "tree"), (self.dst, "tree"), (self.dst, "tree/in"), (self.dst, "tree/in/file")]:
            os.utime(os.path.join(base, name), (time.time(), old), follow_symlinks=False)
        return os.path.join(self.dst, "tree/in/file")

    def test_expiry_observes_the_whole_tree_and_link(self):
        path = self.aged_copy()
        self.assertIn("would remove", self.run_park())
        self.run_park("--go", expire="0")
        self.assertTrue(self.linked("tree"))
        with open(path, "rb"):
            self.run_park("--go")
            self.assertTrue(self.linked("tree"))
        self.run_park("--go")
        self.assertFalse(self.linked("tree"))
        self.assertFalse(os.path.exists(path))

    def test_recent_nested_write_keeps_old_tree(self):
        path = self.aged_copy()
        with open(path, "ab") as f:
            f.write(b"new")
        self.run_park("--go")
        self.assertTrue(self.linked("tree"))
        self.assertTrue(os.path.isfile(path))

    def test_the_copy_goes_when_its_link_is_gone(self):
        self.entry("done"); self.run_park("--go"); self.run_park("--go")
        self.assertEqual(os.listdir(self.dst), ["done"])
        os.unlink(os.path.join(self.src, "done")); self.run_park("--go")
        self.assertEqual(os.listdir(self.dst), [])

    def _age_parked(self, name, hours):
        ts = time.time() - hours * 3600
        for p in (os.path.join(self.src, name), os.path.join(self.dst, name), os.path.join(self.dst, name, "in"), os.path.join(self.dst, name, "in", "file")):
            os.utime(p, (ts, ts), follow_symlinks=False)

    def test_max_mb_evicts_oldest_unbusy_entries_and_unlinks_them(self):
        for name in ("old", "mid", "new"):
            self.entry(name, kb=200)
        self.run_park("--go")
        self._age_parked("old", 10)
        self._age_parked("mid", 5)
        self._age_parked("new", 1)

        # Cap disabled (0) keeps all three
        self.run_park("--go", max_mb="0")
        self.assertEqual(sorted(os.listdir(self.dst)), ["mid", "new", "old"])

        # Dry run reports oldest over cap without mutating
        out = self.run_park(max_mb="0.45")
        self.assertIn("would remove", out)
        self.assertIn("old", out)
        self.assertTrue(self.linked("old"))

        # Apply evicts oldest + unlinks its /tmp symlink, keeping newer entries under cap
        self.run_park("--go", max_mb="0.45")
        self.assertFalse(self.linked("old"))
        self.assertEqual(sorted(os.listdir(self.dst)), ["mid", "new"])
        self.assertTrue(self.linked("mid"))
        self.assertTrue(self.linked("new"))

    def test_max_mb_never_evicts_busy_entry(self):
        for name in ("old", "mid", "new"):
            self.entry(name, kb=200)
        self.run_park("--go")
        self._age_parked("old", 10)
        self._age_parked("mid", 5)
        self._age_parked("new", 1)

        with open(os.path.join(self.dst, "old", "in", "file"), "rb"):
            self.run_park("--go", max_mb="0.45")
            self.assertTrue(self.linked("old"))
            self.assertFalse(self.linked("mid"))
            self.assertTrue(self.linked("new"))
            self.assertEqual(sorted(os.listdir(self.dst)), ["new", "old"])

    def test_drop_removes_read_only_owned_subtrees(self):
        self.entry("ro-release")
        ro_dir = os.path.join(self.src, "ro-release", "in")
        self.run_park("--go")
        dst_ro = os.path.join(self.dst, "ro-release", "in")
        os.chmod(dst_ro, 0o555)
        self.addCleanup(lambda: os.path.exists(dst_ro) and os.chmod(dst_ro, 0o755))
        os.unlink(os.path.join(self.src, "ro-release"))
        self.run_park("--go")
        self.assertEqual(os.listdir(self.dst), [])


if __name__ == "__main__":
    unittest.main()
