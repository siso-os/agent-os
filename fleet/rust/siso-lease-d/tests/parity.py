"""Asks leases.py and siso-lease-d the same questions and fails on any difference.

    python3 -B tests/parity.py target/release/siso-lease-d [--seed N]

Everything runs on 127.0.0.1 with databases in a temporary folder. Ids, times and ports differ between two runs of the
same program, so those are compared by their form; every other byte has to be equal.
"""
import argparse
import collections
import concurrent.futures
import contextlib
import http.client
import io
import json
import os
import pathlib
import random
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

HERE = pathlib.Path(__file__).resolve()
FLEET = HERE.parents[3]
COORD = "coord-parity"
TOKEN = "made-up-token"
for key in [k for k in os.environ if k.startswith("SISO_")]:
    del os.environ[key]
os.environ["SISO_LEASE_CONFIG"] = "off"
os.environ["no_proxy"] = "*"
sys.path.insert(0, str(FLEET / "tools"))
from control_plane import lease_cli  # noqa: E402
from control_plane import leases as L  # noqa: E402

COUNTS = collections.Counter()
WRONG = []


def same(kind, asked, python, rust):
    COUNTS[kind] += 1
    if python != rust:
        WRONG.append(kind)
        if len(WRONG) <= 25:
            print(f"DIFFERENT {kind}: {str(asked)[:600]}\n  python {str(python)[:1500]}\n  rust   {str(rust)[:1500]}", flush=True)


def true(kind, what, ok):
    same(kind, what, True, bool(ok))


# ---------------------------------------------------------------- servers

class Server:
    def __init__(self, command, db, token=None, coordinator=COORD):
        self.db = str(db)
        env = dict(os.environ, **({"SISO_CONTROL_TOKEN": token} if token else {}))
        argv = [*command, "--db", self.db, "serve", "--port", "0"]
        # A file and not a pipe: Python writes a traceback for every request it hangs up on, and would wait on a full pipe.
        self.said = pathlib.Path(f"{self.db}.stderr")
        with self.said.open("w") as said:
            self.process = subprocess.Popen(
                argv + (["--coordinator-id", coordinator] if coordinator else []), env=env, stdout=subprocess.DEVNULL, stderr=said,
            )
        until = time.time() + 60
        while "\n" not in self.said.read_text() and self.process.poll() is None and time.time() < until:
            time.sleep(0.01)
        self.banner = self.said.read_text().partition("\n")[0] + "\n"
        found = re.search(r"http://127\.0\.0\.1:(\d+)", self.banner)
        if not found:
            raise SystemExit(f"{argv} did not start: {self.said.read_text()}")
        self.port = int(found[1])
        self.url = f"http://127.0.0.1:{self.port}"

    def stop(self, how=signal.SIGTERM):
        self.process.send_signal(how)
        self.process.wait()

    def ask(self, method, path, body=None, headers=None):
        """(status, body text), or ("dropped", "") when the server hung up without an answer."""
        if body is not None and not isinstance(body, bytes):
            body = json.dumps(body).encode()
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        try:
            c.request(method, path, body, headers or {})
            r = c.getresponse()
            return r.status, r.read().decode()
        except (http.client.HTTPException, ConnectionError):
            return "dropped", ""
        finally:
            c.close()


# ---------------------------------------------------------------- what may differ

DATE = re.compile(r"\d{4,}-\d\d-\d\dT\d\d:\d\d:\d\dZ")


class Names:
    """Gives every random id a number in the order of appearance, so that the same id has to turn up in the same places."""

    def __init__(self):
        self.seen = {}

    def text(self, text):
        text = re.sub(r"ls-[0-9a-f]{12}|coord-[0-9a-f]{12}", lambda m: self.seen.setdefault(m[0], f"id#{len(self.seen)}"), text)
        now = time.time()

        def date(m):
            try:
                away = calendar_seconds(m[0]) - now
            except ValueError:
                return m[0]
            return f"<now{about(away):+d}s>" if abs(away) < 1e6 else "<date far away>"

        text = DATE.sub(date, text)
        text = re.sub(r'("expires_in_s": )(-?\d+)', lambda m: f"{m[1]}<{about(int(m[2]))}s>", text)
        return re.sub(r"http://127\.0\.0\.1:\d+", "http://127.0.0.1:<port>", text)


def about(seconds):
    """To two minutes. None of the lengths used here lies where one second more or less would change the answer."""
    return round((seconds + 20) / 120) * 120


def calendar_seconds(text):
    import calendar
    return calendar.timegm(time.strptime(text, "%Y-%m-%dT%H:%M:%SZ"))


# ---------------------------------------------------------------- paths, by /claim and /check

PARTS = ["src", "lib", "a", "A", "b", "*", "**", "?", "x*", "*.py", "a.py", "a.PY", "[id]", "[!a]", "[]x]", "[", "]", "..", ".",
         "", "f?.rs", "sr?", "src ", "é", "É", "日本", "a*b?c", "{a,b}", "ſ", "İ", "ß", "node_modules", "\\", "a\\b", "~", "-", "[a/b]"]
HAND = ["*", ".", "./", "/", "//", "**", "src", "src/", "src/**", "src/a.py", "src/a.pyi", "SRC/A.py", "app/[id]/page.tsx", "app/42/page.tsx",
        "/work/app/src/a.py", "/work/app", "/work/*", "*/a.py", "a?c", "abc", "abbc", "../x", "x", "../../x", "/..", "a/../..", "src/../lib",
        "lib/x", "[x", "[]", "[]]", "[!]", "[!]]", "[[a]]", " src/a.py ", "a\tb", "docs/*.md", "docs/readme.md", "docs/[a-z]*.md", "***", "?*",
        "*?", "??", "?", "a/b/c/d/e/f", "a/*/c/*/e/*", "a/?/c/?/e/?", "*a*b*c*", "xxaxxbxxcxx", "Ⅷ", "ⅷ", "ΑΣ", "ας", "a,b"]


def make_path(rng):
    path = "/".join(rng.choice(PARTS) for _ in range(rng.randint(1, 5)))
    return rng.choice(["", "", "", "", "/", "./", "/work/app/", " "]) + path


def paths(rng, py, rs):
    left = [p for p in dict.fromkeys(HAND + [make_path(rng) for _ in range(170)])]
    right = [p for p in dict.fromkeys(HAND + [make_path(rng) for _ in range(170)])]
    stored = {}
    for n, p in enumerate(left):
        body = {"owner": f"o{n}", "machine": "m", "repo": "acme/paths", "paths": [p], "force": True}
        a, b = (s.ask("POST", "/claim", body) for s in (py, rs))
        same("paths stored", p, Names().text(a[1]), Names().text(b[1]))
        if a[0] == 200:
            stored[f"o{n}"] = p
    for q in right:
        answers = []
        for s in (py, rs):
            status, text = s.ask("POST", "/check", {"repo": "paths", "paths": [q]})
            answers.append({c["owner"] for c in json.loads(text).get("conflicts", [])} if status in (200, 409) else status)
        for owner, p in stored.items():
            want = L.paths_overlap(L.norm_path(p), L.norm_path(q)) if L.norm_path(q) else True
            same("path pairs", (p, q), (want, want), tuple(isinstance(a, set) and owner in a for a in answers))
    a, b = (s.ask("GET", "/leases?repo=paths") for s in (py, rs))
    same("requests", "list of overlapping paths", Names().text(a[1]), Names().text(b[1]))
    same("overlaps in one list", "", len(json.loads(a[1])["overlaps"]), len(json.loads(b[1])["overlaps"]))
    COUNTS["overlaps in one list"] = len(json.loads(b[1])["overlaps"])
    for s in (py, rs):
        for owner in stored:
            s.ask("POST", "/release", {"owner": owner})


# ---------------------------------------------------------------- the same requests to both servers

ODD = [None, True, False, 0, 7, 5, -1, 1.5, "", " ", "x", [], ["a"], {}, {"a": 1}, "é", 10**30, float("nan"), [None], [1, "b"], "\u0000", "a\u0000b"]
GOALS = ["", "Add a login page to the shop", "login page for the shop", "Shop login page: add", "Write the billing report", "billing report",
         "the and for", "É login ÉCOLE page shop", "x" * 300, "one two three four", "three four five six", "ab cd ef"]
REPOS = ["acme/app", "ACME/App", "app", "https://example.com/acme/app.git", "git@example.com:acme/app.git", "other/app", "/srv/work/app", "~/app",
         "./app", "acme\\app", "acme/app/", "siso-os", "siso-hosts", "example-org/siso-omarchy", "other/siso-os", "/", ".git", "ÉCOLE/É", " app "]
FILES = ["src/a.py", "src/*.py", "src", "docs/**", "docs/x.md", "*", "README.md", "/work/app/src/a.py", "lib/[id].ts", "lib/é.ts", "a,b", "", " "]


def odd(key, value, rng):
    if rng.random() < 0.85:
        return value
    value = rng.choice(ODD)
    if key == "ttl_min" and (value != value or value in (0, 1, -1, 10**30)):
        # NaN, 0 and -1 last 0.05 s and True a minute. Two servers asked in turn cannot agree on when those end; the claims
        # called "late" cover them. 10**30 ends after the year 9999, a known difference with a test of its own in crowd().
        return 60
    if key in ("id", "lease_id") and value != value:
        return "nan"   # Python says no to NaN, and keeps a claim without an id all the same
    return value


def make_request(rng):
    ids = ["one", "two", "three", "ünï", "4"]
    owner = rng.choice(["ann", "bob", "cy", "déa", "5", "ann "])
    path = rng.choice([
        [rng.choice(FILES) for _ in range(rng.randint(1, 4))],
        ",".join(rng.choice(FILES) for _ in range(rng.randint(1, 3))),
        [make_path(rng) for _ in range(rng.randint(1, 5))],
        [f"many/{n}" for n in range(rng.choice([64, 65, 80]))],
    ][:3 if rng.random() < 0.95 else 4])
    kind = rng.choices(["claim", "check", "heartbeat", "release", "list", "raw", "other"], [40, 15, 12, 12, 12, 6, 6])[0]
    if kind == "claim":
        body = {"owner": owner, "machine": rng.choice(["m1", "m2", "", None]), "repo": rng.choice(REPOS), "paths": path, "goal": rng.choice(GOALS)}
        extra = {"branch": "feat/x", "pr": rng.choice(["12", 12, "#3"]), "ttl_min": rng.choice([60, 30.5, "45", " 1_0 ", 1000]), "force": rng.random() < 0.5,
                 "id": rng.choice(ids), "lease_id": rng.choice(ids), "work_id": rng.choice(["w1", "w2"]), "thread_id": "t1", "unknown": [1],
                 "expected_coordinator": rng.choice([COORD, COORD, "coord-other", "it's \"x\"", socket.gethostname()])}
        body |= {k: v for k, v in extra.items() if rng.random() < 0.25}
    elif kind == "check":
        body = {"owner": owner, "repo": rng.choice(REPOS), "paths": path, "goal": rng.choice(GOALS), "branch": None}
        body = {k: v for k, v in body.items() if rng.random() < 0.8}
    elif kind == "heartbeat":
        body = {rng.choice(["id", "lease_id"]): rng.choice([*ids, "missing", "it's"]), "ttl_min": rng.choice([60, 90, "30"])}
    elif kind == "release":
        body = {k: v for k, v in {"id": rng.choice(ids), "owner": owner, "repo": rng.choice(REPOS)}.items() if rng.random() < 0.5}
    elif kind == "list":
        from urllib.parse import quote
        query = [f"repo={quote(rng.choice(REPOS), safe='')}", f"include_expired={rng.choice(['1', '0', 'yes', ''])}", "x", "=", "repo=%FF", "repo=%zz%4", "repo="]
        return "GET", "/leases" + rng.choice(["", "?" + "&".join(rng.sample(query, rng.randint(0, 3)))]), None
    elif kind == "raw":
        return "POST", rng.choice(["/claim", "/check", "/release", "/heartbeat"]), rng.choice([
            b"", b"{", b"null", b"[]", b"0", b'""', b"false", b'{"a":1,}', b"{'a':1}", b"\xff\xfe", b'{"repo":"\xc3"}', b" {} ", b"nul", b'{"owner":"a" "b"}',
            b'{"id":"one","id":"two"}', b'{"repo":"app","goal":"\\u00e9 \\ud83d\\ude00"}', b'{"ttl_min":01}', b'{"id":"a\nb"}', b'{} {}', b'{"id":"\\x"}',
            b'{"id":-0.0,"ttl_min":1E3}', b'{"id":1e400}', b'{"id":' + b"9" * 60 + b"}", b"\xef\xbb\xbf{}", b'{"paths":"a","repo":"app"}'])
    else:
        return rng.choice([("GET", "/"), ("GET", "/nothing"), ("POST", "/leases"), ("POST", "/"), ("GET", "/claim"), ("POST", "/claim/"),
                           ("POST", "//check"), ("GET", "//leases"), ("GET", "/health?x=1"), ("POST", "/release?x=1"), ("GET", "/health/")]) + (None,)
    return "POST", "/" + kind, {k: odd(k, v, rng) for k, v in body.items()}


def both(py, rs, method, path, body, names, headers=None):
    asked = (method, path, body if not isinstance(body, bytes) else body[:200])
    a, b = py.ask(method, path, body, headers), rs.ask(method, path, body, headers)
    if a[0] == "dropped":
        # leases.py lets an unexpected exception end the connection; here the caller is told.
        COUNTS["requests Python hangs up on, 400 here"] += 1
        true("requests", asked, b[0] == 400 and "error" in json.loads(b[1]))
        return a, b
    same("requests", asked, (a[0], names[0].text(a[1])), (b[0], names[1].text(b[1])))
    if b[1]:
        true("answers written as json.dumps writes them", asked, json.dumps(json.loads(b[1])) == b[1])
    return a, b


def requests(rng, py, rs, count):
    names = Names(), Names()
    both(py, rs, "GET", "/health", None, names)
    big = b'{"goal":"' + b"x" * 64 * 1024 + b'"}'
    for path in ("/claim", "/check", "/nothing"):
        both(py, rs, "POST", path, big, names)
    both(py, rs, "POST", "/check", b"{}", names, {"Content-Length": "abc"})
    # Half a surrogate pair cannot be stored. Python finds out late and names the class; here it is no JSON.
    for body in ({"owner": "\ud800", "repo": "app", "paths": "a"}, {"owner": "o", "repo": "app", "paths": "a", "machine": "\udc00"}):
        same("half characters refused", body, 400, py.ask("POST", "/claim", body)[0])
        same("half characters refused", body, 400, rs.ask("POST", "/claim", body)[0])
    for n in range(count):
        both(py, rs, *make_request(rng), names)
        if n % 25 == 24:
            both(py, rs, "GET", "/leases", None, names)
        if n % 250 == 249:   # some that run out, and what each call says about them
            both(py, rs, "POST", "/release", {"owner": "ann"}, names)
            calls = [("GET", "/leases?include_expired=1&repo=late", None), ("POST", "/heartbeat", {"id": "late0"}),
                     ("POST", "/check", {"repo": "late"}), ("POST", "/release", {"id": "late1"}), ("GET", "/leases", None),
                     ("POST", "/claim", {"owner": "new", "repo": "late", "paths": "*", "id": "late0"})]
            for k, ttl in enumerate((0, -3, float("nan"), False)):
                both(py, rs, "POST", "/claim", {"owner": "late", "repo": "late", "paths": f"p{k}", "id": f"late{k}", "ttl_min": ttl, "force": True}, names)
                time.sleep(0.1)
                for call in rng.sample(calls, 3):
                    both(py, rs, *call, names)
            both(py, rs, "POST", "/release", {"owner": "new"}, names)


def tokens(folder, python, rust):
    py, rs = (Server(c, folder / f"token-{n}.sqlite", TOKEN) for n, c in enumerate((python, rust)))
    names = Names(), Names()
    for given in (None, "", "Bearer ", "Bearer wrong", f"bearer {TOKEN}", TOKEN, f"Bearer {TOKEN} ", f"Bearer {TOKEN}x", f"Bearer  {TOKEN}", f"Bearer {TOKEN}"):
        for method, path, body in (("GET", "/health", None), ("GET", "/leases", None), ("GET", "/x", None), ("POST", "/claim", {}), ("POST", "/x", {}), ("POST", "/check", b"{")):
            both(py, rs, method, path, body, names, {} if given is None else {"Authorization": given})
    py.stop()
    rs.stop()


# ---------------------------------------------------------------- the command line

def python_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = lease_cli.main(argv)
        except SystemExit as e:
            code = e.code
    return code, out.getvalue(), err.getvalue()


def run_cli(command, argv):
    p = subprocess.run([*command, *argv], capture_output=True, text=True, check=False)
    return p.returncode, p.stdout, p.stderr


def cli_calls(rng, count):
    """A story with every flag, then made-up calls."""
    yield from [
        ["list"], ["--json", "list"], ["health"], ["health", "--json"],
        ["claim", "--owner", "ann", "--repo", "acme/app", "--paths", "src/a.py,docs/**", "--goal", "Add a login page to the shop", "--machine", "m1", "--id", "ls-a"],
        ["claim", "--owner", "bob", "--repo", "app", "--paths", "src/*.py,docs/x.md,README.md", "--machine", "m2", "--goal", "login page of the shop", "--json"],
        ["claim", "--owner", "bob", "--repo", "app", "--paths", "src/*.py,docs/x.md", "--machine", "m2", "--goal", "login page of the shop"],
        ["claim", "--owner", "bob", "--repo", "app", "--paths", "src", "--force", "--branch", "feat/é", "--pr", "12", "--ttl-min", "90", "--id", "ls-b"],
        ["claim", "--owner", "bob", "--repo", "app", "--paths", "src", "--force", "--id", "ls-b", "--json"],
        ["claim", "--owner", "cy", "--repo", "app", "--paths", "zzz", "--id", "ls-b"],
        ["claim", "--owner", "cy", "--repo", "app", "--paths", " , ", "--json"],
        ["claim", "--owner", "cy", "--repo", "other/app", "--paths", "src"],
        ["claim", "--owner=cy", "--repo=third", "--paths=a,b,c,d,e", "--ttl-min=5"],
        ["list"], ["list", "--json"], ["list", "--repo", "third"], ["list", "--include-expired"],
        ["check", "--repo", "app"], ["check", "--repo", "app", "--paths", "src/a.py", "--json"], ["check", "--repo", "app", "--owner", "bob"],
        ["check", "--repo", "none", "--paths", "x"], ["check", "--repo", "app", "--goal", "shop login page", "--paths", "zz"],
        ["heartbeat", "--id", "ls-b"], ["heartbeat", "--id", "ls-b", "--json", "--ttl-min", "5"], ["heartbeat", "--id", "nope"], ["heartbeat", "--id", "it's", "--json"],
        ["release"], ["release", "--json"], ["release", "--id", "nope"], ["release", "--id", "ls-b", "--json"], ["release", "--owner", "cy", "--repo", "third"],
        ["release", "--owner", "ann"], ["list"],
        # wrong usage
        [], ["nothing"], ["claim"], ["claim", "--owner", "a"], ["list", "--what"], ["list", "extra"], ["check"], ["heartbeat"], ["claim", "--ttl-min", "x"],
        ["heartbeat", "--id"], ["list", "--repo"], ["list", "--json=1"], ["--db"],
        # beginnings of flags
        ["list", "--inc"], ["list", "--js"], ["--js", "list"], ["claim", "--ow", "a", "--re", "r9", "--pa", "x", "--id", "ls-c"], ["release", "--ow", "a"],
    ]
    owners, repos, files = ["ann", "bob", "cy"], ["app", "acme/app", "other/app"], ["src", "src/a.py", "docs/*", "a,b,c,d,e,f", "é/ü.ts", "/work/app/src"]
    for _ in range(count):
        o, r, f, g = rng.choice(owners), rng.choice(repos), rng.choice(files), rng.choice(GOALS)
        yield rng.choice([
            ["claim", "--owner", o, "--repo", r, "--paths", f, "--goal", g], ["claim", "--owner", o, "--repo", r, "--paths", f, "--goal", g, "--force"],
            ["check", "--repo", r, "--paths", f], ["check", "--repo", r, "--goal", g, "--owner", o], ["release", "--owner", o], ["list"], ["list", "--repo", r],
        ]) + rng.choice([[], ["--json"]])


def usage(result):
    """argparse words its usage text itself, so a wrong call only has to end the same way."""
    code, out, err = result
    return (code, out, "<usage>") if code == 2 and err else result


def same_cli(kind, calls, left, right, names):
    for argv in calls:
        a, b = left(argv), right(argv)
        a, b = ((r[0], n.text(r[1]), n.text(r[2])) for r, n in zip(map(usage, (a, b)), names))
        same(kind, argv, a, b)


def command_line(rng, folder, python, rust, count):
    def on(run, *before):
        return lambda argv: run([*before, *argv])

    def native(argv):
        return run_cli(rust, argv)

    os.environ["SISO_LEASE_COORDINATOR_ID"] = COORD
    dbs = [str(folder / f"cli-{n}.sqlite") for n in range(2)]
    same_cli("commands on a local file", cli_calls(rng, count), on(python_cli, "--db", dbs[0]), on(native, "--db", dbs[1]), (Names(), Names()))
    del os.environ["SISO_LEASE_COORDINATOR_ID"]

    for kind, left, right in [
        ("commands, both clients on Python's server", python, python),
        ("commands, both clients on the Rust server", rust, rust),
        ("commands, each client on the other's server", rust, python),
    ]:
        servers = [Server(c, folder / f"cli-server-{len(COUNTS)}-{n}.sqlite", TOKEN) for n, c in enumerate((left, right))]
        token = folder / "token"
        token.write_text(f"# a comment\nOTHER=1\nSISO_CONTROL_TOKEN='{TOKEN}'\n")
        before = [["--url", s.url + "/", "--token-file", str(token)] for s in servers]
        names = Names(), Names()
        same_cli(kind, cli_calls(rng, count), on(python_cli, *before[0]), on(native, *before[1]), names)
        for more in (["--expected-coordinator", COORD, "list"], ["--expected-coordinator", "coord-x", "list"], ["--expected-coordinator", "it's", "health", "--json"],
                     ["--expected-coordinator", "coord-x", "claim", "--owner", "a", "--repo", "r", "--paths", "p"]):
            same_cli(kind, [more], on(python_cli, *before[0]), on(native, *before[1]), names)
        wrong = [["--url", s.url] for s in servers]
        same_cli(kind, [["list"], ["--json", "list"]], on(python_cli, *wrong[0]), on(native, *wrong[1]), names)
        for s in servers:
            s.stop()

    # nobody there, no settings, settings files
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        nobody = f"http://127.0.0.1:{s.getsockname()[1]}"
    kind = "commands about settings"
    names = Names(), Names()
    settings = folder / "client.json"
    db = str(folder / "by-env.sqlite")
    server = Server(rust, folder / "settings.sqlite", TOKEN)
    good = {"url": server.url, "token_file": str(folder / "token")}
    cases = [({"SISO_LEASE_CONFIG": "off"}, None), ({}, None), ({"SISO_LEASE_CONFIG": str(settings)}, None), ({"SISO_LEASE_DB": db}, None),
             ({"SISO_LEASE_URL": nobody}, None), ({"SISO_LEASE_URLS": f" {server.url}/ ,{nobody}", "SISO_CONTROL_TOKEN": f" {TOKEN} "}, None),
             ({"SISO_LEASE_URL": server.url, "SISO_CONTROL_TOKEN_FILE": str(folder / "missing")}, None),
             ({"SISO_LEASE_URL": server.url, "SISO_CONTROL_TOKEN_FILE": os.devnull}, None)]
    cases += [({"SISO_LEASE_CONFIG": str(settings)}, c) for c in (
        good, good | {"expected_coordinator": COORD, "timeout_s": 9}, good | {"expected_coordinator": "x"}, {"urls": [server.url + "/", nobody], "token_file": good["token_file"]},
        {"urls": "", "url": nobody, "timeout_s": "1.5"}, {}, [], {"token_file": "x"})]
    for env, config in cases:
        settings.unlink(missing_ok=True)
        if config is not None:
            settings.write_text(json.dumps(config))
        old = dict(os.environ)
        os.environ.pop("SISO_LEASE_CONFIG", None)
        os.environ.update(env)
        same_cli(kind, [["list"], ["--json", "list"], ["health"], ["heartbeat", "--id", "none"]], python_cli, native, names)
        os.environ.clear()
        os.environ.update(old)
    server.stop()


def serving(folder, rust):
    """How `serve` starts, and what it refuses."""
    python = [sys.executable, "-B", str(FLEET / "bin/siso-lease-plane")]
    kind = "serve"
    for argv in (["--host", "0.0.0.0"], ["--host", "192.0.2.1"], ["--host", "example.com"], ["--port", "x"], ["--host", "0.0.0.0", "--token-file", str(folder / "token")]):
        results = [run_cli(c, ["--db", str(folder / "serve.sqlite"), "serve", *argv]) for c in (python, rust)]
        same(kind, argv, *map(usage, results))
    banners = []
    for c in (python, rust):
        s = Server(c, folder / "serve.sqlite")
        banners.append(Names().text(s.banner))
        s.stop()
    same(kind, "first line", *banners)


# ---------------------------------------------------------------- one file, two programs

def one_file(rng, folder, python, rust, count):
    db = str(folder / "shared.sqlite")
    server = Server(rust, db)
    store = L.LeaseStore(db)
    kind = "calls on one file from both programs"

    def by_python(op, p):
        with contextlib.suppress(L.LeaseError):
            store.dispatch(op, p)

    def by_server(op, p):
        server.ask("POST", "/" + op, p)

    def by_cli(op, p):
        flags = [x for k, v in p.items() for x in ([f"--{k}"] if v is True else [f"--{k}", str(v)])]
        run_cli(rust, ["--db", db, op, *flags])

    def rows(answer):
        leases = json.loads(answer) if isinstance(answer, str) else answer
        return [{k: v for k, v in x.items() if k != "expires_in_s"} for x in leases["leases"]], leases.get("overlaps")

    for n in range(count):
        owner, repo = rng.choice(["ann", "bob", "cy"]), rng.choice(["app", "acme/app", "lib"])
        op, p = rng.choice([
            ("claim", {"owner": owner, "repo": repo, "paths": rng.choice(FILES[:10]), "goal": rng.choice(GOALS[:6]), "force": True}),
            ("claim", {"owner": owner, "repo": repo, "paths": rng.choice(FILES[:10]), "id": rng.choice(["one", "two"])}),
            ("release", {"owner": owner}), ("heartbeat", {"id": rng.choice(["one", "two"])}),
        ])
        rng.choice([by_python, by_server, by_cli])(op, p)
        a, b = store.list(), server.ask("GET", "/leases")[1]
        same(kind, (n, op, p), rows(a), rows(b))
        if n % 10 == 0:
            same(kind, (n, "by command"), rows(a), rows(run_cli(rust, ["--db", db, "list", "--json"])[1]))
    # Another file in its place, as after a restore.
    store.close()
    store.dispatch("claim", {"owner": "x", "repo": "r", "paths": "p", "force": True})
    fresh = str(folder / "fresh.sqlite")
    other = L.LeaseStore(fresh)
    other.dispatch("claim", {"owner": "restored", "repo": "r", "paths": "p"})
    other.close()
    store.close()
    for end in ("-wal", "-shm"):
        pathlib.Path(db + end).unlink(missing_ok=True)
    os.replace(fresh, db)
    same(kind, "after the file was replaced", ["restored"], [x["owner"] for x in json.loads(server.ask("GET", "/leases")[1])["leases"]])
    server.stop()
    same(kind, "Python takes over", ["restored"], [x["owner"] for x in L.LeaseStore(db).list()["leases"]])


# ---------------------------------------------------------------- many at once, and a killed server

def crowd(folder, rust):
    server = Server(rust, folder / "crowd.sqlite")

    def everybody(n, call):
        gate = threading.Barrier(n)

        def one(k):
            gate.wait()
            return call(k)

        with concurrent.futures.ThreadPoolExecutor(n) as pool:
            return list(pool.map(one, range(n)))

    for turn in range(10):
        got = everybody(50, lambda k, t=turn: server.ask("POST", "/claim", {"owner": f"a{k}", "repo": f"race{t}", "paths": "src/a.py"})[0])
        same("races of 50 for one path, one winner", turn, {200: 1, 409: 49}, dict(collections.Counter(got)))

    def agent(k):
        me = f"agent{k}"
        return [server.ask("POST", "/claim", {"owner": me, "repo": "crowd", "paths": [f"d{k}/{n}" for n in range(5)]})[0],
                server.ask("GET", "/leases?repo=crowd")[0], server.ask("POST", "/check", {"repo": "crowd", "paths": f"d{k}/1", "owner": me})[0],
                server.ask("POST", "/release", {"owner": me})[0]]

    for status in [s for one in everybody(200, agent) for s in one]:
        same("requests from 200 agents at once", "", 200, status)

    # kill -9 in the middle of the work: every claim that was answered has to be there afterwards
    for turn in range(3):
        held, stop = [], threading.Event()

        def work(k, t=turn, server=server, held=held, stop=stop):
            n = 0
            while not stop.is_set():
                name = f"kept-{t}-{k}-{n}"
                n += 1
                status, _ = server.ask("POST", "/claim", {"owner": name, "repo": "kept", "paths": f"{t}/{k}/{n}", "id": name})
                if status == 200:
                    held.append(name)
                elif status == "dropped":
                    return

        crew = [threading.Thread(target=work, args=(k,)) for k in range(20)]
        for t in crew:
            t.start()
        time.sleep(0.4)
        server.stop(signal.SIGKILL)
        stop.set()
        for t in crew:
            t.join()
        server = Server(rust, folder / "crowd.sqlite")
        there = {x["owner"] for x in json.loads(server.ask("GET", "/leases?repo=kept")[1])["leases"]}
        by_python = {x["owner"] for x in L.LeaseStore(str(folder / "crowd.sqlite")).list("kept")["leases"]}
        true("claims held through kill -9", "some were made", held)
        for name in held:
            same("claims held through kill -9", name, (True, True), (name in there, name in by_python))
    # A crash of the server must not end one thread: bytes that are no request.
    for junk in (b"\r\n\r\n", b"\x00" * 100 + b"\n\n", b"GET\n\n", b"POST /claim HTTP/1.0\r\nContent-Length: 99999999999999999999\r\n\r\n", b"X" * 70000, b""):
        with socket.create_connection(("127.0.0.1", server.port), 20) as s, contextlib.suppress(OSError):
            s.sendall(junk)
            s.shutdown(socket.SHUT_WR)
            s.recv(1000)
        same("alive after junk", junk[:20], 200, server.ask("GET", "/health")[0])
    # Python gives such a date and then answers no list at all; here the claim is refused and the list goes on.
    for ttl in (1e10, 1e300, "inf"):
        status, _ = server.ask("POST", "/claim", {"owner": "far", "repo": "far", "paths": "p", "ttl_min": ttl})
        same("dates past the year 9999 refused", ttl, (400, 200), (status, server.ask("GET", "/leases")[0]))
    server.stop()


def main():
    p = argparse.ArgumentParser()
    p.add_argument("binary")
    p.add_argument("--seed", type=int, default=20260101)
    p.add_argument("--requests", type=int, default=2500)
    p.add_argument("--commands", type=int, default=40)
    a = p.parse_args()
    rng = random.Random(a.seed)
    python, rust = [sys.executable, "-B", str(FLEET / "bin/siso-lease-plane")], [str(pathlib.Path(a.binary).resolve())]
    folder = pathlib.Path(tempfile.mkdtemp(prefix="lease-parity-"))
    os.environ["HOME"] = str(folder)
    try:
        py, rs = Server(python, folder / "python.sqlite"), Server(rust, folder / "rust.sqlite")
        for part in (lambda: paths(rng, py, rs), lambda: requests(rng, py, rs, a.requests), lambda: (py.stop(), rs.stop()), lambda: tokens(folder, python, rust),
                     lambda: command_line(rng, folder, python, rust, a.commands), lambda: serving(folder, rust), lambda: one_file(rng, folder, python, rust, 150),
                     lambda: crowd(folder, rust)):
            part()
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    for kind, n in COUNTS.items():
        print(f"{n:7}  {kind}")
    print(f"{sum(COUNTS.values()):7}  in all, {len(WRONG)} different (seed {a.seed})")
    return 1 if WRONG else 0


if __name__ == "__main__":
    sys.exit(main())
