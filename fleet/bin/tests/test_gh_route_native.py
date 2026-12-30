#!/usr/bin/env python3
"""Routing, guard, token, fallback and signal tests for native/siso_gh_route.c, the App-token router in front of `gh`."""
from __future__ import annotations

import json
import os
import pty
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

NATIVE_SRC = Path(__file__).resolve().parents[2] / "native" / "siso_gh_route.c"

# What each call is paid from, with Acme (minus its runners) and other-org routed.
CLASSIFIED = [
    # Routed reads -> app
    (["pr", "view", "5", "-R", "acme/site"], "app"),
    (["pr", "checks", "5", "--repo=Acme/site"], "app"),
    (["pr", "diff", "5", "-Racme/site"], "app"),
    (["pr", "list", "-R", "acme/site"], "app"),
    (["run", "list", "-R", "acme/site", "-w", "fast checks"], "app"),
    (["run", "view", "123", "-R", "acme/site"], "app"),
    (["workflow", "list", "-R", "acme/site"], "app"),
    (["workflow", "view", "ci.yml", "-R", "acme/site"], "app"),
    (["issue", "view", "1", "-R", "other-org/x"], "app"),
    (["issue", "list", "-R", "other-org/x"], "app"),
    (["pr", "view", "https://github.com/acme/site/pull/5"], "app"),
    (["api", "repos/acme/site/pulls"], "app"),
    (["api", "/repos/ACME/site/commits/x/check-runs", "--jq", ".a"], "app"),
    (["api", "repos/acme/site/actions/runs?per_page=5"], "app"),
    (["api", "repos/acme/site/branches"], "app"),
    (["api", "repos/acme/site/branches/main"], "app"),
    (["api", "repos/acme/site/check-runs/1"], "app"),
    (["api", "repos/acme/site/check-suites/1"], "app"),
    (["api", "repos/acme/site/commits"], "app"),
    (["api", "repos/acme/site/compare/a...b"], "app"),
    (["api", "repos/acme/site/contents/README.md"], "app"),
    (["api", "repos/acme/site/git/refs"], "app"),
    (["api", "repos/acme/site/issues"], "app"),
    (["api", "repos/acme/site/statuses/abc"], "app"),
    (["api", "-X", "GET", "repos/acme/site/pulls", "-f", "state=open"], "app"),
    (["api", "--method=get", "repos/acme/site/pulls", "-F", "page=2"], "app"),
    (["search", "issues", "--repo", "acme/site", "--repo", "acme/shop,acme/api", "mutation"], "app"),
    # Writes & packed flags -> login
    (["pr", "merge", "5", "-R", "acme/site"], "login"),
    (["pr", "create", "-R", "acme/site"], "login"),
    (["run", "rerun", "5", "-R", "acme/site"], "login"),
    (["auth", "status"], "login"),
    (["api", "repos/acme/site/issues", "-f", "title=x"], "login"),
    (["api", "repos/acme/site/issues", "-ftitle=x"], "login"),
    (["api", "repos/acme/site/issues", "--input", "x.json"], "login"),
    (["api", "-X", "DELETE", "repos/acme/site/git/refs/x"], "login"),
    (["api", "-XPATCH", "repos/acme/site/pulls/5"], "login"),
    (["api", "--method", "PUT", "repos/acme/site/contents/a"], "login"),
    (["api", "repos/acme/site/pulls/5", "-iXPOST"], "login"),
    (["api", "repos/acme/site/issues", "-if", "title=x"], "login"),
    (["api", "graphql", "-f", 'query=mutation{a(owner:"acme"){id}}'], "login"),
    # Viewer-dependent / disallowed REST endpoints -> login
    (["pr", "list", "-R", "acme/site", "--author", "@me"], "login"),
    (["pr", "list", "-R", "acme/site", "--search", "review-requested:@me"], "login"),
    (["pr", "status", "-R", "acme/site"], "login"),
    (["issue", "status", "-R", "acme/site"], "login"),
    (["api", "repos/acme/site"], "login"),
    (["api", "repos/acme/site?x=/pulls/"], "login"),
    (["api", "repos/acme/site/releases?x=/pulls/"], "login"),
    (["api", "repos/acme/pulls"], "login"),
    (["api", "repos/acme/site/actions"], "login"),
    (["pr", "view", "5", "-R", "acme/site", "--json", "number,latestReviews"], "login"),
    (["api", "repos/acme/site/pulls/5/reviews"], "login"),
    (["api", "repos/acme/site/actions/runs/5/pending_deployments"], "login"),
    (["release", "list", "-R", "acme/site"], "login"),
    (["api", "repos/acme/site/releases"], "login"),
    (["api", "users/acme/repos"], "login"),
    (["api", "orgs/acme/repos"], "login"),
    # Multi-owner / unrouted owner / none -> login
    (["pr", "view", "5"], "login"),
    (["pr", "checks", "acme/branch"], "login"),
    (["pr", "view", "5", "-R", "elsewhere/site"], "login"),
    (["pr", "view", "https://github.com/other-org/x/pull/5", "-R", "acme/site"], "login"),
    (["pr", "view", "5", "-R", "acme/site", "-cR", "elsewhere/x"], "login"),
    (["search", "prs", "--repo", "acme/site", "--repo", "elsewhere/x"], "login"),
    (["search", "prs", "--repo", "acme/site,elsewhere/x"], "login"),
    (["search", "prs", "repo:elsewhere/x", "--repo", "acme/site"], "login"),
    (["search", "prs", "--owner", "elsewhere", "--repo", "acme/site"], "login"),
    (["search", "issues", "https://github.com/acme/site"], "login"),
    # Web / watch / stdin / hostname / skip-glob -> login
    (["pr", "view", "5", "-R", "acme/site", "--web"], "login"),
    (["pr", "view", "5", "-R", "acme/site", "-w"], "login"),
    (["pr", "checks", "5", "-R", "acme/site", "--watch"], "login"),
    (["pr", "checks", "5", "-R", "acme/site", "--watch=true"], "login"),
    (["pr", "view", "5", "-R", "acme/site", "-cw"], "login"),
    (["api", "-X", "GET", "repos/acme/site/pulls", "-F", "q=@-"], "login"),
    (["api", "-X", "GET", "repos/acme/site/pulls", "-F", "q=@/dev/stdin"], "login"),
    (["api", "repos/acme/site/pulls", "--hostname", "ghe.example"], "login"),
    (["api", "repos/acme/site/actions/runners"], "login"),
]


def _write_exec(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)
    return path


def _base_env(work: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        "PATH": f"{work / 'real'}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "HOME": str(work),
        "XDG_CONFIG_HOME": str(work / ".config"),
        "XDG_CACHE_HOME": str(work / ".cache"),
        "XDG_STATE_HOME": str(work / ".local" / "state"),
        "TMPDIR": str(work),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "fixture",
        "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
        "GIT_COMMITTER_NAME": "fixture",
        "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
    }
    if extra:
        env.update(extra)
    return env


def _read_counters(work: Path) -> str:
    state_dir = work / ".local" / "state" / "siso-gh-route"
    if not state_dir.exists():
        return ""
    return "".join(
        p.read_text(encoding="utf-8")
        for p in sorted(state_dir.iterdir())
        if p.is_file()
    )


class GhRouteNative(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cc = shutil.which("cc") or shutil.which("clang") or shutil.which("gcc")
        assert cc, "C compiler is required for native tests"
        cls._bin = tempfile.TemporaryDirectory()
        cls.native = Path(cls._bin.name) / "siso-gh-route"
        proc = subprocess.run(
            [cc, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", "-Wpedantic", "-o", str(cls.native), str(NATIVE_SRC)],
            capture_output=True, text=True, check=False,
        )
        assert proc.returncode == 0, f"Strict C11 compile failed:\n{proc.stderr}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls._bin.cleanup()

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name).resolve()

    def run_native(self, args: list[str], env: dict[str, str], argv0: str | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run([argv0 or str(self.native), *args], executable=str(self.native), env=env,
                              capture_output=True, text=True, check=False, timeout=20)

    def test_selftest(self) -> None:
        r = self.run_native(["--siso-native-selftest"], _base_env(self.work))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.startswith("siso-gh-route-native ok ("), r.stdout)

    def test_version_adds_a_line_and_never_replaces_the_real_gh_version(self) -> None:
        _write_exec(self.work / "real" / "gh", '#!/bin/sh\necho "gh version 9.9.9: $*"\n')
        own = self.run_native(["--version"], _base_env(self.work))
        self.assertEqual(own.returncode, 0, own.stderr)
        first, second = own.stdout.splitlines()
        self.assertEqual(first, "gh version 9.9.9: --version")
        self.assertRegex(second, r"^siso-gh-route \d+ \(os=\w+ arch=\w+\)$")
        as_gh = self.run_native(["--version"], _base_env(self.work), argv0="gh")
        self.assertEqual(as_gh.stdout, "gh version 9.9.9: --version\n")
        (self.work / "empty").mkdir()
        alone = self.run_native(["--version"], _base_env(self.work, {"PATH": str(self.work / "empty")}))
        self.assertEqual((alone.returncode, alone.stdout), (0, second + "\n"))

    def test_route_classification(self) -> None:
        _write_exec(self.work / "real" / "gh", '#!/bin/sh\necho "${GH_TOKEN:-login}: $*"\n')
        _write_exec(self.work / "app", '#!/bin/sh\nGH_TOKEN=app exec "$@"\n')
        routes = self.work / ".config" / "siso-stack" / "gh-routes"
        routes.parent.mkdir(parents=True)
        routes.write_text("# owners\nAcme !*/actions/runners* ~/app\nother-org ~/app\n", encoding="utf-8")
        explain = _base_env(self.work, {"SISO_GH_ROUTE": "explain"})
        with ThreadPoolExecutor(4) as pool:
            ran = list(pool.map(lambda case: self.run_native(case[0], explain), CLASSIFIED))
        for (args, expected), r in zip(CLASSIFIED, ran):
            with self.subTest(args=args):
                self.assertEqual((r.returncode, r.stdout.strip()), (0, expected), r.stderr)
        for args, expected in (CLASSIFIED[0], (["pr", "merge", "5", "-R", "acme/site"], "login")):
            r = self.run_native(args, _base_env(self.work))
            self.assertEqual(r.stdout, f"{expected}: {' '.join(args)}\n")

    def test_without_a_routes_file_every_call_is_the_callers_own(self) -> None:
        _write_exec(self.work / "real" / "gh", '#!/bin/sh\necho "${GH_TOKEN:-login}: $*"\n')
        r = self.run_native(["pr", "view", "5", "-R", "acme/site"], _base_env(self.work))
        self.assertEqual((r.returncode, r.stdout), (0, "login: pr view 5 -R acme/site\n"))

    def test_exec_guard(self) -> None:
        deny_cmds = [
            # git push
            "git push",
            "git push origin",
            "git push origin HEAD",
            "git push origin @",
            "git push origin :",
            "git push origin HEAD:",
            "git push origin refs/heads/*:refs/heads/*",
            "git push origin main",
            "git push origin +main",
            "git push origin origin/main",
            "git push origin refs/heads/master",
            "git push origin HEAD:main",
            "git push origin HEAD:refs/heads/main",
            "git push origin feature:master",
            "git push origin feature other:main",
            "git push origin :master",
            "git push --delete origin main",
            "git push origin -d master",
            "git push --mirror origin",
            "git push --all origin",
            "git push --branches origin",
            "git push --force origin topic",
            "git push origin -f topic",
            "git push -uf origin topic",
            "git push origin +HEAD:topic",
            "git push origin --force-with-lease topic",
            "git push --force-with-lease=refs/heads/topic:abc origin topic",
            "/usr/bin/git -C checkout -c color.ui=false push origin main",
            # gh api writes
            "gh api repos/{owner}/{repo}/contents/path -X PUT",
            "gh api repos/{owner}/{repo}/contents/file -f branch=main",
            "gh api repos/{owner}/{repo}/contents/file -F branch=master",
            "gh api repos/{owner}/{repo}/contents/file --field=message=test",
            "gh api repos/{owner}/{repo}/contents/a --raw-field branch=refs/heads/main",
            "gh api repos/{owner}/{repo}/contents/file --input -",
            "gh api repos/{owner}/{repo}/contents/file --input=data.json -f branch=topic",
            "gh api repos/{owner}/{repo}/contents/file -Fbranch=@data",
            "gh api repos/{owner}/{repo}/contents/file -f branch=topic -f branch=main",
            "gh api repos/{owner}/{repo}/contents/file -f BRANCH=topic",
            "gh api repos/{owner}/{repo}/git/refs/heads/main -XDELETE",
            "gh api repos/{owner}/{repo}/git/refs/heads/master --method PATCH",
            "gh api repos/{owner}/{repo}/git/refs/heads/main -fsha=abc",
            "gh api repos/{owner}/{repo}/git/refs/heads/%6dain?x=1 --method=DELETE",
            "gh api repos/{owner}/{repo}/git/refs -f ref=refs/heads/main",
            "gh api repos/{owner}/{repo}/git/refs/heads/{branch} -X PATCH",
            "gh api repos/{owner}/{repo}/branches/:branch/protection -X DELETE",
            "gh api repos/{owner}/{repo}/merges -f base=master",
            "gh api repos/{owner}/{repo}/merges -Fhead=topic",
            "gh api repos/{owner}/{repo}/merges --raw-field=base=main",
            "gh api repos/{owner}/{repo}/branches/main/protection -X PUT",
            "gh api repos/{owner}/{repo}/branches/master/protection/enforce_admins --method=POST",
            "gh api repos/{owner}/{repo}/pulls/123/merge -X PUT",
            "gh api repos/{owner}/{repo}/pulls/123/merge/ --input -",
            "/usr/bin/gh api -X PATCH -H Accept:json /repos/a/b/git/refs/heads/main",
            "gh api repos/a/b/contents/../pulls/1/merge -X PUT",
            "gh api repos/a/b/git/refs/heads/topic/../main -X DELETE",
            # privileged CLI & wrappers
            "gh pr merge 42",
            "gh -R a/b pr merge",
            "gh pr --repo=a/b merge 42",
            "gh repo delete a/b",
            "gh release create v1",
            "gh release delete v1",
            "sh -c gh",
            "env git push origin main",
        ]
        allow_cmds = [
            "git push origin feat/my-branch",
            "git push -u origin topic",
            "git push origin HEAD:refs/heads/topic",
            "git push origin one two:three",
            "git push origin main:topic",
            "git push origin feature/mainland",
            "git -C checkout fetch origin main",
            "gh api repos/{owner}/{repo}/contents/file",
            "gh api repos/{owner}/{repo}/pulls/123/merge -X GET",
            "gh api repos/{owner}/{repo}/contents/file -f ref=main --method GET",
            "gh api repos/{owner}/{repo}/branches/main/protection --jq .enabled",
            "gh api repos/{owner}/{repo}/git/refs/heads/main --paginate",
            "gh api repos/{owner}/{repo}/contents/file -XPUT -f branch=feat/example",
            "gh api repos/{owner}/{repo}/merges -f base=topic -f head=main",
            "gh api repos/{owner}/{repo}/git/refs/heads/topic -X PATCH",
            "gh api repos/{owner}/{repo}/issues/2/comments -f body=main",
            "gh pr view 42",
            "gh -R a/b pr list",
            "gh issue list",
            "gh pr create --base main",
            "gh pr edit 2 --title merge",
            "gh pr comment 2 --body main",
            "gh release list",
            "gh pr --help",
            "git fetch",
        ]

        env = _base_env(self.work)

        def guard(cmd: str) -> subprocess.CompletedProcess[str]:
            return self.run_native(["--siso-native-selftest", "--guard", *cmd.split(" ")], env)

        with ThreadPoolExecutor(4) as pool:
            denied, allowed = list(pool.map(guard, deny_cmds)), list(pool.map(guard, allow_cmds))
        for cmd, r in zip(deny_cmds, denied):
            with self.subTest(deny=cmd):
                self.assertEqual(r.returncode, 2, r.stdout)
                self.assertIn("exec blocked by GitHub App guard:", r.stderr)
        for cmd, r in zip(allow_cmds, allowed):
            with self.subTest(allow=cmd):
                self.assertEqual((r.returncode, r.stdout.strip()), (0, "allow"), r.stderr)

    def test_token_cache_fast_path_zero_node_and_no_leak(self) -> None:
        """Fresh cached token bypasses Node.js completely, sets GH_TOKEN, never leaks it."""
        tmp_path, native_bin = self.work, self.native
        canary = "ghs_canary_fixture_token_never_leak_001"
        token_seen_file = tmp_path / "seen_token.txt"
        _write_exec(
            tmp_path / "real" / "gh",
            f'#!/bin/sh\nprintf "%s" "${{GH_TOKEN:-}}" > "{token_seen_file}"\necho "ok-from-gh: $*"\n',
        )
        # Poison `node` binary on PATH: if C11 tries to spawn node on a fresh cache, test FAILS!
        poison_dir = tmp_path / "poison"
        _write_exec(poison_dir / "node", "#!/bin/sh\necho POISON_NODE_CALLED >&2\nexit 99\n")

        policy_dir = tmp_path / ".config" / "siso-stack" / "policy.d"
        policy_dir.mkdir(parents=True, exist_ok=True)
        state_dir = tmp_path / ".local" / "state" / "siso-stack" / "acme"
        state_dir.mkdir(parents=True, exist_ok=True)
        key_path = tmp_path / "fake.pem"
        key_path.write_text("unused-when-cached", encoding="utf-8")

        (policy_dir / "acme.json").write_text(
            json.dumps(
                {
                    "house": "acme",
                    "githubApp": {
                        "clientId": "IvFixtureClient",
                        "installationId": 42,
                        "privateKeyPath": str(key_path),
                    },
                }
            ),
            encoding="utf-8",
        )
        (state_dir / "gh-app-token.json").write_text(
            json.dumps(
                {
                    "identity": "https://api.github.com|IvFixtureClient|42",
                    "token": canary,
                    "expiresAtMs": int((time.time() + 3600) * 1000),
                }
            ),
            encoding="utf-8",
        )
        routes = tmp_path / ".config" / "siso-stack" / "gh-routes"
        routes.write_text(f"acme node /opt/siso/siso-gh-app.mjs --house acme exec\n", encoding="utf-8")

        env = _base_env(
            tmp_path,
            {"PATH": f"{poison_dir}:{tmp_path / 'real'}:/usr/bin:/bin"},
        )
        r = subprocess.run(
            [str(native_bin), "api", "repos/acme/site/pulls"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert r.returncode == 0, r.stderr
        assert r.stdout == "ok-from-gh: api repos/acme/site/pulls\n"
        assert r.stderr == ""
        assert "POISON_NODE_CALLED" not in r.stderr
        assert token_seen_file.read_text(encoding="utf-8") == canary
        assert canary not in r.stdout
        assert canary not in r.stderr
        assert _read_counters(tmp_path) == "a"
        assert canary not in _read_counters(tmp_path)

    def test_fallback_on_http_errors_and_304_preservation(self) -> None:
        """401/403/404/429/rate-limit/not-accessible/resolve-error fall back cleanly without GH_TOKEN; 304 stays app."""
        tmp_path, native_bin = self.work, self.native
        canary = "ghs_secret_fallback_canary_999"
        policy = tmp_path / "policy.json"
        cache = tmp_path / "tok.json"
        policy.write_text(
            json.dumps(
                {
                    "house": "acme",
                    "githubApp": {
                        "appId": 12345,
                        "installationId": 67890,
                        "privateKeyPath": str(tmp_path / "unused.pem"),
                        "tokenCachePath": str(cache),
                    },
                }
            ),
            encoding="utf-8",
        )
        cache.write_text(
            json.dumps(
                {
                    "identity": "https://api.github.com|12345|67890",
                    "token": canary,
                    "expiresAtMs": int((time.time() + 3600) * 1000),
                }
            ),
            encoding="utf-8",
        )
        routes = tmp_path / ".config" / "siso-stack" / "gh-routes"
        routes.parent.mkdir(parents=True, exist_ok=True)
        routes.write_text(f"acme siso-gh-app --config {policy} exec\n", encoding="utf-8")

        fallback_errs = [
            "gh: Bad credentials (HTTP 401)",
            "gh: Forbidden (HTTP 403)",
            "gh: Not Found (HTTP 404)",
            "gh: Too Many Requests (HTTP 429)",
            "GraphQL: Resource not accessible by integration",
            "GraphQL: Could not resolve to a Repository",
            "GraphQL: Could not resolve to an Issue",
            "API rate limit exceeded",
        ]
        for idx, err_msg in enumerate(fallback_errs):
            work = tmp_path / f"case_{idx}"
            _write_exec(
                work / "real" / "gh",
                (
                    "#!/bin/sh\n"
                    'if [ -n "${GH_TOKEN:-}" ]; then\n'
                    '  echo "{}"\n'
                    f'  echo "{err_msg}" >&2\n'
                    "  exit 1\n"
                    "fi\n"
                    'echo "login-ok:$*"\n'
                ),
            )
            env = _base_env(work, {"SISO_GH_ROUTES": str(routes)})
            r = subprocess.run(
                [str(native_bin), "api", "repos/acme/site/pulls"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            assert r.returncode == 0, f"case {err_msg}: {r.stderr}"
            assert r.stdout == "login-ok:api repos/acme/site/pulls\n"
            assert r.stderr == ""
            assert canary not in r.stdout and canary not in r.stderr
            assert _read_counters(work) == "f"

        # HTTP 304 must NOT trigger fallback
        work304 = tmp_path / "case_304"
        _write_exec(
            work304 / "real" / "gh",
            '#!/bin/sh\n[ -n "${GH_TOKEN:-}" ] || echo "WRONG_FALLBACK"\necho "gh: HTTP 304" >&2\nexit 1\n',
        )
        env304 = _base_env(work304, {"SISO_GH_ROUTES": str(routes)})
        r304 = subprocess.run(
            [str(native_bin), "api", "repos/acme/site/pulls", "-H", "If-None-Match: etag"],
            env=env304,
            capture_output=True,
            text=True,
            check=False,
        )
        assert r304.returncode == 1
        assert r304.stdout == ""
        assert r304.stderr == "gh: HTTP 304\n"
        assert _read_counters(work304) == "a"

    def test_large_concurrent_stdout_stderr_and_binary_nul_bytes(self) -> None:
        """Drains >256 KiB on stdout AND >256 KiB on stderr concurrently without deadlock, preserving NUL bytes."""
        tmp_path, native_bin = self.work, self.native
        _write_exec(
            tmp_path / "real" / "gh",
            (
                "#!/usr/bin/env python3\n"
                "import sys\n"
                "chunk_out = b'A\\x00B' * 90000\n"
                "chunk_err = b'E' * 270000\n"
                "sys.stdout.buffer.write(chunk_out)\n"
                "sys.stdout.buffer.flush()\n"
                "sys.stderr.buffer.write(chunk_err)\n"
                "sys.stderr.buffer.flush()\n"
            ),
        )
        _write_exec(tmp_path / "app", '#!/bin/sh\nGH_TOKEN=app exec "$@"\n')
        routes = tmp_path / ".config" / "siso-stack" / "gh-routes"
        routes.parent.mkdir(parents=True, exist_ok=True)
        routes.write_text("acme ~/app\n", encoding="utf-8")

        env = _base_env(tmp_path)
        r = subprocess.run(
            [str(native_bin), "api", "repos/acme/site/contents/blob.bin"],
            env=env,
            capture_output=True,
            timeout=15,
            check=False,
        )
        assert r.returncode == 0
        assert r.stdout == b"A\x00B" * 90000
        assert r.stderr == b"E" * 270000
        # Zero temp directories/files left in TMPDIR
        assert not [p for p in tmp_path.iterdir() if p.name.startswith("siso-gh-route")]

    def test_tty_stdout_stays_on_login(self) -> None:
        tmp_path, native_bin = self.work, self.native
        _write_exec(tmp_path / "real" / "gh", '#!/bin/sh\necho "${GH_TOKEN:-login}"\n')
        _write_exec(tmp_path / "app", '#!/bin/sh\nGH_TOKEN=app exec "$@"\n')
        routes = tmp_path / ".config" / "siso-stack" / "gh-routes"
        routes.parent.mkdir(parents=True, exist_ok=True)
        routes.write_text("acme ~/app\n", encoding="utf-8")

        master_fd, slave_fd = pty.openpty()
        try:
            proc = subprocess.Popen(
                [str(native_bin), "pr", "view", "5", "-R", "acme/site"],
                env=_base_env(tmp_path),
                stdin=subprocess.DEVNULL,
                stdout=slave_fd,
                stderr=subprocess.DEVNULL,
            )
            os.close(slave_fd)
            slave_fd = -1
            out = b""
            while True:
                try:
                    data = os.read(master_fd, 4096)
                    if not data:
                        break
                    out += data
                except OSError:
                    break
            rc = proc.wait(timeout=5)
            assert rc == 0
            assert out.decode("utf-8").strip() == "login"
            assert _read_counters(tmp_path) == "l"
        finally:
            if slave_fd >= 0:
                os.close(slave_fd)
            os.close(master_fd)

    def test_signal_forwarding_terminates_child_and_returns_128_plus_sig(self) -> None:
        tmp_path, native_bin = self.work, self.native
        pid_file = tmp_path / "hung.pid"
        _write_exec(tmp_path / "real" / "gh", '#!/bin/sh\necho "should-not-reach"\n')
        _write_exec(tmp_path / "app", f'#!/bin/sh\necho $$ > "{pid_file}"\nexec sleep 30\n')
        routes = tmp_path / ".config" / "siso-stack" / "gh-routes"
        routes.parent.mkdir(parents=True, exist_ok=True)
        routes.write_text("acme ~/app\n", encoding="utf-8")

        for sig, expected_rc in [(signal.SIGTERM, 143), (signal.SIGINT, 130), (signal.SIGHUP, 129)]:
            if pid_file.exists():
                pid_file.unlink()
            proc = subprocess.Popen(
                [str(native_bin), "api", "repos/acme/site/pulls"],
                env=_base_env(tmp_path),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            deadline = time.time() + 5.0
            while not pid_file.exists() or not pid_file.read_text(encoding="utf-8").strip():
                assert time.time() < deadline, "app child did not start"
                time.sleep(0.01)
            child_pid = int(pid_file.read_text(encoding="utf-8").strip())
            proc.send_signal(sig)
            rc = proc.wait(timeout=5)
            assert rc == expected_rc
            # Ensure hung child exited too
            end = time.time() + 5.0
            while time.time() < end:
                try:
                    os.kill(child_pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.02)
            else:
                self.fail(f"hung child pid {child_pid} survived {sig}")

    def test_two_native_copies_on_path_do_not_recurse(self) -> None:
        tmp_path, native_bin = self.work, self.native
        _write_exec(tmp_path / "real" / "gh", '#!/bin/sh\necho "real-gh: $*"\n')
        copy1 = tmp_path / "c1" / "gh"
        copy2 = tmp_path / "c2" / "gh"
        copy1.parent.mkdir(parents=True, exist_ok=True)
        copy2.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(native_bin, copy1)
        shutil.copy2(native_bin, copy2)

        env = _base_env(tmp_path, {"PATH": f"{copy1.parent}:{copy2.parent}:{tmp_path / 'real'}:/usr/bin:/bin"})
        r = subprocess.run([str(copy1), "--version"], env=env, capture_output=True, text=True, timeout=5, check=False)
        assert r.returncode == 0
        assert r.stdout == "real-gh: --version\n"

    def test_missing_real_gh_exits_127(self) -> None:
        tmp_path, native_bin = self.work, self.native
        empty_bin = tmp_path / "empty"
        empty_bin.mkdir()
        env = _base_env(tmp_path, {"PATH": str(empty_bin)})
        r = subprocess.run([str(native_bin), "pr", "list"], env=env, capture_output=True, text=True, check=False)
        assert r.returncode == 127
        assert "no other gh on PATH" in r.stderr

    def test_doors_and_node_ancestor_allow(self) -> None:
        tmp_path, native_bin = self.work, self.native
        # A version manager's shim can refuse to run under another HOME, so call the node it points at.
        node = subprocess.run(["node", "-p", "process.execPath"], capture_output=True, text=True, check=True).stdout.strip()
        _write_exec(tmp_path / "real" / "gh", '#!/bin/sh\necho "merged: $*"\n')
        doors = tmp_path / ".config" / "siso-stack" / "gh-doors"
        doors.parent.mkdir(parents=True, exist_ok=True)
        doors.write_text("Acme/Shop PR_kwDOshop ops/ship.ts land ops/ship land --pr N\n", encoding="utf-8")

        # Initialize a checkout matching acme/shop
        shop = tmp_path / "shop"
        env = _base_env(tmp_path)
        subprocess.run(["git", "init", "-q", str(shop)], env=env, check=True)
        subprocess.run(["git", "-C", str(shop), "remote", "add", "origin", "https://github.com/Acme/Shop.git"], env=env, check=True)

        # Refused even with SISO_GH_ROUTE=off
        for extra in [{}, {"SISO_GH_ROUTE": "off"}]:
            r = subprocess.run(
                [str(native_bin), "pr", "merge", "5"],
                env=_base_env(tmp_path, extra),
                cwd=shop,
                capture_output=True,
                text=True,
                check=False,
            )
            assert r.returncode == 1
            assert r.stdout == ""
            assert "gh: not merged. acme/shop lands only through its own check of today's main: ops/ship land --pr N" in r.stderr

        # Allowed when invoked through `node .../ops/ship.ts land`
        ship_script = tmp_path / "ops" / "ship.ts"
        ship_script.parent.mkdir(parents=True, exist_ok=True)
        ship_script.write_text(
            f"const r = require('node:child_process').spawnSync({json.dumps(str(native_bin))}, "
            "['pr', 'merge', '5', '-R', 'acme/shop'], { encoding: 'utf8' });"
            "process.stdout.write(r.stdout + r.stderr);"
            "process.exit(r.status ?? 1);\n",
            encoding="utf-8",
        )
        ok = subprocess.run([node, str(ship_script), "land", "--pr", "5"], env=env, capture_output=True, text=True, check=False)
        assert ok.returncode == 0, ok.stderr
        assert ok.stdout.startswith("merged: pr merge 5")

        # Refused when verb does not match `land`
        bad = subprocess.run([node, str(ship_script), "check"], env=env, capture_output=True, text=True, check=False)
        assert bad.returncode == 1
        assert bad.stdout.startswith("gh: not merged.")

    def test_corrupt_or_mismatched_cache_and_insecure_api_do_not_hit_fast_path(self) -> None:
        """Corrupt JSON, wrong identity, or insecure http remote apiUrl never use cached token."""
        tmp_path, native_bin = self.work, self.native
        _write_exec(tmp_path / "real" / "gh", '#!/bin/sh\necho "gh:${GH_TOKEN:-login}"\n')
        # Fake siso-gh-app executable that marks when fallback-to-command happened
        fake_app = _write_exec(
            tmp_path / "fakebin" / "siso-gh-app",
            '#!/bin/sh\necho "FALLBACK_CMD:$*"\n',
        )

        state_dir = tmp_path / "state"
        state_dir.mkdir()
        cache = state_dir / "gh-app-token.json"
        key_path = tmp_path / "k.pem"
        key_path.write_text("unused", encoding="utf-8")

        policy = tmp_path / "policy.json"
        policy.write_text(
            json.dumps(
                {
                    "house": "acme",
                    "githubApp": {
                        "clientId": "cid-expected",
                        "installationId": 100,
                        "privateKeyPath": str(key_path),
                    },
                }
            ),
            encoding="utf-8",
        )
        routes = tmp_path / ".config" / "siso-stack" / "gh-routes"
        routes.parent.mkdir(parents=True, exist_ok=True)
        routes.write_text(
            f"acme {fake_app} --config {policy} --state-dir {state_dir} exec\n",
            encoding="utf-8",
        )

        env = _base_env(tmp_path)

        # Case 1: corrupt JSON cache
        cache.write_text("{not valid json", encoding="utf-8")
        r1 = subprocess.run([str(native_bin), "api", "repos/acme/site/pulls"], env=env, capture_output=True, text=True)
        assert r1.returncode == 0 and r1.stdout.startswith("FALLBACK_CMD:")

        # Case 2: identity mismatch
        cache.write_text(
            json.dumps(
                {
                    "identity": "https://api.github.com|cid-OTHER|100",
                    "token": "ghs_wrong_identity",
                    "expiresAtMs": int((time.time() + 3600) * 1000),
                }
            ),
            encoding="utf-8",
        )
        r2 = subprocess.run([str(native_bin), "api", "repos/acme/site/pulls"], env=env, capture_output=True, text=True)
        assert r2.returncode == 0 and r2.stdout.startswith("FALLBACK_CMD:")

        # Case 3: insecure http:// remote apiUrl
        policy.write_text(
            json.dumps(
                {
                    "house": "acme",
                    "githubApp": {
                        "clientId": "cid-expected",
                        "installationId": 100,
                        "privateKeyPath": str(key_path),
                        "apiUrl": "http://api.example.com",
                    },
                }
            ),
            encoding="utf-8",
        )
        cache.write_text(
            json.dumps(
                {
                    "identity": "http://api.example.com|cid-expected|100",
                    "token": "ghs_insecure_api",
                    "expiresAtMs": int((time.time() + 3600) * 1000),
                }
            ),
            encoding="utf-8",
        )
        r3 = subprocess.run([str(native_bin), "api", "repos/acme/site/pulls"], env=env, capture_output=True, text=True)
        assert r3.returncode == 0 and r3.stdout.startswith("FALLBACK_CMD:")

        # Case 4: SISO_HOUSE + SISO_FLEET_STATE_DIR env resolution works on valid cache
        pol_d = tmp_path / ".config" / "siso-stack" / "policy.d"
        pol_d.mkdir(parents=True, exist_ok=True)
        (pol_d / "envhouse.json").write_text(
            json.dumps(
                {
                    "githubApp": {
                        "clientId": "cid-env",
                        "installationId": 7,
                        "privateKeyPath": str(key_path),
                    }
                }
            ),
            encoding="utf-8",
        )
        env_state = tmp_path / "env_state"
        env_state.mkdir()
        (env_state / "gh-app-token.json").write_text(
            json.dumps(
                {
                    "identity": "https://api.github.com|cid-env|7",
                    "token": "ghs_env_token_ok",
                    "expiresAtMs": int((time.time() + 3600) * 1000),
                }
            ),
            encoding="utf-8",
        )
        routes.write_text(f"acme {fake_app} exec\n", encoding="utf-8")
        env4 = _base_env(tmp_path, {"SISO_HOUSE": "envhouse", "SISO_FLEET_STATE_DIR": str(env_state)})
        r4 = subprocess.run([str(native_bin), "api", "repos/acme/site/pulls"], env=env4, capture_output=True, text=True)
        assert r4.returncode == 0
        assert r4.stdout == "gh:ghs_env_token_ok\n"


if __name__ == "__main__":
    unittest.main()
