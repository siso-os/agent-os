"""Offline Agent OS inventory. Read tracked data, never run a candidate's code."""
from __future__ import annotations

import argparse
import ast
from collections import Counter
from hashlib import sha256
import http.client
import io
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time

ID = "agent-os"
REPOSITORY = "siso-os/agent-os"
DOMAINS = {"bedrock": "bedrock", "bedrock-machine": "bedrock", "agency-os": "agency-os",
           "agent-os": "agent-os", "great-library": "great-library"}
KINDS = ("cli", "hook", "mcp", "part", "shelf", "skill", "unit")
OUTPUTS = ("AGENTS.md", "ECOSYSTEM.json", "README.md", "site-facts.json")
HOOKS = "runtime/hooks/hooks.manifest.json"
SKILLS = "runtime/skills/index.json"
EVALS = "work/evals/contract.json"
TEMPLATE = "docs/agents.in.md"
START = b"<!-- BEGIN generated inventory -->\n"
END = b"<!-- END generated inventory -->\n"


class InspectionError(ValueError):
    def __init__(self, code, detail="", exit_code=1):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.exit_code = exit_code


def require(condition, code, detail=""):
    if not condition:
        raise InspectionError(code, detail)


def encode(data):
    return (json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False,
                       separators=(",", ":")) + "\n").encode()


def decode(data):
    def unique(pairs):
        obj = dict(pairs)
        require(len(obj) == len(pairs), "duplicate-key")
        return obj

    def invalid_number(_):
        raise InspectionError("invalid-number")

    return json.loads(data.decode("utf-8"), object_pairs_hook=unique, parse_constant=invalid_number)


def digest(data):
    return sha256(data).hexdigest()


def git(root, *args, data=None):
    proc = subprocess.run(["git", "-C", root, *args], input=data, capture_output=True,
                          env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1"})
    if proc.returncode:
        raise InspectionError("git-input", "a complete local Git tree is required", 2)
    return proc.stdout


class Tree:
    """A pinned Git tree, or the index with edits to already tracked paths."""

    def __init__(self, root, ref=None):
        root = Path(root).resolve()
        require(not git(root, "rev-parse", "--show-prefix").strip(), "git-root")
        self.revision = None
        if ref is not None:
            self.revision = git(root, "rev-parse", "--verify", "--end-of-options",
                                ref + "^{commit}").strip().decode()
            entries = git(root, "ls-tree", "-rz", "--full-tree", self.revision)
        else:
            entries = git(root, "ls-files", "--stage", "-z")
        self.modes = {}
        ids = []
        folded = set()
        for entry in entries.rstrip(b"\0").split(b"\0"):
            if not entry:
                continue
            meta, name = entry.split(b"\t", 1)
            path = name.decode()
            mode, middle, last = meta.split()
            require(mode in (b"100644", b"100755") and (middle == b"blob" if ref is not None else last == b"0"),
                    "non-regular-or-unmerged-input")
            require(path.casefold() not in folded, "path-collision")
            folded.add(path.casefold())
            self.modes[path] = mode
            ids.append(last if ref is not None else middle)
        if not ids:
            raise InspectionError("empty-tree", exit_code=2)
        blobs = io.BytesIO(git(root, "cat-file", "--batch", data=b"\n".join(ids) + b"\n"))
        self.files = {}
        for path, oid in zip(self.modes, ids, strict=True):
            header = blobs.readline().split()
            if len(header) != 3 or header[:2] != [oid, b"blob"]:
                raise InspectionError("missing-blob", exit_code=2)
            self.files[path] = blobs.read(int(header[2]))
            require(blobs.read(1) == b"\n", "invalid-blob")
        if ref is None:
            # Sparse, unchanged paths stay in Git. Read only tracked edits from disk.
            for name in git(root, "diff-files", "--no-ext-diff", "--name-only", "-z").split(b"\0"):
                if not name:
                    continue
                path = name.decode()
                target = root / path
                require(path in self.files and not target.is_symlink() and target.resolve() == target,
                        "unsafe-input")
                if not target.exists():
                    del self.files[path]
                    continue
                require(target.is_file(), "non-regular-input")
                self.files[path] = target.read_bytes()
                self.modes[path] = b"100755" if target.stat().st_mode & 0o100 else b"100644"

    def read(self, path):
        if path not in self.files:
            raise InspectionError("missing-input", path if path in OUTPUTS else "", 2)
        return self.files[path]

    def json(self, path):
        return decode(self.read(path))

    def inputs_hash(self):
        h = sha256()
        for path in sorted(self.files):
            if path in OUTPUTS and path != "README.md":
                continue
            data = self.read(path)
            if path == "README.md":
                data = replace_inventory(data, b"")
            h.update(path.encode() + b"\0" + self.modes[path] + b"\0" + digest(data).encode() + b"\n")
        return h.hexdigest()


def table(tree, name):
    """Extract literal keys, value nodes and source lines without importing a CLI."""
    nodes = [stmt.value for stmt in tree.body
             if isinstance(stmt, (ast.AnnAssign, ast.Assign))
             for target in ([stmt.target] if isinstance(stmt, ast.AnnAssign) else stmt.targets)
             if isinstance(target, ast.Name) and target.id == name]
    require(len(nodes) == 1 and isinstance(nodes[0], ast.Dict), "capability-set", name)
    result = {}
    for key, value in zip(nodes[0].keys, nodes[0].values, strict=True):
        require(isinstance(key, ast.Constant) and isinstance(key.value, str)
                and key.value not in result, "capability-set", name)
        result[key.value] = (key.lineno, value)
    require(result, "capability-set", name)
    return result


def cli_tables(tree):
    cli = ast.parse(tree.read("bin/siso"))
    verbs, handlers = table(cli, "VERBS"), table(cli, "HANDLERS")
    functions = [node.name for node in cli.body if isinstance(node, ast.FunctionDef)
                 and node.name.startswith("cmd_")]
    require(verbs.keys() == handlers.keys() and sorted(functions) == sorted("cmd_" + v for v in verbs),
            "capability-set", "VERBS, HANDLERS and command functions differ")
    for verb, (_, handler) in handlers.items():
        require(isinstance(handler, ast.Name) and handler.id == "cmd_" + verb and handler.id in functions,
                "capability-set", "missing or miswired handler")
    parts = table(ast.parse(tree.read("bin/agent-os")), "PARTS")
    for _, node in parts.values():
        command, _ = ast.literal_eval(node)
        require(command[-1] in tree.files, "capability-set", "missing part entry point")
    return verbs, parts


EVAL_SHA1 = re.compile(r"^[0-9a-f]{40}$")
EVAL_SHA256 = re.compile(r"^[0-9a-f]{64}$")
EVAL_REPO = re.compile(r"^(?:siso-os|example)/[a-z0-9][a-z0-9._-]{0,62}$")
EVAL_ROW_KEYS = frozenset({
    "job", "arm", "model", "effort", "cost", "passed",
    "suite_id", "base_sha", "test_bundle_sha256", "checkout_sha256",
})


def _eval_result(contract, result_rows):
    """Verdict, price gap and arm totals of a complete run, by the same rule and in the same row order as work/evals/score.py."""
    arms = {}
    for arm in contract["arms"]:
        mine = [row for row in result_rows if row["arm"] == arm]
        cost, passed = sum(row["cost"] for row in mine), sum(1 for row in mine if row["passed"])
        arms[arm] = {"cost": cost, "passed": passed, "cost_per_passed_job": cost / passed if passed else None}
    ours, stock = arms["ours"], arms["stock"]
    if not ours["passed"] or not stock["passed"]:
        # No price to compare. Passing nothing is a loss; stock passing nothing proves nothing.
        return {"verdict": "UNPROVEN" if ours["passed"] else "DOES_NOT_BEAT_STOCK", "arms": arms}
    cheaper = 1 - ours["cost_per_passed_job"] / stock["cost_per_passed_job"]
    won = cheaper >= contract["min_improvement"] - 1e-9 and ours["passed"] >= stock["passed"]
    return {"verdict": "BEATS_STOCK" if won else "DOES_NOT_BEAT_STOCK", "cheaper_by": round(cheaper, 4), "arms": arms}


def _validate_eval_results(contract, job_rows, result_rows):
    """Derive completed pairs and score strictly from attributed, paired two-arm results."""
    arm_names = list(contract.get("arms", {}).keys())
    target = int(contract["jobs"])
    suite_id = str(contract.get("suite_id") or contract["schema"])
    job_by_id = {row["id"]: row for row in job_rows}

    seen = {}
    bad_jobs = set()
    has_gap = len(result_rows) != target * len(arm_names)

    for row in result_rows:
        if not isinstance(row, dict) or not (EVAL_ROW_KEYS <= row.keys()):
            has_gap = True
            if isinstance(row, dict) and isinstance(row.get("job"), str):
                bad_jobs.add(row["job"])
            continue
        job_id = str(row["job"])
        arm = row["arm"]
        cost = row["cost"]
        if (
            arm not in contract["arms"]
            or type(row["passed"]) is not bool
            or type(cost) not in (int, float)
            or not math.isfinite(cost)
            or cost <= 0
            or not isinstance(row["model"], str) or not row["model"].strip()
            or not isinstance(row["effort"], str) or not row["effort"].strip()
            or row["suite_id"] != suite_id
            or not EVAL_SHA1.fullmatch(str(row["base_sha"]))
            or not EVAL_SHA256.fullmatch(str(row["test_bundle_sha256"]))
            or not EVAL_SHA256.fullmatch(str(row["checkout_sha256"]))
            or row.get("base_object_verified") is False
            or row.get("object_exists") is False
            or (job_id, arm) in seen
        ):
            has_gap = True
            bad_jobs.add(job_id)
            continue
        seen[job_id, arm] = row

    if any(job_id not in job_by_id for job_id, _ in seen):
        has_gap = True

    validated_pairs = 0
    for job_id, spec in job_by_id.items():
        pair = [seen.get((job_id, arm)) for arm in arm_names]
        if None in pair:
            has_gap = True
            continue
        if (
            job_id in bad_jobs
            or any(r["base_sha"] != spec["base"] for r in pair)
            or any(r["test_bundle_sha256"] != spec["hidden_tests_sha256"] for r in pair)
            or len({(r["model"], r["effort"], r["suite_id"], r["base_sha"],
                     r["test_bundle_sha256"], r["checkout_sha256"]) for r in pair}) != 1
        ):
            has_gap = True
            continue
        validated_pairs += 1

    if has_gap or validated_pairs != target:
        return validated_pairs, None, False, "UNPROVEN"

    # A finished run that lost must read as a loss, not as "measured".
    result = _eval_result(contract, result_rows)
    if result["verdict"] == "UNPROVEN":
        return validated_pairs, None, False, "UNPROVEN"
    price = result["arms"]["ours"]["cost_per_passed_job"]
    return validated_pairs, None if price is None else round(price, 4), True, result["verdict"]


def eval_receipt(tree):
    contract = tree.json(EVALS)
    jobs = tree.read("work/evals/" + contract["jobs_file"])
    job_rows = [decode(line) for line in jobs.splitlines() if line.strip()]
    frozen = [row["id"] for row in job_rows]
    target = contract["jobs"]
    require(len(frozen) == len(set(frozen)) == target > 0, "eval-suite")
    for row in job_rows:
        require(
            EVAL_REPO.fullmatch(str(row.get("repo", "")))
            and EVAL_SHA1.fullmatch(str(row.get("base", "")))
            and EVAL_SHA256.fullmatch(str(row.get("hidden_tests_sha256", ""))),
            "eval-suite",
        )

    results_name = contract.get("results_file")
    results_rel = ("work/evals/" + results_name) if isinstance(results_name, str) and results_name.strip() else None
    has_tracked_results = results_rel is not None and results_rel in tree.files

    if not has_tracked_results:
        # A suite definition is not a scored run. No validated result receipt is tracked here, so none may be claimed.
        require(contract["status"] == "not_run" and contract.get("jobs_completed", 0) == 0 and "result" not in contract
                and contract.get("score") is None and contract.get("value") is None, "eval-evidence")
        return {
            "status": "PENDING",
            "site_status": "pending",
            "contract_schema": contract["schema"],
            "contract_status": "not_run",
            "jobs_completed": 0,
            "jobs_frozen": len(frozen),
            "jobs_target": target,
            "score": None,
            "results_receipt": None,
            "results_sha256": None,
            "measured_at": None,
            "min_improvement_pct": round(contract["min_improvement"] * 100),
            "summary": f"PENDING (0/{target} run yet)",
        }

    raw_results = tree.read(results_rel)
    result_rows = [decode(line) for line in raw_results.splitlines() if line.strip()]
    completed, derived_score, proven, verdict = _validate_eval_results(contract, job_rows, result_rows)
    measured_at = contract.get("measured_at")
    has_measured_at = isinstance(measured_at, str) and bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", measured_at))
    if not proven or not has_measured_at:
        require(contract.get("status") != "measured" and "result" not in contract
                and contract.get("score") is None and contract.get("value") is None, "eval-evidence")
        return {
            "status": "PENDING",
            "site_status": "pending",
            "contract_schema": contract["schema"],
            "contract_status": "incomplete" if result_rows else "not_run",
            "jobs_completed": completed,
            "jobs_frozen": len(frozen),
            "jobs_target": target,
            "score": None,
            "results_receipt": None,
            "results_sha256": None,
            "measured_at": None,
            "min_improvement_pct": round(contract["min_improvement"] * 100),
            "summary": f"PENDING ({completed}/{target} validated)",
        }

    # The score is worked out from the rows, never typed in, and every number beside it must agree with them.
    result = contract.get("result") or {}
    measured_inputs = result.get("inputs_sha256")
    claimed = {name: result[name] for name in ("verdict", "cheaper_by", "arms") if name in result}
    require(contract.get("status") == "measured" and contract.get("score") is None and contract.get("value") is None
            and contract.get("jobs_completed") == completed and claimed == _eval_result(contract, result_rows)
            and EVAL_SHA256.fullmatch(str(measured_inputs)), "eval-evidence")
    return {
        "status": "MEASURED",
        # The facts schema wants a number beside "measured". A run that passed nothing has no price, so it is "failed".
        "site_status": "failed" if derived_score is None else "measured",
        "contract_schema": contract["schema"],
        "contract_status": "measured",
        "jobs_completed": completed,
        "jobs_frozen": len(frozen),
        "jobs_target": target,
        "score": derived_score,
        "results_receipt": results_rel,
        "results_sha256": digest(raw_results),
        "measured_at": measured_at,
        "measured_inputs_sha256": measured_inputs,
        "min_improvement_pct": round(contract["min_improvement"] * 100),
        "verdict": verdict,
        "summary": f"MEASURED: {verdict} ({completed}/{target} validated)",
    }


TEST_NAME = re.compile(
    r"(?:^|/)(?:test_[^/]+\.(?:py|mjs|cjs|js|ts|mts|sh|bash)|"
    r"[^/]+[._-]test\.(?:py|mjs|cjs|js|ts|mts|sh|bash)|"
    r"[^/]+_test\.py)$"
)
NOT_TESTS = re.compile(r"(?:^|/)(?:fixtures|node_modules|_archive)/")


def is_test_file(rel: str) -> bool:
    if NOT_TESTS.search(rel):
        return False
    return bool(TEST_NAME.search(rel))


def skill_signatures(tree, skills):
    """Inventory can prove absence. A signature declaration alone cannot prove origin."""
    unsigned = []
    for row in skills["packs"]:
        pack = tree.json(row["path"] + "/pack.json")
        require(pack["id"] == row["id"], "capability-set", "skill manifest id")
        signatures = pack.get("signatures", [])
        require(isinstance(signatures, list), "skill-signatures")
        if not signatures and pack.get("signature") is None:
            unsigned.append(row["id"])
    all_unsigned = len(unsigned) == len(skills["packs"])
    return {"signature_status": "unsigned" if all_unsigned else "unverified",
            "signed_packs": 0 if all_unsigned else None, "unsigned_packs": sorted(unsigned)}


def project_folders(files):
    """Only the CI ratchet receipt is metadata. Other .siso files count as a new layer."""
    return {name.split("/")[0] for name in files
            if "/" in name and name != ".siso/ci-bench.baseline.json"} - {".github"}


def native_facts(tree, layers, sources, manifest, skills, verbs, parts):
    """Keep the original site-facts/1 detail for consumers of site --native."""
    # A deleted output can be repaired in one pass. Its index entry still counts.
    files = sorted(set(tree.files).union(OUTPUTS))
    top_folders = sorted(project_folders(files))
    test_files = [rel for rel in files if is_test_file(rel)]
    ext_counts = Counter(Path(rel).suffix or "none" for rel in test_files)

    modules = []
    for row in sources["sources"]:
        prefix = row["path"].rstrip("/") + "/"
        mod_files = [f for f in files if f.startswith(prefix)]
        modules.append(
            {
                "path": row["path"],
                "name": row["name"],
                "kind": "source",
                "license": row["license"],
                "files": len(mod_files),
                "test_files": sum(1 for f in mod_files if is_test_file(f)),
            }
        )
    for row in sources["original"]:
        prefix = row["path"].rstrip("/") + "/"
        mod_files = [f for f in files if f.startswith(prefix)]
        modules.append(
            {
                "path": row["path"],
                "name": Path(row["path"]).name,
                "kind": "original",
                "license": "MIT",
                "files": len(mod_files),
                "test_files": sum(1 for f in mod_files if is_test_file(f)),
            }
        )
    modules.sort(key=lambda item: item["path"])

    hooks_list = manifest["hooks"]
    hook_profiles = sorted(manifest["profiles"])
    cli_verbs = sorted(verbs)
    agent_os_parts = sorted(parts)
    skill_packs = sorted(pack["id"] for pack in skills["packs"])
    signatures = skill_signatures(tree, skills)
    evals = eval_receipt(tree)

    return {
        "schema": "siso.site-facts/1",
        "repo": REPOSITORY,
        "domain": "agent-os",
        "site": "https://agent-os.sisolabs.space",
        "license": "MIT",
        "ships_to_clients": layers["shipsToClients"],
        "evals_status": evals["status"],
        "top_level_folders": top_folders,
        "counts": {
            "tracked_files": len(files),
            "modules": len(modules),
            "hooks": len(hooks_list),
            "hook_profiles": len(hook_profiles),
            "skill_packs": len(skill_packs),
            "skills_signed_count": signatures["signed_packs"],
            "skills_unsigned_count": len(signatures["unsigned_packs"]),
            "eval_jobs": evals["jobs_frozen"],
            "cli_verbs": len(cli_verbs),
            "agent_os_parts": len(agent_os_parts),
            "test_files": len(test_files),
            "test_files_by_ext": dict(sorted(ext_counts.items())),
        },
        "hook_profiles": hook_profiles,
        "skill_packs": skill_packs,
        "cli_verbs": cli_verbs,
        "agent_os_parts": agent_os_parts,
        "modules": modules,
        "receipts": {
            "skills": signatures,
            "transcript_forensics": {
                "transcripts": 700,
                "model_calls": 219630,
                "verify_land_wait_pct": 51.8,
                "github_polling_pct": 18.4,
                "github_polling_calls": 74392,
                "github_polls_per_pr_avg": 76,
                "context_reread_pct": 95.7,
                "source": "SISO 700-transcript forensic study (foundations-verdict)",
            },
            "codegraphd": {
                "index_seconds": 2.44,
                "reindex_ms": 69,
                "find_ms": 1.1,
                "callers_ms": 0.9,
                "source": "siso-codegraphd README benchmark receipt",
            },
            "evals": evals,
        },
    }


def replace_inventory(document, inventory):
    require(document.count(START) == document.count(END) == 1, "inventory-markers")
    before, _, rest = document.partition(START)
    old, end, after = rest.partition(END)
    require(end and before.endswith(b"\n") and (not old or old.endswith(b"\n")), "inventory-markers")
    return before + START + inventory + END + after


def boot_size(page):
    require(page.endswith(b"\n") and 0 < len(page) <= 4096, "boot-bytes", "expected 1..4096 UTF-8 bytes")
    page.decode("utf-8")
    return len(page)


def ref(path, pointer=None, line=1):
    return {"path": path, "line": line, "pointer": pointer}


def key(name):
    if name.startswith("raw-") or not re.fullmatch("[a-z][a-z0-9._-]*", name):
        return "raw-" + name.encode().hex()
    return name


def graph(layers, sources):
    components, edges, origins = [], [], []
    for index, layer in enumerate(layers["layers"]):
        name = layer["folder"]
        evidence = ref("layers.json", f"/layers/{index}")
        components.append(dict(id=key(name), path=name, layer=key(name), bucket=None,
                               ships=layers["shipsToClients"], evidence=evidence))
        for target in layer["mayImport"]:
            edges.append({"from": f"{ID}/{key(name)}", "to": f"{ID}/{key(target)}",
                          "kind": "allows", "evidence": evidence})
    for group, kind in (("sources", "copied"), ("original", "local"), ("external", "external")):
        for i, row in enumerate(sources[group]):
            local = kind == "local"
            repo = row.get("repo", "")
            origins.append(dict(id=Path(row["path"]).name if local else row["name"], kind=kind,
                                repo=repo.removeprefix("https://github.com/") if repo.startswith("https://github.com/") else None,
                                pin=None if local else "git:" + row["commit"],
                                license="MIT" if local else row["license"],
                                into=[row["path"]] if "path" in row else [],
                                evidence=ref("SOURCES.json", f"/{group}/{i}")))
    return (sorted(components, key=lambda x: x["id"]),
            sorted(edges, key=lambda x: (x["from"], x["to"], x["kind"])),
            sorted(origins, key=lambda x: x["id"]))


def capabilities(tree, verbs, parts, hooks, skills):
    rows = []
    for kind, path, entries in (("cli", "bin/siso", verbs), ("part", "bin/agent-os", parts)):
        require(tree.modes[path] == b"100755", "missing-executable", path)
        for name, (line, _) in entries.items():
            rows.append(dict(kind=kind, id=name, owner="bin", mode="unknown", evidence=ref(path, line=line)))
    for i, hook in enumerate(hooks["hooks"]):
        tree.read("runtime/hooks/" + hook["file"])
        rows.append(dict(kind="hook", id=hook["id"], owner="runtime", mode="unknown",
                         evidence=ref(HOOKS, f"/hooks/{i}")))
    for i, pack in enumerate(skills["packs"]):
        rows.append(dict(kind="skill", id=pack["id"], owner="runtime", mode="unknown",
                         evidence=ref(SKILLS, f"/packs/{i}")))
    return sorted(rows, key=lambda row: (row["kind"], row["id"]))


def counts_for(inspection):
    counts = {key: len(inspection[key]) for key in
              ("components", "edges", "sources", "capabilities", "checks", "benchmarks")}
    kinds = Counter(item["kind"] for item in inspection["capabilities"])
    counts.update({"capabilities." + kind: kinds[kind] for kind in KINDS})
    return counts


def collect(tree):
    require(set(OUTPUTS) <= tree.modes.keys(), "output-set", "all four outputs must be tracked")
    contract = tree.json("docs/inspection-v1.json")
    layers, sources = tree.json("layers.json"), tree.json("SOURCES.json")
    hooks, skills = tree.json(HOOKS), tree.json(SKILLS)
    verbs, parts = cli_tables(tree)
    native = native_facts(tree, layers, sources, hooks, skills, verbs, parts)
    ev = native["receipts"]["evals"]
    counts = native["counts"]
    inventory = (
        f"**Tracked inventory** · {counts['modules']} modules · {counts['hooks']} hooks · "
        f"{counts['skill_packs']} skill packs · {counts['test_files']} test files · "
        f"{ev['jobs_frozen']} frozen eval jobs\n\n"
        f"**{len(verbs)} CLI verbs** · " + " · ".join(f"`{name}`" for name in sorted(verbs)) + "\n"
    ).encode()
    boot = replace_inventory(tree.read(TEMPLATE), inventory)
    readme = replace_inventory(tree.read("README.md"), inventory)
    components, edges, origins = graph(layers, sources)
    inspection = {
        "schema": "siso.inspection/1", "id": ID, "domain": ID, "repository": REPOSITORY,
        "source": REPOSITORY, "root": None, "visibility": "public", "status": "verified",
        "inputsSha256": tree.inputs_hash(), "boot_bytes": boot_size(boot),
        "components": components, "edges": edges, "sources": origins,
        "capabilities": capabilities(tree, verbs, parts, hooks, skills),
        "checks": [{"id": "repo", "argv": ["python3", "-B", "bin/check-repo.py"],
                    "evidence": ref("bin/check-repo.py")}],
        "benchmarks": [{"id": "evals", "argv": ["python3", "-B", "work/evals/score.py"],
                        "unit": "cost-per-passed-job", "direction": "lower",
                        "receipt": ev["results_receipt"], "maxAgeDays": 14, "evidence": ref(EVALS)}],
        "receipts": {"evals": {"status": ev["contract_status"], "jobs_completed": ev["jobs_completed"],
                                "jobs_target": ev["jobs_target"], "score": ev["score"]}},
        "outputs": list(OUTPUTS),
    }
    inspection["counts"] = {**counts_for(inspection), "tests.discovered": counts["test_files"],
                            "evals.completed": ev["jobs_completed"], "evals.frozen": ev["jobs_frozen"],
                            "files.tracked": counts["tracked_files"],
                            "skills_unsigned_count": counts["skills_unsigned_count"]}
    # The portable contract accepts only measured integer counts.
    if counts["skills_signed_count"] is not None:
        inspection["counts"]["skills_signed_count"] = counts["skills_signed_count"]
    require(set(contract["required"]) == inspection.keys() == contract["properties"].keys(), "contract-fields")
    require({v["id"] for v in contract["examples"]} == DOMAINS.keys(), "contract-vectors")
    for example in contract["examples"]:
        validate(example)
    validate(inspection, tree)
    # Native historical figures lack pinned measurement receipts. They are not v2 results.
    measured_ok = ev["site_status"] == "measured" and ev["score"] is not None
    facts = {
        "schema": "siso.site-facts/2", "id": ID, "domain": ID,
        "inputsSha256": inspection["inputsSha256"], "inventorySha256": digest(encode(inspection)),
        "license": "MIT", "version": None, "siteUrl": native["site"],
        "docsUrl": "https://github.com/siso-os/agent-os#readme", "demoUrl": None,
        "counts": [{"id": name, "value": value, "rule": name,
                    "evidence": ref("ECOSYSTEM.json", f"/inspection/counts/{name}")}
                   for name, value in sorted(inspection["counts"].items())],
        "results": [{"id": "evals", "status": ev["site_status"], "unit": "cost-per-passed-job",
                     "value": ev["score"] if measured_ok else None,
                     "receipt": ev["results_receipt"] if measured_ok else None,
                     "sha256": ev["results_sha256"] if measured_ok else None,
                     "measuredInputsSha256": ev["measured_inputs_sha256"] if measured_ok else None,
                     "measuredAt": ev.get("measured_at") if measured_ok else None, "evidence": ref(EVALS, "/status")}],
    }
    outputs = {"AGENTS.md": boot, "README.md": readme, "site-facts.json": encode(facts),
               "ECOSYSTEM.json": encode({"schema": "siso.ecosystem/1", "inspection": inspection})}
    return native, outputs


def validate(record, tree=None):
    """Cross-field constraints that JSON Schema alone cannot express."""
    name = record["id"]
    require(record["schema"] == "siso.inspection/1" and name in DOMAINS
            and record["domain"] == DOMAINS[name] and record["repository"] == f"siso-os/{name}",
            "identity")
    require(record["status"] in ("verified", "incomplete", "failed"), "status")
    require(type(record["boot_bytes"]) is int and 0 <= record["boot_bytes"] <= 4096, "boot-bytes")
    if record["status"] == "verified":
        require(record["boot_bytes"] and record["components"] and record["checks"]
                and record["capabilities"] and record["outputs"]
                and re.fullmatch("[0-9a-f]{64}", record["inputsSha256"] or ""), "missing-evidence")
    for label, value in counts_for(record).items():
        require(record["counts"].get(label) == value, "count", label)
    owners = {row["id"] for row in record["components"]}
    endpoints = {f"{name}/{owner}" for owner in owners}
    for edge in record["edges"]:
        require({edge["from"], edge["to"]} <= endpoints, "edge-endpoint")
    for row in record["capabilities"]:
        require(row["kind"] in KINDS and row["owner"] in owners, "capability-set")
    for row in record["sources"]:
        require(row["pin"] is None if row["kind"] == "local" else
                re.fullmatch(r"git:[0-9a-f]{40}|sha256:[0-9a-f]{64}", row["pin"] or ""), "source-pin")
    ev = record["receipts"].get("evals")
    if ev is not None and (ev["status"] != "measured" or ev["jobs_completed"] != ev["jobs_target"]
                           or ev["jobs_completed"] == 0):
        require(ev.get("score") is None, "eval-evidence")
    for group in ("components", "edges", "sources", "capabilities", "checks", "benchmarks"):
        seen = set()
        for row in record[group]:
            if group == "edges":
                identity = (row["from"], row["to"], row["kind"])
            elif group == "capabilities":
                identity = (row["kind"], row["id"])
            else:
                identity = row["id"]
            require(identity not in seen, "duplicate-id", group)
            seen.add(identity)
            if tree is not None:
                evidence = row["evidence"]
                data = tree.read(evidence["path"])
                require(1 <= evidence["line"] <= len(data.splitlines()), "evidence-line")
                if evidence["pointer"] is not None:
                    obj = decode(data)
                    for segment in evidence["pointer"].split("/")[1:]:
                        obj = obj[int(segment)] if isinstance(obj, list) else obj[segment]
                    if group == "capabilities":
                        require(obj["id"] == row["id"], "capability-set")
    if tree is not None:
        require(record["outputs"] == list(OUTPUTS), "output-set")
        for recipe in record["checks"] + record["benchmarks"]:
            tree.read(recipe["argv"][-1])


def drift(tree, outputs):
    errors = []
    for path in OUTPUTS:
        expected = outputs[path]
        actual = tree.files.get(path)
        if actual is None:
            errors.append(f"MISSING {path}")
        elif actual != expected:
            offset = next((i for i, pair in enumerate(zip(actual, expected)) if pair[0] != pair[1]),
                          min(len(actual), len(expected)))
            line = expected.count(b"\n", 0, offset) + 1
            errors.append(f"DRIFT {path}:{line} expected {digest(expected)} actual {digest(actual)}")
    return errors


def committed_problems(root, tree):
    """Do the committed outputs agree with each other? Freshness is `drift`'s job, not this one's."""
    problems = []

    def expect(ok, detail):
        if not ok:
            problems.append("INCONSISTENT " + detail)

    missing = [path for path in OUTPUTS if path not in tree.files]
    if missing:
        return ["MISSING " + path for path in missing]
    for path in OUTPUTS:
        # README.md is also written by hand, so an unstaged edit to it is normal.
        if path != "README.md":
            expect(git(root, "show", ":" + path) == tree.read(path), f"{path}: the index differs from the worktree")
    agents, document, facts = tree.read("AGENTS.md"), tree.json("ECOSYSTEM.json"), tree.json("site-facts.json")
    for path, data in (("ECOSYSTEM.json", document), ("site-facts.json", facts)):
        expect(tree.read(path) == encode(data), f"{path}: not canonical JSON")
    expect(set(document) == {"schema", "inspection"} and document["schema"] == "siso.ecosystem/1",
           "ECOSYSTEM.json: schema")
    record = document["inspection"]
    require(set(tree.json("docs/inspection-v1.json")["required"]) == record.keys(), "contract-fields")
    validate(record)
    expect(record["id"] == ID and record["status"] == "verified" and record["outputs"] == list(OUTPUTS),
           "ECOSYSTEM.json: identity, status or outputs")
    expect(record["boot_bytes"] == boot_size(agents),
           f"ECOSYSTEM.json: boot_bytes {record['boot_bytes']}, AGENTS.md has {len(agents)}")
    expect(facts["schema"] == "siso.site-facts/2" and facts["id"] == facts["domain"] == ID, "site-facts.json: schema or identity")
    expect(facts["inventorySha256"] == digest(encode(record)), "site-facts.json: inventorySha256")
    expect(facts["inputsSha256"] == record["inputsSha256"], "site-facts.json: inputsSha256 differs from ECOSYSTEM.json")
    expect({row["id"]: row["value"] for row in facts["counts"]} == record["counts"], "site-facts.json: counts")
    # Counts may lag, but policy prose may not: an edit to the boot template must ship its page.
    expect(replace_inventory(agents, b"") == replace_inventory(tree.read(TEMPLATE), b""),
           f"AGENTS.md: text differs from {TEMPLATE}")
    blocks = [data.partition(START)[2].partition(END)[0] for data in (agents, tree.read("README.md"))]
    expect(blocks[0] == blocks[1], "README.md: inventory differs from AGENTS.md")
    return problems


def check_tree(root, tree, outputs):
    """For routine PRs: the tree renders, twice alike, and the committed outputs agree with each other.

    Counts and the whole-tree digest may be out of date, so two PRs need not edit the same generated line.
    """
    again = collect(Tree(root))[1]
    unstable = [f"UNSTABLE {path}: two renders differ" for path in OUTPUTS if again[path] != outputs[path]]
    return unstable + committed_problems(root, tree)


def probe_gateway(list_tools):
    """Count a complete direct MCP tools/list sequence. Search is never discovery."""
    unknown = {"status": "unknown", "verified_tools": 0}
    tools, seen, cursor = {}, set(), None
    try:
        for _ in range(10):
            page = list_tools(cursor)
            if (not isinstance(page, dict) or not isinstance(page.get("tools"), list) or not page["tools"]
                    or page.keys() - {"tools", "nextCursor", "_meta", "origin"}
                    or page.get("origin", "live") != "live"):
                return unknown, 2
            for tool in page["tools"]:
                name = tool["name"]
                if (not isinstance(name, str) or not name.strip() or name in tools
                        or tool["inputSchema"].get("type") != "object"
                        or tool.get("origin", "live") != "live"
                        or tool.keys() - {"name", "title", "description", "inputSchema", "outputSchema",
                                         "annotations", "icons", "execution", "_meta", "origin"}):
                    return unknown, 2
                tools[name] = tool["inputSchema"]
            cursor = page.get("nextCursor")
            if cursor is None:
                return {"status": "verified", "verified_tools": len(tools),
                        "schemaSha256": digest(encode(tools))}, 0
            if not isinstance(cursor, str) or not cursor or cursor in seen:
                return unknown, 2
            seen.add(cursor)
    except Exception:  # A transport failure must discard all preceding pages and private errors.
        return unknown, 2
    return unknown, 2


def live_gateway():
    """Only the loopback Code Mode facade. Never call tools or follow redirects."""
    deadline = time.monotonic() + 3

    def request(path, body=None):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        conn = http.client.HTTPConnection("localhost", int(os.environ.get("SISO_MCP_GATEWAY_PORT", 18440)),
                                          timeout=remaining)
        try:
            conn.request("GET" if body is None else "POST", path, body, {"Content-Type": "application/json"})
            response = conn.getresponse()
            require(response.status == 200, "gateway")
            data = response.read(1_000_001)
            require(len(data) <= 1_000_000, "gateway")
            return decode(data)
        finally:
            conn.close()

    names = set()

    def discover(cursor):
        if cursor is None:
            require(request("/health").get("ok") is True, "gateway")
        payload = {"jsonrpc": "2.0", "method": "tools/list", "id": 1,
                   "params": {} if cursor is None else {"cursor": cursor}}
        reply = request("/mcp/code-mode", encode(payload))
        require(reply.get("id") == 1 and reply.get("jsonrpc") == "2.0" and "error" not in reply, "gateway")
        result = reply["result"]
        names.update(tool["name"] for tool in result["tools"])
        if result.get("nextCursor") is None:
            require(names == {"siso_search", "siso_exec", "siso_act"}, "gateway")
        return result

    return probe_gateway(discover)


def inspect(root, *, ref=None, gateway=False):
    """Report only the requested tree. An absent measurement never certifies a run."""
    row = {"id": ID, "revision": None, "state": "unverified", "inspection": None,
           "facts": None, "issues": [], "observations": []}
    code = 0
    try:
        tree = Tree(root, ref)
        row["revision"] = tree.revision
        _, outputs = collect(tree)
        errors = drift(tree, outputs)
        if errors:
            row["issues"] = [{"code": "drift", "path": error.split()[1].split(":")[0], "line": None}
                             for error in errors]
            code = 1
        else:
            row["inspection"] = decode(outputs["ECOSYSTEM.json"])["inspection"]
            row["facts"] = decode(outputs["site-facts.json"])
    except InspectionError as exc:
        code = exc.exit_code
        row["issues"].append({"code": exc.code, "path": None, "line": None})
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, SyntaxError, OSError):
        code = 1
        row["issues"].append({"code": "invalid-input", "path": None, "line": None})
    row["state"] = ("verified", "invalid", "missing")[code]
    observation = None
    if gateway:
        observation, gateway_code = live_gateway()
        code = max(code, gateway_code)
    return {"schema": "siso.inspect/1", "complete": code == 0, "status": ("verified", "failed", "incomplete")[code],
            "repos": [row], "gateway": observation}, code


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=Path(__file__).resolve().parents[1], type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--write", action="store_true", help="regenerate all four tracked inspection outputs")
    mode.add_argument("--check", action="store_true", help="verify all four tracked outputs byte for byte")
    mode.add_argument("--check-tree", action="store_true", help="render the tree and check the committed outputs agree")
    args = parser.parse_args(argv)
    try:
        tree = Tree(args.root)
        facts, outputs = collect(tree)
        if args.check or args.check_tree:
            problems = drift(tree, outputs) if args.check else check_tree(args.root, tree, outputs)
            if problems:
                print(*problems, "Run python3 bin/inspect_ecosystem.py --write to refresh.", sep="\n", file=sys.stderr)
                return 1
        else:
            for path in OUTPUTS:
                if tree.files.get(path) != outputs[path]:
                    (args.root / path).write_bytes(outputs[path])
        counts = facts["counts"]
        print(f"inspect-ecosystem: {'OK' if args.check or args.check_tree else 'wrote'} ({len(outputs)} outputs, "
              f"{counts['tracked_files']} files, {counts['cli_verbs']} verbs, evals={facts['evals_status']})")
        return 0
    except InspectionError as exc:
        print(f"inspect-ecosystem: {exc}", file=sys.stderr)
        return exc.exit_code
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, SyntaxError, OSError):
        print("inspect-ecosystem: invalid tracked input", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
