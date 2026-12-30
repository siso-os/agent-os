"""Run only against an unpacked hooks archive, outside the checkout."""
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory

cli = Path(sys.argv[1]).resolve() / "runtime/hooks/bin/siso-hooks.mjs"


def snapshot(home):
    return {p.relative_to(home): p.read_bytes() if p.is_file() else None for p in home.rglob("*")}


def rehearse(home, case):
    env = {"HOME": str(home), "PATH": os.environ["PATH"]}

    def run(*args, ok=True, payload=""):
        result = subprocess.run(args, cwd=home, env=env, input=payload, text=True, capture_output=True)
        print(*args, result.stdout, result.stderr, flush=True)
        assert (result.returncode == 0) == ok
        return result.stdout + result.stderr

    def hooks(action, *args, ok=True):
        return run("node", cli, action, *args, ok=ok)

    client = case in ("clean", "owner")
    if case == "owner":
        base = home / ".claude"
        (base / "hooks").mkdir(parents=True)
        (base / "hooks/local.sh").write_bytes(b"echo local\n")
        (base / "settings.json").write_bytes(
            b'{"hooks":{"PreToolUse":[{"hooks":[{"type":"command","command":"echo local"}]}]}}\r\n')
        for i in range(100):
            skill = base / "skills" / str(i)
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text(f"local {i}\n")
    before = snapshot(home)
    if client:
        assert "would" in hooks("install", "--client")
        assert snapshot(home) == before
        output = hooks("install", "--client", "--apply")
        undo = next(line.removeprefix("Undo: ") for line in output.splitlines() if line.startswith("Undo: "))
        root = home / ".siso-client-hooks"
        settings = root / "settings.json"
        assert snapshot(home / ".claude") == {Path(*p.parts[1:]): v for p, v in before.items() if len(p.parts) > 1}
        assert {p.parts[0] for p in snapshot(home).keys() - before.keys()} == {root.name}
        installed = snapshot(home)
        hooks("install", "--client", "--apply", ok=False)
        assert snapshot(home) == installed
        hooks("doctor", "--client")
        env["SISO_MODEL_RULE_TOOLS"] = str(home / "absent")
        assert "route.py" in hooks("doctor", "--client", ok=False)
        del env["SISO_MODEL_RULE_TOOLS"]
    else:
        hooks("install", "--profile", "all")
        settings = home / ".claude/settings.json"
        root = next((home / ".siso/agent-hooks").iterdir())
        if case == "missing":
            (root / "fleet/tools/control_plane/route.py").unlink(missing_ok=True)
            assert "route.py" in hooks("doctor", "--profile", "all", ok=False)
            return
        hooks("doctor", "--profile", "all")
    groups = json.loads(settings.read_text())["hooks"]["PreToolUse"]
    command = next(g["hooks"][0]["command"] for g in groups if "Agent" in g.get("matcher", "")
                   and "model-guard" in g["hooks"][0]["command"])
    assert str(root) in shlex.split(command)[-1]
    for model in ("claude-opus-5-6", "unknown-example-model"):
        answer = run("sh", "-c", command, payload=json.dumps({"tool_name": "Agent", "tool_input": {"model": model}}))
        if model.startswith("claude"):
            assert not answer.strip(), answer
            print("Allowed", model)
        else:
            decision = json.loads(answer)["hookSpecificOutput"]
            assert decision["permissionDecision"] == "deny" and model in decision["permissionDecisionReason"]
            print("Refused", model)
    if client:
        extra = root / "owner.txt"
        extra.write_text("keep")
        run(*shlex.split(undo), ok=False)
        assert extra.read_text() == "keep"
        extra.unlink()
        run(*shlex.split(undo))
        assert snapshot(home) == before
        print("Undo restored the entire home byte for byte", case)


for scenario in sys.argv[2:] or ["missing", "rule", "clean", "owner"]:
    with TemporaryDirectory(prefix="hooks test '") as directory:
        rehearse(Path(directory).resolve(), scenario)
