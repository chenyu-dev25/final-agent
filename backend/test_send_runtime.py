"""The composer can switch its default while the preceding request is routing."""
import io
import json
from pathlib import Path
from queue import Queue
import tempfile
import unittest
from unittest.mock import Mock, patch

import server
from engine import Engine
from router_llm import RouterLLM


class SendRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(server.runtime_policy, "_root", return_value=self.root))
        self.enterContext(patch.multiple(
            server, _input_q=Queue(), _engine=Engine(), _adapter=Mock(), _effects=Mock(),
            _record_request=Mock(return_value="new"), _router_llm=None, UPLOADS_DIR=self.root,
            _ready_agents=lambda: ["dsh", "codex"], _auto_resolve_workspace=lambda *_: "",
            _router_context=lambda *_: [], _prompt_settings=None, _prompt_token=b"test"))
        self.choose("dsh")

    def choose(self, agent, allowed=("dsh", "codex")):
        policy = server.runtime_policy
        policy.save(dict(revision=policy.read()["revision"], allowed=list(allowed),
                         defaultRuntime=agent), server.AGENT_RUNTIMES)

    def send(self, text, **kwargs):
        data = json.dumps(dict(text=text, tier_preference="standard", **kwargs)).encode()
        handler = Mock(path="/api/send", headers={"Content-Length": str(len(data))},
                       rfile=io.BytesIO(data), _prompt_token_ok=lambda: True)
        with patch.object(server.threading, "Thread"):
            server.Handler.do_POST(handler)
        self.assertTrue(handler._json.call_args.args[0]["ok"])
        return server._input_q.get_nowait()

    def test_manual_and_image_requests_each_keep_their_selection(self):
        first = self.send("交给当前执行器执行：检查工作目录")
        self.choose("codex")
        image = self.root / "one.png"
        image.write_bytes(b"\x89PNG\r\n\x1a\n")
        second = self.send("查看图片", images=[str(image)])
        server._process_router_event(first)
        self.choose("dsh")
        server._process_router_event(second)
        self.assertEqual([t.runtime for t in server._engine.snapshot()], ["dsh", "codex"])

    def test_router_sees_and_uses_the_original_default(self):
        event = self.send("请检查本地目录并生成报告")
        self.choose("codex")
        tool = {"id": "call", "function": {
            "name": "orchestrator_route",
            "arguments": json.dumps({"decisions": [{"kind": "accept"}]}),
        }}
        chat = Mock(side_effect=[{"content": "", "tool_calls": [tool]}, {"content": ""}])
        server._router_llm = RouterLLM(tool_chat_fn=chat)
        server._process_router_event(event)
        self.assertIn("新任务的执行器为 dsh", chat.call_args_list[0].args[0][1]["content"])
        self.assertEqual(server._engine.snapshot()[0].runtime, "dsh")

    def test_disabled_or_unset_selection_does_not_fall_through_to_new_default(self):
        disabled = self.send("交给当前执行器执行：整理文件")
        self.choose("")
        unset = self.send("交给当前执行器执行：检查文件")
        self.choose("codex", allowed=("codex",))
        server._process_router_event(disabled)
        server._process_router_event(unset)
        self.assertFalse(server._engine.snapshot())

    def test_explicit_agent_and_local_lookup_keep_precedence(self):
        with patch.object(server, "_create_lookup") as lookup:
            server._process_router_event(self.send("帮我查昨天下午的分支"))
            lookup.assert_called_once()
        for kwargs, text in (({"runtime": "codex"}, "写一份报告"), ({}, "使用 Codex 写一份报告")):
            server._process_router_event(self.send("交给执行器执行：" + text, **kwargs))
        self.assertEqual([t.runtime for t in server._engine.snapshot()], ["codex", "codex"])

    def test_continuation_keeps_the_original_agent_and_session(self):
        task = server._engine.create("整理变更", runtime="codex")
        session = task.session_id
        server._engine.report(task.id, True, "第一版")
        server._process_router_event(self.send("继续", task_id=task.id))
        self.assertEqual(server._engine.claim_round(task.id), "继续")
        self.assertEqual((task.runtime, task.session_id), ("codex", session))
        self.assertEqual(len(server._engine.snapshot()), 1)
