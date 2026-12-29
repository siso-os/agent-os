"""Fifty agents on one repo: every claim and list is answered fast, nobody is told to carry on unclaimed, and no clash is missed."""
import itertools
import os
import random
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
from control_plane import leases as L  # noqa: E402

AGENTS, REPO = 50, "acme/app"
LIMIT_S = 0.020


def paths(i):
    return [f"services/team{i}/module{j}/" + ("**/*.py" if j % 2 else f"handler_{j}.py") for j in range(5)]


def plain_search(a, b):
    """The rule as it was before the quick answers: the search alone, for every pair."""
    a, b = (re.sub(r"\[!?\]?[^\]]*\]", "*", p).lower() if p != "." else "*" for p in (a, b))
    if a.startswith("/") != b.startswith("/"):
        a, b = (a, "*/" + b) if a.startswith("/") else ("*/" + a, b)
    return any(L._some_path_fits_both(p, q) for p, q in ((a, b), (a + "/*", b), (a, b + "/*")))


class LeaseScale(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="siso-lease-scale-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.store = self.open("leases.sqlite")

    def open(self, name):
        store = L.LeaseStore(os.path.join(self.tmp, name))
        self.addCleanup(store.close)
        return store

    def claim(self, i, store=None, **kw):
        return (store or self.store).claim(f"agent-{i}", "box", REPO, kw.pop("paths", paths(i)), f"alpha{i} beta{i}", **kw)

    def test_fifty_agents_with_five_paths_each_stay_under_twenty_milliseconds(self):
        claims, lists = [], []
        def timed(into, call):   # processor time: what the server spends, whatever else the machine is doing
            t = time.thread_time()
            got = call()
            into.append(time.thread_time() - t)
            return got
        for i in range(AGENTS):
            self.assertEqual(timed(claims, lambda i=i: self.claim(i))["status"], "ok")
        for _ in range(20):
            got = timed(lists, lambda: self.store.list(REPO))
        self.assertEqual((got["count"], "overlaps" in got), (AGENTS, False))
        for name, took in (("claim", claims), ("list", lists)):
            middle = sorted(took)[len(took) // 2]
            self.assertLess(middle, LIMIT_S, f"{name}: {middle * 1e3:.1f} ms")
        for wanted in ("services/team7/module0/handler_0.py", "services/team7/module1/deep/x.py", "services/team7",
                       "services/*/module2/handler_2.py", "SERVICES/TEAM7/MODULE0/HANDLER_0.PY",
                       "/work/app/services/team7/module0/handler_0.py", "*"):
            with self.subTest(wanted):
                got = self.claim("late", paths=[wanted])
                self.assertEqual(got["status"], "conflict")
                self.assertIn("agent-7", [c["owner"] for c in got["conflicts"]])
        self.assertEqual(self.claim("late", paths=["services/team7/module0/handler_0.pyi"])["status"], "ok")

    def test_fifty_agents_at_once_over_http_are_all_answered(self):
        srv = L.make_server(self.store, "127.0.0.1", 0, token="t")
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        start, got = threading.Barrier(AGENTS), []
        def agent(i):
            c = L.RemoteStore(f"http://127.0.0.1:{srv.server_address[1]}", "t", timeout=30)
            start.wait()
            for call in (lambda: c.claim(f"agent-{i}", "box", REPO, [*paths(i), "shared/one.py"]), lambda: c.list(REPO)):
                try:
                    got.append(call()["status"])
                except L.LeaseError as e:
                    got.append(str(e))
        threads = [threading.Thread(target=agent, args=(i,)) for i in range(AGENTS)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual({s: got.count(s) for s in set(got)}, {"ok": AGENTS + 1, "conflict": AGENTS - 1})

    def test_quick_answers_equal_the_plain_search_in_the_same_order(self):
        r = random.Random(7)
        parts = ["src", "lib", "a", "A", "*", "**", "x*", "?", "[id]", "f.py", "*.py", "sr?"]
        def some():
            return L.split_paths([r.choice(["", "", "", "/"]) + "/".join(r.choices(parts, k=r.randint(1, 4)))
                                  for _ in range(r.randint(1, 7))])
        clashes = 0
        for _ in range(400):
            active = [{"id": f"l{i}", "owner": f"o{r.randint(0, 3)}", "machine": "m", "goal": "", "paths": some(),
                       "repo": r.choice(["app", "x/app", "y/app", "z"])} for i in range(6)]
            want = []
            for a, b in itertools.combinations(active, 2):
                both = [[p, q] for p in a["paths"] for q in b["paths"] if plain_search(p, q)]
                if both and a["owner"] != b["owner"] and L.same_repo(a["repo"], b["repo"]):
                    want.append(([a["id"], b["id"]], both[:5]))
            self.assertEqual([(o["lease_ids"], o["paths"]) for o in L.LeaseStore._overlaps(active)], want)
            mine = some()
            want = [(x["id"], both[:5]) for x in active if x["owner"] != "o1" and L.same_repo(x["repo"], "app")
                    and (both := [[p, q] for p in mine for q in x["paths"] if plain_search(p, q)])]
            got = L.LeaseStore._conflicts(active, "app", mine, "", "o1")
            self.assertEqual([(c["lease_id"], c["reasons"][0]["overlap"]) for c in got], want)
            clashes += len(want)
        self.assertGreater(clashes, 300)

    def test_the_repo_index_is_used_and_every_spelling_of_the_repo_still_clashes(self):
        self.claim(1)
        with self.store._conn() as c:
            asked = []
            c.set_trace_callback(asked.append)
            self.store._active(c, time.time(), REPO)
            c.set_trace_callback(None)
            plan = " ".join(r["detail"] for r in c.execute("EXPLAIN QUERY PLAN " + asked[-1]))
        self.assertIn("leases_repo_idx (repo=? AND expires_at>?)", plan)
        for repo, status in (("app", "conflict"), ("ACME/app.git", "conflict"), ("https://example.com/acme/app", "conflict"),
                             ("other/app", "ok"), ("acme/app2", "ok")):
            with self.subTest(repo):
                self.assertEqual(self.store.check(repo, paths(1))["status"], status)

    def test_one_connection_serves_every_call_and_close_lets_go(self):
        opened, real = [], sqlite3.connect
        self.addCleanup(setattr, sqlite3, "connect", real)
        sqlite3.connect = lambda *a, **k: opened.append(a[0]) or real(*a, **k)
        store = self.open("one.sqlite")
        for i in range(5):
            self.claim(i, store)
            store.list(REPO)
        self.assertEqual(len(opened), 1)
        with store._conn() as c:
            self.assertEqual([c.execute(f"PRAGMA {p}").fetchone()[0] for p in ("journal_mode", "synchronous", "busy_timeout")],
                             ["wal", 1, 10000])
        store.close()
        self.assertFalse(os.path.exists(store.db_path + "-wal"), "the last connection out folds the log away")
        self.assertEqual((store.list(REPO)["count"], len(opened)), (5, 2))

    def test_another_file_at_the_path_is_opened_and_a_failed_claim_leaves_no_lock(self):
        self.claim(1)
        self.store.close()
        self.claim(1)
        for end in ("", "-wal", "-shm"):
            if os.path.exists(self.store.db_path + end):
                os.unlink(self.store.db_path + end)
        self.assertEqual(self.store.list(REPO)["count"], 0)
        self.assertEqual(self.claim(2, lease_id="ls-x")["status"], "ok")
        with self.assertRaises(L.LeaseError):
            self.claim(3, lease_id="ls-x")
        with self.assertRaises(sqlite3.Error):
            self.claim(3, branch=object())   # refused by SQLite in the middle of the transaction
        self.assertEqual(self.claim(4)["status"], "ok")
        self.store.db_path = os.path.join(self.tmp, "second.sqlite")
        self.assertEqual(self.store.list(REPO)["count"], 0)

    @unittest.skipUnless(hasattr(os, "fork"), "needs fork")
    def test_a_forked_child_opens_its_own_connection(self):
        self.claim(1)
        parents = self.store._db
        pid = os.fork()
        if not pid:
            code = 1
            try:
                code = int(self.store.list(REPO)["count"] != 1 or self.store._db is parents)
            finally:
                os._exit(code)
        self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), 0)
        self.assertEqual(self.claim(2)["status"], "ok")


if __name__ == "__main__":
    unittest.main()
