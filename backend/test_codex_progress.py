"""Exercise Codex completion and process boundaries with temporary local CLIs."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import adapters


def event(kind, **fields):
    return f"print({json.dumps(dict(type=kind, **fields))!r}, flush=True)\n"


def answer(**fields):
    return event("item.completed", item=dict(type="agent_message", text="answer", **fields))


START = event("thread.started", thread_id="test-thread") + event("turn.started")
COMPLETE = event("turn.completed")


class CodexProgressTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, HOME=str(self.home)))
        self.adapter = adapters.PiAdapter(timeout=5, stop_grace=.2)

    def invoke(self, script, callback=None):
        self.activity, self.deltas = [], []
        self.completed = callback or Mock()
        cmd = [sys.executable, "-B", "-I", "-c", "import time, sys, signal\n" + script]
        with patch.object(self.adapter, "_command", return_value=cmd):
            result = self.adapter.run("request", "task-session", str(self.home), runtime="codex", task_id="task",
                                      on_activity=self.activity.append, on_delta=self.deltas.append,
                                      on_turn_completed=self.completed)
        self.assertFalse(self.adapter._running)
        return result

    def test_completed_turn_is_observed_before_exit_exactly_once(self):
        marker = self.home / "observed"
        callback = Mock(side_effect=marker.touch)
        script = START + answer(phase="final_answer") + COMPLETE + COMPLETE + """
import os
for _ in range(100):
    if os.path.isfile("observed"):
        sys.exit(0)
    time.sleep(.01)
sys.exit(7)
"""
        result = self.invoke(script, callback)
        callback.assert_called_once_with()
        self.assertTrue(result.ok, result.output)
        self.assertEqual(result.output, "answer")

    def test_exit_error_or_late_failure_overrides_completed_event(self):
        result = self.invoke(START + answer() + COMPLETE + "sys.exit(7)")
        self.assertFalse(result.ok)
        self.assertIn("exit 7", result.output)
        self.completed.assert_called_once_with()
        result = self.invoke(START + answer() + COMPLETE + event("turn.failed"))
        self.assertFalse(result.ok)

    def test_turn_boundary_ignores_late_items_but_not_failure_or_new_turn(self):
        late = event("item.completed", item=dict(type="agent_message", phase="final_answer", text="late"))
        tool = event("item.completed", item=dict(type="command_execution", id="late-tool"))
        body = START + answer(phase="final_answer") + COMPLETE + late + tool + COMPLETE
        result = self.invoke(body)
        self.assertTrue(result.ok, result.output)
        self.assertEqual(result.output, "answer")
        self.assertEqual(self.deltas, ["answer\n"])
        self.assertFalse(self.activity)
        self.completed.assert_called_once_with()
        for failure in (event("turn.failed"), event("error"), event("turn.completed", error="failed")):
            with self.subTest(failure=failure):
                self.assertFalse(self.invoke(body + failure + late + COMPLETE).ok)
        self.assertFalse(self.invoke(START + COMPLETE + late).ok)
        result = self.invoke(body + event("turn.started") + late + COMPLETE)
        self.assertTrue(result.ok, result.output)
        self.assertEqual(result.output, "late")
        self.assertEqual(self.completed.call_count, 2)

    def test_replayed_tool_completion_does_not_extend_deadline(self):
        tool = dict(type="command_execution", id="cmd")
        end = event("item.completed", item=dict(tool, status="completed", exit_code=0))
        replay = end * 8 + event("item.started", item=tool) + event("item.updated", item=dict(tool, aggregated_output="x"))
        with patch.object(adapters._CommandWatchdog, "progress") as progress:
            result = self.invoke(START + replay + answer() + COMPLETE)
        self.assertTrue(result.ok, result.output)
        self.assertEqual(len(self.activity), 1)
        self.assertEqual(progress.call_count, 2)  # one completion and one answer
        result = self.invoke(START + replay + answer() + COMPLETE + event("turn.started") + replay + answer() + COMPLETE)
        self.assertTrue(result.ok, result.output)
        self.assertEqual(len(self.activity), 2)

    @unittest.skipUnless(hasattr(os, "killpg"), "POSIX process groups")
    def test_cancel_during_cleanup_even_if_cli_exits_zero(self):
        script = "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n" + START + answer() + COMPLETE + "time.sleep(9)"
        stops = []
        result = self.invoke(script, lambda: stops.append(self.adapter.stop("task")))
        self.assertEqual(stops, [True])
        self.assertFalse(result.ok)
        self.assertEqual(result.output, "stopped")

    def test_intermediate_text_or_invalid_turn_never_becomes_delivery(self):
        for tail in (answer(phase="commentary"), answer(role="user"), answer(status="failed"),
                     answer() + event("turn.started"), answer() + event("turn.completed", error="failed")):
            with self.subTest(event=tail):
                self.assertFalse(self.invoke(START + tail).ok)
                self.completed.assert_not_called()

    def test_old_cli_and_progress_callback_failure_preserve_answer(self):
        result = self.invoke(START + answer())
        self.assertTrue(result.ok, result.output)
        self.assertEqual(result.output, "answer")
        self.completed.assert_not_called()
        result = self.invoke(START + answer() + COMPLETE, Mock(side_effect=ValueError))
        self.assertTrue(result.ok, result.output)
        self.assertEqual(result.output, "answer")

    def test_command_output_only_renews_deadline_when_it_grows(self):
        tool = dict(type="command_execution", id="cmd")
        start = event("item.started", item=tool)
        update = event("item.updated", item=dict(tool, aggregated_output="PRIVATE"))
        more = event("item.updated", item=dict(tool, aggregated_output="PRIVATE more"))
        end = event("item.completed", item=dict(tool, status="completed", exit_code=0))
        with patch.object(adapters._CommandWatchdog, "progress") as progress:
            result = self.invoke(START + start * 2 + update * 2 + more + end + more + answer() + COMPLETE)
        self.assertTrue(result.ok, result.output)
        self.assertEqual(progress.call_count, 5)  # start, two advances, end, answer
        self.assertEqual(len(self.activity), 2)
        self.assertNotIn("PRIVATE", "".join(self.activity + self.deltas))

    def test_activity_is_redacted_and_only_real_work_renews_idle_timeout(self):
        script = "print('PRIVATE startup log')\n" + START
        for kind in ("command_execution", "file_change", "mcp_tool_call", "web_search"):
            tool = dict(type=kind, id=kind, command="PRIVATE command", arguments="PRIVATE args")
            script += event("item.started", item=tool) + event("item.completed", item=dict(tool, status="completed"))
        script += event("item.completed", item=dict(type="command_execution", id="failed", status="failed"))
        script += event("item.completed", item=dict(type="reasoning", text="PRIVATE thoughts"))
        with patch.object(adapters._CommandWatchdog, "progress") as progress:
            result = self.invoke(script + answer() + COMPLETE)
        self.assertTrue(result.ok, result.output)
        self.assertEqual(result.output, "answer")
        self.assertEqual(self.deltas, ["answer\n"])
        self.assertNotIn("PRIVATE", "".join(self.activity))
        self.assertEqual(len(self.activity), 8)
        self.assertEqual(progress.call_count, 9)
