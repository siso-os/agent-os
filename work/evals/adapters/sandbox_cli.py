#!/usr/bin/env python3
"""Run one model CLI in a bubblewrap sandbox that can reach only its model endpoint.

Use it as `cli_backend.py --bin sandbox_cli.py`. An agent under test runs as the same user as the
grader, so a private HOME alone does not stop it reading hidden tests or fetching a later fix.
Here it sees /usr, its own checkout, home and tmp, and one relayed socket to ANTHROPIC_BASE_URL.
Both arms get the same paths and tools. Only `ours` also sees its mounted hooks and their variables.
Linux only; needs bwrap. Python 3.12+ standard library.
"""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from urllib.parse import urlsplit

KEEP = ("LANG", "LC_ALL", "TZ", "GIT_CONFIG_NOSYSTEM", "GIT_TERMINAL_PROMPT", "PYTHONDONTWRITEBYTECODE",
        "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN")
OURS = ("SISO_AGENT_OS_MOUNT", "SISO_HOOKS_MANIFEST", "SISO_AGENT_INSTRUCTIONS")
ETC = ("ssl", "ca-certificates", "passwd", "group", "nsswitch.conf", "localtime", "ld.so.cache")


def pump(src: socket.socket, dst: socket.socket) -> None:
    try:
        while data := src.recv(65536):
            dst.sendall(data)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def relay(listener: socket.socket, connect) -> None:
    def serve(client: socket.socket) -> None:
        with client:
            try:
                upstream = connect()
            except OSError:
                return
            with upstream:
                back = threading.Thread(target=pump, args=(upstream, client), daemon=True)
                back.start()
                pump(client, upstream)
                back.join()

    while True:
        try:
            client, _ = listener.accept()
        except OSError:
            return
        threading.Thread(target=serve, args=(client,), daemon=True).start()


def unix_client(path: str) -> socket.socket:
    sock = socket.socket(socket.AF_UNIX)
    sock.connect(path)
    return sock


def endpoint() -> tuple[str, int]:
    url = urlsplit(os.environ.get("ANTHROPIC_BASE_URL", ""))
    if url.scheme != "http" or url.hostname != "127.0.0.1" or not url.port:
        raise SystemExit("sandbox_cli: ANTHROPIC_BASE_URL must be a local http://127.0.0.1:PORT gateway")
    return url.hostname, url.port


def inside(argv: list[str]) -> int:
    listener = socket.create_server(endpoint())
    threading.Thread(target=relay, args=(listener, lambda: unix_client("/run/model/s")), daemon=True).start()
    return subprocess.run(argv).returncode


def command(base: Path, arm: str, cli: str, sockets: str, argv: list[str]) -> list[str]:
    cmd = ["bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--clearenv",
           "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
           "--symlink", "usr/lib", "/lib64", "--symlink", "usr/bin", "/sbin",
           "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/run",
           "--ro-bind", sockets, "/run/model", "--ro-bind", cli, "/opt/bin/" + Path(cli).name,
           "--ro-bind", str(Path(__file__).resolve()), "/opt/relay.py", "--bind", str(base), "/work"]
    for name in ETC:
        cmd += ["--ro-bind-try", f"/etc/{name}", f"/etc/{name}"]
    env = {k: os.environ[k] for k in KEEP if k in os.environ}
    env |= {"PATH": "/opt/bin:/usr/bin", "HOME": "/work/home", "TMPDIR": "/work/tmp",
            "GIT_CONFIG_GLOBAL": "/work/home/.gitconfig"}
    if arm == "ours":
        # Hook commands hold absolute host paths, so the same tree is also visible at its own path.
        cmd += ["--bind", str(base), str(base)]
        env |= {k: os.environ[k] for k in OURS if k in os.environ}
    for key, value in env.items():
        cmd += ["--setenv", key, value]
    return [*cmd, "--chdir", "/work/repo", "/usr/bin/python3", "-I", "/opt/relay.py", "--inside",
            "/opt/bin/" + Path(cli).name, *argv]


def main(argv: list[str]) -> int:
    if argv[:1] == ["--inside"]:
        return inside(argv[1:])
    arm = os.environ.get("SISO_EVAL_ARM", "")
    home, base = Path(os.environ["HOME"]).resolve(), Path.cwd().resolve().parent
    if arm not in ("ours", "stock") or home != base / "home" or not (base / "repo").is_dir():
        raise SystemExit("sandbox_cli: run this through arm_adapter.py")
    found = shutil.which("claude")
    if not found:
        raise SystemExit("sandbox_cli: claude is not on PATH")
    address = endpoint()
    with tempfile.TemporaryDirectory(prefix="model-") as sockets:
        listener = socket.socket(socket.AF_UNIX)
        listener.bind(sockets + "/s")
        listener.listen(64)
        threading.Thread(target=relay, args=(listener, lambda: socket.create_connection(address)), daemon=True).start()
        try:
            return subprocess.run(command(base, arm, os.path.realpath(found), sockets, argv)).returncode
        finally:
            listener.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
