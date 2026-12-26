"""Default-only dispatch, bounded independent sessions and optional packaged Pi test."""
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from http.server import ThreadingHTTPServer

import adapters
import runtime_policy as policy
import server
from engine import Engine
from state_store import StateStore
from test_runtime_probe import Fixture
from worker_queue import WorkerQueue


class FixedAgentTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), FA_OUT_DIR=str(self.home/"tasks")))
        self.enterContext(patch.multiple(server, _engine=Engine(), _effects=Mock(), _events=[], _event_seq=0,
                                         _task_busy=set(), _state_store=None, _router_llm=None, _adapter=Mock()))

    def test_sources_follow_default_and_respect_source_override(self):
        for rt in ("dsh", "pi", "codex"):
            policy.save(dict(revision=policy.read()["revision"], allowed=["dsh","pi","codex"],
                             defaultRuntime=rt), adapters.AGENT_RUNTIMES)
            tid = server._dispatch_automation_item({"prompt":"write notes"})
            self.assertEqual(server._engine.get(tid).runtime, rt)
            self.assertEqual(server._source_runtime("default"), rt)
            self.assertEqual(server._source_runtime("pi"), "pi")

    def test_unsolicited_switch_refused(self):
        task = server._engine.create("review",runtime="pi")
        for text in ("继续完善报告", "不要换成 DSH", "比较 DSH 和 Pi"):
            host = server._make_orchestrator_host("r3", text, task_hint=task.id)
            result, = host.execute("orchestrator_route", {"decisions":[dict(
                kind="switch_runtime", ticket_id=task.id, target_runtime="dsh")]})["results"]
            self.assertIn("refused", result)
        self.assertEqual(task.runtime, "pi")
        self.assertFalse(task.runtime_history)

    def test_new_default_does_not_move_existing_task(self):
        task = server._engine.create("review", runtime="pi")
        session = task.session_id
        server._engine.report(task.id, True, "done")
        policy.save(dict(revision=0, allowed=["pi", "dsh"], defaultRuntime="dsh"), adapters.AGENT_RUNTIMES)
        server._continue_task(task.id, "continue", "r2", "", None)
        self.assertEqual((task.runtime, task.session_id, len(server._engine.snapshot())), ("pi", session, 1))
        self.assertEqual(server._select_smart_runtime("new", llm_runtime="codex"), "dsh")

    def test_parallel_capacity_and_conflicting_workspaces(self):
        queue = WorkerQueue(limit=2)
        gate, free = threading.Event(), threading.Event()
        events = [threading.Event() for _ in range(4)]
        queue.submit("/work/project", lambda: (events[0].set(), gate.wait(5)))
        queue.submit("/work/project/sub", events[1].set)
        queue.submit("/work/other", lambda: (events[2].set(), free.wait(5)))
        queue.submit("/work/unrelated", events[3].set)
        try:
            self.assertTrue(events[0].wait(2) and events[2].wait(2))
            self.assertFalse(events[1].is_set() or events[3].is_set())
            free.set()
            self.assertTrue(events[3].wait(2))
            self.assertFalse(events[1].is_set())
        finally:
            gate.set()
            free.set()
        self.assertTrue(events[1].wait(2))

    def test_stopping_queued_task_does_not_start_cli(self):
        queue = WorkerQueue(limit=1)
        gate, done = threading.Event(), threading.Event()
        queue.submit("/busy", lambda: gate.wait(5))
        task = server._engine.create("wait")
        with patch.object(server, "_workers", queue), patch.object(server, "run_task_rounds") as run:
            server.launch_worker(task.id)
            self.assertEqual(task.state, "queued")
            server._engine.begin_stop(task.id)
            server._engine.finish_stop(task.id)
            queue.submit("/next", done.set)
            gate.set()
            self.assertTrue(done.wait(2))
            self.assertNotIn(task.id, server._task_busy)
            run.assert_not_called()

    @unittest.skipUnless(os.environ.get("FA_TEST_PI"), "requires a packaged Pi executable")
    def test_packaged_pi_probe_and_session_after_restart(self):
        binary = os.environ["FA_TEST_PI"]
        self.enterContext(patch.dict(os.environ, {"HOME":str(self.home), "PATH":"/usr/bin:/bin",
                                    "TMPDIR":str(self.home), "LANG":"en_US.UTF-8"}, clear=True))
        self.enterContext(patch.multiple(adapters, _PACKAGED_PI=binary, _find_binary=lambda _: None))
        self.assertTrue(adapters._probe_one_runtime("pi")["builtin"])
        self.assertEqual(adapters._probe_one_runtime("pi", False)["status"], "needs_auth")
        api = self.enterContext(ThreadingHTTPServer(("127.0.0.1",0), Fixture))
        api.calls, api.actual = [], None
        threading.Thread(target=api.serve_forever, daemon=True).start()
        self.addCleanup(api.shutdown)
        model = "org/small"
        draft = dict(name="Local test", url=f"http://127.0.0.1:{api.server_port}/v1",
                     key="test-secret", agents=["pi"], models=[model])
        receipt = policy.probe(dict(probe="check", draft=draft, revision=0, agent="pi", model=model))
        self.assertEqual(receipt["status"], "ok")
        policy.save(dict(allowed=["pi"], defaultRuntime="pi", revision=0, add=draft,
                         receipts=[receipt]), adapters.AGENT_RUNTIMES)
        self.assertTrue(adapters._probe_one_runtime("pi", False)["ready"])
        db = self.home/"isolated.sqlite3"
        self.enterContext(patch.object(server, "handle_worker_report"))
        for i in range(2):
            store = StateStore(db)
            adapter = adapters.PiAdapter(timeout=30)
            self.addCleanup(adapter.shutdown)
            with patch.multiple(server, _adapter=adapter, _state_store=store, _engine=Engine(store=store),
                                 _live_output={}, classify_with_squilla=lambda _: None):
                try:
                    if not i:
                        server.handle_line("帮我生成一份周报 session-test", "r1",
                                           tier_models=dict(fast=model,standard=model,pro=model))
                        task, = server._engine.snapshot()
                        tid, sid = task.id, task.session_id
                    else:
                        server.handle_line("继续", "r2", task_hint=tid)
                    server.run_task_rounds(tid)
                    current = server._engine.get(tid)
                    self.assertEqual(current.state, "completed", current.error)
                    self.assertEqual((current.runtime,current.model,current.session_id), ("pi",model,sid))
                    self.assertEqual(current.result.strip(), "OK")
                    self.assertEqual(api.calls[-1][2]["model"], model)
                finally:
                    store.close()
        self.assertIn("session-test", str(api.calls[-1][2]["messages"]))
        self.assertEqual(len(api.calls), 3)
        self.assertFalse((self.home/".pi/agent/models.json").exists())
