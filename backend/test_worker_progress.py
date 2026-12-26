"""Exercise per-round timeouts without launching any external Agent or model."""
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import adapters


class WorkerProgressTests(unittest.TestCase):
    def test_default_uses_monotonic_idle_and_absolute_deadlines(self):
        with patch.object(adapters, "time") as clock, patch.object(adapters, "_kill_process_group") as kill:
            clock.monotonic.return_value = 1000
            busy = adapters._CommandWatchdog(Mock(), None)
            stalled = adapters._CommandWatchdog(Mock(), None)
            fixed = adapters._CommandWatchdog(Mock(), 240)
            clock.monotonic.return_value = 1230
            busy.progress()
            fixed.progress()
            self.assertEqual(busy.deadline, 1470)
            clock.monotonic.return_value = 1241
            stalled.progress()  # A late event cannot revive an expired run.
            stalled.run()
            fixed.run()
            self.assertEqual((stalled.expired_after, fixed.expired_after), (240, 240))
            clock.monotonic.return_value = 1460
            busy.progress()
            clock.monotonic.return_value = 1480
            busy.run()
            self.assertEqual(busy.expired_after, 480)
            self.assertEqual(kill.call_count, 3)

    def invoke(self, runtime, script, timeout=None):
        with tempfile.TemporaryDirectory() as tmp:
            adapter = adapters.PiAdapter(cli="fixture", timeout=timeout)
            cmd = [sys.executable, "-I", "-B", "-c", "import time,sys,subprocess\n" + script]
            result = adapter._run_command(cmd, tmp, {"PATH": os.defpath}, runtime, "task", "session",
                                          "", None, None)
            self.assertFalse(adapter._running)
            return result

    def test_tool_activity_extends_both_runtimes_without_a_ui_listener(self):
        cases = {
            "pi": (dict(type="tool_execution_start", toolName="read", toolCallId="one"),
                   dict(type="tool_execution_end", toolCallId="one", isError=False),
                   dict(type="message_end", message={"role": "assistant", "content": "done"})),
            "dsh": (dict(type="tool_call", callId="one", tool="read"),
                    dict(type="tool_result", callId="one", status="completed"),
                    dict(type="final", text="done")),
        }
        for rt, events in cases.items():
            with self.subTest(rt=rt), patch.object(adapters, "_IDLE_SECONDS", 1.0):
                script = "".join(f"time.sleep(.4)\nprint({json.dumps(e)!r},flush=True)\n" for e in events)
                result = self.invoke(rt, script)
                self.assertTrue(result.ok, result.output)
                self.assertEqual(result.output, "done")

    def test_only_nonempty_visible_deltas_count(self):
        with patch.object(adapters._CommandWatchdog, "progress") as progress:
            self.invoke("dsh", """
print('{"type":"text","text":" "}')
print('{"type":"text","text":"progress"}')
""")
            self.invoke("pi", """
print('{"type":"message_update","assistantMessageEvent":{"type":"text_delta","delta":"progress"}}')
""")
            self.assertEqual(progress.call_count, 2)

    def test_noise_stderr_thinking_and_retries_do_not_renew(self):
        with patch.object(adapters._CommandWatchdog, "progress") as progress:
            self.invoke("dsh", """
print('{"type":"thinking","text":"hidden"}')
print('{"type":"status","phase":"step_end"}')
print('{"type":"tool_result","callId":"one","status":"error"}')
print('diagnostic', file=sys.stderr)
""")
            self.invoke("pi", """
print('{"type":"agent_start"}')
print('{"type":"auto_retry_start"}')
print('{"type":"message_update","assistantMessageEvent":{"type":"thinking_delta","delta":"hidden"}}')
""")
            progress.assert_not_called()

    @unittest.skipUnless(hasattr(os, "killpg"), "POSIX process groups")
    def test_timeout_still_reaps_pipe_holder_after_parent_exit(self):
        result = self.invoke("pi", """
subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(4)"])
print('{"type":"tool_execution_start","toolName":"read"}')
""", timeout=.5)
        self.assertFalse(result.ok)
        self.assertIn("timeout after", result.output)
