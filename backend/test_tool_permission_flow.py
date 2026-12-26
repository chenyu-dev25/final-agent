"""Exercise the desktop permission endpoint against a real adapter and an inert ACP peer."""
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
import os
from pathlib import Path
from queue import Queue
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import adapters
from engine import COMPLETED, FAILED, RUNNING, Engine
import server
from state_store import StateStore
import tool_permissions


SID = "02e3f099-91a6-4835-9148-50ca551a5491"
TARGET = "pending-only-document.txt"

# The fake CLI never opens TARGET or executes a tool. Its only trace is the
# decision received over stdin, outside the task workspace in a temporary HOME.
PEER = r"""
import json, sys
from pathlib import Path

def send(**fields):
    print(json.dumps(dict(jsonrpc="2.0", **fields)), flush=True)

assert sys.argv[1:] == ["acp", "--stdio"]
for method in ("initialize", "session/new", "session/prompt"):
    msg = json.loads(sys.stdin.readline())
    assert msg["method"] == method
    if method == "initialize":
        send(id=msg["id"], result=dict(agentCapabilities={}))
    elif method == "session/new":
        send(id=msg["id"], result=dict(sessionId=sid))
    else:
        assert msg["params"]["sessionId"] == sid
        send(id=71, method="session/request_permission", params=dict(
            sessionId=sid, toolCall=dict(toolCallId="c1", kind="read", rawInput=dict(path=target)),
            options=[dict(kind="allow_always", optionId="remember"), dict(kind="allow_once", optionId="once")]))
        answer = json.loads(sys.stdin.readline())
        assert answer["id"] == 71
        with (Path.home() / "answer.json").open("x") as trace:
            json.dump(answer["result"]["outcome"], trace)
        if answer["result"]["outcome"] == dict(outcome="selected", optionId="once"):
            send(method="session/update", params=dict(sessionId=sid, update=dict(
                sessionUpdate="agent_message_chunk", content=dict(type="text", text="peer done"))))
            send(id=msg["id"], result=dict(stopReason="end_turn"))
"""


class ToolPermissionFlow(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, clear=True, HOME=str(self.home),
                                     PATH=str(self.home), FA_OUT_DIR=str(self.home / "out")))
        cli = self.home / "peer"
        cli.write_text(f"#!{sys.executable}\nsid={SID!r}\ntarget={TARGET!r}\n" + PEER)
        cli.chmod(0o700)
        self.enterContext(patch.object(adapters, "resolve_runtime_bin", return_value=str(cli)))
        self.store = StateStore(self.home / "state.sqlite3")
        self.addCleanup(self.store.close)
        adapter = adapters.PiAdapter(timeout=10, stop_grace=0.1)
        # Stop at the report queue so no model, verifier or memory service runs.
        running = threading.Event()
        running.set()
        self.enterContext(patch.multiple(
            server, _engine=Engine(store=self.store), _state_store=self.store, _adapter=adapter,
            _events=[], _event_seq=0, _live_output={}, _input_q=Queue(), _router_loop_running=running,
            _shutting_down=threading.Event(), _prompt_token=b"desktop",
            _tool_permissions=tool_permissions.ToolPermissions(timeout=8)))
        http = self.enterContext(server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler))
        threading.Thread(target=http.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(http.shutdown)
        self.client = HTTPConnection("127.0.0.1", http.server_port, timeout=3)
        self.addCleanup(self.client.close)
        self.pool = self.enterContext(ThreadPoolExecutor(max_workers=1))
        self.addCleanup(adapter.shutdown)

    def api(self, body=None, *, token="desktop", status=200):
        headers = {"X-FA-Prompt-Token": token, "Content-Type": "application/json"}
        if body is None:
            self.client.request("GET", "/api/tasks.json", headers=headers)
        else:
            self.client.request("POST", "/api/tool-permission", json.dumps(body), headers)
        response = self.client.getresponse()
        data = json.load(response)
        self.assertEqual(response.status, status, data)
        if body is None:
            row, = data["tasks"]
            return row
        return data

    def assert_private(self, task_id, permission_id):
        history = [self.store.load_tasks(), self.store.load_events(), self.store.load_task_runs(task_id),
                   self.store.worker_stream(task_id, 0), server._events, server._live_output]
        self.assertNotIn(TARGET, repr(history))
        self.assertNotIn(permission_id, repr(history))

    def exercise(self, allow):
        task = server._engine.create("检查文档", "req", runtime="antigravity", routing_mode="runtime_default")
        server._engine.mark_running(task.id)
        worker = self.pool.submit(server._run_one_round, task.id, task.text, 0, "req")
        deadline = time.monotonic() + 5
        while "permission" not in (row := self.api()):
            if worker.done():
                self.fail(f"Worker exited before requesting permission: {worker.result()}, {row}")
            if time.monotonic() >= deadline:
                self.fail("Permission did not appear on the task")
            time.sleep(0.02)

        self.assertEqual((row["id"], row["round"], row["state"], row["native_id"]), (task.id, 0, RUNNING, SID))
        pending = row["permission"]
        self.assertTrue(pending["id"])
        self.assertEqual(pending, dict(id=pending["id"], round=0, tool="读取文件",
                                      detail=str(self.home / "out" / task.id / TARGET)))
        self.assertNotIn("permission", self.api(token="wrong"))
        decision = dict(task_id=task.id, id=pending["id"], round=0, allow=allow)
        self.api(decision, token="wrong", status=403)
        self.api(dict(decision, allow=1), status=400)
        self.api(dict(decision, round=1), status=409)
        self.api(dict(decision, id="stale"), status=409)
        self.assertEqual(self.api()["permission"], pending)
        self.assertFalse(worker.done())
        self.assert_private(task.id, pending["id"])

        self.assertTrue(self.api(decision)["ok"])
        self.api(dict(decision, allow=not allow), status=409)
        self.assertTrue(worker.result(timeout=5))
        outcome = json.loads((self.home / "answer.json").read_text())
        self.assertEqual(outcome, dict(outcome="selected", optionId="once") if allow else dict(outcome="cancelled"))
        row = self.api()
        self.assertNotIn("permission", row)
        self.assertEqual((row["id"], row["round"], row["native_id"]), (task.id, 0, SID))
        self.assertEqual(row["state"], COMPLETED if allow else FAILED)
        report = server._input_q.get_nowait()
        self.assertEqual((report["task_id"], report["round"], report["request_id"], report["ok"]),
                         (task.id, 0, "req", allow))
        self.assertEqual(report["output"], "peer done" if allow else tool_permissions.DECLINED)
        self.assertTrue(server._input_q.empty())
        self.assert_private(task.id, pending["id"])

    def test_allow_once_resumes_the_live_prompt(self):
        self.exercise(True)

    def test_deny_cancels_the_live_prompt(self):
        self.exercise(False)


class PermissionLifetime(unittest.TestCase):
    def setUp(self):
        self.perms = tool_permissions.ToolPermissions(timeout=3)
        self.engine = Engine()
        self.task = self.engine.create("查看内容", "req", runtime="antigravity")
        self.engine.mark_running(self.task.id)
        self.info = dict(tool="读取文件", detail="document")
        self.pool = self.enterContext(ThreadPoolExecutor(max_workers=3))

    def pending(self, task, current):
        result = self.pool.submit(self.perms.request, task, self.info, current)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            row = task.view()
            self.perms.attach([row])
            if p := row.get("permission"):
                return result, dict(task_id=task.id, id=p["id"], round=p["round"], allow=True)
            time.sleep(.01)
        self.fail("No live permission for this round")

    def test_concurrent_tasks_cannot_share_a_grant(self):
        other = self.engine.create("查看文档", "other", runtime="antigravity")
        self.engine.mark_running(other.id)
        first, one = self.pending(self.task, lambda: True)
        second, two = self.pending(other, lambda: True)
        self.assertFalse(self.perms.respond(dict(one, task_id=other.id)))
        self.assertFalse(self.perms.respond(dict(two, task_id=self.task.id)))
        self.assertTrue(self.perms.respond(dict(two, allow=False)))
        self.assertIs(second.result(1), False)
        self.assertFalse(first.done())
        self.assertTrue(self.perms.respond(one))
        self.assertIs(first.result(1), True)
        again, three = self.pending(self.task, lambda: True)
        self.assertNotEqual(three["id"], one["id"])
        self.assertFalse(self.perms.respond(one))
        self.assertTrue(self.perms.respond(dict(three, allow=False)))
        self.assertIs(again.result(1), False)

    def test_stale_session_stopped_or_expired(self):
        alive = threading.Event()
        alive.set()
        future, choice = self.pending(self.task, alive.is_set)
        for update in (dict(session_id="new"), dict(round=1), dict(state="stopping")):
            row = dict(self.task.view(), **update)
            self.perms.attach([row])
            self.assertNotIn("permission", row)
        alive.clear()
        self.assertFalse(self.perms.respond(choice))
        self.assertIsNone(future.result(1))
        self.perms.timeout = .1
        future, choice = self.pending(self.task, lambda: True)
        self.assertIsNone(future.result(1))
        self.assertFalse(self.perms.respond(choice))
        row = self.task.view()
        self.perms.attach([row])
        self.assertNotIn("permission", row)
