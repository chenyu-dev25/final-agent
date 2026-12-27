"""Isolated worker, event stream and task view tests. No network or model."""
import json
from pathlib import Path
import queue
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import adapters
from engine import Engine
import server


class TimingTests(unittest.TestCase):
    def setUp(self):
        self.home = self.enterContext(tempfile.TemporaryDirectory())
        self.engine = Engine()
        self.adapter = adapters.PiAdapter(cli=str(Path(adapters.__file__).with_name("fake_pi.py")))
        self.enterContext(patch.multiple(server, _engine=self.engine, _state_store=None,
            _adapter=self.adapter, _router_llm=None, _desk=None, _portrait=None, _hermes_memory=Mock(),
            _prompt_token=None, _events=[], _event_seq=0, _live_output={},
            _input_q=queue.Queue(), _router_loop_running=threading.Event(),
            _active_timers={}, _latest_timing={}))
        self.task = self.engine.create("first", request_id="first", workspace=self.home)
        self.engine.mark_running(self.task.id)

    def api(self, path):
        handler = object.__new__(server.Handler)
        handler.path, handler.headers = "/api/" + path, {}
        with patch.object(handler, "_json") as response:
            handler.do_GET()
            return response.call_args.args[0]

    def test_process_to_delivery_and_resume(self):
        received = {"first": time.time() - 5, "second": time.time() - 3, "extra": time.time() - 1}
        server.append_event("user", "first", request_id="first", time=received["first"])
        server.run_task_rounds(self.task.id)
        for request in ("second", "extra"):
            server.append_event("user", request, request_id=request, time=received[request])
            self.engine.append(self.task.id, request, request_id=request)
        server.append_event("user", "unrelated", request_id="other")
        server.run_task_rounds(self.task.id)
        events = self.api("events?since=0")["events"]
        for rnd, request in enumerate(["first", "extra"]):
            phases = [e for e in events if e["kind"] == "agent_timing" and e["round"] == rnd]
            self.assertEqual([e["timing"]["phase"] for e in phases], ["starting", "running", "returning"])
            self.assertEqual({e["request_id"] for e in phases}, {request})
            self.assertIsNone(phases[0]["timing"]["launch_ms"])
            self.assertIsNone(phases[1]["timing"]["run_ms"])
            self.assertIsNone(phases[2]["timing"]["return_ms"])
            delivery, = [json.loads(e["text"]) for e in events if e["kind"] == "delivery" and e["round"] == rnd]
            self.assertTrue(delivery["ok"])
            final = delivery["execution"]["timing"]
            self.assertEqual(final["phase"], "done")
            expected = round((final["started_at"] - received[request]) * 1000)
            self.assertEqual(final["dispatch_ms"], expected)
            self.assertEqual({e["timing"]["dispatch_ms"] for e in phases}, {expected})
            self.assertGreater(final["run_ms"], 0)
            self.assertEqual(sum(final[k] for k in ["launch_ms", "run_ms", "return_ms"]), final["elapsed_ms"])
            self.assertEqual(phases[-1]["timing"]["elapsed_ms"], final["launch_ms"] + final["run_ms"])
        self.assertFalse(server._active_timers)
        self.assertEqual(self.api("tasks.json")["tasks"][0]["timing"], final)
        server._latest_timing.clear()
        server._events[:] = [e for e in events if e["kind"] not in server._SKIP_PERSIST_KINDS]
        server._recover_deliveries()
        self.assertEqual(self.api("tasks.json")["tasks"][0]["timing"], final)

    def test_user_timestamp_survives_retry_and_replay(self):
        saved = []
        store = Mock()
        store.save_event.side_effect = lambda event: saved.append(json.loads(json.dumps(event)))
        with patch.object(server, "_state_store", store), patch.object(server.time, "time", return_value=100):
            self.assertEqual(server._record_request("first", "first"), "new")
            server.append_event("user", "direct", request_id="direct")
        self.assertEqual([event["time"] for event in saved], [100, 100])
        server._restore_events(saved)
        with patch.object(server.time, "time", return_value=101.25):
            self.assertEqual(server._record_request("first", "first"), "duplicate")
            timer = server._RoundTimer(self.task, "first")
            starting = timer.mark("starting")
        self.assertEqual(starting["dispatch_ms"], 1250)
        self.assertEqual(self.api("tasks.json")["tasks"][0]["timing"], starting)
        self.assertEqual(self.api("events?since=0")["events"][0]["time"], 100)
        self.assertEqual(timer.mark("stopped")["dispatch_ms"], 1250)

    def test_dispatch_rejects_bad_or_missing_receipt(self):
        user = dict(kind="user", request_id="first")
        for event in (user, dict(user, kind="router", time=99), dict(user, request_id="other", time=99),
                      dict(user, task_id="other", time=99), dict(user, round=1, time=99),
                      *(dict(user, time=t) for t in (None, True, "99", 0, -1, float("nan"), float("inf"), 101))):
            with self.subTest(event=event), patch.object(server.time, "time", return_value=100):
                server._events[:] = [event]
                timer = server._RoundTimer(self.task, "first")
                self.assertIsNone(timer.mark("starting")["dispatch_ms"])
                timer.mark("stopped")

    def test_no_borrowing_when_last_request_is_unknown_or_reused(self):
        server.append_event("user", "first", request_id="first")
        server.append_event("user", "second", request_id="second")
        self.task.round = 1
        for ids in ([], ["first"], ["second", "missing"], ["second", ""]):
            with self.subTest(ids=ids):
                self.task.round_request_ids[1] = ids
                timer = server._RoundTimer(self.task, "first")
                self.assertIsNone(timer.mark("starting")["dispatch_ms"])
                timer.mark("stopped")

    def test_report_queue_is_part_of_return_time(self):
        server._router_loop_running.set()
        server.run_task_rounds(self.task.id)
        queued = self.api("tasks.json")["tasks"][0]["timing"]
        self.assertEqual(queued["phase"], "returning")
        server.handle_worker_report(server._input_q.get_nowait())
        done = self.api("tasks.json")["tasks"][0]["timing"]
        self.assertEqual(done["phase"], "done")
        self.assertEqual(queued["run_ms"], done["run_ms"])
        self.assertEqual(done["elapsed_ms"] - queued["elapsed_ms"], done["return_ms"])

    def test_failed_spawn_does_not_claim_execution(self):
        with patch.object(adapters.subprocess, "Popen", side_effect=OSError("unavailable")):
            server.run_task_rounds(self.task.id)
        times = [e["timing"]["phase"] for e in server._events if e["kind"] == "agent_timing"]
        self.assertNotIn("running", times)
        d, = [json.loads(e["text"]) for e in server._events if e["kind"] == "delivery"]
        self.assertFalse(d["ok"])
        self.assertIsNone(d["execution"]["timing"]["run_ms"])

    def test_cancel_and_late_old_round_do_not_replace_current(self):
        timer = server._RoundTimer(self.task, "first")
        timer.mark("starting")
        self.task.round = 1
        newer = server._RoundTimer(self.task, "two")
        newer.mark("starting")
        newer.mark("stopped")
        timer.mark("done")
        self.assertEqual(self.api("tasks.json")["tasks"][0]["timing"]["phase"], "stopped")
        self.assertFalse(server._active_timers)
