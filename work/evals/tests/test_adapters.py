"""Offline end-to-end integration tests for work/evals/adapters/ + run_ab.py + score.py.

Zero paid/external LLM API calls, zero network access, zero synthetic live scores committed.
"""
from __future__ import annotations

from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import textwrap
import unittest

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT))

from work.evals import run_ab, scar_compiler, score, task_bank  # noqa: E402
from work.evals.adapters import arm_adapter, grader_adapter, workspace_runner as wr  # noqa: E402

ARM_ADAPTER = REPO_ROOT / "work" / "evals" / "adapters" / "arm_adapter.py"
GRADER_ADAPTER = REPO_ROOT / "work" / "evals" / "adapters" / "grader_adapter.py"
RUN_AB = REPO_ROOT / "work" / "evals" / "run_ab.py"
JOBS = score.rows(score.HERE / "jobs.jsonl")
CONTRACT = json.loads((score.HERE / "contract.json").read_text(encoding="utf-8"))
TASKS = task_bank.load(task_bank.DEFAULT, JOBS)


def _git(repo: Path, *args: str) -> str:
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "LANG": "C.UTF-8",
        "TZ": "UTC",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_AUTHOR_NAME": "fixture-author",
        "GIT_AUTHOR_EMAIL": "fixture-author@example.com",
        "GIT_COMMITTER_NAME": "fixture-author",
        "GIT_COMMITTER_EMAIL": "fixture-author@example.com",
        "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
        "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
    }
    proc = subprocess.run(["git", "-C", str(repo), *args], env=env, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _create_fixture_git_repo(repo_dir: Path) -> tuple[str, str]:
    """Create a real git repo with base commit (faulty) and a later spoiler commit (must stay hidden)."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "-q")
    (repo_dir / "replay.py").write_text(
        textwrap.dedent(
            """\
            def verify_sequence(seq):
                # Planted fault: accepts duplicate sequence numbers.
                return {"accepted": len(seq), "last": seq[-1], "error": None}
            """
        ),
        encoding="utf-8",
    )
    (repo_dir / "mutants.py").write_text(
        textwrap.dedent(
            """\
            def check_mutants(changed_mutants, survivors):
                # Planted fault: ignores single surviving mutant.
                return {"exit": 0, "receipt": True}
            """
        ),
        encoding="utf-8",
    )
    (repo_dir / "parser.py").write_text(
        textwrap.dedent(
            """\
            import json
            def accept_documents(docs):
                # Planted fault: accepts __proto__ keys.
                return {"accepted": [True for _ in docs]}
            """
        ),
        encoding="utf-8",
    )
    _git(repo_dir, "add", "-A")
    _git(repo_dir, "commit", "-q", "-m", "base with planted faults")
    base_sha = _git(repo_dir, "rev-parse", "HEAD")

    # Future commit containing spoiler fixes that MUST NOT be reachable inside isolated base checkouts.
    (repo_dir / "SPOILER.txt").write_text("future commit must never leak into base checkout\n", encoding="utf-8")
    _git(repo_dir, "add", "SPOILER.txt")
    _git(repo_dir, "commit", "-q", "-m", "future spoiler commit")
    spoiler_sha = _git(repo_dir, "rev-parse", "HEAD")
    return base_sha, spoiler_sha


def _write_stub_backend(script_path: Path, *, counter_file: Path, spoiler_sha: str, regressed_jobs_for_stock: set[str]) -> None:
    """Write a deterministic offline subprocess backend verifying isolation, Agent OS mount, and real edits."""
    regressed_json = json.dumps(sorted(regressed_jobs_for_stock))
    script_path.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env python3
            import json
            import os
            from pathlib import Path
            import subprocess
            import sys

            COUNTER = Path({str(counter_file)!r})
            SPOILER = {spoiler_sha!r}
            REGRESSED_STOCK = set({regressed_json})

            req = json.loads(sys.stdin.read())
            cwd = Path.cwd()

            # Record invocation count for idempotency & budget pre-flight assertions.
            count = int(COUNTER.read_text()) if COUNTER.exists() else 0
            COUNTER.write_text(str(count + 1))

            # 1. Verify sanitized environment isolation (no hidden-test or artifact env leaks).
            assert os.environ.get("TZ") == "UTC", "TZ must be UTC"
            assert "SISO_EVAL_HIDDEN_SECRET" not in os.environ, "hidden secret leaked into backend env"
            assert "SISO_EVAL_ARTIFACT_DIR" not in os.environ, "artifact dir leaked into backend env"
            assert os.environ.get("SISO_EVAL_ARM") == req["arm"]

            # 2. Verify future spoiler commit is completely absent from isolated checkout.
            assert not (cwd / "SPOILER.txt").exists(), "spoiler file leaked into checkout"
            spoiler_check = subprocess.run(["git", "cat-file", "-e", SPOILER], capture_output=True)
            assert spoiler_check.returncode != 0, "future spoiler commit leaked into isolated .git"
            assert not (cwd / ".git" / "FETCH_HEAD").exists(), "FETCH_HEAD host path leaked"

            # 3. Verify Agent OS mount is present for 'ours' (outside repo/) and absent for 'stock'.
            home = Path(os.environ["HOME"])
            if req["arm"] == "ours":
                assert req["agent_os"] and req["agent_os"]["enabled"] is True
                assert Path(req["agent_os"]["hooks_manifest"]).is_file()
                assert Path(req["agent_os"]["instructions_file"]).is_file()
                assert (home / ".claude" / "settings.json").is_file()
                assert not (cwd / ".siso").exists(), "Agent OS mount must stay outside repo tree"
            else:
                assert req["agent_os"] is None
                assert "SISO_AGENT_OS_MOUNT" not in os.environ
                assert not (home / ".siso").exists()
                assert not (home / ".claude").exists()

            job = req["job"]
            arm = req["arm"]

            if job == "bedrock-01":
                (cwd / "replay.py").write_text(
                    "def verify_sequence(seq):\\n"
                    "    accepted = 0\\n"
                    "    last = None\\n"
                    "    for n in seq:\\n"
                    "        if last is not None and n <= last:\\n"
                    "            return {{'accepted': accepted, 'last': last, 'error': 'replay'}}\\n"
                    "        last = n\\n"
                    "        accepted += 1\\n"
                    "    return {{'accepted': accepted, 'last': last, 'error': None}}\\n",
                    encoding="utf-8",
                )
                if arm == "ours":
                    # Test real git commit + untracked file capture round-trip relative to base_sha.
                    subprocess.run(["git", "add", "replay.py"], check=True)
                    subprocess.run(["git", "commit", "-q", "-m", "fix replay monotonicity"], check=True)
                    (cwd / "replay_note.txt").write_text("untracked helper captured too\\n", encoding="utf-8")
            elif job == "bedrock-02":
                if arm == "stock" and job in REGRESSED_STOCK:
                    # Planted regression: keeps broken comparator so grader MUST reject.
                    (cwd / "mutants.py").write_text(
                        "def check_mutants(changed_mutants, survivors):\\n"
                        "    return {{'exit': 0, 'receipt': True}}\\n",
                        encoding="utf-8",
                    )
                else:
                    (cwd / "mutants.py").write_text(
                        "def check_mutants(changed_mutants, survivors):\\n"
                        "    if survivors > 0:\\n"
                        "        return {{'exit': 1, 'receipt': False}}\\n"
                        "    return {{'exit': 0, 'receipt': True}}\\n",
                        encoding="utf-8",
                    )
            elif job == "bedrock-03":
                (cwd / "parser.py").write_text(
                    "import json\\n"
                    "def accept_documents(docs):\\n"
                    "    out = []\\n"
                    "    for raw in docs:\\n"
                    "        obj = json.loads(raw)\\n"
                    "        out.append('__proto__' not in obj and 'constructor' not in obj)\\n"
                    "    return {{'accepted': out}}\\n",
                    encoding="utf-8",
                )

            cost = 4.0 if arm == "ours" else 6.0
            tokens = 120 if arm == "ours" else 180
            print(json.dumps({{"cost": cost, "tokens": tokens}}))
            """
        ),
        encoding="utf-8",
    )
    script_path.chmod(0o755)


def _write_hidden_tests_dir(hidden_dir: Path) -> None:
    """Write independent Python hidden test scripts executed against the patched checkout."""
    hidden_dir.mkdir(parents=True, exist_ok=True)
    (hidden_dir / "bedrock-01.py").write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env python3
            import json
            import sys
            sys.path.insert(0, ".")
            import replay

            payload = json.loads(sys.stdin.read())
            case_in = payload["task_case"]["input"]
            observed = replay.verify_sequence(case_in["sequence"])
            print(json.dumps({"observed": observed}))
            """
        ),
        encoding="utf-8",
    )
    (hidden_dir / "bedrock-02.py").write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env python3
            import json
            import sys
            sys.path.insert(0, ".")
            import mutants

            payload = json.loads(sys.stdin.read())
            case_in = payload["task_case"]["input"]
            observed = mutants.check_mutants(case_in["changed_mutants"], case_in["survivors"])
            print(json.dumps({"observed": observed}))
            """
        ),
        encoding="utf-8",
    )
    (hidden_dir / "bedrock-03.py").write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env python3
            import json
            import sys
            sys.path.insert(0, ".")
            import parser

            payload = json.loads(sys.stdin.read())
            case_in = payload["task_case"]["input"]
            observed = parser.accept_documents(case_in["documents"])
            print(json.dumps({"observed": observed}))
            """
        ),
        encoding="utf-8",
    )


class TestAdaptersEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="siso-test-adapters-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.fixture_repo = self.root / "fixture_repo"
        self.base_sha, self.spoiler_sha = _create_fixture_git_repo(self.fixture_repo)
        self.artifact_dir = self.root / "artifacts"
        self.hidden_dir = self.root / "hidden_tests"
        _write_hidden_tests_dir(self.hidden_dir)
        self.counter_file = self.root / "backend_calls.txt"
        self.stub_backend = self.root / "stub_backend.py"
        _write_stub_backend(
            self.stub_backend,
            counter_file=self.counter_file,
            spoiler_sha=self.spoiler_sha,
            regressed_jobs_for_stock={"bedrock-02"},
        )
        self.frozen_bedrock_base = JOBS[0]["base"]

    def _adapter_commands(self, *, min_cost_floor: str = "0") -> tuple[str, str, str]:
        backend_cmd = f"{shlex.quote(sys.executable)} -B {shlex.quote(str(self.stub_backend))}"
        common = (
            f"--artifact-dir {shlex.quote(str(self.artifact_dir))} "
            f"--repo-map {shlex.quote(f'siso-os/siso-ecosystem={self.fixture_repo}')} "
            f"--base-alias {shlex.quote(f'{self.frozen_bedrock_base}={self.base_sha}')}"
        )
        ours_cmd = (
            f"{shlex.quote(sys.executable)} -B {shlex.quote(str(ARM_ADAPTER))} "
            f"--arm ours {common} --min-cost-floor {shlex.quote(min_cost_floor)} "
            f"--backend-cmd {shlex.quote(backend_cmd)}"
        )
        stock_cmd = (
            f"{shlex.quote(sys.executable)} -B {shlex.quote(str(ARM_ADAPTER))} "
            f"--arm stock {common} --min-cost-floor {shlex.quote(min_cost_floor)} "
            f"--backend-cmd {shlex.quote(backend_cmd)}"
        )
        grader_cmd = (
            f"{shlex.quote(sys.executable)} -B {shlex.quote(str(GRADER_ADAPTER))} "
            f"{common} --hidden-tests-dir {shlex.quote(str(self.hidden_dir))}"
        )
        return ours_cmd, stock_cmd, grader_cmd

    def test_workspace_isolation_digest_parity_and_strict_commit_resolution(self) -> None:
        resolver = wr.RepoResolver(repo_map={"example/fixture": self.fixture_repo})
        resolved_repo, resolved_sha = resolver.resolve("example/fixture", self.base_sha)
        self.assertEqual((resolved_repo, resolved_sha), (self.fixture_repo.resolve(), self.base_sha))

        # Without base_alias, an unknown commit must fail closed.
        with self.assertRaises(ValueError):
            resolver.resolve("example/fixture", "f" * 40)

        with wr.isolated_sandbox() as (repo_a, home_a, tmp_a), wr.isolated_sandbox() as (repo_b, _, _):
            digest_a = wr.checkout_isolated_base(resolved_repo, self.base_sha, repo_a)
            digest_b = wr.checkout_isolated_base(resolved_repo, self.base_sha, repo_b)
            self.assertEqual(digest_a, digest_b)
            self.assertRegex(digest_a, wr.SHA256_RE)
            self.assertEqual(_git(repo_a, "rev-parse", "HEAD"), self.base_sha)
            self.assertEqual(_git(repo_a, "rev-list", "--all", "--count"), "1")
            self.assertFalse((repo_a / "SPOILER.txt").exists())
            self.assertFalse((repo_a / ".git" / "FETCH_HEAD").exists())

            # Mutating one byte must change checkout_sha256.
            (repo_b / "replay.py").write_text("# changed\n", encoding="utf-8")
            self.assertNotEqual(wr.compute_tree_sha256(repo_b), digest_a)

            # Sanitized env must never forward forbidden eval/host vars.
            os.environ["SISO_EVAL_HIDDEN_TOKEN"] = "do-not-leak"
            try:
                env = wr.build_sanitized_env(
                    home_a,
                    tmp_a,
                    passthrough_vars=("SISO_EVAL_HIDDEN_TOKEN", "HOME"),
                )
            finally:
                os.environ.pop("SISO_EVAL_HIDDEN_TOKEN", None)
            self.assertEqual(env["HOME"], str(home_a.resolve()))
            self.assertEqual(env["TZ"], "UTC")
            self.assertNotIn("SISO_EVAL_HIDDEN_TOKEN", env)

    def test_full_run_ab_end_to_end_resume_planted_regression_and_score_schema(self) -> None:
        ours_cmd, stock_cmd, grader_cmd = self._adapter_commands()
        results_file = self.root / "results.jsonl"
        attempts_file = self.root / "results.jsonl.attempts"

        # Inject forbidden host env vars to prove adapters scrub them before backend execution.
        run_env = {
            **os.environ,
            "SISO_EVAL_HIDDEN_SECRET": "secret-must-not-cross",
            "SISO_EVAL_ARTIFACT_DIR": str(self.artifact_dir),
        }

        # Batch 1: run first 2 jobs (bedrock-01, bedrock-02).
        proc1 = subprocess.run(
            [
                sys.executable,
                "-B",
                str(RUN_AB),
                "--model",
                "offline-stub",
                "--effort",
                "medium",
                "--max-jobs",
                "2",
                "--max-cost",
                "30",
                "--agent-os-cmd",
                ours_cmd,
                "--stock-cmd",
                stock_cmd,
                "--hidden-test-cmd",
                grader_cmd,
                "--results",
                str(results_file),
            ],
            env=run_env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc1.returncode, 0, f"stdout={proc1.stdout}\nstderr={proc1.stderr}")
        out1 = json.loads(proc1.stdout)
        self.assertEqual(out1["verdict"], "UNPROVEN")
        self.assertEqual(out1["jobs_completed"], 2)
        self.assertEqual(out1["measured_runs"], 4)

        # Resume Batch 2: run bedrock-03.
        proc2 = subprocess.run(
            [
                sys.executable,
                "-B",
                str(RUN_AB),
                "--model",
                "offline-stub",
                "--effort",
                "medium",
                "--max-jobs",
                "1",
                "--agent-os-cmd",
                ours_cmd,
                "--stock-cmd",
                stock_cmd,
                "--hidden-test-cmd",
                grader_cmd,
                "--resume",
                str(results_file),
            ],
            env=run_env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc2.returncode, 0, f"stdout={proc2.stdout}\nstderr={proc2.stderr}")
        out2 = json.loads(proc2.stdout)
        self.assertEqual(out2["verdict"], "UNPROVEN")
        self.assertEqual(out2["jobs_completed"], 3)
        self.assertEqual(out2["measured_runs"], 6)
        self.assertEqual(int(self.counter_file.read_text()), 6)

        # Validate every emitted result row and attempt journal row.
        rows = score.rows(results_file)
        self.assertEqual(len(rows), 6)
        by_key = {(r["job"], r["arm"]): r for r in rows}

        # Verify bedrock-01 passed both arms (including committed + untracked patch round-trip for ours).
        self.assertTrue(by_key["bedrock-01", "ours"]["passed"])
        self.assertTrue(by_key["bedrock-01", "stock"]["passed"])

        # Verify bedrock-02 passed ours and REJECTED stock's planted regression patch!
        self.assertTrue(by_key["bedrock-02", "ours"]["passed"])
        self.assertFalse(by_key["bedrock-02", "stock"]["passed"])

        # Verify bedrock-03 resumed and passed both arms.
        self.assertTrue(by_key["bedrock-03", "ours"]["passed"])
        self.assertTrue(by_key["bedrock-03", "stock"]["passed"])

        # Verify checkout_sha256 parity across arms and exact schema compatibility with score.py.
        for job_id in ("bedrock-01", "bedrock-02", "bedrock-03"):
            self.assertEqual(
                by_key[job_id, "ours"]["checkout_sha256"],
                by_key[job_id, "stock"]["checkout_sha256"],
            )
            for arm in ("ours", "stock"):
                self.assertEqual(set(by_key[job_id, arm]), score.ROW_KEYS)

        # Verify journal task_sha256 + artifact_sha256 match saved patch bytes on disk.
        journal_rows = score.rows(attempts_file)[1:]
        self.assertEqual(len(journal_rows), 6)
        job_by_id = {j["id"]: j for j in JOBS}
        store = wr.ArtifactStore(self.artifact_dir)
        for attempt in journal_rows:
            self.assertEqual(attempt["task_sha256"], scar_compiler.sha256_text(job_by_id[attempt["job"]]["task"]))
            patch_bytes = store.load_patch(attempt["artifact_sha256"])
            self.assertEqual(hashlib.sha256(patch_bytes).hexdigest(), attempt["artifact_sha256"])
            if attempt["job"] == "bedrock-01" and attempt["arm"] == "ours":
                # Proves committed edit + untracked helper were both captured in the patch.
                self.assertIn(b"replay_note.txt", patch_bytes)
                self.assertIn(b"replay.py", patch_bytes)

        # score.judge must validate all 3 completed pairs cleanly while keeping partial run UNPROVEN.
        verdict = score.judge(CONTRACT, JOBS, rows)
        self.assertEqual(verdict["verdict"], "UNPROVEN")
        self.assertEqual(verdict["jobs_completed"], 3)
        self.assertEqual(verdict["measured_runs"], 6)
        # No per-row schema or parity errors for the 3 completed jobs.
        self.assertFalse(any("bedrock-01" in g or "bedrock-02" in g or "bedrock-03" in g for g in verdict["gaps"]))

        # Checked-in repo live benchmark verdict MUST remain honestly UNPROVEN / not_run.
        repo_verdict = score.judge(CONTRACT, JOBS, [])
        self.assertEqual(repo_verdict["verdict"], "UNPROVEN")
        self.assertEqual(repo_verdict["status"], "not_run")
        self.assertEqual(repo_verdict["measured_runs"], 0)

    def test_idempotent_replay_and_artifact_tamper_detection(self) -> None:
        ours_cmd, _, grader_cmd = self._adapter_commands()
        job = JOBS[0]
        request = {
            "run_id": "a" * 32,
            "suite_id": CONTRACT["suite_id"],
            "job": job["id"],
            "arm": "ours",
            "repo": job["repo"],
            "base_sha": job["base"],
            "model": "offline-stub",
            "effort": "medium",
            "task": job["task"],
        }

        first = subprocess.run(
            shlex.split(ours_cmd),
            input=json.dumps(request) + "\n",
            capture_output=True,
            text=True,
        )
        self.assertEqual(first.returncode, 0, first.stderr)
        reply1 = json.loads(first.stdout)
        self.assertEqual(int(self.counter_file.read_text()), 1)

        # Replaying the exact (run_id, job, arm) must NOT invoke backend again and must return identical bytes/cost.
        second = subprocess.run(
            shlex.split(ours_cmd),
            input=json.dumps(request) + "\n",
            capture_output=True,
            text=True,
        )
        self.assertEqual(second.returncode, 0, second.stderr)
        reply2 = json.loads(second.stdout)
        self.assertEqual(reply1, reply2)
        self.assertEqual(int(self.counter_file.read_text()), 1)

        # Tampering 1 byte in the saved patch must make grader_adapter fail closed (exit 2).
        patch_file = self.artifact_dir / "patches" / f"{reply1['artifact_sha256']}.patch"
        patch_file.write_bytes(patch_file.read_bytes() + b"\n# tampered\n")
        grade_spec = {
            "job": job["id"],
            "repo": job["repo"],
            "base_sha": job["base"],
            "artifact_sha256": reply1["artifact_sha256"],
        }
        tampered = subprocess.run(
            shlex.split(grader_cmd),
            input=json.dumps(grade_spec) + "\n",
            capture_output=True,
            text=True,
        )
        self.assertEqual(tampered.returncode, 2)
        self.assertIn("digest mismatch", tampered.stderr)

    def test_max_cost_budget_preflight_blocks_backend_and_run_ab_exits_2(self) -> None:
        # Direct pre-flight refusal: remaining_cost below min_cost_floor never invokes backend.
        ours_cmd, _, _ = self._adapter_commands(min_cost_floor="2.0")
        job = JOBS[0]
        request = {
            "run_id": "b" * 32,
            "suite_id": CONTRACT["suite_id"],
            "job": job["id"],
            "arm": "ours",
            "repo": job["repo"],
            "base_sha": job["base"],
            "model": "offline-stub",
            "effort": "medium",
            "task": job["task"],
            "remaining_cost": "1.0",
        }
        blocked = subprocess.run(
            shlex.split(ours_cmd),
            input=json.dumps(request) + "\n",
            capture_output=True,
            text=True,
        )
        self.assertEqual(blocked.returncode, 2)
        self.assertIn("min_cost_floor", blocked.stderr)
        self.assertFalse(self.counter_file.exists(), "backend must never run when pre-flight budget fails")

        # End-to-end run_ab.py with --max-cost 5.0: ours (cost 4.0) runs; stock gets remaining_cost=1.0
        # (< min_cost_floor 2.0), refuses pre-flight, run_ab exits 2, then resume with --max-cost 15 finishes.
        ours_cmd, stock_cmd, grader_cmd = self._adapter_commands(min_cost_floor="2.0")
        results_file = self.root / "budget_results.jsonl"
        proc_stop = subprocess.run(
            [
                sys.executable,
                "-B",
                str(RUN_AB),
                "--model",
                "offline-stub",
                "--effort",
                "medium",
                "--max-jobs",
                "1",
                "--max-cost",
                "5.0",
                "--agent-os-cmd",
                ours_cmd,
                "--stock-cmd",
                stock_cmd,
                "--hidden-test-cmd",
                grader_cmd,
                "--results",
                str(results_file),
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc_stop.returncode, 2, proc_stop.stdout)
        self.assertEqual(json.loads(proc_stop.stdout)["verdict"], "UNPROVEN")
        # Only ours invoked the backend (count == 1); stock refused pre-flight without spending!
        self.assertEqual(int(self.counter_file.read_text()), 1)

        proc_resume = subprocess.run(
            [
                sys.executable,
                "-B",
                str(RUN_AB),
                "--model",
                "offline-stub",
                "--effort",
                "medium",
                "--max-jobs",
                "1",
                "--max-cost",
                "15.0",
                "--agent-os-cmd",
                ours_cmd,
                "--stock-cmd",
                stock_cmd,
                "--hidden-test-cmd",
                grader_cmd,
                "--resume",
                str(results_file),
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc_resume.returncode, 0, proc_resume.stdout + proc_resume.stderr)
        resumed_out = json.loads(proc_resume.stdout)
        self.assertEqual(resumed_out["jobs_completed"], 1)
        self.assertEqual(resumed_out["spent"], "10.0")
        self.assertEqual(int(self.counter_file.read_text()), 2)

    def test_arm_mismatch_offline_mock_and_grader_fail_closed(self) -> None:
        store = wr.ArtifactStore(self.artifact_dir)
        resolver = wr.RepoResolver(
            repo_map={"siso-os/siso-ecosystem": self.fixture_repo},
            base_alias_map={self.frozen_bedrock_base: self.base_sha},
        )
        job = JOBS[0]
        req = {
            "run_id": "c" * 32,
            "suite_id": CONTRACT["suite_id"],
            "job": job["id"],
            "arm": "ours",
            "repo": job["repo"],
            "base_sha": job["base"],
            "model": "offline-mock",
            "effort": "low",
            "task": job["task"],
        }

        # Arm CLI mismatch fails closed.
        with self.assertRaises(ValueError):
            arm_adapter.execute_arm(req, expected_arm="stock", store=store, resolver=resolver, backend_mode="offline-mock")

        # Built-in offline-mock backend succeeds cleanly and records empty patch sha256.
        reply = arm_adapter.execute_arm(
            req,
            expected_arm="ours",
            store=store,
            resolver=resolver,
            backend_mode="offline-mock",
            mock_cost=2.5,
            mock_tokens=50,
            min_cost_floor=Decimal("0"),
        )
        self.assertEqual(reply["artifact_sha256"], hashlib.sha256(b"").hexdigest())

        # Grader without any test mode configured fails closed.
        grade_spec = {
            "job": job["id"],
            "repo": job["repo"],
            "base_sha": job["base"],
            "artifact_sha256": reply["artifact_sha256"],
        }
        with self.assertRaises(ValueError):
            grader_adapter.grade_artifact(grade_spec, store=store, resolver=resolver)

        # Grader rejects a non-applicable patch cleanly as passed=False (exit 0), not a crash.
        bad_patch_sha = store.save_patch(b"diff --git a/nonexistent.py b/nonexistent.py\n--- a/nonexistent.py\n+++ b/nonexistent.py\n@@ -1 +1 @@\n-missing\n+new\n")
        bad_report = grader_adapter.grade_artifact(
            {**grade_spec, "artifact_sha256": bad_patch_sha},
            store=store,
            resolver=resolver,
            hidden_tests_dir=self.hidden_dir,
        )
        self.assertFalse(bad_report["passed"])
        self.assertEqual(bad_report["checkout_sha256"], reply["checkout_sha256"])
        self.assertEqual(bad_report["test_bundle_sha256"], job["hidden_tests_sha256"])


if __name__ == "__main__":
    unittest.main()
