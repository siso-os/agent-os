"""The private bank is pinned, its plant leaves no trace, and the sandbox hides the host."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

EVALS = Path(__file__).resolve().parents[1]
ROOT = EVALS.parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from work.evals import scar_compiler  # noqa: E402
from work.evals.adapters import arm_adapter, bank, grader_adapter, sandbox_cli  # noqa: E402
from work.evals.adapters import workspace_runner as wr  # noqa: E402

PLANT = """diff --git a/rule.py b/rule.py
--- a/rule.py
+++ b/rule.py
@@ -1 +1 @@
-LIMIT = 90
+LIMIT = 180
"""


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=x", "-c", "user.email=x@example.com", *args],
                          check=True, capture_output=True, text=True).stdout


class BankTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.bank = self.root / "bank"
        (self.bank / "plants").mkdir(parents=True)
        (self.bank / "_lib.py").write_text("")
        (self.bank / "job-1.py").write_text("print('{\"passed\": false}')\n")
        (self.bank / "plants/job-1.patch").write_text(PLANT)
        self.scar = {"id": "job-1", "bundle_sha256": bank.bundle_sha256(self.bank, "job-1")}
        self.repo = self.root / "repo"
        self.repo.mkdir()
        (self.repo / "rule.py").write_text("LIMIT = 90\n")
        git(self.repo, "init", "-q")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "the good version")

    def test_any_changed_bank_file_is_refused(self):
        self.assertEqual(bank.load_plant(self.bank, self.scar), PLANT.encode())
        for name in ("_lib.py", "job-1.py", "plants/job-1.patch"):
            path = self.bank / name
            before = path.read_text()
            path.write_text(before + "\n")
            with self.assertRaisesRegex(ValueError, "differs from the pin"):
                bank.load_plant(self.bank, self.scar)
            path.write_text(before)

    def test_the_plant_is_in_the_tree_and_nowhere_in_git(self):
        copy = self.root / "copy"
        shutil.copytree(self.repo, copy)
        commit, digest = bank.plant(self.repo, PLANT.encode())
        self.assertEqual((self.repo / "rule.py").read_text(), "LIMIT = 180\n")
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.assertEqual(git(self.repo, "log", "--format=%s").split(), ["Base"])
        objects = git(self.repo, "cat-file", "--batch-all-objects", "--batch-check=%(objectname) %(objecttype)")
        blobs = [git(self.repo, "cat-file", "-p", row.split()[0]) for row in objects.splitlines() if row.endswith("blob")]
        self.assertEqual(blobs, ["LIMIT = 180\n"])
        self.assertEqual(bank.plant(copy, PLANT.encode()), (commit, digest), "both arms must start from one commit")

    def test_a_frozen_base_never_runs_with_an_unpinned_bank(self):
        store = wr.ArtifactStore(self.root / "store")
        job = scar_compiler.load_jobs_jsonl(EVALS / "jobs.jsonl")[0]
        shutil.copy(self.bank / "job-1.py", self.bank / f"{job['id']}.py")
        (self.bank / f"plants/{job['id']}.patch").write_text("")

        class Resolver:
            def resolve(self, repo, base):
                return None, base

        original = wr.checkout_isolated_base
        self.addCleanup(setattr, wr, "checkout_isolated_base", original)
        wr.checkout_isolated_base = lambda *args: "0" * 64
        spec = {"job": job["id"], "repo": job["repo"], "base_sha": job["base"], "artifact_sha256": store.save_patch(b"")}
        with self.assertRaisesRegex(ValueError, "differs from the pin"):
            grader_adapter.grade_artifact(spec, store=store, resolver=Resolver(), hidden_tests_dir=self.bank)
        self.assertTrue(callable(arm_adapter.execute_arm))

    def test_every_frozen_job_pins_its_bundle(self):
        scars = json.loads((EVALS / "scars.json").read_text())["scars"]
        self.assertEqual(len({s["bundle_sha256"] for s in scars}), 40)
        self.assertTrue(all(" The change belongs in " in s["task"] for s in scars))


class SandboxTest(unittest.TestCase):
    ENV = {"ANTHROPIC_BASE_URL": "http://127.0.0.1:18999", "SISO_AGENT_OS_MOUNT": "/mount", "SISO_EVAL_ARM": "stock", "PRIVATE": "x"}

    def setUp(self):
        saved = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(saved)))
        os.environ.update(self.ENV)

    def test_only_ours_sees_agent_os(self):
        build = lambda arm: " ".join(sandbox_cli.command(Path("/base-dir"), arm, "/x/claude", "/socks", ["-p"]))
        self.assertIn("SISO_AGENT_OS_MOUNT /mount", build("ours"))
        for text in ("SISO_", "PRIVATE", "--bind /base-dir /base-dir"):
            self.assertNotIn(text, build("stock"))
        self.assertNotIn("PRIVATE", build("ours"))

    def test_a_remote_endpoint_is_refused(self):
        os.environ["ANTHROPIC_BASE_URL"] = "https://api.example.com"
        with self.assertRaises(SystemExit):
            sandbox_cli.endpoint()

    @unittest.skipUnless(sys.platform == "linux" and shutil.which("bwrap") and Path("/usr/bin/python3").exists(), "needs bwrap")
    def test_the_sandbox_hides_files_and_the_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            base, socks = Path(tmp) / "base", Path(tmp) / "socks"
            for d in (base / "repo", base / "home", base / "tmp", socks):
                d.mkdir(parents=True)
            secret = Path(tmp) / "hidden-test.py"
            secret.write_text("answer")
            probe = Path(tmp) / "probe"
            probe.write_text("#!/usr/bin/python3\nimport os, socket, sys\nopen('made', 'w').write('x')\n"
                             "s = socket.socket(); s.settimeout(2)\n"
                             f"print(os.path.exists({str(secret)!r}), s.connect_ex(('1.1.1.1', 443)) != 0, sorted(k for k in os.environ if 'SISO' in k))\n")
            probe.chmod(0o755)
            run = subprocess.run(sandbox_cli.command(base, "stock", str(probe), str(socks), []), capture_output=True, text=True, timeout=30)
            if run.returncode and "namespace" in run.stderr.lower():
                self.skipTest("this host allows no user namespaces")
            self.assertEqual(run.stdout.strip(), "False True []", run.stderr)
            self.assertTrue((base / "repo/made").is_file())


if __name__ == "__main__":
    unittest.main()
