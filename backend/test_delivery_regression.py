"""Local regressions for worker delivery, model bridging and lightweight chat."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

import artifacts
import gemini_chat
import runtime_protocols
import supervision
import verifier
from router_llm import RouterLLM


class DeliveryTests(unittest.TestCase):
    def test_single_document_scope(self):
        self.assertEqual(supervision.markdown_delivery("请保存为 intro.md"), "intro.md")
        self.assertEqual(supervision.markdown_delivery("请保存为 Markdown 文件。"), "result.md")
        for text in ("不要写入 a.md", "保存为 ../a.md", "写入 a.md 和写入 b.md", "生成 a.py",
                     "覆盖 a.md", "不保存为 Markdown 文件", "写入 .hidden.md"):
            self.assertFalse(supervision.markdown_delivery(text), text)

    def test_lists_use_set_difference_without_guessing_ranges(self):
        counts = supervision.list_evidence("旧：A,B,A。\n新: B, C, D")
        self.assertIn("去重 2", counts)
        self.assertIn("仅第二份有 2 项，仅第一份有 1 项", counts)
        for text in ("甲：A,B", "甲：A,B\n甲：B,C", "一：1,2\n二：3-4,5", "甲：A,B\n乙：C,D\n丙：E,F"):
            self.assertFalse(supervision.list_evidence(text))
        self.assertEqual(supervision.markdown_delivery("保存为 a.md，不要列出原有条目。"), "a.md")
        self.assertFalse(supervision.markdown_delivery("不要列出原有条目。不要保存为 a.md"))

    def test_literal_lists_do_not_guess_or_reorder(self):
        rows = "原有编码：A,B,C。\n新版本全部编码：D,C,B,Z,A,Z。"
        q = "只写新增编码，逗号分隔。\n" + rows
        self.assertEqual(supervision.added_ids(q), "D,Z")
        self.assertEqual(supervision.added_ids("新增的给我", q), "D,Z")
        for other in ("不要给新增的", "新增的有问题吗", "只要数量", "新增的，按大小排序"):
            self.assertFalse(supervision.added_ids(other, q))
        self.assertFalse(supervision.added_ids(q.replace("原有", "第一组")))
        group = "按一级分类分组，列出全部路径。\n分类：甲/a；乙/b；甲/c"
        self.assertIn("甲 2、乙 1", supervision.grouped_paths(group))
        self.assertFalse(supervision.grouped_paths(group.replace("乙/b", "乙/…")))
        self.assertFalse(supervision.grouped_paths("不要" + group))

    def test_export_refuses_partial_or_overwrite(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        body = "<!-- FA-DOCUMENT -->\n# Doc\n<!-- FA-END -->"
        for name, answer in (("../a.md", body), ("b.md", body[:-1]), ("a.md", "write denied")):
            with self.assertRaises(ValueError):
                artifacts.deliver_markdown(folder, name, answer)
        with self.assertRaises(ValueError):
            artifacts.deliver_markdown(folder, "a.md", body + body)
        artifacts.deliver_markdown(folder, "a.md", "准备交付文档。" + body)
        for name in ("a.md", "link.md"):
            if name == "link.md":
                (Path(folder) / name).symlink_to("a.md")
            with self.assertRaises(FileExistsError):
                artifacts.deliver_markdown(folder, name, body.replace("Doc", "New"))
        self.assertEqual((Path(folder) / "a.md").read_text(), "# Doc\n")
        self.assertEqual(len(list(Path(folder).iterdir())), 2)

    def test_new_document_does_not_verify_historical_fact(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(folder) / "result.md"
        path.write_text("branch=demo")
        result = verifier.verify_task_result(task_id="t", prompt="查昨天的分支，写入 result.md",
                      artifacts=[{"path": str(path)}], result_text="已生成 result.md")
        self.assertEqual(result["verdict"], "unproven")
        self.assertIn("时间", result["checks"][-1]["detail"])

    def test_greeting_excludes_tools_and_cannot_dispatch(self):
        execute = Mock()
        fn = Mock(return_value={"tool_calls": [{"id": "1", "function": {
            "name": "orchestrator_route", "arguments": "{}"}}]})
        router = RouterLLM(tool_chat_fn=fn)
        router.orchestrate("你好", execute, greeting_only=True, max_steps=1)
        execute.assert_not_called()
        messages, tools = fn.call_args.args
        self.assertEqual(tools, [])
        self.assertLess(len(str(messages)), 240)


class BridgeTests(unittest.TestCase):
    def test_provider_scope(self):
        self.assertTrue(runtime_protocols.dsh_chat({"url": "https://api.siliconflow.cn/v1"}, "Kimi"))
        self.assertFalse(runtime_protocols.dsh_chat({"url": "https://api.siliconflow.cn.example"}, "Kimi"))
        self.assertFalse(runtime_protocols.dsh_chat({"url": "https://api.siliconflow.cn/v1"}, "other"))

    def test_tool_round_trip(self):
        body = {"contents": [
            {"role": "user", "parts": [{"text": "read"}]},
            {"role": "model", "parts": [{"functionCall": {"name": "read", "args": {"file": "q"}}}]},
            {"role": "user", "parts": [{"functionResponse": {"name": "read", "response": {"value": 1}}}]}
        ]}
        messages = gemini_chat.request(body, "m")["messages"]
        self.assertEqual(messages[-1]["tool_call_id"], messages[-2]["tool_calls"][0]["id"])
        body["contents"].pop()
        with self.assertRaises(ValueError):
            gemini_chat.request(body, "m")

    def test_stream_waits_for_complete_call(self):
        def frame(piece, stop=None):
            return b"data: " + json.dumps({"model": "m", "choices": [{"delta": {
                "tool_calls": [{"index": 0, "function": piece}]}, "finish_reason": stop}]}).encode()
        start = frame({"name": "read", "arguments": '{"file":'})
        end = frame({"arguments": '"q"}'}, "tool_calls")
        events = list(gemini_chat.stream([start, end], "m"))
        self.assertEqual(len(events), 1)
        call = json.loads(events[0][6:])["candidates"][0]["content"]["parts"][0]["functionCall"]
        self.assertEqual(call, {"name": "read", "args": {"file": "q"}})
        for lines, model in (([start], "m"), ([start, end], "other"), ([end], "m")):
            with self.assertRaises(ValueError):
                list(gemini_chat.stream(lines, model))
