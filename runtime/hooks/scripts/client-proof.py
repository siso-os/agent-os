"""Run only against an unpacked hooks archive, outside the checkout."""
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import statistics
import time
from tempfile import TemporaryDirectory

cli = Path(sys.argv[1]).resolve() / "runtime/hooks/bin/siso-hooks.mjs"


def snapshot(home):
    return {p.relative_to(home): p.read_bytes() if p.is_file() else None for p in home.rglob("*")}


def prove(command, home, env, name, codex, benchmark=False):
    with TemporaryDirectory() as workspace:
        cwd = Path(workspace)
        log = cwd / "events.jsonl"
        def invoke(payload, deny=False):
            started = time.perf_counter()
            result = subprocess.run(["sh", "-c", command], cwd=cwd, env=env, text=True, capture_output=True,
                                    input=json.dumps({"cwd": workspace, **payload}), check=True)
            elapsed = (time.perf_counter() - started) * 1000
            assert not result.stderr, result.stderr
            if deny:
                out = json.loads(result.stdout)
                if name == "verify-stop":
                    assert out["decision"] == "block"
                else:
                    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
            else:
                assert not result.stdout.strip(), result.stdout
            return elapsed

        if name == "model-guard":
            tool = "mcp__t3-code__delegate_task" if codex else "Agent"
            invoke({"tool_name": tool, "tool_input": {"model": "unknown-example-model"}}, True)
            allowed = {"tool_name": tool, "tool_input": {"model": "claude-sonnet-5-6"}}
        elif name == "safety-guard":
            def shell(cmd):
                return {"tool_name": "exec_command" if codex else "Bash", "tool_input": {"cmd" if codex else "command": cmd}}
            invoke(shell("rm -rf /"), True)
            subprocess.run(["git", "init", "-q"], cwd=cwd, env=env, check=True)
            (cwd / ".env").write_text("example")
            subprocess.run(["git", "add", ".env"], cwd=cwd, env=env, check=True)
            invoke(shell("git commit -m update"), True)
            subprocess.run(["git", "rm", "-q", "--cached", ".env"], cwd=cwd, env=env, check=True)
            (cwd / "sample.ini").write_text("api_key=example")
            subprocess.run(["git", "add", "sample.ini"], cwd=cwd, env=env, check=True)
            env = {**env, "SISO_GITLEAKS": str(cwd / "unavailable")}
            invoke(shell("git commit -m update"), True)
            allowed = shell("git status")
        else:
            allowed = {"transcript_path": str(log), "last_assistant_message": "Done"}
            events = ([{"payload":{"type":"custom_tool_call","name":"apply_patch","input":"sample"}}] if codex else
                      [{"message":{"content":[{"type":"tool_use","name":"Edit","input":{"file_path":"sample.js"}}]}}])
            log.write_text(json.dumps(events[0]) + "\n")
            invoke(allowed, True)
            if codex:
                events.extend([{"payload":{"type":"function_call","name":"exec_command","call_id":"check",
                                           "arguments":json.dumps({"cmd":"npm test"})}},
                               {"payload":{"type":"function_call_output","call_id":"check","output":"Process exited with code 0"}}])
            else:
                events.extend([{"message":{"content":[{"type":"tool_use","name":"Bash","id":"check","input":{"command":"npm test"}}]}},
                               {"message":{"content":[{"type":"tool_result","tool_use_id":"check","content":"passed"}]}}])
            log.write_text("".join(json.dumps(event) + "\n" for event in events))
        invoke(allowed)
        print(name, "refusal and allowance passed", "Codex" if codex else "Claude")
        if benchmark:
            samples = [invoke(allowed) for _ in range(21)]
            print(f"{name} median {statistics.median(samples):.1f} ms over 21 calls, including shell and Node startup", flush=True)


def rehearse(home, case):
    env = {"HOME": str(home), "PATH": os.environ["PATH"]}

    def run(*args, ok=True, payload=""):
        result = subprocess.run(args, cwd=home, env=env, input=payload, text=True, capture_output=True)
        print(*args, result.stdout, result.stderr, flush=True)
        assert (result.returncode == 0) == ok
        return result.stdout + result.stderr

    def hooks(action, *args, ok=True):
        return run("node", cli, action, *args, ok=ok)

    client = case in ("clean", "owner", "changed")
    logins = [home / "login one", home / "login two", home / "active"]
    args = ["--client"]
    if case in ("owner", "changed"):
        for login in logins:
            login.mkdir()
            (login / "settings.json").write_text('{"theme":"local","hooks":{"Stop":[]}}\n')
        env["CLAUDE_CONFIG_DIR"] = str(logins[-1])
        for login in logins[:2]:
            args.extend(["--claude-dir", str(login)])
        (home / ".codex").mkdir()
        (home / ".codex/hooks.json").write_text('{"hooks":{"Stop":[]}}')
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
        preview = hooks("install", *args)
        assert "would" in preview and snapshot(home) == before
        output = hooks("install", *args, "--apply")
        undo = next(line.removeprefix("Undo: ") for line in output.splitlines() if line.startswith("Undo: "))
        root = home / ".siso-client-hooks"
        targets = [home / ".claude/settings.json", home / ".codex/hooks.json"]
        if case != "clean":
            targets.extend(login / "settings.json" for login in logins)
        for target in targets:
            assert str(target) in preview and target.exists()
            old = json.loads(before.get(target.relative_to(home), b"{}"))
            current = json.loads(target.read_bytes())
            for key, value in old.items():
                if key == "hooks":
                    for event, groups in value.items():
                        assert current[key][event][:len(groups)] == groups
                else:
                    assert current[key] == value
        for path, data in before.items():
            if data is not None and home / path not in targets:
                assert (home / path).read_bytes() == data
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
    if not client:
        groups = json.loads(settings.read_text())["hooks"]["PreToolUse"]
        command = next(g["hooks"][0]["command"] for g in groups if "Agent" in g.get("matcher", "")
                       and "model-guard" in g["hooks"][0]["command"])
        assert str(root) in shlex.split(command)[-1]
        prove(command, home, env, "model-guard", False)
        return
    if client:
        for target in targets:
            codex = target.name == "hooks.json"
            host = "CODEX_HOME" if codex else "CLAUDE_CONFIG_DIR"
            seen = []
            for event, groups in json.loads(target.read_bytes())["hooks"].items():
                for group in groups:
                    for hook in group["hooks"]:
                        command = hook["command"]
                        if str(root.name) not in command:
                            continue
                        name = next(n for n in ("model-guard", "safety-guard", "verify-stop") if n in command)
                        assert event == ("Stop" if name == "verify-stop" else "PreToolUse")
                        seen.append(name)
                        prove(command, home, {**env, host: str(target.parent)}, name, codex,
                              benchmark=target == targets[0] and case == "clean")
            assert sorted(seen) == ["model-guard", "safety-guard", "verify-stop"]
        if case == "changed":
            for target in targets:
                data = json.loads(target.read_bytes())
                data["later"] = True
                data["hooks"]["PreToolUse"].append({"hooks": [{"type":"command", "command":"echo later"}]})
                target.write_text(json.dumps(data))
        extra = root / "owner.txt"
        extra.write_text("keep")
        run(*shlex.split(undo), ok=False)
        assert extra.read_text() == "keep"
        extra.unlink()
        run(*shlex.split(undo))
        if case == "changed":
            for target in targets:
                old = json.loads(before[target.relative_to(home)])
                old["later"] = True
                old["hooks"].setdefault("PreToolUse", []).append({"hooks": [{"type":"command", "command":"echo later"}]})
                assert json.loads(target.read_bytes()) == old
            assert not root.exists()
            print("Undo preserved subsequent edits")
            return
        assert snapshot(home) == before
        print("Undo restored the entire home byte for byte", case)


for scenario in sys.argv[2:] or ["missing", "rule", "clean", "owner", "changed"]:
    with TemporaryDirectory(prefix="hooks test '") as directory:
        rehearse(Path(directory).resolve(), scenario)
