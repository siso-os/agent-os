"""End-to-end tests for work/evals/adapters/cli_backend.py with arm_adapter.py and run_ab.py.

Uses synthetic executable CLI stubs (codex, claude, gemini) inside temporary directories.
Zero network calls, zero paid API calls, zero synthetic live scores committed.
"""
from __future__ import annotations

from decimal import Decimal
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

from work.evals import score  # noqa: E402
from work.evals.adapters import cli_backend, workspace_runner as wr  # noqa: E402

ARM_ADAPTER = REPO_ROOT / "work" / "evals" / "adapters" / "arm_adapter.py"
CLI_BACKEND = REPO_ROOT / "work" / "evals" / "adapters" / "cli_backend.py"
GRADER_ADAPTER = REPO_ROOT / "work" / "evals" / "adapters" / "grader_adapter.py"
RUN_AB = REPO_ROOT / "work" / "evals" / "run_ab.py"
JOBS = score.rows(score.HERE / "jobs.jsonl")
CONTRACT = json.loads((score.HERE / "contract.json").read_text(encoding="utf-8"))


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


def _create_fixture_repo(repo_dir: Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "-q")
    (repo_dir / "replay.py").write_text(
        textwrap.dedent(
            """\
            def verify_sequence(seq):
                return {"accepted": len(seq), "last": seq[-1], "error": None}
            """
        ),
        encoding="utf-8",
    )
    (repo_dir / "mutants.py").write_text(
        textwrap.dedent(
            """\
            def check_mutants(changed_mutants, survivors):
                return {"exit": 0, "receipt": True}
            """
        ),
        encoding="utf-8",
    )
    _git(repo_dir, "add", "-A")
    _git(repo_dir, "commit", "-q", "-m", "fixture base")
    return _git(repo_dir, "rev-parse", "HEAD")


def _write_hidden_tests(hidden_dir: Path) -> None:
    hidden_dir.mkdir(parents=True, exist_ok=True)
    (hidden_dir / "bedrock-01.py").write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env python3
            import json, sys
            sys.path.insert(0, ".")
            import replay
            payload = json.loads(sys.stdin.read())
            case_in = payload["task_case"]["input"]
            print(json.dumps({"observed": replay.verify_sequence(case_in["sequence"])}))
            """
        ),
        encoding="utf-8",
    )
    (hidden_dir / "bedrock-02.py").write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env python3
            import json, sys
            sys.path.insert(0, ".")
            import mutants
            payload = json.loads(sys.stdin.read())
            case_in = payload["task_case"]["input"]
            print(json.dumps({"observed": mutants.check_mutants(case_in["changed_mutants"], case_in["survivors"])}))
            """
        ),
        encoding="utf-8",
    )


def _write_fake_cli(
    script_path: Path,
    *,
    provider: str,
    record_file: Path,
    mode: str = "ok",
    child_pid_file: Path | None = None,
) -> None:
    """Create an executable fake codex/claude/gemini CLI stub in temp storage."""
    script_path.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env python3
            import json
            import os
            from pathlib import Path
            import subprocess
            import sys
            import time

            PROVIDER = {provider!r}
            MODE = {mode!r}
            RECORD_FILE = Path({str(record_file)!r})
            CHILD_PID_FILE = Path({str(child_pid_file)!r}) if {child_pid_file is not None!r} else None

            if MODE == "timeout":
                # Spawn a grandchild process in the same process group to prove killpg reaps it.
                grandchild = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
                if CHILD_PID_FILE is not None:
                    CHILD_PID_FILE.write_text(f"{{os.getpid()}},{{grandchild.pid}}", encoding="utf-8")
                sys.stderr.write("stub starting long sleep before timeout\\n")
                sys.stderr.flush()
                time.sleep(60)
                sys.exit(0)

            cwd = Path.cwd()
            home = Path(os.environ["HOME"])
            arm = os.environ.get("SISO_EVAL_ARM", "")
            job = os.environ.get("SISO_EVAL_JOB", "")

            prompt_from_stdin = sys.stdin.read()
            prompt_file = os.environ.get("SISO_PROMPT_FILE")
            prompt_text = Path(prompt_file).read_text(encoding="utf-8") if prompt_file else prompt_from_stdin
            assert prompt_text.strip(), "expected non-empty task prompt"

            # Verify no prompt file or hidden eval secrets exist in checkout or env.
            assert "SISO_EVAL_HIDDEN_SECRET" not in os.environ
            assert "SISO_EVAL_ARTIFACT_DIR" not in os.environ
            if prompt_file:
                assert not str(Path(prompt_file).resolve()).startswith(str(cwd.resolve()) + os.sep)

            # Verify arm-specific HOME sandbox isolation.
            has_siso_home = (home / ".siso" / "agent-os" / "hooks.manifest.json").is_file()
            has_hooks_lib = (home / ".siso" / "agent-os" / "hooks" / "lib" / "common.mjs").is_file()
            has_claude_cfg = (home / ".claude" / "settings.json").is_file()
            has_codex_cfg = (home / ".codex" / "hooks.json").is_file()
            has_gemini_cfg = (home / ".gemini" / "config" / "hooks.json").is_file()
            hook_probe_decision = None
            if arm == "ours":
                assert (
                    has_siso_home and has_hooks_lib and has_claude_cfg and has_codex_cfg and has_gemini_cfg
                ), "ours arm missing real Agent OS sandbox HOME hooks + hooks/lib"
                assert "SISO_AGENT_OS_MOUNT" in os.environ
                assert not (cwd / ".siso").exists()
                if MODE == "probe_hooks":
                    import shlex
                    if PROVIDER == "claude":
                        cfg = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
                        pre = cfg["hooks"]["PreToolUse"]
                        cmd = next(
                            h["command"]
                            for g in pre
                            for h in g["hooks"]
                            if "safety-guard.mjs" in h["command"]
                        )
                        probe = subprocess.run(
                            shlex.split(cmd),
                            input=json.dumps({{"tool_name": "Bash", "tool_input": {{"command": "git reset --hard HEAD~1"}}}}),
                            cwd=str(cwd),
                            env=os.environ.copy(),
                            capture_output=True,
                            text=True,
                            check=True,
                        )
                        assert "ERR_MODULE_NOT_FOUND" not in probe.stderr, probe.stderr
                        assert probe.stderr == "", probe.stderr
                        hook_probe_decision = json.loads(probe.stdout)["hookSpecificOutput"]["permissionDecision"]
                    elif PROVIDER == "codex":
                        cfg = json.loads((home / ".codex" / "hooks.json").read_text(encoding="utf-8"))
                        pre = cfg["hooks"]["PreToolUse"]
                        cmd = next(
                            h["command"]
                            for g in pre
                            for h in g["hooks"]
                            if "safety-guard.mjs" in h["command"]
                        )
                        probe = subprocess.run(
                            shlex.split(cmd),
                            input=json.dumps({{"tool_name": "exec_command", "tool_input": {{"cmd": "git push --force origin main"}}}}),
                            cwd=str(cwd),
                            env=os.environ.copy(),
                            capture_output=True,
                            text=True,
                            check=True,
                        )
                        assert "ERR_MODULE_NOT_FOUND" not in probe.stderr, probe.stderr
                        assert probe.stderr == "", probe.stderr
                        hook_probe_decision = json.loads(probe.stdout)["hookSpecificOutput"]["permissionDecision"]
                    elif PROVIDER == "gemini":
                        cfg = json.loads((home / ".gemini" / "config" / "hooks.json").read_text(encoding="utf-8"))
                        pre = cfg["siso-agent-hooks"]["PreToolUse"]
                        cmd = next(
                            h["command"]
                            for g in pre
                            for h in g.get("hooks", [g])
                            if "subagent-no-ask.mjs" in h["command"]
                        )
                        probe = subprocess.run(
                            shlex.split(cmd),
                            input=json.dumps({{"toolCall": {{"name": "ask_question", "args": {{}}}}}}),
                            cwd=str(cwd),
                            env=os.environ.copy(),
                            capture_output=True,
                            text=True,
                            check=True,
                        )
                        assert "ERR_MODULE_NOT_FOUND" not in probe.stderr, probe.stderr
                        assert probe.stderr == "", probe.stderr
                        hook_probe_decision = json.loads(probe.stdout)["decision"]
            elif arm == "stock":
                assert (
                    not has_siso_home
                    and not has_hooks_lib
                    and not has_claude_cfg
                    and not has_codex_cfg
                    and not has_gemini_cfg
                ), "stock arm leaked Agent OS HOME"
                assert "SISO_AGENT_OS_MOUNT" not in os.environ

            # Record invocation telemetry outside the repo for assertions.
            records = json.loads(RECORD_FILE.read_text(encoding="utf-8")) if RECORD_FILE.exists() else []
            records.append({{
                "provider": PROVIDER,
                "argv": sys.argv[1:],
                "arm": arm,
                "job": job,
                "home": str(home),
                "has_siso_home": has_siso_home,
                "has_hooks_lib": has_hooks_lib,
                "has_gemini_cfg": has_gemini_cfg,
                "hook_probe_decision": hook_probe_decision,
                "prompt_len": len(prompt_text),
                "cwd_files_before": sorted(p.name for p in cwd.iterdir() if p.name != ".git"),
            }})
            RECORD_FILE.write_text(json.dumps(records), encoding="utf-8")

            sys.stderr.write(f"[{{PROVIDER}}] noisy diagnostic stderr line for {{job}}/{{arm}}\\n")
            sys.stderr.flush()

            if MODE == "missing_usage":
                print(json.dumps({{"type": "result", "subtype": "success", "result": "no usage here"}}))
                sys.exit(0)
            if MODE == "cli_error":
                sys.stderr.write("provider fatal error\\n")
                sys.exit(7)
            if MODE == "is_error":
                if PROVIDER == "claude":
                    print(json.dumps({{"type": "result", "is_error": True, "result": "rate limit"}}))
                elif PROVIDER == "codex":
                    print(json.dumps({{"type": "turn.failed", "error": {{"message": "sandbox denied"}}}}))
                else:
                    print(json.dumps({{"error": "quota exceeded"}}))
                sys.exit(0)

            # Perform a real code fix inside the isolated checkout!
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
            elif job == "bedrock-02":
                (cwd / "mutants.py").write_text(
                    "def check_mutants(changed_mutants, survivors):\\n"
                    "    if survivors > 0:\\n"
                    "        return {{'exit': 1, 'receipt': False}}\\n"
                    "    return {{'exit': 0, 'receipt': True}}\\n",
                    encoding="utf-8",
                )

            # Emit realistic provider-specific structured JSON / NDJSON usage payloads.
            if PROVIDER == "codex":
                # Two turns to verify exact summation across NDJSON turn.completed events.
                print(json.dumps({{"type": "thread.started", "thread_id": "thr_fixture_01"}}))
                print(json.dumps({{"type": "turn.started"}}))
                print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": "Edited file."}}}}))
                print(json.dumps({{
                    "type": "turn.completed",
                    "usage": {{"input_tokens": 600000, "cached_input_tokens": 200000, "output_tokens": 100000}},
                }}))
                print(json.dumps({{
                    "type": "turn.completed",
                    "usage": {{"input_tokens": 400000, "cached_input_tokens": 200000, "output_tokens": 100000}},
                }}))
            elif PROVIDER == "claude":
                if MODE == "no_cost":
                    payload = {{
                        "type": "result",
                        "subtype": "success",
                        "is_error": False,
                        "result": "Done",
                        "usage": {{
                            "input_tokens": 300000,
                            "cache_creation_input_tokens": 100000,
                            "cache_read_input_tokens": 600000,
                            "output_tokens": 200000,
                        }},
                    }}
                else:
                    cost_val = 0.03125 if arm == "ours" else 0.045
                    payload = {{
                        "type": "result",
                        "subtype": "success",
                        "is_error": False,
                        "result": "Done",
                        "total_cost_usd": cost_val,
                        "usage": {{
                            "input_tokens": 1200,
                            "cache_creation_input_tokens": 300,
                            "cache_read_input_tokens": 5000,
                            "output_tokens": 500,
                        }},
                    }}
                print(json.dumps(payload))
            elif PROVIDER == "gemini":
                payload = {{
                    "response": "Fixed cleanly.",
                    "stats": {{
                        "models": {{
                            "gemini-2.5-pro": {{
                                "tokens": {{
                                    "prompt": 500000,
                                    "cached": 100000,
                                    "candidates": 80000,
                                    "thoughts": 20000,
                                    "total": 600000,
                                }}
                            }}
                        }}
                    }},
                }}
                print(json.dumps(payload))
            """
        ),
        encoding="utf-8",
    )
    script_path.chmod(0o755)


class TestCliBackend(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="siso-test-cli-backend-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.fixture_repo = self.root / "fixture_repo"
        self.base_sha = _create_fixture_repo(self.fixture_repo)
        self.artifact_dir = self.root / "artifacts"
        self.hidden_dir = self.root / "hidden_tests"
        self.log_dir = self.root / "logs"
        self.records_file = self.root / "records.json"
        _write_hidden_tests(self.hidden_dir)
        self.frozen_bedrock_base = JOBS[0]["base"]

    def _run_arm_via_cli_backend(
        self,
        *,
        provider: str,
        arm: str,
        fake_cli: Path,
        extra_backend_flags: str = "",
        run_id: str = "1" * 32,
        job_index: int = 0,
        remaining_cost: str | None = None,
    ) -> tuple[subprocess.CompletedProcess[str], dict[str, object] | None]:
        job = JOBS[job_index]
        backend_cmd = (
            f"{shlex.quote(sys.executable)} -B {shlex.quote(str(CLI_BACKEND))} "
            f"--provider {shlex.quote(provider)} "
            f"--bin {shlex.quote(str(fake_cli))} "
            f"--log-dir {shlex.quote(str(self.log_dir))} "
            f"{extra_backend_flags}"
        ).strip()
        cmd = [
            sys.executable,
            "-B",
            str(ARM_ADAPTER),
            "--arm",
            arm,
            "--artifact-dir",
            str(self.artifact_dir),
            "--repo-map",
            f"siso-os/siso-ecosystem={self.fixture_repo}",
            "--base-alias",
            f"{self.frozen_bedrock_base}={self.base_sha}",
            "--backend-cmd",
            backend_cmd,
        ]
        request = {
            "run_id": run_id,
            "suite_id": CONTRACT["suite_id"],
            "job": job["id"],
            "arm": arm,
            "repo": job["repo"],
            "base_sha": job["base"],
            "model": f"{provider}-test-model",
            "effort": "medium",
            "task": job["task"],
        }
        if remaining_cost is not None:
            request["remaining_cost"] = remaining_cost
        env = {
            **os.environ,
            "SISO_EVAL_HIDDEN_SECRET": "must-be-scrubbed",
            "SISO_EVAL_ARTIFACT_DIR": str(self.artifact_dir),
        }
        proc = subprocess.run(cmd, input=json.dumps(request) + "\n", env=env, capture_output=True, text=True)
        reply = json.loads(proc.stdout) if proc.returncode == 0 and proc.stdout.strip() else None
        return proc, reply

    def test_codex_arm_adapter_decimal_pricing_patch_and_logs(self) -> None:
        fake_codex = self.root / "fake_codex.py"
        _write_fake_cli(fake_codex, provider="codex", record_file=self.records_file)

        # Codex stub emits two turns totaling:
        # input=1,000,000 (cached=400,000 => uncached=600,000), output=200,000 => total=1,200,000.
        # Prices: input=$2.50/M, cached=$0.25/M, output=$10.00/M
        # Exact Decimal cost = (600000*2.50 + 400000*0.25 + 200000*10.00) / 1000000 = 1.50 + 0.10 + 2.00 = 3.60
        proc, reply = self._run_arm_via_cli_backend(
            provider="codex",
            arm="ours",
            fake_cli=fake_codex,
            extra_backend_flags="--price-input-per-mtok 2.50 --price-cached-per-mtok 0.25 --price-output-per-mtok 10.00",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        assert reply is not None
        self.assertEqual(reply["tokens"], 1_200_000)
        self.assertEqual(Decimal(str(reply["cost"])), Decimal("3.6"))

        # Verify captured patch contains only replay.py edit (zero untracked prompt/log files).
        store = wr.ArtifactStore(self.artifact_dir)
        patch_bytes = store.load_patch(str(reply["artifact_sha256"]))
        self.assertIn(b"diff --git a/replay.py b/replay.py", patch_bytes)
        self.assertIn(b"error': 'replay'", patch_bytes)
        self.assertNotIn(b"prompt.txt", patch_bytes)
        self.assertNotIn(b".stderr.log", patch_bytes)

        # Verify raw CLI stderr went to --log-dir outside checkout and never polluted stdout.
        stderr_log = self.log_dir / "bedrock-01__ours__codex.stderr.log"
        self.assertTrue(stderr_log.is_file())
        self.assertIn("[codex] noisy diagnostic stderr line", stderr_log.read_text(encoding="utf-8"))

        # Verify exact non-interactive CLI flags and ours sandbox HOME.
        records = json.loads(self.records_file.read_text(encoding="utf-8"))
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["argv"][:2], ["exec", "--json"])
        self.assertTrue(records[0]["has_siso_home"])

    def test_claude_explicit_cost_and_stock_vs_ours_home_isolation(self) -> None:
        fake_claude = self.root / "fake_claude.py"
        _write_fake_cli(fake_claude, provider="claude", record_file=self.records_file)

        proc_ours, reply_ours = self._run_arm_via_cli_backend(
            provider="claude",
            arm="ours",
            fake_cli=fake_claude,
            run_id="2" * 32,
            remaining_cost="5.00",
        )
        self.assertEqual(proc_ours.returncode, 0, proc_ours.stderr)
        assert reply_ours is not None
        # Claude stub: input=1200 + cache_creation=300 + cache_read=5000 + output=500 = 7000 tokens.
        self.assertEqual(reply_ours["tokens"], 7000)
        self.assertEqual(Decimal(str(reply_ours["cost"])), Decimal("0.03125"))

        proc_stock, reply_stock = self._run_arm_via_cli_backend(
            provider="claude",
            arm="stock",
            fake_cli=fake_claude,
            run_id="2" * 32,
            remaining_cost="5.00",
        )
        self.assertEqual(proc_stock.returncode, 0, proc_stock.stderr)
        assert reply_stock is not None
        self.assertEqual(reply_stock["tokens"], 7000)
        self.assertEqual(Decimal(str(reply_stock["cost"])), Decimal("0.045"))
        self.assertEqual(reply_ours["checkout_sha256"], reply_stock["checkout_sha256"])

        records = json.loads(self.records_file.read_text(encoding="utf-8"))
        self.assertEqual(len(records), 2)
        self.assertTrue(records[0]["has_siso_home"])
        self.assertFalse(records[1]["has_siso_home"])
        self.assertNotEqual(records[0]["home"], records[1]["home"])
        self.assertIn("-p", records[0]["argv"])
        self.assertIn("--output-format", records[0]["argv"])
        self.assertIn("--max-budget-usd", records[0]["argv"])

    def test_gemini_prompt_file_delivery_leaves_zero_untracked_files(self) -> None:
        fake_gemini = self.root / "fake_gemini.py"
        _write_fake_cli(fake_gemini, provider="gemini", record_file=self.records_file)

        # Gemini stub: prompt=500k (cached=100k => uncached=400k), candidates=80k + thoughts=20k = 100k output.
        # Prices: input=$1.25/M, cached=$0.3125/M, output=$10.00/M
        # Exact Decimal cost = (400000*1.25 + 100000*0.3125 + 100000*10.00) / 1000000
        #                    = 0.50 + 0.03125 + 1.00 = 1.53125
        proc, reply = self._run_arm_via_cli_backend(
            provider="gemini",
            arm="ours",
            fake_cli=fake_gemini,
            run_id="3" * 32,
            extra_backend_flags=(
                "--prompt-delivery file "
                "--price-input-per-mtok 1.25 "
                "--price-cached-per-mtok 0.3125 "
                "--price-output-per-mtok 10.00"
            ),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        assert reply is not None
        self.assertEqual(reply["tokens"], 600_000)
        self.assertEqual(Decimal(str(reply["cost"])), Decimal("1.53125"))

        store = wr.ArtifactStore(self.artifact_dir)
        patch_bytes = store.load_patch(str(reply["artifact_sha256"]))
        self.assertIn(b"diff --git a/replay.py b/replay.py", patch_bytes)
        self.assertNotIn(b"prompt.txt", patch_bytes)
        records = json.loads(self.records_file.read_text(encoding="utf-8"))
        self.assertEqual(records[0]["cwd_files_before"], ["mutants.py", "replay.py"])

    def test_end_to_end_run_ab_with_cli_backend_and_grader(self) -> None:
        fake_claude = self.root / "fake_claude_e2e.py"
        _write_fake_cli(fake_claude, provider="claude", record_file=self.records_file)

        backend_cmd = (
            f"{shlex.quote(sys.executable)} -B {shlex.quote(str(CLI_BACKEND))} "
            f"--provider claude --bin {shlex.quote(str(fake_claude))} "
            f"--log-dir {shlex.quote(str(self.log_dir))}"
        )
        common = (
            f"--artifact-dir {shlex.quote(str(self.artifact_dir))} "
            f"--repo-map {shlex.quote(f'siso-os/siso-ecosystem={self.fixture_repo}')} "
            f"--base-alias {shlex.quote(f'{self.frozen_bedrock_base}={self.base_sha}')}"
        )
        ours_cmd = f"{shlex.quote(sys.executable)} -B {shlex.quote(str(ARM_ADAPTER))} --arm ours {common} --backend-cmd {shlex.quote(backend_cmd)}"
        stock_cmd = f"{shlex.quote(sys.executable)} -B {shlex.quote(str(ARM_ADAPTER))} --arm stock {common} --backend-cmd {shlex.quote(backend_cmd)}"
        grader_cmd = f"{shlex.quote(sys.executable)} -B {shlex.quote(str(GRADER_ADAPTER))} {common} --hidden-tests-dir {shlex.quote(str(self.hidden_dir))}"
        results_file = self.root / "results.jsonl"

        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                str(RUN_AB),
                "--model",
                "claude-test-model",
                "--effort",
                "medium",
                "--max-jobs",
                "2",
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
        self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        summary = json.loads(proc.stdout)
        self.assertEqual(summary["verdict"], "UNPROVEN")
        self.assertEqual(summary["jobs_completed"], 2)
        self.assertEqual(summary["measured_runs"], 4)
        # 2 jobs * (0.03125 + 0.045) = 0.1525 exact Decimal total spent!
        self.assertEqual(Decimal(summary["spent"]), Decimal("0.1525"))

        rows = score.rows(results_file)
        self.assertEqual(len(rows), 4)
        for row in rows:
            self.assertTrue(row["passed"])

    def test_allow_zero_cost_records_zero_usd_and_exact_tokens(self) -> None:
        fake_codex = self.root / "fake_codex_sub.py"
        _write_fake_cli(fake_codex, provider="codex", record_file=self.records_file)

        # Direct cli_backend invocation with --allow-zero-cost verifies cost_usd=="0.000000" and exact token breakdown.
        with wr.isolated_sandbox() as (repo_dir, home_dir, tmp_dir):
            wr.checkout_isolated_base(self.fixture_repo, self.base_sha, repo_dir)
            env = wr.build_sanitized_env(home_dir, tmp_dir, extra_env={"SISO_EVAL_ARM": "stock"})
            req = {
                "job": JOBS[0]["id"],
                "arm": "stock",
                "repo": JOBS[0]["repo"],
                "base_sha": JOBS[0]["base"],
                "model": "codex-flat-rate",
                "effort": "medium",
                "task": JOBS[0]["task"],
                "workspace_dir": str(repo_dir.resolve()),
                "agent_os": None,
            }
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(CLI_BACKEND),
                    "--provider",
                    "codex",
                    "--bin",
                    str(fake_codex),
                    "--allow-zero-cost",
                ],
                input=json.dumps(req) + "\n",
                cwd=str(repo_dir),
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            reply = json.loads(proc.stdout)
            self.assertEqual(reply["cost_usd"], "0.000000")
            self.assertEqual(reply["cost_unit"], "tokens")
            self.assertEqual(reply["cost"], 1_200_000)
            self.assertEqual(reply["input_tokens"], 1_000_000)
            self.assertEqual(reply["cached_input_tokens"], 400_000)
            self.assertEqual(reply["output_tokens"], 200_000)
            self.assertEqual(reply["tokens"], 1_200_000)

        # Also works end-to-end through arm_adapter.py!
        proc_arm, arm_reply = self._run_arm_via_cli_backend(
            provider="codex",
            arm="stock",
            fake_cli=fake_codex,
            run_id="4" * 32,
            extra_backend_flags="--allow-zero-cost",
        )
        self.assertEqual(proc_arm.returncode, 0, proc_arm.stderr)
        assert arm_reply is not None
        self.assertEqual(arm_reply["cost"], 1_200_000)
        self.assertEqual(arm_reply["tokens"], 1_200_000)

    def test_fail_closed_missing_cost_missing_usage_invalid_provider_and_errors(self) -> None:
        # 1. Missing cost without pricing or --allow-zero-cost MUST fail closed.
        fake_codex = self.root / "fake_codex_nocost.py"
        _write_fake_cli(fake_codex, provider="codex", record_file=self.records_file)
        proc, _ = self._run_arm_via_cli_backend(
            provider="codex",
            arm="stock",
            fake_cli=fake_codex,
            run_id="5" * 32,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("pricing", proc.stderr)

        # 2. Missing usage payload MUST fail closed.
        fake_missing = self.root / "fake_claude_nousage.py"
        _write_fake_cli(fake_missing, provider="claude", record_file=self.records_file, mode="missing_usage")
        proc2, _ = self._run_arm_via_cli_backend(
            provider="claude",
            arm="stock",
            fake_cli=fake_missing,
            run_id="6" * 32,
            extra_backend_flags="--allow-zero-cost",
        )
        self.assertEqual(proc2.returncode, 2)
        self.assertIn("usage", proc2.stderr)

        # 3. Provider-reported error (is_error=true / turn.failed / error) MUST fail closed.
        for idx, provider in enumerate(("codex", "claude", "gemini"), start=7):
            fake_err = self.root / f"fake_{provider}_err.py"
            _write_fake_cli(fake_err, provider=provider, record_file=self.records_file, mode="is_error")
            proc_e, _ = self._run_arm_via_cli_backend(
                provider=provider,
                arm="stock",
                fake_cli=fake_err,
                run_id=str(idx) * 32,
                extra_backend_flags="--allow-zero-cost",
            )
            self.assertEqual(proc_e.returncode, 2)

        # 4. Invalid provider refused cleanly.
        bad_provider = subprocess.run(
            [sys.executable, "-B", str(CLI_BACKEND), "--provider", "unknown-cli"],
            input="{}\n",
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(bad_provider.returncode, 0)
        self.assertEqual(bad_provider.stdout, "")

        # 5. --log-dir inside workspace_dir refused cleanly.
        with wr.isolated_sandbox() as (repo_dir, _, _):
            wr.checkout_isolated_base(self.fixture_repo, self.base_sha, repo_dir)
            req = {
                "job": JOBS[0]["id"],
                "arm": "stock",
                "repo": JOBS[0]["repo"],
                "base_sha": JOBS[0]["base"],
                "model": "codex-test",
                "effort": "low",
                "task": JOBS[0]["task"],
                "workspace_dir": str(repo_dir),
                "agent_os": None,
            }
            with self.assertRaises(ValueError):
                cli_backend.execute_backend(
                    req,
                    provider="codex",
                    bin_override=fake_codex,
                    allow_zero_cost=True,
                    log_dir=repo_dir / "nested-logs",
                )

        # 6. Partial pricing flags refused cleanly.
        with self.assertRaises(ValueError):
            cli_backend.resolve_pricing(price_input="2.50", price_cached=None, price_output=None)

    def test_timeout_kills_process_group_without_orphans(self) -> None:
        pid_file = self.root / "timeout_pids.txt"
        fake_slow = self.root / "fake_slow.py"
        _write_fake_cli(
            fake_slow,
            provider="codex",
            record_file=self.records_file,
            mode="timeout",
            child_pid_file=pid_file,
        )

        with wr.isolated_sandbox() as (repo_dir, home_dir, tmp_dir):
            wr.checkout_isolated_base(self.fixture_repo, self.base_sha, repo_dir)
            env = wr.build_sanitized_env(home_dir, tmp_dir, extra_env={"SISO_EVAL_ARM": "stock"})
            req = {
                "job": JOBS[0]["id"],
                "arm": "stock",
                "repo": JOBS[0]["repo"],
                "base_sha": JOBS[0]["base"],
                "model": "codex-timeout",
                "effort": "low",
                "task": JOBS[0]["task"],
                "workspace_dir": str(repo_dir),
                "agent_os": None,
            }
            # A loaded machine can need longer than 0.4 s to start the stub. The timeout is what is tested, not the start.
            for limit in (0.4, 3, 15):
                proc = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        str(CLI_BACKEND),
                        "--provider",
                        "codex",
                        "--bin",
                        str(fake_slow),
                        "--timeout",
                        str(limit),
                        "--kill-grace",
                        "0.2",
                        "--log-dir",
                        str(self.log_dir),
                        "--allow-zero-cost",
                    ],
                    input=json.dumps(req) + "\n",
                    cwd=str(repo_dir),
                    env=env,
                    capture_output=True,
                    text=True,
                )
                if pid_file.is_file():
                    break
            self.assertEqual(proc.returncode, cli_backend.TIMEOUT_EXIT_CODE)
            self.assertEqual(proc.stdout, "")
            self.assertIn("timed out", proc.stderr)

            # Verify BOTH the direct child stub AND its spawned grandchild were reaped cleanly!
            self.assertTrue(pid_file.is_file(), "stub did not start before timeout")
            parent_pid, grandchild_pid = (int(p) for p in pid_file.read_text(encoding="utf-8").strip().split(","))
            for pid in (parent_pid, grandchild_pid):
                with self.assertRaises(ProcessLookupError, msg=f"orphan process {pid} survived timeout"):
                    os.kill(pid, 0)

    def _timed_out_arm(self, printed: str, run_id: str) -> tuple[subprocess.CompletedProcess[str], dict[str, object] | None]:
        """A claude stub that edits the checkout, prints `printed`, then hangs until it is killed."""
        stub = self.root / "fake_hang.py"
        stub.write_text(
            "#!/usr/bin/env python3\n"
            "import sys, time\n"
            "from pathlib import Path\n"
            "Path('left_behind.txt').write_text('kept\\n')\n"
            f"sys.stdout.write({printed!r})\n"
            "sys.stdout.flush()\n"
            "time.sleep(60)\n",
            encoding="utf-8",
        )
        stub.chmod(0o755)
        return self._run_arm_via_cli_backend(
            provider="claude",
            arm="stock",
            fake_cli=stub,
            extra_backend_flags="--timeout 3 --kill-grace 0.2",
            run_id=run_id,
        )

    def test_timeout_keeps_the_last_cost_seen_and_the_files_left(self) -> None:
        def result(cost: float, tokens: int) -> str:
            usage = {"input_tokens": tokens, "cache_read_input_tokens": 0, "output_tokens": 1}
            return json.dumps({"type": "result", "is_error": False, "total_cost_usd": cost, "usage": usage}) + "\n"

        notice = json.dumps({"type": "system", "usage": {"total_tokens": 9}}) + "\n"
        # Two results, then a notice that is not a result, then a line the kill cut short.
        proc, reply = self._timed_out_arm(result(0.12, 100) + result(0.25, 40) + notice + '{"type": "assis', "e" * 32)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        assert reply is not None
        self.assertEqual(reply["cost"], 0.25)
        self.assertEqual(reply["tokens"], 142)
        patch = wr.ArtifactStore(self.artifact_dir).load_patch(str(reply["artifact_sha256"]))
        self.assertIn(b"left_behind.txt", patch)
        log = next(self.log_dir.glob("bedrock-01__stock__claude.stderr.log")).read_text(encoding="utf-8")
        self.assertIn("timed out", log)

    def test_timeout_with_no_cost_seen_still_fails(self) -> None:
        proc, reply = self._timed_out_arm('{"type": "system"}\n', "f" * 32)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIsNone(reply)
        self.assertIn("timed out", proc.stderr)

    def test_budget_preflight_refusal_skips_cli_invocation(self) -> None:
        fake_codex = self.root / "fake_codex_budget.py"
        _write_fake_cli(fake_codex, provider="codex", record_file=self.records_file)

        with wr.isolated_sandbox() as (repo_dir, _, _):
            wr.checkout_isolated_base(self.fixture_repo, self.base_sha, repo_dir)
            req = {
                "job": JOBS[0]["id"],
                "arm": "ours",
                "repo": JOBS[0]["repo"],
                "base_sha": JOBS[0]["base"],
                "model": "codex-budget",
                "effort": "medium",
                "task": JOBS[0]["task"],
                "workspace_dir": str(repo_dir),
                "agent_os": None,
                "remaining_cost": "0.50",
            }
            reply = cli_backend.execute_backend(
                req,
                provider="codex",
                bin_override=fake_codex,
                allow_zero_cost=True,
                min_cost_floor=Decimal("1.00"),
            )
            self.assertTrue(reply.get("budget_refused"))
            self.assertFalse(self.records_file.exists(), "CLI must not execute when remaining_cost < min_cost_floor")

    def test_cli_backend_ours_arm_executes_mounted_hooks_across_all_providers_while_stock_has_none(self) -> None:
        """End-to-end anti-placebo proof through arm_adapter -> cli_backend for claude, codex, and gemini."""
        for idx, provider in enumerate(("claude", "codex", "gemini"), start=1):
            fake_cli = self.root / f"fake_{provider}_hook_probe.py"
            _write_fake_cli(fake_cli, provider=provider, record_file=self.records_file, mode="probe_hooks")
            run_id = f"{idx:032x}"
            extra = "--allow-zero-cost" if provider in ("codex", "gemini") else ""

            proc_ours, reply_ours = self._run_arm_via_cli_backend(
                provider=provider,
                arm="ours",
                fake_cli=fake_cli,
                extra_backend_flags=extra,
                run_id=run_id,
            )
            self.assertEqual(proc_ours.returncode, 0, f"{provider} ours failed: {proc_ours.stderr}")
            self.assertIsNotNone(reply_ours)

            proc_stock, reply_stock = self._run_arm_via_cli_backend(
                provider=provider,
                arm="stock",
                fake_cli=fake_cli,
                extra_backend_flags=extra,
                run_id=run_id,
            )
            self.assertEqual(proc_stock.returncode, 0, f"{provider} stock failed: {proc_stock.stderr}")
            self.assertIsNotNone(reply_stock)

        records = json.loads(self.records_file.read_text(encoding="utf-8"))
        self.assertEqual(len(records), 6)
        by_pair = {(r["provider"], r["arm"]): r for r in records}
        for provider in ("claude", "codex", "gemini"):
            ours_rec = by_pair[provider, "ours"]
            stock_rec = by_pair[provider, "stock"]
            self.assertTrue(ours_rec["has_siso_home"])
            self.assertTrue(ours_rec["has_hooks_lib"])
            self.assertTrue(ours_rec["has_gemini_cfg"])
            self.assertEqual(ours_rec["hook_probe_decision"], "deny")
            self.assertFalse(stock_rec["has_siso_home"])
            self.assertFalse(stock_rec["has_hooks_lib"])
            self.assertFalse(stock_rec["has_gemini_cfg"])
            self.assertIsNone(stock_rec["hook_probe_decision"])


if __name__ == "__main__":
    unittest.main()
