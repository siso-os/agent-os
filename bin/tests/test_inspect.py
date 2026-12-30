"""Conformance examples, real Git mutations and fail-closed MCP discovery."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

BIN = Path(__file__).resolve().parents[1]
ROOT = BIN.parent
sys.path.insert(0, str(BIN))
import inspect_ecosystem as reader
sys.path.insert(0, str(BIN.parent))
from work.evals import score


class Contract(unittest.TestCase):
    def test_all_five_vectors_obey_identity_and_evidence_rules(self):
        doc = reader.decode((ROOT / "docs/inspection-v1.json").read_bytes())
        examples = doc["examples"]
        self.assertCountEqual([v["id"] for v in examples], reader.DOMAINS)
        self.assertEqual(len(set(reader.DOMAINS.values())), 4)
        self.assertEqual(reader.DOMAINS["bedrock-machine"], "bedrock")
        inventory = reader.decode(reader.collect(reader.Tree(ROOT))[1]["ECOSYSTEM.json"])["inspection"]
        for v in examples + [inventory]:
            with self.subTest(repo=v["id"], status=v["status"]):
                self.assertEqual(set(v), set(doc["required"]))
                self.assertEqual(set(v), set(doc["properties"]))
                reader.validate(v)
                with self.assertRaisesRegex(reader.InspectionError, "identity"):
                    reader.validate({**v, "domain": "other"})
                with self.assertRaisesRegex(reader.InspectionError, "status"):
                    reader.validate({**v, "status": "healthy"})
        for v in examples:
            with self.assertRaisesRegex(reader.InspectionError, "missing-evidence"):
                reader.validate({**v, "status": "verified"})

    def test_conformance_mutations_use_the_documented_error_codes(self):
        contract = reader.decode((ROOT / "docs/inspection-v1.json").read_bytes())
        examples = {row["id"]: row for row in contract["examples"]}
        self.assertEqual({v["base"] for v in contract["x-conformance"]}, set(examples))
        for vector in contract["x-conformance"]:
            with self.subTest(vector=vector):
                row = {**examples[vector["base"]], **vector["patch"]}
                if vector["error"] is None:
                    reader.validate(row)
                else:
                    with self.assertRaises(reader.InspectionError) as raised:
                        reader.validate(row)
                    self.assertEqual(raised.exception.code, vector["error"])

    def test_public_projection_and_pending_evaluation(self):
        # The live render: the committed copies may be older than this tree until a release.
        _, outputs = reader.collect(reader.Tree(ROOT))
        info = reader.decode(outputs["ECOSYSTEM.json"])["inspection"]
        facts = reader.decode(outputs["site-facts.json"])
        defs = reader.decode((ROOT / "docs/inspection-v1.json").read_bytes())["$defs"]
        for kind, rows in (("facts", [facts]), ("count", facts["counts"]), ("result", facts["results"]),
                           ("capability", info["capabilities"]), ("component", info["components"]),
                           ("source", info["sources"]), ("edge", info["edges"]),
                           ("check", info["checks"]), ("probe", info["benchmarks"])):
            for row in rows:
                self.assertEqual(set(row), set(defs[kind]["required"]), kind)
        self.assertEqual(info["status"], "verified")
        self.assertEqual(info["boot_bytes"], len(outputs["AGENTS.md"]))
        self.assertEqual(facts["inputsSha256"], info["inputsSha256"])
        self.assertEqual(facts["inventorySha256"], reader.digest(reader.encode(info)))
        self.assertEqual({c["id"]: c["value"] for c in facts["counts"]}, info["counts"])
        self.assertEqual(info["counts"]["capabilities.mcp"], 0)
        self.assertEqual(info["counts"]["capabilities.cli"], 11)
        self.assertNotIn("skills_signed_count", info["counts"], "only verify.py can say that a signature is good")
        self.assertEqual(info["counts"]["skills_unsigned_count"], 0)
        receipt = info["receipts"]["evals"]
        self.assertEqual(receipt, {"status": "measured", "jobs_completed": 40, "jobs_target": 40, "score": 0.0986})
        shown, contract = facts["results"][0], json.loads((ROOT / reader.EVALS).read_bytes())
        self.assertEqual((shown["status"], shown["value"], shown["receipt"]),
                         ("measured", 0.0986, "work/evals/" + contract["results_file"]))
        # The run measured an older tree, so the facts must not say that it measured this one.
        self.assertEqual(shown["measuredInputsSha256"], contract["result"]["inputs_sha256"])
        self.assertNotEqual(shown["measuredInputsSha256"], facts["inputsSha256"])
        for status in ("not_run", "measured"):
            with self.assertRaisesRegex(reader.InspectionError, "eval-evidence"):
                reader.validate({**info, "receipts": {"evals": {**receipt, "jobs_completed": 0, "status": status, "score": 0}}})

    def test_duplicate_json_fields_are_invalid(self):
        with self.assertRaisesRegex(reader.InspectionError, "duplicate-key"):
            reader.decode(b'{"status":"incomplete","status":"verified"}')


class GitInventory(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        # Copy only the tracked candidate, including pre-commit edits. No dependence
        # on a remote, checkout layout, configured Git identity or untracked inputs.
        candidate = reader.Tree(ROOT)
        for name, data in candidate.files.items():
            path = cls.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            path.chmod(int(candidate.modes[name], 8))
        reader.git(cls.root, "init", "-q")
        reader.git(cls.root, "add", "-f", ".")
        # A routine change may leave ROOT's generated files old. Strict tests start from a refreshed copy.
        for name, data in reader.collect(reader.Tree(cls.root))[1].items():
            (cls.root / name).write_bytes(data)
        reader.git(cls.root, "add", ".")
        cls.source = reader.Tree(cls.root)
        reader.git(cls.root, "-c", "user.name=fixture", "-c", "user.email=fixture@example.com",
                   "-c", "commit.gpgSign=false", "commit", "-qm", "fixture")

    def mutate(self, name, data):
        path = self.root / name
        self.addCleanup(path.write_bytes, path.read_bytes())
        path.write_bytes(data)

    def stage(self, name, data):
        """Commit-like edit: the worktree and the index both hold it."""
        self.addCleanup(reader.git, self.root, "add", "-A")
        self.mutate(name, data)
        reader.git(self.root, "add", name)

    def run_emitter(self, *args):
        return subprocess.run([sys.executable, "-B", BIN / "emit-site-facts.py", "--root", self.root, *args],
                              capture_output=True, text=True)

    def test_untracked_files_do_not_change_any_rendered_byte(self):
        baseline = self.run_emitter("--check")
        self.assertEqual(baseline.returncode, 0, baseline.stderr)
        outside = self.root / "bin/tests/test_untracked.py"
        self.addCleanup(outside.unlink)
        outside.write_bytes(b"raise AssertionError")
        run = self.run_emitter()
        self.assertEqual(run.returncode, 0, run.stderr)
        for name in reader.OUTPUTS:
            self.assertEqual((self.root / name).read_bytes(), self.source.read(name), name)
        self.assertEqual(self.run_emitter("--check").returncode, 0)

    def test_check_tree_accepts_unrelated_edits_and_new_tests(self):
        self.assertEqual(self.run_emitter("--check-tree").returncode, 0)
        extra = self.root / "bin/tests/test_unrelated.py"
        self.addCleanup(reader.git, self.root, "rm", "-qf", "--cached", "bin/tests/test_unrelated.py")
        self.addCleanup(extra.unlink)
        extra.write_bytes(b"# one more test file\n")
        reader.git(self.root, "add", "bin/tests/test_unrelated.py")
        self.stage("bin/ship", self.source.read("bin/ship") + b"\n")
        strict = self.run_emitter("--check")
        self.assertEqual(strict.returncode, 1)
        self.assertIn("DRIFT ECOSYSTEM.json", strict.stderr)
        for script in ("emit-site-facts.py", "inspect_ecosystem.py"):
            run = subprocess.run([sys.executable, "-B", BIN / script, "--root", self.root, "--check-tree"],
                                 capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stderr)

    def test_parallel_changes_merge_without_touching_generated_files(self):
        def git(*args):
            return reader.git(self.root, "-c", "user.name=fixture", "-c", "user.email=fixture@example.com",
                              "-c", "commit.gpgSign=false", *args)

        base = git("rev-parse", "HEAD").strip().decode()
        self.addCleanup(git, "checkout", "-q", "--detach", base)
        for branch, name in (("one", "bin/ship"), ("two", "work/evals/score.py")):
            git("checkout", "-qb", branch, base)
            (self.root / name).write_bytes(self.source.read(name) + b"\n# " + branch.encode() + b"\n")
            git("commit", "-qam", branch)
            self.assertEqual(self.run_emitter("--check-tree").returncode, 0)
        git("merge", "-q", "--no-edit", "one")
        self.assertEqual(self.run_emitter("--check-tree").returncode, 0)

    def test_check_tree_rejects_every_planted_corruption(self):
        def edit(name, change):
            data = self.source.json(name)
            change(data)
            return name, reader.encode(data)

        def reseal(change):
            """Damage the inventory and fix its seal, so only the deeper check can object."""
            name, eco = edit("ECOSYSTEM.json", change)
            seal = reader.digest(reader.encode(reader.decode(eco)["inspection"]))
            return [(name, eco), edit("site-facts.json", lambda d: d.update(inventorySha256=seal))]

        agents, readme = self.source.read("AGENTS.md"), self.source.read("README.md")
        layers = self.source.json("layers.json")
        faults = {
            "schema": ([edit("ECOSYSTEM.json", lambda d: d.update(schema="siso.ecosystem/9"))], "ECOSYSTEM.json: schema"),
            "inspection schema": (reseal(lambda d: d["inspection"].update(schema="other/1")), "identity"),
            "facts schema": ([edit("site-facts.json", lambda d: d.update(schema="siso.site-facts/1"))], "site-facts.json: schema"),
            "boot_bytes": (reseal(lambda d: d["inspection"].update(boot_bytes=d["inspection"]["boot_bytes"] - 1)), "boot_bytes"),
            "seal": ([edit("site-facts.json", lambda d: d.update(inventorySha256="0" * 64))], "inventorySha256"),
            "unsealed inventory": ([edit("ECOSYSTEM.json", lambda d: d["inspection"]["capabilities"][0].update(mode="read"))],
                                   "inventorySha256"),
            "inputs": ([edit("site-facts.json", lambda d: d.update(inputsSha256="0" * 64))], "inputsSha256"),
            "public count": ([edit("site-facts.json", lambda d: d["counts"][0].update(value=9999))], "site-facts.json: counts"),
            "inventory count": (reseal(lambda d: d["inspection"]["counts"].update(components=99)), "count: components"),
            "lost field": (reseal(lambda d: d["inspection"].pop("edges")), "contract-fields"),
            "not JSON": ([("ECOSYSTEM.json", b"<<<<<<< ours\n")], "invalid tracked input"),
            "not canonical": ([("site-facts.json", self.source.read("site-facts.json") + b"\n")], "canonical"),
            "hand-edited boot page": ([("AGENTS.md", agents.replace(b"public", b"secret", 1))], "AGENTS.md: text"),
            "template without its page": ([(reader.TEMPLATE, self.source.read(reader.TEMPLATE) + b"new rule\n")], "AGENTS.md: text"),
            "hand-edited README count": ([("README.md", readme.replace(b"**Tracked inventory**", b"**Edited inventory**"))],
                                         "README.md: inventory"),
            "boot page over budget": ([(reader.TEMPLATE, self.source.read(reader.TEMPLATE) + b"x" * 4096 + b"\n")], "boot-bytes"),
            "layer edge to nowhere": ([("layers.json", reader.encode({**layers, "layers": [
                {**layers["layers"][0], "mayImport": ["gone"]}, *layers["layers"][1:]]}))], "edge-endpoint"),
            "broken sources": ([("SOURCES.json", b"{}\n")], "invalid tracked input"),
            "miswired verb": ([("bin/siso", self.source.read("bin/siso").replace(b'"where": cmd_where', b'"where": cmd_have'))],
                              "capability-set"),
        }
        for label, (edits, message) in faults.items():
            with self.subTest(fault=label):
                for name, data in edits:
                    self.assertNotEqual(data, self.source.read(name))
                    self.stage(name, data)
                run = self.run_emitter("--check-tree")
                self.doCleanups()
                self.assertEqual(run.returncode, 1, run.stdout)
                self.assertIn(message, run.stderr)
        self.assertEqual(self.run_emitter("--check").returncode, 0)

    def test_check_tree_needs_every_output_staged_and_present(self):
        self.mutate("site-facts.json", self.source.read("site-facts.json").replace(b"\n", b" \n"))
        self.assertIn("index differs", self.run_emitter("--check-tree").stderr)
        (self.root / "site-facts.json").unlink()
        run = self.run_emitter("--check-tree")
        self.assertEqual(run.returncode, 1)
        self.assertIn("MISSING site-facts.json", run.stderr)

    def test_check_tree_rejects_a_render_that_changes_between_runs(self):
        tree = reader.Tree(self.root)
        _, outputs = reader.collect(tree)
        self.assertEqual(reader.check_tree(self.root, tree, outputs), [])
        problems = reader.check_tree(self.root, tree, {**outputs, "ECOSYSTEM.json": b"other"})
        self.assertEqual(problems, ["UNSTABLE ECOSYSTEM.json: two renders differ"])

    def test_ci_is_strict_on_release_branches_only(self):
        ci = (ROOT / ".github/workflows/ci.yml").read_text()
        self.assertRegex(ci, r"HEAD_REF: \$\{\{ github\.head_ref \}\}\n +run: \|\n"
                             r' +if \[\[ "\$HEAD_REF" == release/\* \]\]; then\n +python3 bin/emit-site-facts\.py --check\n'
                             r" +else\n +python3 bin/emit-site-facts\.py --check-tree\n +fi\n")

    def test_inventory_never_promotes_signature_presence_to_verification(self):
        path = "runtime/skills/agent-ship/pack.json"
        for signatures, unsigned in (([{"key_id": "unknown"}], []), ([], ["agent-ship"])):
            pack = self.source.json(path)
            pack["signatures"] = signatures
            self.mutate(path, reader.encode(pack))
            native, outputs = reader.collect(reader.Tree(self.root))
            self.assertEqual(native["receipts"]["skills"]["signature_status"], "unverified")
            self.assertEqual(native["receipts"]["skills"]["unsigned_packs"], unsigned)
            self.assertIsNone(native["counts"]["skills_signed_count"])
            counts = reader.decode(outputs["ECOSYSTEM.json"])["inspection"]["counts"]
            self.assertEqual(counts["skills_unsigned_count"], len(unsigned))
            self.assertNotIn("skills_signed_count", counts)

    def test_same_count_verb_swap_fails_before_drift_and_leaves_ref_intact(self):
        source = self.source.read("bin/siso")
        swapped = source.replace(b'"where": "locate', b'"whence": "locate', 1)
        self.assertNotEqual(swapped, source)
        self.assertEqual(swapped.split(b"HANDLERS =")[1], source.split(b"HANDLERS =")[1])
        self.mutate("bin/siso", swapped)
        check = self.run_emitter("--check")
        self.assertEqual(check.returncode, 1)
        self.assertIn("capability-set", check.stderr)
        pinned, code = reader.inspect(self.root, ref="HEAD")
        self.assertEqual(code, 0, pinned)
        self.assertEqual(pinned["repos"][0]["state"], "verified")

    def test_dispatch_must_name_the_right_function(self):
        self.mutate("bin/siso", self.source.read("bin/siso").replace(b'"where": cmd_where', b'"where": cmd_have'))
        check = self.run_emitter("--check")
        self.assertEqual(check.returncode, 1)
        self.assertIn("capability-set", check.stderr)

    def test_missing_cli_cannot_fall_back_to_parts(self):
        cli = self.root / "bin/siso"
        self.addCleanup(cli.chmod, 0o755)
        self.addCleanup(cli.write_bytes, cli.read_bytes())
        cli.unlink()
        report, code = reader.inspect(self.root)
        self.assertEqual(code, 2)
        self.assertEqual(report["status"], "incomplete")
        self.assertIsNone(report["repos"][0]["inspection"])

    def test_all_outputs_are_checked_as_raw_bytes(self):
        for name in reader.OUTPUTS:
            original = self.source.read(name)
            damaged = original.replace(b"**Tracked inventory**", b"**Edited inventory**") if name == "README.md" else original.replace(b"\n", b"\r\n")
            self.mutate(name, damaged)
        check = self.run_emitter("--check")
        self.assertEqual(check.returncode, 1, check.stderr)
        for name in reader.OUTPUTS:
            self.assertIn("DRIFT " + name, check.stderr)

    def test_deleted_output_is_detected_and_repaired_in_one_render(self):
        target = self.root / "site-facts.json"
        self.addCleanup(target.write_bytes, target.read_bytes())
        target.unlink()
        check = self.run_emitter("--check")
        self.assertEqual(check.returncode, 1)
        self.assertIn("MISSING site-facts.json", check.stderr)
        self.assertFalse(target.exists())
        self.assertEqual(self.run_emitter().returncode, 0)
        self.assertEqual(target.read_bytes(), self.source.read("site-facts.json"))
        self.assertEqual(self.run_emitter("--check").returncode, 0)

    def test_unpaired_or_duplicate_markers_are_rejected(self):
        doc = self.source.read("README.md")
        for broken in (doc.replace(reader.END, b""), doc + reader.START,
                       reader.END + reader.START, doc.replace(reader.START, b"")):
            with self.assertRaisesRegex(reader.InspectionError, "inventory-markers"):
                reader.replace_inventory(broken, b"")

    def test_multibyte_boot_budget_includes_final_lf(self):
        template = self.source.read(reader.TEMPLATE)
        padding = 4096 - len(self.source.read("AGENTS.md")) - len("é".encode())
        exact = "é".encode() + b"x" * padding + template
        self.mutate(reader.TEMPLATE, exact)
        _, outputs = reader.collect(reader.Tree(self.root))
        self.assertEqual(len(outputs["AGENTS.md"]), 4096)
        self.mutate(reader.TEMPLATE, b"x" + exact)
        run = self.run_emitter("--check")
        self.assertEqual(run.returncode, 1)
        self.assertIn("boot-bytes", run.stderr)

    def test_claimed_score_without_a_run_cannot_be_emitted(self):
        contract = self.source.json(reader.EVALS)
        self.mutate(reader.EVALS, reader.encode({**contract, "score": 0.95}))
        run = self.run_emitter("--stdout")
        self.assertEqual(run.returncode, 1)
        self.assertIn("eval-evidence", run.stderr)
        self.assertEqual(run.stdout, "")

    def test_a_loss_cannot_be_published_as_a_win(self):
        contract = self.source.json(reader.EVALS)
        self.mutate(reader.EVALS, reader.encode({**contract, "result": {**contract["result"], "verdict": "BEATS_STOCK"}}))
        run = self.run_emitter("--stdout")
        self.assertEqual(run.returncode, 1)
        self.assertIn("eval-evidence", run.stderr)

    def test_incomplete_79_row_results_cannot_claim_measured_or_score(self):
        contract = self.source.json(reader.EVALS)
        jobs = [reader.decode(line) for line in self.source.read("work/evals/" + contract["jobs_file"]).splitlines() if line.strip()]
        suite_id = contract["suite_id"]
        rows = []
        for idx, job in enumerate(jobs):
            checkout = f"{idx + 1:064x}"
            for arm, cost in (("ours", 7.0), ("stock", 10.0)):
                rows.append(
                    {
                        "job": job["id"],
                        "arm": arm,
                        "model": "m",
                        "effort": "medium",
                        "cost": cost,
                        "passed": True,
                        "suite_id": suite_id,
                        "base_sha": job["base"],
                        "test_bundle_sha256": job["hidden_tests_sha256"],
                        "checkout_sha256": checkout,
                    }
                )
        self.assertEqual(reader._validate_eval_results(contract, jobs, rows[:-1]), (39, None, False, "UNPROVEN"))
        self.assertEqual(reader._validate_eval_results(contract, jobs, rows), (40, 7.0, True, "BEATS_STOCK"))

        # A finished run that lost is still measured, and must say that it lost. The scorer must agree every time.
        def planted(cost, failed=0):
            return [{**r, "cost": cost, "passed": at >= failed * 2} if r["arm"] == "ours" else r
                    for at, r in enumerate(rows)]
        for name, run, verdict in (("dearer", planted(12.0), "DOES_NOT_BEAT_STOCK"),
                                   ("only 19% cheaper", planted(8.1), "DOES_NOT_BEAT_STOCK"),
                                   ("cheaper with one job fewer", planted(5.0, 1), "DOES_NOT_BEAT_STOCK"),
                                   ("20% cheaper", planted(8.0), "BEATS_STOCK")):
            with self.subTest(name):
                self.assertEqual(reader._validate_eval_results(contract, jobs, run)[2:], (True, verdict))
                self.assertEqual(score.judge(contract, jobs, run)["verdict"], verdict)


class EvalReceipt(unittest.TestCase):
    """The published result against its rows. Reads three files, so it needs no copy of the repository."""

    @classmethod
    def setUpClass(cls):
        cls.files = {"work/evals/" + name: (ROOT / "work/evals" / name).read_bytes()
                     for name in ("contract.json", "jobs.jsonl", "results.jsonl")}
        cls.contract = json.loads(cls.files[reader.EVALS])
        cls.rows = [json.loads(line) for line in cls.files["work/evals/results.jsonl"].splitlines()]

    def receipt(self, contract, rows=None):
        files = {**self.files, reader.EVALS: reader.encode(contract)}
        if rows is not None:
            files["work/evals/results.jsonl"] = b"".join(json.dumps(row).encode() + b"\n" for row in rows)
        return reader.eval_receipt(Mock(files=files, read=files.__getitem__, json=lambda path: reader.decode(files[path])))

    def test_every_published_number_must_match_the_rows(self):
        contract = self.contract
        result, ours = contract["result"], contract["result"]["arms"]["ours"]
        self.assertEqual(self.receipt(contract)["verdict"], "DOES_NOT_BEAT_STOCK")
        for name, wrong in (
            ("jobs_completed", {**contract, "jobs_completed": 39}),
            ("cheaper_by", {**contract, "result": {**result, "cheaper_by": -0.2}}),
            ("arm cost", {**contract, "result": {**result, "arms": {**result["arms"], "ours": {**ours, "cost": 3.0}}}}),
            ("arm passed", {**contract, "result": {**result, "arms": {**result["arms"], "ours": {**ours, "passed": 39}}}}),
            ("no arms", {**contract, "result": {k: v for k, v in result.items() if k != "arms"}}),
        ):
            with self.subTest(name), self.assertRaisesRegex(reader.InspectionError, "eval-evidence"):
                self.receipt(wrong)

    def test_a_result_without_a_full_run_is_refused(self):
        contract = self.contract
        rows = self.rows
        win = {"verdict": "BEATS_STOCK"}
        unrun = {**{k: v for k, v in contract.items() if k not in ("result", "results_file")}, "status": "not_run", "jobs_completed": 0}
        partial = {**{k: v for k, v in contract.items() if k != "result"}, "status": "incomplete"}
        for name, base, run in (("no results file", unrun, None),
                                ("a results file that is not there", {**unrun, "results_file": "gone.jsonl"}, None),
                                ("an empty results file", partial, []),
                                ("79 rows", partial, rows[:-1])):
            with self.subTest(name):
                self.assertEqual(self.receipt(base, run)["status"], "PENDING")
                with self.assertRaisesRegex(reader.InspectionError, "eval-evidence"):
                    self.receipt({**base, "result": win}, run)

    def test_an_arm_that_passed_nothing_has_no_price(self):
        contract = self.contract
        rows = self.rows
        jobs = [json.loads(line) for line in self.files["work/evals/jobs.jsonl"].splitlines()]

        def failing(*arms):
            return [{**row, "passed": row["arm"] not in arms} for row in rows]
        for arms, verdict in ((("ours",), "DOES_NOT_BEAT_STOCK"), (("ours", "stock"), "DOES_NOT_BEAT_STOCK"),
                              (("stock",), "UNPROVEN")):
            with self.subTest(arms):
                run = failing(*arms)
                self.assertEqual(score.judge(contract, jobs, run)["verdict"], verdict)
                self.assertEqual(reader._validate_eval_results(contract, jobs, run),
                                 (40, None, verdict != "UNPROVEN", verdict))
        lost = failing("ours")
        answer = score.judge(contract, jobs, lost)
        result = {k: v for k, v in contract["result"].items() if k != "cheaper_by"}
        receipt = self.receipt({**contract, "result": {**result, "arms": answer["arms"]}}, lost)
        # The facts schema wants a number beside "measured", and there is none.
        self.assertEqual((receipt["contract_status"], receipt["site_status"], receipt["score"]), ("measured", "failed", None))


class Gateway(unittest.TestCase):
    @staticmethod
    def tool(name):
        return {"name": name, "inputSchema": {"type": "object"}}

    def assert_unknown(self, callback):
        observation, code = reader.probe_gateway(callback)
        self.assertEqual(code, 2)
        self.assertEqual(observation, {"status": "unknown", "verified_tools": 0})

    def test_r4_exception_with_six_ranked_hints_and_no_direct_result(self):
        gateway = Mock()
        gateway.list_tools.side_effect = RuntimeError("offline")
        hints = [{**self.tool(f"hint{i}"), "available": True, "rank": i} for i in range(6)]
        gateway.search.return_value = hints
        self.assert_unknown(gateway.list_tools)
        gateway.search.assert_not_called()
        self.assert_unknown(lambda _: {"tools": hints})
        self.assert_unknown(lambda _: {"tools": [self.tool("one")], "fallback": True})
        self.assert_unknown(lambda _: {"tools": [{**self.tool("one"), "source": "ranked"}]})
        self.assert_unknown(lambda _: {"tools": [self.tool("cached")], "origin": "cached"})
        self.assert_unknown(lambda _: {"tools": []})

    def test_repeated_cursor_empty_tail_or_duplicate_discards_every_page(self):
        for tail in ({"tools": [self.tool("two")], "nextCursor": "again"},
                     {"tools": []}, {"tools": [self.tool("one")]}, OSError("lost")):
            pages = Mock(side_effect=[{"tools": [self.tool("one")], "nextCursor": "again"}, tail])
            self.assert_unknown(pages)
            self.assertEqual(pages.call_count, 2)

    def test_direct_complete_pages_count_exact_tools(self):
        pages = Mock(side_effect=[{"tools": [self.tool("one")], "nextCursor": "page"},
                                  {"tools": [self.tool("two")]}])
        observation, code = reader.probe_gateway(pages)
        self.assertEqual((code, observation["status"], observation["verified_tools"]), (0, "verified", 2))

    def test_live_failure_does_not_change_offline_evidence(self):
        with patch.object(reader.http.client, "HTTPConnection", side_effect=OSError("offline")):
            report, code = reader.inspect(ROOT, gateway=True)
        offline, _ = reader.inspect(ROOT)
        self.assertEqual(code, 2)
        self.assertFalse(report["complete"])
        self.assertEqual(report["gateway"], {"status": "unknown", "verified_tools": 0})
        self.assertEqual(report["repos"], offline["repos"])


if __name__ == "__main__":
    unittest.main()
