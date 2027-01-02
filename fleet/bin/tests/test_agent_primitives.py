#!/usr/bin/env python3
"""Unit and planted-fault tests for fleet/tools/agent_primitives.

Covers every primitive absorbed from Bedrock per ADR-0031:
- cachelint (KV-cache prefix drift, prompt builders, markdown, budgets, price drift)
- trace_compile (def-use mining, compiler, siso.trace-lock/1 lock/verify/replay)
- problem_graph (zero-stored-state linter, DAG evaluator, Katz cascade, what-if, <=2KB slices)
- gq023_meter (mature 14d receipts, meta-churn falsifier, cost-per-accepted-change)
- stop_gate (compound-packet & intake stop-check + bounded StopLoopGuard)
- god_questions_bridge (great-library gq.py discovery, query/next/record-ask/plan-brief, fail-closed errors)
"""
from __future__ import annotations

import copy
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

TOOLS_DIR = Path(__file__).resolve().parents[2] / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from agent_primitives import (  # noqa: E402
    GodQuestionsBridge,
    GodQuestionsBridgeError,
    LEDGER_FILE,
    PACKET_SCHEMA,
    StopLoopGuard,
    TRACE_LOCK_SCHEMA,
    check_price_drift,
    cli,
    compile_trace,
    cost_per_accepted_change,
    divide_half_up,
    evaluate_graph,
    extract_task_slice,
    is_meta_only_path,
    is_safe_relative_path,
    last_assistant_text,
    lint_budget,
    lint_code,
    lint_graph,
    lint_kv_prefix_content,
    lint_markdown,
    lock_trace,
    match_path_glob,
    measure_gq023,
    mine_def_use,
    replay_spell,
    resolve_gq_script,
    scan_paths,
    simulate_what_if,
    stop_check,
    tally_changes,
    top_bottlenecks,
    verify_spell,
)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _valid_packet() -> dict:
    return {
        "schema": PACKET_SCHEMA,
        "producedAtUtc": "2026-12-28T10:00:00Z",
        "agentRole": "builder",
        "taskId": "T-100",
        "sourceSha256": "a" * 64,
        "ideas": [
            {
                "id": "IDEA-1",
                "title": "Keep KV prefix static",
                "summary": "Move timestamps to suffix.",
                "importance": "T0_LAW",
                "target": "agent-os",
                "proofCmd": "python3 -m unittest",
                "sourceRef": "docs/MIGRATION-FROM-BEDROCK.md",
            }
        ],
        "corpusAtoms": [],
        "beads": [],
        "benchSamples": [],
        "selfIterations": [],
    }


def _sample_graph() -> list[dict]:
    return [
        {
            "id": "O-1",
            "level": "L0_OBJECTIVE",
            "domain": "agent-os",
            "title": "Fast Reliable Agent Loops",
            "statement": "Every agent turn executes fast with high KV cache hit rate.",
            "whyItMatters": "Cuts token spend and latency.",
            "firstPrinciples": {
                "physicalFloor": "100ms",
                "units": "ms",
                "governingLaws": ["KV prefix stability"],
                "inversionFailures": ["timestamp in system prompt"],
            },
            "criteria": [],
            "edges": {"decomposesInto": ["D-1"], "dependsOn": [], "amplifies": [], "conflictsWith": []},
            "dataBindings": [],
            "falsifiers": [],
            "gq": ["GQ-012"],
            "owner": "agent-os",
            "reviewBy": "2027-06-01",
        },
        {
            "id": "D-1",
            "level": "L1_DOMAIN",
            "domain": "agent-os",
            "title": "Prompt Prefix Hygiene",
            "statement": "Static prefixes stay stable across turns.",
            "whyItMatters": "Avoids cache misses.",
            "firstPrinciples": None,
            "criteria": [],
            "edges": {"decomposesInto": ["P-1", "P-2"], "dependsOn": [], "amplifies": [], "conflictsWith": []},
            "dataBindings": [],
            "falsifiers": [],
            "gq": [],
            "owner": "agent-os",
            "reviewBy": "2027-06-01",
        },
        {
            "id": "P-1",
            "level": "L2_PROBLEM",
            "domain": "agent-os",
            "title": "Eliminate volatile timestamps in prompt prefix",
            "statement": "Prompt builders must not interpolate current time into system prompts.",
            "whyItMatters": "Prevents full-prefix cache busting.",
            "firstPrinciples": {
                "physicalFloor": "0 misses",
                "units": "misses",
                "governingLaws": ["Byte identity"],
                "inversionFailures": ["Date.now in preamble"],
            },
            "criteria": [
                {"id": "C-1", "predicate": "cachelint clean", "kind": "command", "cost": "cheap", "cmd": "python3 -m fleet.tools.agent_primitives cachelint AGENTS.md"},
            ],
            "edges": {
                "decomposesInto": [],
                "dependsOn": [],
                "amplifies": [
                    {
                        "targetId": "P-2",
                        "mechanism": "stable prefixes enable deterministic trace replay",
                        "leverageWeight": {"value": 0.6, "grade": "DERIVED", "basis": "measured"},
                    }
                ],
                "conflictsWith": [],
            },
            "dataBindings": [{"ref": "agent-os:fleet/tools/agent_primitives/cachelint.py", "kind": "guard", "role": "guard"}],
            "falsifiers": [],
            "gq": ["GQ-023"],
            "triggers": {"terms": ["cachelint", "prefix", "timestamp"], "paths": ["cachelint.py"]},
            "owner": "agent-os",
            "reviewBy": "2027-06-01",
        },
        {
            "id": "P-2",
            "level": "L2_PROBLEM",
            "domain": "agent-os",
            "title": "Deterministic trace spell replay",
            "statement": "Repeated workflows replay at zero LLM tokens.",
            "whyItMatters": "Zero marginal token cost.",
            "firstPrinciples": {
                "physicalFloor": "0 tokens",
                "units": "tokens",
                "governingLaws": ["Deterministic def-use"],
                "inversionFailures": ["ambiguous binding"],
            },
            "criteria": [
                {"id": "C-2", "predicate": "trace-lock verified", "kind": "command", "cost": "cheap", "cmd": "python3 -m unittest"},
            ],
            "edges": {
                "decomposesInto": [],
                "dependsOn": [{"targetId": "P-1", "mechanism": "requires stable prompt prefix", "threshold": 0.8}],
                "amplifies": [],
                "conflictsWith": [],
            },
            "dataBindings": [],
            "falsifiers": [],
            "gq": [],
            "triggers": {"terms": ["trace", "spell", "replay"], "paths": ["trace_compile.py"]},
            "owner": "agent-os",
            "reviewBy": "2027-06-01",
        },
    ]


class TestCachelint(unittest.TestCase):
    def test_code_detects_volatile_clock_entropy_unsorted_and_tainted_var(self) -> None:
        ts_src = (
            "const nowIso = new Date();\n"
            "export function buildSystemPrompt(cfg) {\n"
            "  const id = randomUUID();\n"
            "  const keys = Object.keys(cfg).join(',');\n"
            "  return `time=${nowIso} id=${id} keys=${keys}`;\n"
            "}\n"
        )
        findings = lint_code("prompt.ts", ts_src)
        codes = {f.code for f in findings}
        self.assertEqual(codes, {"volatile-time", "entropy", "unsorted-keys"})

    def test_code_ignores_comments_sorted_keys_and_trailing_uncached_user_turn(self) -> None:
        ts_src = (
            "// Never call new Date() or Math.random() in a prompt\n"
            "export function buildSystemPrompt(cfg, today) {\n"
            "  const keys = Object.keys(cfg).toSorted().join(',');\n"
            "  return `stable ${today} ${keys}`;\n"
            "}\n"
            "export function callModel(today) {\n"
            "  const messages = [\n"
            "    { role: 'system', content: `stable ${today}` },\n"
            "    { role: 'user', content: `now=${Date.now()}` }\n"
            "  ];\n"
            "  return messages;\n"
            "}\n"
        )
        self.assertEqual(lint_code("prompt.ts", ts_src), [])
        bad_sys = (
            "export function callModel() {\n"
            "  const messages = [\n"
            "    { role: 'system', content: `now=${Date.now()}` },\n"
            "    { role: 'user', content: 'hi' }\n"
            "  ];\n"
            "  return messages;\n"
            "}\n"
        )
        self.assertEqual([f.code for f in lint_code("prompt.ts", bad_sys)], ["volatile-time"])

    def test_python_prompt_builder_catches_datetime_and_uuid(self) -> None:
        py_src = (
            "import datetime, uuid\n"
            "def build_prompt():\n"
            "    # datetime.now() in comment is ignored\n"
            "    return f'{datetime.datetime.now()} {uuid.uuid4()}'\n"
        )
        codes = {f.code for f in lint_code("agent.py", py_src)}
        self.assertEqual(codes, {"volatile-time", "entropy"})

    def test_markdown_and_budget_checks(self) -> None:
        md = (
            "# Prompt\n"
            "Live: !`date -u` and !`uuidgen`\n"
            "Template: {{now}} and {{uuid}}\n"
            "```bash\n"
            "echo $(date) $RANDOM\n"
            "```\n"
        )
        findings = lint_markdown("SKILL.md", md)
        codes = {f.code for f in findings}
        self.assertEqual(codes, {"volatile-time", "entropy"})
        # Planted fault: over-budget AGENTS.md (>100 lines and >8KB)
        big_agents = "\n".join(f"line {i}: " + ("x" * 90) for i in range(110))
        b_findings = lint_budget("AGENTS.md", big_agents)
        self.assertEqual(len(b_findings), 2)
        self.assertTrue(all(f.code == "over-budget" for f in b_findings))

    def test_kv_prefix_planted_fault_in_first_60_percent_vs_suffix(self) -> None:
        static_pad = ("Static rule line keeping prefix deterministic.\n" * 40)
        bad_doc = 'generatedAt: 2026-12-28T12:00:00Z\n"runId": "abc"\n' + static_pad
        good_doc = static_pad + "\n# Volatile suffix\ngeneratedAt: 2026-12-28T12:00:00Z\n"
        bad_hits = lint_kv_prefix_content("context.md", bad_doc)
        good_hits = lint_kv_prefix_content("context.md", good_doc)
        self.assertGreaterEqual(len(bad_hits), 2)
        self.assertEqual(bad_hits[0].kind, "dynamic-timestamp")
        self.assertGreater(bad_hits[0].prefix_bytes_invalidated, len(static_pad))
        self.assertEqual(good_hits, [])

    def test_price_drift_planted_fault(self) -> None:
        drifted = json.dumps(
            {
                "promptCachePricing": {
                    "cacheReadMultiplier": {"default": 0.25},
                    "cacheWriteMultiplier": {"5m": 1.25, "1h": 2.0},
                }
            },
            indent=2,
        )
        findings = check_price_drift(drifted)
        self.assertTrue(any(f.code == "price-drift" for f in findings))

        aligned = json.dumps(
            {
                "promptCachePricing": {
                    "cacheReadMultiplier": {"default": 0.1},
                    "cacheWriteMultiplier": {"5m": 1.25, "1h": 2.0},
                }
            },
            indent=2,
        )
        self.assertEqual(check_price_drift(aligned), [])


class TestTraceCompile(unittest.TestCase):
    def _green_trace(self) -> tuple[list[dict], dict]:
        inputs = {"repo": "demo-app", "srcFile": "src/main.py"}
        trace = [
            {
                "step": 1,
                "tool": "read_file",
                "args": {"path": "src/main.py"},
                "output": {"hash": "h12345"},
                "sideEffect": "none",
            },
            {
                "step": 2,
                "tool": "unused_probe",
                "args": {"query": "unused"},
                "output": {"junk": "ignore"},
                "sideEffect": "none",
            },
            {
                "step": 3,
                "tool": "write_receipt",
                "args": {"out": "dist/demo-app.json", "tag": "sha:h12345"},
                "output": {"written": True},
                "sideEffect": "reversible",
            },
        ]
        return trace, inputs

    def test_mine_compile_lock_verify_and_replay_roundtrip(self) -> None:
        trace, inputs = self._green_trace()
        mined = mine_def_use(trace, inputs)
        # Unused read step 2 must be sliced out
        self.assertEqual([n["step"] for n in mined["nodes"]], [1, 3])

        digest = "b" * 64
        locked = lock_trace(
            trace,
            name="write-demo-receipt",
            inputs=inputs,
            input_tree_digest=digest,
            allowed_paths={"read": ["src/**"], "write": ["dist/*.json"]},
        )
        self.assertTrue(locked["ok"], locked)
        spell = locked["spell"]
        self.assertEqual(spell["schema"], TRACE_LOCK_SCHEMA)
        self.assertEqual(spell["llmTokens"], 0)
        self.assertTrue(verify_spell(spell, expected_input_tree_digest=digest)["ok"])

        seen_calls: list[dict] = []

        def runner(req: dict) -> dict:
            seen_calls.append(req)
            if req["tool"] == "read_file":
                return {"exitCode": 0, "output": {"hash": "h99999"}}
            return {"exitCode": 0, "output": {"written": req["args"]["out"], "tag": req["args"]["tag"]}}

        replayed = replay_spell(
            spell,
            inputs={"repo": "beta-app", "srcFile": "src/other.py"},
            current_tree_digest=digest,
            runner=runner,
        )
        self.assertTrue(replayed["ok"], replayed)
        self.assertEqual(replayed["stepsRun"], 2)
        self.assertEqual(replayed["result"], {"written": "dist/beta-app.json", "tag": "sha:h99999"})
        self.assertEqual(seen_calls[0]["args"]["path"], "src/other.py")

    def test_planted_faults_secret_tamper_drift_escape_and_irreversible_coverage(self) -> None:
        trace, inputs = self._green_trace()
        digest = "c" * 64

        # Planted fault 1: secret in trace inputs (constructed dynamically so repo scanner stays clean)
        synthetic_bearer = "Bearer " + ("X" * 28)
        tainted = lock_trace(trace, name="bad", inputs={**inputs, "auth": synthetic_bearer}, input_tree_digest=digest)
        self.assertFalse(tainted["ok"])
        self.assertEqual(tainted["reason"], "SECRET_DETECTED")

        # Planted fault 2: irreversible step without branch coverage fails closed
        irrev = copy.deepcopy(trace)
        irrev[2]["sideEffect"] = "irreversible"
        uncovered = compile_trace(irrev, inputs=inputs)
        self.assertFalse(uncovered["ok"])
        self.assertEqual(uncovered["reason"], "INCOMPLETE_COVERAGE")

        # Planted fault 3: ambiguous binding becomes residual_llm -> REQUIRES_DECISION
        ambiguous = [
            {"step": 1, "tool": "a", "args": {}, "output": {"v": "dup"}, "sideEffect": "none"},
            {"step": 2, "tool": "b", "args": {}, "output": {"v": "dup"}, "sideEffect": "none"},
            {"step": 3, "tool": "c", "args": {"x": "dup"}, "output": "ok", "sideEffect": "reversible"},
        ]
        amb = compile_trace(ambiguous)
        self.assertFalse(amb["ok"])
        self.assertEqual(amb["reason"], "REQUIRES_DECISION")

        # Planted fault 4: tampered spell manifest fails DIGEST_MISMATCH; drifted tree fails TREE_DRIFT
        spell = lock_trace(
            trace,
            name="write-demo-receipt",
            inputs=inputs,
            input_tree_digest=digest,
            allowed_paths={"read": ["src/**"], "write": ["dist/*.json"]},
        )["spell"]
        tampered = copy.deepcopy(spell)
        tampered["name"] = "evil-name"
        self.assertEqual(verify_spell(tampered)["reason"], "DIGEST_MISMATCH")
        self.assertEqual(verify_spell(spell, expected_input_tree_digest="d" * 64)["reason"], "TREE_DRIFT")

        # Planted fault 5: runtime path traversal escape refused during replay
        escaped = replay_spell(
            spell,
            inputs={"repo": "../etc/passwd", "srcFile": "src/main.py"},
            current_tree_digest=digest,
            runner=lambda _req: {"exitCode": 0, "output": {"hash": "h1"}},
        )
        self.assertFalse(escaped["ok"])
        self.assertEqual(escaped["reason"], "PATH_ESCAPE")
        self.assertFalse(is_safe_relative_path("../escape"))
        self.assertTrue(match_path_glob("src/**/*.py", "src/a/b/c.py"))


class TestProblemGraph(unittest.TestCase):
    def test_lint_evaluate_bottlenecks_what_if_and_slice(self) -> None:
        nodes = _sample_graph()
        self.assertEqual(lint_graph(nodes, "2027-01-02"), [])

        # C-1 fails (P-1=0), C-2 passes (P-2=1 but gated by P-1 threshold 0.8 -> realized 0)
        states = evaluate_graph(nodes, {"C-1": False, "C-2": True})
        self.assertEqual(states["P-1"]["derivedScore"], 0.0)
        self.assertEqual(states["P-2"]["upstreamBlockedBy"], ["P-1"])
        self.assertEqual(states["P-2"]["realized"], 0.0)

        bottlenecks = top_bottlenecks(states, limit=2)
        self.assertEqual(bottlenecks[0]["id"], "P-1")
        self.assertGreater(bottlenecks[0]["downstreamCascadeScore"], bottlenecks[1]["downstreamCascadeScore"])

        sim = simulate_what_if(nodes, {"C-1": False, "C-2": True}, "P-1", 1.0)
        self.assertEqual([u["id"] for u in sim["unlocked"]], ["P-2"])
        self.assertTrue(any(x["id"] == "P-2" and x["delta"] == 1.0 for x in sim["improvedRealized"]))
        self.assertEqual(sim["predictedAmplify"][0]["predictedLift"], 0.6)

        task_slice = extract_task_slice(nodes, states, "fix cachelint prefix timestamp", budget_bytes=2048)
        self.assertLessEqual(task_slice["bytes"], 2048)
        self.assertIn("P-1", [n["id"] for n in task_slice["nodes"]])
        self.assertIn("cachelint.py", task_slice["markdown"])

    def test_planted_faults_forbidden_stored_state_cycle_and_expired_review(self) -> None:
        bad_nodes = copy.deepcopy(_sample_graph())
        bad_nodes[2]["score"] = 0.99  # Planted fault: forbidden stored score
        bad_nodes[2]["reviewBy"] = "2025-01-01"  # Planted fault: expired
        # Planted fault: cycle P-1 dependsOn P-2 while P-2 dependsOn P-1
        bad_nodes[2]["edges"]["dependsOn"] = [{"targetId": "P-2", "mechanism": "cycle", "threshold": 0.5}]

        findings = lint_graph(bad_nodes, "2027-01-02")
        codes = {f["code"] for f in findings}
        self.assertIn("FORBIDDEN_STORED_STATE", codes)
        self.assertIn("EXPIRED_REVIEW_BY", codes)
        self.assertIn("STRUCTURAL_CYCLE", codes)
        with self.assertRaises(ValueError):
            evaluate_graph(bad_nodes, {})


class TestGq023Meter(unittest.TestCase):
    def test_tally_and_cost_per_accepted_change(self) -> None:
        self.assertTrue(is_meta_only_path("docs/README.md"))
        self.assertFalse(is_meta_only_path("fleet/tools/agent_primitives/cachelint.py"))
        self.assertEqual(divide_half_up(5, 2), 3)

        receipts = [
            {"id": "PR-1", "mergedDay": "2026-12-01", "merged": True, "reverted14d": False, "reachedDev": True},
            {"id": "PR-2", "mergedDay": "2026-12-05", "merged": True, "reverted14d": False, "reachedDev": True},
            {"id": "PR-3", "mergedDay": "2026-12-20", "merged": True, "reverted14d": False, "reachedDev": True},  # pending (<14d)
            {"id": "PR-4", "mergedDay": "2026-12-02", "merged": True, "reverted14d": True, "reachedDev": True},  # reverted
            {"id": "PR-5", "mergedDay": "2026-12-03", "merged": False, "reverted14d": False, "reachedDev": False},
        ]
        win = {"from": "2026-12-01", "to": "2026-12-28"}
        tallied = tally_changes(receipts, win, "2026-12-28")
        self.assertEqual(tallied["acceptedChanges"], 2)
        self.assertEqual(tallied["pendingChanges"], 1)
        self.assertEqual(tallied["rejected"]["reverted"], 1)
        self.assertEqual(tallied["rejected"]["notMerged"], 1)

        measured = cost_per_accepted_change(
            tokens_observed=100_000,
            shadow_cost_minor=500,
            receipts=receipts,
            window=win,
            today="2026-12-28",
        )
        self.assertEqual(measured["verdict"], "MEASURED")
        self.assertEqual(measured["costPerAcceptedChangeMinor"], 250)
        self.assertEqual(measured["tokensPerAcceptedChange"], 50_000)

        # Planted fault: zero tokens or zero mature changes -> fail-closed UNMEASURABLE
        unmeas = cost_per_accepted_change(tokens_observed=0, shadow_cost_minor=0, receipts=receipts, window=win, today="2026-12-28")
        self.assertEqual(unmeas["verdict"], "UNMEASURABLE")
        self.assertEqual(unmeas["exit"], 2)
        self.assertIsNone(unmeas["costPerAcceptedChangeMinor"])

    def test_measure_gq023_git_pass_and_planted_meta_churn_fail(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "Alice",
                "GIT_AUTHOR_EMAIL": "alice@example.com",
                "GIT_COMMITTER_NAME": "Alice",
                "GIT_COMMITTER_EMAIL": "alice@example.com",
                "GIT_AUTHOR_DATE": "2026-12-10T12:00:00Z",
                "GIT_COMMITTER_DATE": "2026-12-10T12:00:00Z",
            }
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True, env=env)
            subprocess.run(["git", "remote", "add", "origin", "https://example.com/repo.git"], cwd=repo, check=True, env=env)
            for i in range(5):
                (repo / f"src_{i}.py").write_text(f"x = {i}\n", encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=repo, check=True, env=env)
                subprocess.run(["git", "commit", "-q", "-m", f"feat: product {i}"], cwd=repo, check=True, env=env)

            top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()
            evidence = {
                "repo": top,
                "from": "2026-12-01",
                "to": "2026-12-14",
                "asOf": "2026-12-28",
                "tokensObserved": 200_000,
                "receipts": [
                    {"id": "PR-1", "mergedDay": "2026-12-10", "merged": True, "reverted14d": False, "reachedDev": True},
                    {"id": "PR-2", "mergedDay": "2026-12-11", "merged": True, "reverted14d": False, "reachedDev": True},
                ],
            }
            ok_rep = measure_gq023(repo, window_days=14, evidence=evidence, today_override="2026-12-28")
            self.assertEqual(ok_rep["verdict"], "PASS", ok_rep)
            self.assertEqual(ok_rep["exit"], 0)
            self.assertEqual(ok_rep["costPerAcceptedChangeTokens"], 100_000)

            # Planted fault: add 2 meta-only commits -> 2/7 = 28.6% > 20% falsifier cap -> FAIL (exit 1)
            for i in range(2):
                (repo / f"notes_{i}.md").write_text("meta churn\n", encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=repo, check=True, env=env)
                subprocess.run(["git", "commit", "-q", "-m", f"docs: meta {i}"], cwd=repo, check=True, env=env)
            fail_rep = measure_gq023(repo, window_days=14, evidence=evidence, today_override="2026-12-28")
            self.assertEqual(fail_rep["verdict"], "FAIL", fail_rep)
            self.assertEqual(fail_rep["exit"], 1)
            self.assertTrue(fail_rep["metaChurnExceeded"])


class TestStopGateAndLoopGuard(unittest.TestCase):
    def test_stop_check_accepts_valid_packet_and_rejects_prose_or_stranded_intake(self) -> None:
        prose_verdict = stop_check("Done! Everything looks great.")
        self.assertFalse(prose_verdict.ok)
        self.assertTrue(any("NO_PACKET" in r for r in prose_verdict.reasons))

        pkt = _valid_packet()
        fenced = f"Summary\n```COMPOUND-PACKET\n{json.dumps(pkt)}\n```\n"
        ok_verdict = stop_check(fenced)
        self.assertTrue(ok_verdict.ok, ok_verdict.reasons)
        self.assertEqual(ok_verdict.valid_packets, 1)

        # Planted fault: T0_LAW without proofCmd is refused
        bad_pkt = copy.deepcopy(pkt)
        del bad_pkt["ideas"][0]["proofCmd"]
        bad_verdict = stop_check(f"```COMPOUND-PACKET\n{json.dumps(bad_pkt)}\n```")
        self.assertFalse(bad_verdict.ok)
        self.assertTrue(any("proofCmd" in r for r in bad_verdict.reasons))

        # Planted fault: undistilled raw dossier in intake_dir refuses stop until recorded in DISTILL-LEDGER.jsonl
        with tempfile.TemporaryDirectory() as td:
            intake = Path(td)
            raw_doc = intake / "dossier.md"
            raw_bytes = b"Raw findings from research run.\n"
            raw_doc.write_bytes(raw_bytes)
            v_stranded = stop_check(fenced, intake_dir=intake)
            self.assertFalse(v_stranded.ok)
            self.assertEqual(v_stranded.stranded_files, ("dossier.md",))

            (intake / LEDGER_FILE).write_text(
                json.dumps({"rawPath": "dossier.md", "rawSha256": hashlib.sha256(raw_bytes).hexdigest()}) + "\n",
                encoding="utf-8",
            )
            v_distilled = stop_check(fenced, intake_dir=intake)
            self.assertTrue(v_distilled.ok, v_distilled.reasons)

    def test_last_assistant_text_and_bounded_loop_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            transcript = Path(td) / "t.jsonl"
            transcript.write_text(
                json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "hello"}]}}) + "\n"
                + "{partial trailing line\n",
                encoding="utf-8",
            )
            self.assertEqual(last_assistant_text(json.dumps({"transcript_path": str(transcript)})), "hello")
            self.assertEqual(last_assistant_text("not json"), "")

            # Planted fault: repeated identical stop-gate failures trigger ESCALATE instead of infinite loop
            state_file = Path(td) / "loop-state.json"
            guard = StopLoopGuard(max_consecutive_blocks=3, max_identical_blocks=2, state_path=state_file)
            bad = stop_check("prose only")
            d1 = guard.evaluate("sess-1", bad)
            d2 = guard.evaluate("sess-1", bad)
            d3 = guard.evaluate("sess-1", bad)
            self.assertEqual(d1.action, "BLOCK")
            self.assertEqual(d2.action, "BLOCK")
            self.assertEqual(d3.action, "ESCALATE")
            self.assertIn("LOOP_GUARD_STUCK", d3.escalate_reason or "")

            # Persisted state reloads across guard instances and resets cleanly on ALLOW
            guard2 = StopLoopGuard(max_consecutive_blocks=3, max_identical_blocks=2, state_path=state_file)
            good = stop_check(f"```COMPOUND-PACKET\n{json.dumps(_valid_packet())}\n```")
            d_ok = guard2.evaluate("sess-1", good)
            self.assertEqual(d_ok.action, "ALLOW")
            self.assertEqual(d_ok.consecutive_blocks, 0)


class TestGodQuestionsBridge(unittest.TestCase):
    def _write_mock_gq(self, root: Path, *, mode: str = "ok") -> Path:
        script = root / "engines" / "god-questions" / "gq.py"
        script.parent.mkdir(parents=True, exist_ok=True)
        if mode == "corrupt":
            script.write_text("print('not-json')\n", encoding="utf-8")
            return script
        script.write_text(
            "import json, sys\n"
            "cmd = sys.argv[1]\n"
            "if cmd == 'query':\n"
            "    print(json.dumps({'schema': 'great-library.god-questions-query/1', 'count': 1, 'records': [{'id': 'GQ-012', 'pillar': 'agent-os', 'domain': 'context', 'question': 'Does compaction preserve intent?', 'falsifiable_test': 'Measure restatements across 10 transcripts'}]}))\n"
            "elif cmd == 'next':\n"
            "    print(json.dumps({'schema': 'great-library.god-questions-next/1', 'count': 1, 'results': [{'leverage_score': 145, 'record': {'id': 'GQ-023', 'pillar': 'agent-os', 'domain': 'economics', 'question': 'What is cost per accepted change?', 'falsifiable_test': 'Measure 14d unreverted receipts'}}]}))\n"
            "elif cmd == 'record-ask':\n"
            "    print(json.dumps({'schema': 'great-library.god-questions-telemetry/1', 'ok': True, 'record': {'id': sys.argv[2], 'times_asked': 1, 'problems_waiting': 1}}))\n"
            "elif cmd == 'validate':\n"
            "    print(json.dumps({'schema': 'great-library.god-questions-validate/1', 'ok': True, 'records': 1, 'errors': []}))\n"
            "else:\n"
            "    sys.exit(2)\n",
            encoding="utf-8",
        )
        return script

    def test_bridge_resolution_queries_and_planning_brief(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            gl_root = Path(td) / "great-library"
            script = self._write_mock_gq(gl_root)
            found = resolve_gq_script(env={"SISO_GREAT_LIBRARY_ROOT": str(gl_root)})
            self.assertEqual(found, script.resolve())

            bridge = GodQuestionsBridge(great_library_root=gl_root)
            q_res = bridge.query(pillar="agent-os", q="compaction")
            self.assertEqual(q_res["count"], 1)
            self.assertEqual(q_res["records"][0]["id"], "GQ-012")

            rec = bridge.record_ask("GQ-023", count=1, waiting_delta=1)
            self.assertTrue(rec["ok"])

            brief = bridge.plan_brief("reduce token cost", pillar="agent-os", budget_bytes=1024)
            self.assertEqual(brief["schema"], "siso.gq-plan-brief/1")
            self.assertEqual(brief["count"], 1)
            self.assertIn("GQ-023", brief["markdown"])
            self.assertLessEqual(brief["bytes"], 1024)

    def test_planted_faults_missing_or_corrupt_gq_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            empty_root = Path(td) / "missing-gl"
            with self.assertRaises(GodQuestionsBridgeError):
                resolve_gq_script(great_library_root=empty_root)

            bad_root = Path(td) / "corrupt-gl"
            self._write_mock_gq(bad_root, mode="corrupt")
            bridge = GodQuestionsBridge(great_library_root=bad_root)
            with self.assertRaises(GodQuestionsBridgeError):
                bridge.query(pillar="agent-os")

    def test_cli_smoke_cachelint_and_stop_gate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            good_md = Path(td) / "AGENTS.md"
            good_md.write_text("# Clean Agent Map\nKeep prefix stable.\n", encoding="utf-8")
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = cli.main(["cachelint", str(good_md)])
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(buf.getvalue())["ok"])

            res = scan_paths([good_md])
            self.assertTrue(res["ok"])

    def test_cli_direct_script_invocation_and_invalid_subcommand(self) -> None:
        cli_script = TOOLS_DIR / "agent_primitives" / "cli.py"
        with tempfile.TemporaryDirectory() as td:
            help_res = subprocess.run(
                [sys.executable, "-B", str(cli_script), "--help"],
                capture_output=True,
                text=True,
                cwd=td,
            )
            self.assertEqual(help_res.returncode, 0, help_res.stderr)
            for sub in ("cachelint", "gq023", "problem-graph", "trace-verify", "stop-gate", "gq-plan"):
                self.assertIn(sub, help_res.stdout)

            bad_res = subprocess.run(
                [sys.executable, "-B", str(cli_script), "does-not-exist"],
                capture_output=True,
                text=True,
                cwd=td,
            )
            self.assertEqual(bad_res.returncode, 2)


if __name__ == "__main__":
    unittest.main()
