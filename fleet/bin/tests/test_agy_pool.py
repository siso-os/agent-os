"""agy-pool: many agents share one agy, and nothing of one agent's reaches another. A fake agy speaks ACP."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest

SLOW = 90  # seconds; every wait ends as soon as the thing happens, and a starved CI machine needs the rest
POOL = Path(__file__).resolve().parents[1] / "agy-pool"
AGY = '''import json, os, sys, threading
def say(m): print(json.dumps(m), flush=True)
def log(*what): open(os.environ["FAKE_LOG"], "a").write(json.dumps([os.getpid(), *what]) + "\\n")
log("start", sorted(os.environ))
n = 0
deferred = []
for line in sys.stdin:
    m = json.loads(line); method, i, p = m.get("method"), m.get("id"), m.get("params") or {}
    s = p.get("sessionId")
    if method is None:
        log("answered", i, m.get("result"))
        if "result" in m: say({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": m["result"]["for"], "text": "allowed"}})
    elif method == "initialize": say({"id": i, "result": {"hello": p}})
    elif method == "session/new":
        n += 1; s = f"{os.getpid()}-{n}"
        say({"method": "session/update", "params": {"sessionId": s, "text": "before the answer"}})
        if p.get("interleave"):
            deferred.append((i, s))
            if len(deferred) == 2:
                for rid, sid in reversed(deferred):
                    say({"id": rid, "result": {"sessionId": sid}})
            continue
        say({"id": i, "result": {"sessionId": s}})
    elif method in ("session/load", "session/resume"):
        log(method, s)
        if p.get("wait"): continue
        if p.get("fail"):
            say({"id": i, "error": {"code": -32602, "message": "missing session"}})
            continue
        say({"method": "session/update", "params": {"sessionId": s, "text": "history"}})
        say({"id": i, "result": {}})
    elif method == "session/prompt":
        if p["text"] == "die": os._exit(1)
        if p["text"] == "stay": continue
        if p["text"] == "ask for a stranger": say({"id": "perm-2", "method": "session/request_permission", "params": {"sessionId": "gone"}})
        if p["text"] == "ask": say({"id": "perm-1", "method": "session/request_permission", "params": {"sessionId": s}})
        if p["text"] == "late":
            say({"method": "session/update", "params": {"sessionId": p["gone"], "text": "stale"}})
            say({"id": "late", "method": "session/request_permission", "params": {"sessionId": p["gone"]}})
        if p["text"] == "unscoped": say({"id": "term", "method": "terminal/create", "params": {}})
        if p["text"] == "cancel question": say({"method": "$/cancel_request", "params": {"requestId": "perm-1"}})
        say({"method": "session/update", "params": {"sessionId": s, "text": "echo " + p["text"]}})
        say({"id": i, "result": {"stopReason": "end_turn"}})
    else: log(method, s or p.get("requestId")); i is not None and say({"id": i, "result": {}})
log("eof")
'''


class Agent:
    """T3's side of one agent, on the pool's socket."""

    def __init__(self, sock):
        self.s = socket.socket(socket.AF_UNIX)
        self.s.settimeout(SLOW)
        self.s.connect(str(sock))
        self.lines = self.s.makefile("r")

    def send(self, **m):
        self.s.sendall(json.dumps(m).encode() + b"\n")

    def ask(self, method, i=1, **params):
        """The answer, and what arrived before it. Every agent uses the same ids, as T3 does."""
        self.send(id=i, method=method, params=params)
        seen = []
        while line := self.lines.readline():
            m = json.loads(line)
            if m.get("id") == i and "method" not in m:
                return m.get("result"), seen
            seen.append(m)
        return None, seen

    def open(self, hello="t3"):
        self.ask("initialize", 0, client=hello)
        answer, before = self.ask("session/new", cwd="/tmp")
        self.session, self.early = answer["sessionId"], before or [json.loads(self.lines.readline())]
        return self

    def close(self):
        self.lines.close()
        self.s.close()


class AgyPool(unittest.TestCase):
    def setUp(self):
        self.start_pool()

    def start_pool(self):
        home = tempfile.TemporaryDirectory(dir="/tmp" if sys.platform == "darwin" else None)  # a socket path holds 104 characters
        self.addCleanup(home.cleanup)
        self.home, self.log = Path(home.name), Path(home.name, "log")
        Path(home.name, "agy.py").write_text(AGY)
        self.addCleanup(self.check_reaped)
        self.serve()

    def serve(self, per=3, idle=30):
        self.sock = self.home / f"{per}.sock"
        self.server = subprocess.Popen(
            [sys.executable, str(POOL), "serve", str(self.sock), sys.executable, str(self.home / "agy.py")],
            env={**os.environ, "FAKE_LOG": str(self.log), "AGY_POOL_PER": str(per), "AGY_POOL_IDLE": str(idle)})
        self.addCleanup(self.stop, self.server, self.sock)
        self.until(self.listening)

    def stop(self, server, sock):
        server.terminate()
        try:
            self.assertEqual(server.wait(10), 0)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()
            raise
        self.assertFalse(sock.exists())

    def check_reaped(self):
        # Cleanup runs after the servers exit and before TemporaryDirectory removes the log.
        for pid, *_ in self.logged("start"):
            with self.assertRaises(ProcessLookupError, msg=f"worker {pid} survived the pool"):
                os.kill(pid, 0)

    def listening(self):
        with socket.socket(socket.AF_UNIX) as s:
            return s.connect_ex(str(self.sock)) == 0

    def until(self, true, within=SLOW):
        end = time.monotonic() + within
        while not true():
            self.assertLess(time.monotonic(), end, "waited too long")
            time.sleep(.02)

    def agent(self, **kw):
        a = Agent(self.sock)
        self.addCleanup(a.close)
        return a.open(**kw)

    def logged(self, what):
        rows = [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []
        return [r for r in rows if r[1] == what]

    def test_agents_share_a_process_until_it_is_full(self):
        four = [self.agent() for _ in range(4)]
        self.assertEqual([len({a.session.split("-")[0] for a in four[:3]}), len(self.logged("start"))], [1, 2])
        self.assertEqual(len({a.session for a in four}), 4)

    def test_each_agent_hears_only_its_own_session_though_the_ids_are_the_same(self):
        agents = [self.agent() for _ in range(3)]
        for a in agents:
            a.send(id=7, method="session/prompt", params={"sessionId": a.session, "text": a.session})
        for a in agents:
            update, answer = json.loads(a.lines.readline()), json.loads(a.lines.readline())
            self.assertEqual(update["params"], {"sessionId": a.session, "text": "echo " + a.session})
            self.assertEqual((answer["id"], answer["result"]["stopReason"]), (7, "end_turn"))

    def test_an_update_sent_before_the_session_is_known_still_arrives(self):
        for a in (self.agent(), self.agent()):
            self.assertEqual([m["params"] for m in a.early], [{"sessionId": a.session, "text": "before the answer"}])

    def test_simultaneous_session_opens_match_early_notifications_in_reverse_reply_order(self):
        clients = [self.agent(), self.agent()]
        for c in clients:
            c.send(method="session/new", id=8, params={"interleave": True})
        sessions = []
        for c in clients:
            pair = [json.loads(c.lines.readline()) for _ in range(2)]
            answer = next(m for m in pair if m.get("id") == 8)
            early = next(m for m in pair if m.get("method") == "session/update")
            sessions.append(answer["result"]["sessionId"])
            self.assertEqual(early["params"]["sessionId"], sessions[-1])
        self.assertNotEqual(*sessions)

    def test_a_resumed_session_sends_its_history_to_the_agent_that_resumed_it(self):
        self.agent()
        b = Agent(self.sock)
        self.addCleanup(b.close)
        b.ask("initialize", 0, client="t3")
        self.assertEqual([m["params"]["text"] for m in b.ask("session/resume", sessionId="old")[1]], ["history"])

    def test_a_permission_question_goes_to_its_agent_and_the_answer_back(self):
        a, b = self.agent(), self.agent()
        _, seen = b.ask("session/prompt", sessionId=b.session, text="ask")
        self.assertIn("perm-1", [m.get("id") for m in seen])
        b.send(id="perm-1", result={"for": b.session})
        self.assertEqual(json.loads(b.lines.readline())["params"]["text"], "allowed")
        self.assertEqual(a.ask("session/prompt", sessionId=a.session, text="x")[1][-1]["params"]["text"], "echo x")

    def test_a_question_nobody_can_answer_is_refused(self):
        self.agent()
        b = self.agent()
        b.ask("session/prompt", sessionId=b.session, text="ask for a stranger")
        self.until(lambda: self.logged("answered"))
        self.assertEqual(self.logged("answered")[0][2:], ["perm-2", None])

    def test_late_requests_and_updates_never_reach_the_survivor(self):
        a, b = self.agent(), self.agent()
        a.close()
        self.until(lambda: self.logged("session/close"))
        _, seen = b.ask("session/prompt", sessionId=b.session, text="late", gone=a.session)
        self.assertEqual([m["params"]["sessionId"] for m in seen], [b.session])
        self.until(lambda: self.logged("answered"))
        self.assertEqual(self.logged("answered")[0][2:], ["late", None])

    def test_unscoped_terminal_request_is_refused(self):
        a, b = self.agent(), self.agent()
        for client in (a, b):
            _, seen = client.ask("session/prompt", sessionId=client.session,
                                 text="unscoped" if client is a else "ok")
            self.assertEqual([m["method"] for m in seen], ["session/update"])
        self.until(lambda: self.logged("answered"))
        self.assertEqual(self.logged("answered")[0][2:], ["term", None])

    def test_other_client_cannot_claim_prompt_cancel_or_close_a_live_session(self):
        a, b = self.agent(), self.agent()
        for method in ("session/load", "session/resume", "session/prompt", "session/close"):
            with self.subTest(method=method):
                self.assertEqual(b.ask(method, sessionId=a.session, text="x"), (None, []))
        b.send(method="session/cancel", params={"sessionId": a.session})
        b.close()
        self.until(lambda: self.logged("session/close"))
        self.assertEqual([r[2] for r in self.logged("session/cancel")], [b.session])
        self.assertEqual([r[2] for r in self.logged("session/close")], [b.session])
        self.assertEqual(a.ask("session/prompt", sessionId=a.session, text="mine")[1][-1]["params"]["text"], "echo mine")

    def test_failed_load_does_not_reserve_or_close_the_requested_session(self):
        a, b = self.agent(), self.agent()
        self.assertEqual(a.ask("session/load", sessionId="old", fail=True), (None, []))
        a.close()
        self.until(lambda: self.logged("session/close"))
        self.assertEqual([r[2] for r in self.logged("session/close")], [a.session])
        self.assertEqual(b.ask("session/resume", sessionId="old")[1][0]["params"]["text"], "history")

    def test_pending_load_reserves_the_session_only_until_disconnect(self):
        a, b = self.agent(), self.agent()
        a.send(method="session/load", id=9, params={"sessionId": "old", "wait": True})
        self.until(lambda: self.logged("session/load"))
        self.assertEqual(b.ask("session/resume", sessionId="old"), (None, []))
        a.close()
        self.until(lambda: self.logged("session/close"))
        self.assertEqual(b.ask("session/resume", sessionId="old")[1][0]["params"]["text"], "history")

    def test_disconnecting_refuses_a_pending_permission(self):
        a, b = self.agent(), self.agent()
        a.ask("session/prompt", sessionId=a.session, text="ask")
        a.close()
        self.until(lambda: self.logged("session/close"))
        b.send(id="perm-1", result={"for": b.session})
        b.ask("session/prompt", sessionId=b.session, text="sync")
        self.assertEqual([r[2:] for r in self.logged("answered")], [["perm-1", None]])

    def test_only_the_recipient_can_reply_to_a_permission_once(self):
        a, b = self.agent(), self.agent()
        b.ask("session/prompt", sessionId=b.session, text="ask")
        a.send(id="perm-1", result={"for": a.session})
        a.ask("session/prompt", sessionId=a.session, text="sync")
        b.send(id="perm-1", result={"for": b.session})
        b.send(id="perm-1", result={"for": b.session})
        b.ask("session/prompt", sessionId=b.session, text="sync")
        self.assertEqual([r[2:] for r in self.logged("answered")], [["perm-1", {"for": b.session}]])

    def test_server_cancel_goes_only_to_pending_request_owner(self):
        a, b = self.agent(), self.agent()
        a.ask("session/prompt", sessionId=a.session, text="ask")
        _, seen = a.ask("session/prompt", sessionId=a.session, text="cancel question")
        self.assertEqual(seen[0]["method"], "$/cancel_request")
        a.send(id="perm-1", result={"for": a.session})
        a.ask("session/prompt", sessionId=a.session, text="sync")
        self.assertFalse(self.logged("answered"))
        self.assertEqual(len(b.ask("session/prompt", sessionId=b.session, text="sync")[1]), 1)

    def test_cancelling_a_request_cancels_that_agents_request(self):
        a, b = self.agent(), self.agent()
        for x in (a, b):
            x.send(id=7, method="session/prompt", params={"sessionId": x.session, "text": "stay"})
        b.send(method="$/cancel_request", params={"requestId": 7})
        self.until(lambda: self.logged("$/cancel_request"))
        a.send(method="$/cancel_request", params={"requestId": 7})
        self.until(lambda: len(self.logged("$/cancel_request")) == 2)
        first, second = (r[2] for r in self.logged("$/cancel_request"))
        self.assertNotEqual(first, second)
        self.assertNotIn(7, (first, second))

    def test_a_leaving_agent_closes_its_sessions_and_nobody_elses(self):
        a, b = self.agent(), self.agent()
        a.close()
        self.until(lambda: self.logged("session/close"))
        self.assertEqual([[r[1], r[2]] for m in ("session/cancel", "session/close") for r in self.logged(m)],
                         [["session/cancel", a.session], ["session/close", a.session]])
        self.assertEqual(b.ask("session/prompt", sessionId=b.session, text="on")[0], {"stopReason": "end_turn"})

    def test_when_the_shared_process_dies_its_agents_are_told_and_the_next_one_works(self):
        for i in range(10):
            with self.subTest(iteration=i):
                if i:
                    self.start_pool()
                a, b = self.agent(), self.agent()
                a.send(id=3, method="session/prompt", params={"sessionId": a.session, "text": "die"})
                self.assertEqual([a.lines.readline(), b.lines.readline()], ["", ""])
                replacement = self.agent()
                self.assertNotEqual(a.session.split("-")[0], replacement.session.split("-")[0])
                self.assertEqual(len(self.logged("start")), 2)
                self.assertTrue(self.doCleanups())
                self.assertFalse(self.home.exists())

    def test_agents_that_introduce_themselves_differently_do_not_share(self):
        self.assertNotEqual(*(self.agent(hello=h).session.split("-")[0] for h in ("t3", "other")))

    def test_shutdown_reaps_worker_that_hangs_after_eof_with_client_connected(self):
        (self.home / "agy.py").write_text(AGY + "\nimport signal\nsignal.pause()\n")
        agent = self.agent()
        self.server.terminate()
        self.assertEqual(self.server.wait(10), 0)
        self.assertEqual(agent.lines.readline(), "")
        self.assertEqual(self.logged("eof"), [[int(agent.session.split("-")[0]), "eof"]])

    def test_the_server_ends_when_nobody_is_left(self):
        self.serve(per=2, idle=.5)
        self.agent().close()
        self.assertEqual(self.server.wait(SLOW), 0)
        self.assertFalse(self.sock.exists())

    @unittest.skipUnless(sys.platform == "darwin", "launchd and its nc are a Mac's")
    def test_t3s_command_joins_a_pool_that_never_sees_the_threads_login(self):
        fake = self.home / "fake-agy"
        fake.write_text(f"#!/bin/sh\nFAKE_LOG={self.log} exec {sys.executable} {self.home}/agy.py\n")
        fake.chmod(0o755)
        env = {**os.environ, "AGY_POOL_HOME": str(self.home / "p"), "AGY_POOL_IDLE": "1", "AGY_X": "1", "T3CODE_THREAD_ID": "first",
               "T3_ACP_MCP_AUTHORIZATION": "secret-1", "SOME_TOKEN": "secret-2"}
        t3 = subprocess.Popen([str(POOL), str(fake), "acp", "--stdio"], env=env, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True)
        try:
            t3.stdin.write('{"id": 0, "method": "initialize", "params": {}}\n')
            t3.stdin.flush()
            self.assertEqual(json.loads(t3.stdout.readline()), {"id": 0, "result": {"hello": {}}})
            seen = self.logged("start")[0][2]
            self.assertIn("AGY_X", seen)
            self.assertFalse({"T3CODE_THREAD_ID", "T3_ACP_MCP_AUTHORIZATION", "SOME_TOKEN"} & set(seen))
            job = next((self.home / "p").glob("*.plist"))
            self.assertNotIn("secret-", job.read_text())
            self.assertEqual(subprocess.run(["ps", "-o", "comm=", "-p", str(t3.pid)], capture_output=True,
                                            text=True).stdout.strip().split("/")[-1], "nc")
            t3.kill()  # and with its last agent the pool goes, leaving no job or file behind
            self.until(lambda: not list((self.home / "p").iterdir()))
            self.until(lambda: subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/com.siso.agy-pool.{job.stem}"],
                                              capture_output=True).returncode)
        finally:
            for job in (self.home / "p").glob("*.plist"):
                subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/com.siso.agy-pool.{job.stem}"])
            t3.kill()
            t3.communicate()

    def test_anything_but_acp_runs_the_real_agy(self):
        real = self.home / "real"
        real.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
        real.chmod(0o755)
        for args in (["--version"], ["acp", "--help"]):
            out = subprocess.run([str(POOL), str(real), *args], capture_output=True, text=True, timeout=SLOW)
            self.assertEqual(out.stdout.split(), args)


if __name__ == "__main__":
    unittest.main()
