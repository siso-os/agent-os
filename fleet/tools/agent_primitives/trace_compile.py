"""Def-use trace mining, deterministic compilation, and 0-LLM-token Spell locking (`siso.trace-lock/1`).

Absorbed from Bedrock's ``packages/trace-compile`` into ``agent-os`` per ADR-0031.
Mines exact single-source dataflow dependencies from repeated green agent tool traces,
rejects ambiguous or secret-tainted traces fail-closed, seals executable workflows with
SHA-256 digests + path-glob containment, and replays them deterministically at 0 LLM tokens.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Callable, Mapping, Sequence

TRACE_LOCK_SCHEMA = "siso.trace-lock/1"
_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
_VALID_EFFECTS = frozenset({"none", "reversible", "irreversible"})
_WRITE_KEYS = frozenset({"writePath", "out", "output", "dest", "target"})
_READ_KEYS = frozenset({"readPath", "src", "input"})
_NEUTRAL_PATH_KEYS = frozenset({"path", "file"})

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("bearer-token", re.compile(r"\bBearer\s+([A-Za-z0-9._~+/-]{20,})")),
    ("env-secret", re.compile(r"\b[A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD|API_KEY)=([^\s'\"`]{12,})")),
    ("private-key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("aws-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("gh-token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("sk-token", re.compile(r"\bsk-(?:ant-|proj-|live-)?[A-Za-z0-9_-]{20,}\b")),
)


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _redact(raw: str) -> str:
    if len(raw) <= 8:
        return "***"
    return f"{raw[:4]}...{raw[-2:]}"


def scan_text_for_secrets(text: str) -> list[str]:
    hits: list[str] = []
    for label, pattern in _SECRET_PATTERNS:
        for m in pattern.finditer(text):
            val = m.group(1) if m.lastindex else m.group(0)
            hits.append(f"{label}:{_redact(val)}")
    return hits


def _scan_value_for_secrets(value: Any, where: str, out: list[str]) -> None:
    if isinstance(value, str):
        for hit in scan_text_for_secrets(value):
            out.append(f"{where}:{hit}")
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            _scan_value_for_secrets(item, f"{where}[{idx}]", out)
    elif isinstance(value, dict):
        for key in sorted(value):
            _scan_value_for_secrets(value[key], f"{where}.{key}", out)


def _leaves(value: Any, path: tuple[str | int, ...] = ()) -> list[tuple[tuple[str | int, ...], Any]]:
    if value is None or not isinstance(value, (dict, list)):
        return [(path, value)]
    if isinstance(value, list):
        if not value:
            return [(path, value)]
        out: list[tuple[tuple[str | int, ...], Any]] = []
        for idx, child in enumerate(value):
            out.extend(_leaves(child, (*path, idx)))
        return out
    if not value:
        return [(path, value)]
    out = []
    for key in sorted(value):
        out.extend(_leaves(value[key], (*path, key)))
    return out


def _exact_equal(a: Any, b: Any) -> bool:
    return type(a) is type(b) and a == b


def _bind_value(value: Any, sources: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Bind a value to a unique upstream source; never speculate on ambiguous matches."""
    exact = [s for s in sources if value is not None and value != "" and _exact_equal(s["value"], value)]
    if exact:
        matches = exact
    else:
        matches = [
            s
            for s in sources
            if isinstance(s["value"], str) and len(s["value"]) > 0 and isinstance(value, str) and s["value"] in value
        ]
    if not matches:
        return {"kind": "constant", "value": value}
    if len(matches) != 1:
        return {"kind": "residual_llm"}
    hit = matches[0]
    source = {"producer": hit["producer"], "path": list(hit["path"])}
    if exact:
        return {"kind": "user_input" if hit["producer"] is None else "copied_output", "source": source}
    if not isinstance(value, str) or not isinstance(hit["value"], str):
        return {"kind": "residual_llm"}
    parts = value.split(hit["value"])
    if len(parts) != 2:
        return {"kind": "residual_llm"}
    return {"kind": "transform", "source": source, "prefix": parts[0], "suffix": parts[1]}


def mine_def_use(trace: Sequence[Mapping[str, Any]], inputs: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Mine exact def-use bindings and slice backwards from side effects and the final step."""
    sources: list[dict[str, Any]] = [
        {"path": list(path), "value": val, "producer": None}
        for path, val in _leaves(dict(inputs or {}))
    ]
    edges: list[dict[str, Any]] = []
    nodes: list[dict[str, Any]] = []
    previous = -1

    for call in trace:
        step = call.get("step")
        tool = call.get("tool")
        side_effect = call.get("sideEffect")
        if not isinstance(step, int) or isinstance(step, bool) or step <= previous:
            raise ValueError("steps must increase")
        previous = step
        if side_effect not in _VALID_EFFECTS:
            raise ValueError("unknown side effect")
        if call.get("failed") and side_effect == "none":
            continue
        arg_entries: list[dict[str, Any]] = []
        for path, val in _leaves(call.get("args", {})):
            binding = _bind_value(val, sources)
            src = binding.get("source")
            if isinstance(src, dict) and src.get("producer") is not None:
                edges.append(
                    {
                        "producer": src["producer"],
                        "outputPath": list(src["path"]),
                        "consumer": step,
                        "argPath": list(path),
                        "value": val,
                    }
                )
            arg_entries.append({"path": list(path), "binding": binding})
        op = "DECIDE" if call.get("failed") else call.get("operation")
        node: dict[str, Any] = {
            "step": step,
            "tool": tool,
            "sideEffect": side_effect,
            "args": arg_entries,
        }
        if op:
            node["operation"] = op
        nodes.append(node)
        for path, val in _leaves(call.get("output")):
            sources.append({"path": list(path), "value": val, "producer": step})

    live: set[int] = {n["step"] for n in nodes if n["sideEffect"] != "none"}
    if nodes:
        live.add(nodes[-1]["step"])
    for edge in reversed(edges):
        if edge["consumer"] in live:
            live.add(edge["producer"])
    return {
        "nodes": [n for n in nodes if n["step"] in live],
        "edges": [e for e in edges if e["consumer"] in live],
    }


def _classify(node: Mapping[str, Any]) -> str:
    if node.get("operation"):
        return str(node["operation"])
    if any(arg["binding"]["kind"] == "residual_llm" for arg in node["args"]):
        return "DECIDE"
    return "EXECUTE"


def _branch_covered(history: Mapping[str, Any] | None) -> bool:
    if not history:
        return False
    required = history.get("required") or []
    observed = set(history.get("observed") or [])
    if not required:
        return False
    return all(isinstance(b, str) and b.strip() != "" and b in observed for b in required)


def _emit_python_plan(nodes: Sequence[Mapping[str, Any]]) -> str:
    plan_json = json.dumps(nodes, sort_keys=True, ensure_ascii=False)
    return (
        "import json\n"
        f"PLAN = json.loads({json.dumps(plan_json)})\n"
        "def run(tools, inputs=None):\n"
        "    inputs = {} if inputs is None else inputs\n"
        "    outputs = {}\n"
        "    result = None\n"
        "    for node in PLAN:\n"
        "        args = {}\n"
        "        for entry in node['args']:\n"
        "            binding = entry['binding']\n"
        "            if 'source' in binding:\n"
        "                src = binding['source']\n"
        "                cur = inputs if src['producer'] is None else outputs[src['producer']]\n"
        "                for seg in src['path']:\n"
        "                    cur = cur[seg]\n"
        "                val = f\"{binding['prefix']}{cur}{binding['suffix']}\" if binding['kind'] == 'transform' else cur\n"
        "            else:\n"
        "                val = binding['value']\n"
        "            target = args\n"
        "            path = entry['path']\n"
        "            for idx, key in enumerate(path):\n"
        "                if idx == len(path) - 1:\n"
        "                    target[key] = val\n"
        "                else:\n"
        "                    target = target.setdefault(key, {} if isinstance(path[idx + 1], str) else [])\n"
        "        result = tools[node['tool']](args)\n"
        "        outputs[node['step']] = result\n"
        "    return result\n"
    )


def compile_trace(
    trace: Sequence[Mapping[str, Any]],
    *,
    inputs: Mapping[str, Any] | None = None,
    coverage: Mapping[int, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compile a mined def-use trace into a sealed deterministic workflow or refuse fail-closed."""
    mined = mine_def_use(trace, inputs=inputs)
    ir = [{**node, "op": _classify(node)} for node in mined["nodes"]]
    cov = coverage or {}
    blocked = [n["step"] for n in ir if n["sideEffect"] == "irreversible" and not _branch_covered(cov.get(n["step"]))]
    if blocked:
        return {"ok": False, "reason": "INCOMPLETE_COVERAGE", "steps": blocked, "ir": ir, "edges": mined["edges"]}
    residual = [n["step"] for n in ir if n["op"] != "EXECUTE"]
    if residual or not ir:
        return {"ok": False, "reason": "REQUIRES_DECISION", "steps": residual, "ir": ir, "edges": mined["edges"]}
    source = _emit_python_plan(ir)
    return {"ok": True, "source": source, "seal": _sha256_hex(source), "ir": ir, "edges": mined["edges"]}


def is_safe_relative_path(candidate: str) -> bool:
    if not isinstance(candidate, str) or not candidate or "\x00" in candidate or "\\" in candidate:
        return False
    if candidate.startswith("/") or re.match(r"^[A-Za-z]:", candidate):
        return False
    return ".." not in candidate.split("/")


def _match_segment(pattern: str, text: str) -> bool:
    pi = ti = 0
    star = -1
    match = 0
    while ti < len(text):
        if pi < len(pattern) and (pattern[pi] == "?" or pattern[pi] == text[ti]):
            pi += 1
            ti += 1
        elif pi < len(pattern) and pattern[pi] == "*":
            star = pi
            match = ti
            pi += 1
        elif star != -1:
            pi = star + 1
            match += 1
            ti = match
        else:
            return False
    while pi < len(pattern) and pattern[pi] == "*":
        pi += 1
    return pi == len(pattern)


def match_path_glob(pattern: str, candidate: str) -> bool:
    if not is_safe_relative_path(pattern) or not is_safe_relative_path(candidate):
        return False
    p_segs = pattern.split("/")
    c_segs = candidate.split("/")
    memo: dict[tuple[int, int], bool] = {}

    def go(pi: int, ci: int) -> bool:
        key = (pi, ci)
        if key in memo:
            return memo[key]
        if pi == len(p_segs):
            ok = ci == len(c_segs)
        elif p_segs[pi] == "**":
            ok = go(pi + 1, ci) or (ci < len(c_segs) and go(pi, ci + 1))
        elif ci < len(c_segs) and _match_segment(p_segs[pi], c_segs[ci]):
            ok = go(pi + 1, ci + 1)
        else:
            ok = False
        memo[key] = ok
        return ok

    return go(0, 0)


def _param_type_of(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    return "object"


def _collect_strings(value: Any, out: list[str]) -> None:
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, list):
        for item in value:
            _collect_strings(item, out)


def _extract_step_paths(args: Mapping[str, Any], side_effect: str) -> tuple[list[str], list[str]]:
    read_paths: list[str] = []
    write_paths: list[str] = []
    for key in sorted(args):
        val = args[key]
        if key in _WRITE_KEYS:
            _collect_strings(val, write_paths)
        elif key in _READ_KEYS:
            _collect_strings(val, read_paths)
        elif key in _NEUTRAL_PATH_KEYS:
            _collect_strings(val, read_paths if side_effect == "none" else write_paths)
    return read_paths, write_paths


def _render_binding_template(binding: Mapping[str, Any]) -> str:
    kind = binding["kind"]
    if kind == "constant":
        return json.dumps(binding["value"])
    if kind == "residual_llm":
        return "${residual_llm}"
    src = binding["source"]
    ref_path = ".".join(str(p) for p in src["path"])
    ref = f"inputs.{ref_path}" if src["producer"] is None else f"steps.{src['producer']}.{ref_path}"
    if kind == "transform":
        return f"{binding['prefix']}${{{ref}}}{binding['suffix']}"
    return f"${{{ref}}}"


def _build_command_template(tool: str, args: Sequence[Mapping[str, Any]]) -> str:
    for entry in args:
        if entry["path"] in (["cmd"], ["command"]):
            return _render_binding_template(entry["binding"])
    parts = [f"{'.'.join(str(p) for p in a['path'])}={_render_binding_template(a['binding'])}" for a in args]
    return f"{tool}({', '.join(parts)})"


def _build_runtime_command(tool: str, args: Mapping[str, Any]) -> str:
    cmd = args.get("cmd", args.get("command"))
    if isinstance(cmd, str):
        return cmd
    parts = [f"{k}={json.dumps(args[k], sort_keys=True)}" for k in sorted(args)]
    return f"{tool}({', '.join(parts)})"


def _compute_spell_digest(body: Mapping[str, Any]) -> str:
    return _sha256_hex(_canonical_json(body))


def _validate_allowed_globs(allowed_paths: Mapping[str, Sequence[str]]) -> str | None:
    for g in [*allowed_paths.get("read", ()), *allowed_paths.get("write", ())]:
        if not is_safe_relative_path(g):
            return f"unsafe path glob: {g}"
    return None


def lock_trace(
    trace: Sequence[Mapping[str, Any]],
    *,
    name: str,
    input_tree_digest: str,
    inputs: Mapping[str, Any] | None = None,
    coverage: Mapping[int, Mapping[str, Any]] | None = None,
    allowed_paths: Mapping[str, Sequence[str]] | None = None,
    expected_exit_codes: Mapping[int, int] | None = None,
) -> dict[str, Any]:
    """Lock a repeated green trace into a 0-LLM-token sealed `siso.trace-lock/1` Spell manifest."""
    if not isinstance(name, str) or not name.strip():
        return {"ok": False, "reason": "INVALID_INPUT", "detail": "spell name must be non-empty"}
    if not isinstance(input_tree_digest, str) or not _SHA256_HEX.fullmatch(input_tree_digest):
        return {"ok": False, "reason": "INVALID_INPUT", "detail": "inputTreeDigest must be a 64-char lowercase hex sha256"}

    findings: list[str] = []
    if inputs is not None:
        _scan_value_for_secrets(dict(inputs), "inputs", findings)
    for step in trace:
        _scan_value_for_secrets(step.get("args", {}), f"step[{step.get('step')}].args", findings)
        _scan_value_for_secrets(step.get("output"), f"step[{step.get('step')}].output", findings)
    if findings:
        return {
            "ok": False,
            "reason": "SECRET_DETECTED",
            "detail": f"refusing to lock tainted trace ({len(findings)} finding(s))",
            "findings": findings,
        }

    compiled = compile_trace(trace, inputs=inputs, coverage=coverage)
    if not compiled["ok"]:
        step_list = ",".join(str(s) for s in compiled["steps"])
        return {"ok": False, "reason": "COMPILE_FAILED", "detail": f"{compiled['reason']} at steps [{step_list}]"}

    live_steps = {n["step"] for n in compiled["ir"]}
    observed_read: set[str] = set()
    observed_write: set[str] = set()
    for s in trace:
        if s["step"] not in live_steps:
            continue
        reads, writes = _extract_step_paths(s.get("args", {}), s["sideEffect"])
        observed_read.update(reads)
        observed_write.update(writes)

    read_globs = sorted(allowed_paths["read"]) if (allowed_paths and "read" in allowed_paths) else sorted(observed_read)
    write_globs = sorted(allowed_paths["write"]) if (allowed_paths and "write" in allowed_paths) else sorted(observed_write)
    resolved_paths = {"read": read_globs, "write": write_globs}
    bad_glob = _validate_allowed_globs(resolved_paths)
    if bad_glob is not None:
        return {"ok": False, "reason": "PATH_VIOLATION", "detail": bad_glob}
    for r in sorted(observed_read):
        if not any(match_path_glob(g, r) for g in read_globs):
            return {"ok": False, "reason": "PATH_VIOLATION", "detail": f"read path outside allowedPaths.read: {r}"}
    for w in sorted(observed_write):
        if not any(match_path_glob(g, w) for g in write_globs):
            return {"ok": False, "reason": "PATH_VIOLATION", "detail": f"write path outside allowedPaths.write: {w}"}

    in_map = dict(inputs or {})
    input_schema = [{"name": k, "type": _param_type_of(in_map[k]), "required": True} for k in sorted(in_map)]
    exit_codes = expected_exit_codes or {}
    steps = [
        {
            "step": n["step"],
            "tool": n["tool"],
            "sideEffect": n["sideEffect"],
            "args": n["args"],
            "commandTemplate": _build_command_template(n["tool"], n["args"]),
            "expectedExitCode": int(exit_codes.get(n["step"], 0)),
        }
        for n in compiled["ir"]
    ]
    body = {
        "schema": TRACE_LOCK_SCHEMA,
        "name": name.strip(),
        "llmTokens": 0,
        "inputSchema": input_schema,
        "allowedPaths": resolved_paths,
        "steps": steps,
        "source": compiled["source"],
        "sourceSeal": compiled["seal"],
        "inputTreeDigest": input_tree_digest,
    }
    spell = {**body, "spellDigest": _compute_spell_digest(body)}
    return {"ok": True, "spell": spell}


def verify_spell(raw: Any, *, expected_input_tree_digest: str | None = None) -> dict[str, Any]:
    """Fail-closed verification of a sealed Spell manifest."""
    if not isinstance(raw, dict) or raw.get("schema") != TRACE_LOCK_SCHEMA or raw.get("llmTokens") != 0:
        return {"ok": False, "reason": "INVALID_SCHEMA", "detail": "expected siso.trace-lock/1 manifest with llmTokens=0"}
    name = raw.get("name")
    input_schema = raw.get("inputSchema")
    allowed_paths = raw.get("allowedPaths")
    steps = raw.get("steps")
    source = raw.get("source")
    source_seal = raw.get("sourceSeal")
    input_tree_digest = raw.get("inputTreeDigest")
    spell_digest = raw.get("spellDigest")

    if not isinstance(name, str) or not name.strip() or not isinstance(input_schema, list):
        return {"ok": False, "reason": "INVALID_SCHEMA", "detail": "manifest missing valid name or inputSchema"}
    if not isinstance(allowed_paths, dict) or not isinstance(allowed_paths.get("read"), list) or not isinstance(allowed_paths.get("write"), list):
        return {"ok": False, "reason": "INVALID_SCHEMA", "detail": "manifest missing valid allowedPaths"}
    if not isinstance(steps, list) or len(steps) == 0:
        return {"ok": False, "reason": "INVALID_SCHEMA", "detail": "manifest missing valid steps"}
    if not all(isinstance(v, str) for v in (source, source_seal, input_tree_digest, spell_digest)):
        return {"ok": False, "reason": "INVALID_SCHEMA", "detail": "manifest missing source or digests"}
    if not all(_SHA256_HEX.fullmatch(v) for v in (source_seal, input_tree_digest, spell_digest)):
        return {"ok": False, "reason": "INVALID_SCHEMA", "detail": "manifest digests must be 64-char lowercase hex sha256"}

    bad_glob = _validate_allowed_globs(allowed_paths)
    if bad_glob is not None:
        return {"ok": False, "reason": "INVALID_PATH_GLOB", "detail": bad_glob}
    if scan_text_for_secrets(source):
        return {"ok": False, "reason": "SECRET_DETECTED", "detail": "secret pattern found in spell source"}
    if _sha256_hex(source) != source_seal:
        return {"ok": False, "reason": "SEAL_MISMATCH", "detail": "compiled source does not match sourceSeal"}

    body = {k: v for k, v in raw.items() if k != "spellDigest"}
    if _compute_spell_digest(body) != spell_digest:
        return {"ok": False, "reason": "DIGEST_MISMATCH", "detail": "manifest spellDigest does not match canonical contents"}
    if expected_input_tree_digest is not None and input_tree_digest != expected_input_tree_digest:
        return {"ok": False, "reason": "TREE_DRIFT", "detail": f"inputTreeDigest drifted (expected {expected_input_tree_digest})"}
    return {"ok": True, "spellDigest": spell_digest}


def _read_path_value(root: Any, path: Sequence[str | int]) -> Any:
    cur = root
    for seg in path:
        if isinstance(seg, int) and isinstance(cur, list) and 0 <= seg < len(cur):
            cur = cur[seg]
        elif isinstance(seg, str) and isinstance(cur, dict) and seg in cur:
            cur = cur[seg]
        else:
            raise KeyError(f"missing binding {seg}")
    return cur


def _materialize_args(
    step_args: Sequence[Mapping[str, Any]],
    inputs: Mapping[str, Any],
    outputs: Mapping[int, Any],
) -> dict[str, Any]:
    args: dict[str, Any] = {}
    for entry in step_args:
        path = entry["path"]
        binding = entry["binding"]
        kind = binding["kind"]
        if kind == "constant":
            val = binding["value"]
        elif "source" in binding:
            src = binding["source"]
            root = inputs if src["producer"] is None else outputs.get(src["producer"])
            val = _read_path_value(root, src["path"])
            if kind == "transform":
                rendered = val if isinstance(val, str) else json.dumps(val)
                val = f"{binding['prefix']}{rendered}{binding['suffix']}"
        else:
            raise ValueError("unsupported residual_llm binding")
        target: Any = args
        for idx, key in enumerate(path):
            if idx == len(path) - 1:
                if isinstance(target, list):
                    while len(target) <= key:
                        target.append(None)
                target[key] = val
            else:
                nxt_key = path[idx + 1]
                if isinstance(target, dict):
                    if key not in target:
                        target[key] = [] if isinstance(nxt_key, int) else {}
                    target = target[key]
                else:
                    while len(target) <= key:
                        target.append([] if isinstance(nxt_key, int) else {})
                    target = target[key]
    return args


def replay_spell(
    spell: Mapping[str, Any],
    *,
    runner: Callable[[dict[str, Any]], Mapping[str, Any]],
    inputs: Mapping[str, Any] | None = None,
    current_tree_digest: str | None = None,
) -> dict[str, Any]:
    """Deterministically replay a verified 0-LLM-token Spell manifest via an injectable runner."""
    verified = verify_spell(spell, expected_input_tree_digest=current_tree_digest)
    if not verified["ok"]:
        return {"ok": False, "reason": "VERIFY_FAILED", "detail": f"{verified['reason']}: {verified['detail']}"}

    in_map = dict(inputs or {})
    for entry in spell["inputSchema"]:
        name = entry["name"]
        if name not in in_map:
            if entry["required"]:
                return {"ok": False, "reason": "INPUT_INVALID", "detail": f"missing required input: {name}"}
            continue
        actual = _param_type_of(in_map[name])
        if actual != entry["type"]:
            return {"ok": False, "reason": "INPUT_INVALID", "detail": f"input {name} expected {entry['type']}, got {actual}"}

    input_secrets: list[str] = []
    _scan_value_for_secrets(in_map, "inputs", input_secrets)
    if input_secrets:
        return {"ok": False, "reason": "SECRET_DETECTED", "detail": f"secret detected in runtime inputs ({len(input_secrets)} finding(s))"}

    outputs: dict[int, Any] = {}
    last_result: Any = None
    steps_run = 0
    for locked in spell["steps"]:
        try:
            args = _materialize_args(locked["args"], in_map, outputs)
        except Exception as exc:
            return {"ok": False, "reason": "RUNNER_ERROR", "step": locked["step"], "detail": str(exc)}
        reads, writes = _extract_step_paths(args, locked["sideEffect"])
        for r in reads:
            if not any(match_path_glob(g, r) for g in spell["allowedPaths"]["read"]):
                return {"ok": False, "reason": "PATH_ESCAPE", "step": locked["step"], "detail": f"read path escaped allowed globs: {r}"}
        for w in writes:
            if not any(match_path_glob(g, w) for g in spell["allowedPaths"]["write"]):
                return {"ok": False, "reason": "PATH_ESCAPE", "step": locked["step"], "detail": f"write path escaped allowed globs: {w}"}
        req = {
            "step": locked["step"],
            "tool": locked["tool"],
            "sideEffect": locked["sideEffect"],
            "args": args,
            "command": _build_runtime_command(locked["tool"], args),
            "expectedExitCode": locked["expectedExitCode"],
        }
        try:
            outcome = runner(req)
        except Exception as exc:
            return {"ok": False, "reason": "RUNNER_ERROR", "step": locked["step"], "detail": str(exc)}
        exit_code = outcome.get("exitCode", -1)
        if exit_code != locked["expectedExitCode"]:
            return {
                "ok": False,
                "reason": "NON_ZERO_EXIT",
                "step": locked["step"],
                "exitCode": exit_code,
                "detail": f"step {locked['step']} ({locked['tool']}) exited {exit_code}, expected {locked['expectedExitCode']}",
            }
        outputs[locked["step"]] = outcome.get("output")
        last_result = outcome.get("output")
        steps_run += 1

    return {"ok": True, "outputs": outputs, "result": last_result, "stepsRun": steps_run}
