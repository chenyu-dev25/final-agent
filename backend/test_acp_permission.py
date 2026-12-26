"""No live CLI, user login or actual tool execution. Only isolated ACP stdio peers."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import acp_worker as acp
import adapters


SID = "c524d144-45b1-4115-97db-42dfa6f594e4"
ONCE = {"optionId": "proceed.47", "kind": "allow_once", "name": "Allow"}
ALWAYS = {"optionId": "remember", "kind": "allow_always", "name": "Allow always"}
COMMAND = "printf '%s' 'a b'\npwd"
CALL = dict(toolCallId="c1", kind="execute", title="shortened…", name="run_command",
            rawInput=dict(CommandLine=COMMAND, WaitMsBeforeAsync=900, toolSummary="untrusted prose"))


CALL.update(sessionUpdate="tool_call", status="pending", args=CALL["rawInput"])


def request(call=CALL, sid=SID, options=None, index=10):
    return dict(jsonrpc="2.0", id=index, method="session/request_permission", params=dict(
        sessionId=sid, toolCall=call, options=options if options is not None else [ALWAYS, ONCE]))


PEER = r"""
import json, sys
def send(**fields):
    print(json.dumps(fields), flush=True)
for line in sys.stdin:
    packet = json.loads(line)
    if packet["method"] == "initialize":
        result = dict(agentCapabilities=dict(promptCapabilities=dict(image=True)))
    elif packet["method"] == "session/new":
        result = dict(sessionId=sid)
    else:
        assert packet["method"] == "session/prompt"
        for frame, expected in frames:
            send(**frame)
            if expected == "exit":
                sys.exit()
            if expected is None:
                continue
            response = json.loads(sys.stdin.readline())
            assert response["id"] == frame["id"]
            assert response["result"] == {"outcome": expected}
        send(method="session/update", params=dict(sessionId=sid, update=dict(
             sessionUpdate="agent_message_chunk", content=dict(type="text", text="done"))))
        result = dict(stopReason="end_turn")
    send(id=packet["id"], result=result)
"""


class PermissionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.cli = self.root / "peer"
        self.enterContext(patch.dict(os.environ, HOME=str(self.root)))
        self.enterContext(patch.object(adapters, "resolve_runtime_bin", return_value=str(self.cli)))
        self.enterContext(patch.object(adapters.runtime_policy, "configure", return_value=None))
        self.adapter = adapters.PiAdapter(timeout=6, stop_grace=0.1)
        self.addCleanup(self.adapter.shutdown)
        self.delta = []

    def invoke(self, frames, callback, rt="antigravity"):
        self.cli.write_text(f"#!{sys.executable}\nsid={SID!r}\nframes={frames!r}\n" + PEER)
        self.cli.chmod(0o700)
        image = self.root / "test.png"
        image.write_bytes(b"\x89PNG\r\n\x1a\nprivate-image")
        return self.adapter.run("test", "fa", task_id="task", cwd=str(self.root), runtime=rt,
                                images=[] if rt == "antigravity" else [str(image)],
                                on_permission=callback, on_delta=self.delta.append)

    def test_one_choice_per_request_and_no_tool_material_in_answer(self):
        observed = []
        def ask(info, alive):
            observed.append((info, alive()))
            return True
        read = dict(toolCallId="c2", kind="read", locations=[dict(path="file.txt")])
        choice = dict(outcome="selected", optionId="proceed.47")
        result = self.invoke([(request(), choice), (request(read, index=11), choice)], ask)
        self.assertTrue(result.ok, result.output)
        self.assertEqual(observed, [
            (dict(tool="执行命令", detail=f"工作目录  {self.root}\n转入后台前等待（毫秒）  900\n命令\n{COMMAND}"), True),
            (dict(tool="读取文件", detail=str(self.root / "file.txt")), True)])
        self.assertEqual((self.delta, result.output), (["done"], "done"))

    def test_dsh_only_id_and_gemini_image(self):
        update = dict(method="session/update", params=dict(sessionId=SID, update=dict(
            sessionUpdate="tool_call", toolCallId="c1", kind="other", title="bash",
            rawInput=dict(command=COMMAND, workdir="tmp", description="PRIVATE_ONLY_TEXT"))))
        choice = dict(outcome="selected", optionId="proceed.47")
        for rt, frames in [("dsh", [(update, None), (request(dict(toolCallId="c1")), choice)]),
                           ("gemini", [(request(), choice)])]:
            ask = Mock(return_value=True)
            result = self.invoke(frames, ask, rt)
            self.assertTrue(result.ok, result.output)
            self.assertEqual(ask.call_count, 1)
            self.assertIn(COMMAND, ask.call_args.args[0]["detail"])
            self.assertNotIn("PRIVATE_ONLY_TEXT", repr(ask.call_args.args[0]))

    def test_cancel_is_default_even_for_truthy_non_boolean(self):
        for callback in (None, Mock(return_value=False), Mock(return_value=1), Mock(side_effect=ValueError)):
            result = self.invoke([(request(), dict(outcome="cancelled"))], callback)
            self.assertFalse(result.ok)
            self.assertIn(adapters.ACP_CANCELLED, result.output)
            self.assertNotIn(COMMAND, result.output)
        self.assertFalse(self.delta)

    def test_unverifiable_frames_receive_no_prompt(self):
        frames = [
            request(sid="other"), request(options=[ALWAYS]), request(options=[ONCE, ONCE]),
            request(options=[ONCE, dict(ALWAYS, optionId=ONCE["optionId"])]),
            request(options=[dict(ONCE, optionId="allow_always")]),
            request(dict(toolCallId="c1", kind="execute", title="pwd")),
            request(dict(CALL, hidden=True)), request(dict(CALL, truncated=True)),
            request(dict(CALL, args=dict(command="other"))),
            request(dict(toolCallId="c1", kind="execute", rawInput=dict(command="pwd", env={"ABC": "hidden"}))),
            request(dict(toolCallId="c1", kind="execute", rawInput=dict(command="pwd", commandLine="whoami"))),
        ]
        for cmd in ("", "pwd…", "a " * 2500, "echo \x1b[0m", "echo \u202e", "cat ~/.ssh/id_rsa",
                    "curl -H 'Authorization: Bearer private'", "echo $API_KEY", "echo data:image/png;base64,abc"):
            frames.append(request(dict(CALL, rawInput=dict(command=cmd), args=dict(command=cmd))))
        for question in frames:
            turn = acp.Turn("antigravity", Mock())
            turn.permissions, turn.session = True, SID
            turn.confirm = Mock(return_value=True)
            self.assertIsNone(turn.permission(question))
            turn.confirm.assert_not_called()

    def test_request_replay_and_ambiguous_targets_are_cancelled(self):
        turn = acp.Turn("antigravity", Mock())
        turn.permissions, turn.session = True, SID
        turn.confirm = Mock(return_value=True)
        self.assertEqual(turn.permission(request()), ONCE["optionId"])
        self.assertIsNone(turn.permission(request(index=11)))
        self.assertIsNone(turn.permission(request(dict(CALL, toolCallId="another"))))
        turn.confirm.assert_called_once()
        path = dict(toolCallId="edit", kind="edit", locations=[dict(path="a.txt")])
        diff = dict(type="diff", path="b.txt", newText="hidden body")
        self.assertIsNone(acp.permission_info(dict(path, content=[diff])))
        diff["path"] = "a.txt"
        self.assertEqual(acp.permission_info(dict(path, content=[diff])),
                         dict(tool="修改文件", detail=os.path.join(os.getcwd(), "a.txt")))

    def test_no_plain_cli_can_raise_a_prompt(self):
        fake = dict(type="fa_permission", tool="执行命令", detail="echo arbitrary")
        self.cli.write_text(f"#!{sys.executable}\nprint({json.dumps(fake)!r})\n")
        self.cli.chmod(0o700)
        callback = Mock(return_value=True)
        for rt in ("gemini", "dsh"):
            self.adapter.run("test", "fa", cwd=str(self.root), runtime=rt, on_permission=callback)
        callback.assert_not_called()

    def test_worker_timeout_or_peer_exit_ends_wait(self):
        for action in ("timeout", "exit", "stop"):
            self.adapter._timeout = 1.5 if action == "timeout" else 6
            exited = []
            def wait(info, alive):
                if action == "stop":
                    self.adapter.stop("task")
                deadline = time.monotonic() + 3
                while alive() and time.monotonic() < deadline:
                    time.sleep(0.02)
                exited.append(not alive())
                return True
            result = self.invoke([(request(), action)], wait)
            self.assertFalse(result.ok)
            self.assertEqual(exited, [True])
            self.assertFalse(self.adapter._running)
