"""Strict short answers survive report delivery without another model rewriting them."""
import json
import tempfile
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from engine import Engine
import server


class ExactDelivery(unittest.TestCase):
    def setUp(self):
        self.engine = Engine()
        self.router = Mock(supports_tools=True)
        self.router.orchestrate.return_value = Mock(ok=True, final_text="常规汇报")
        self.enterContext(patch.multiple(server, _engine=self.engine, _events=[], _event_seq=0,
                                        _router_llm=self.router, _state_store=None, _desk=None, _portrait=None))
        self.verify = self.enterContext(patch.object(server.verifier, "verify_task_result", return_value={}))
        self.enterContext(patch.object(server.threading, "Thread"))

    def deliver(self, request, output, *, source="manual", ok=True, artifacts=None, original=None, workspace=""):
        rid = "req-local_inbox-1-abc123" if source == "local_inbox" else "req-ui"
        task = self.engine.create(request, rid, source_type=source)
        server.append_event("user", original if original is not None else request, request_id=rid)
        self.engine.report(task.id, ok, output, workspace=workspace, artifacts=artifacts,
                           round_request=request, actual_model="actual")
        for _ in range(2):
            server.handle_worker_report(dict(task_id=task.id, round=0))
        result, = [json.loads(e["text"]) for e in server._events
                   if e["kind"] == "delivery" and e["task_id"] == task.id]
        self.assertEqual(result["request_id"], rid)
        self.assertEqual(result["execution"]["actual_model"], "actual")
        self.assertEqual(task.round_reports[0]["output"], output)
        return result

    def test_preserve_requested_values_without_rewriting_or_reordering(self):
        for question, answer in [
            ("提取工单号，只回复编号。", "00108"),
            ("把图片上的读数倒序写出，只写数字串。", "29  003 18"),
            ("只给数字，用空格隔开。", "5 4"),
            ("请只回答这串数字。", "874"),
            ("只输出「收到」。", "收到"),
            ("只回复：OK", "OK"),
        ]:
            with self.subTest(question):
                result = self.deliver(question, "<think>草稿</think>\n" + answer)
                self.assertEqual((result["source"], result["text"]), ("worker", answer))
        self.router.orchestrate.assert_not_called()
        self.assertEqual(self.verify.call_count, 6)

    def test_prose_tool_logs_ambiguous_requests_and_failed_tasks_keep_normal_review(self):
        for answer, options in [
            ("编号为123。", {}),
            ("调用工具\n123", {}),
            ("<analysis>123", {}),
            ("123", {"ok": False}),
            ("123", {"artifacts": [{"name": "report.md"}]}),
            ("123", {"source": "automation"}),
            ("123", {"original": "不要只回复编号。"}),
            ("123", {"original": "请解释编号的含义"}),
            ("123", {"original": "只回复编号和原因。"}),
        ]:
            with self.subTest(answer=answer, options=options):
                self.assertEqual(self.deliver("只回复编号", answer, **options)["text"], "常规汇报")

    def test_verified_file_retains_strict_reply_and_manifest(self):
        self.verify.return_value = {"verdict": "verified", "checks": [
            {"kind": "artifact", "severity": "verified", "ok": True}]}
        files = [{"name": "count.txt", "size": 3}]
        result = self.deliver("生成 count.txt，最后只回复总数。", "218", artifacts=files)
        self.assertEqual((result["text"], result["source"]), ("218", "worker"))
        self.assertEqual(result["artifacts"], files)
        self.router.orchestrate.assert_called_once()
        self.assertEqual(self.deliver("生成 other.txt，最后只回复数字。", "218",
                                      artifacts=files)["text"], "常规汇报")

    def test_only_file_contents_requires_one_verified_matching_revision(self):
        self.verify.return_value = {"verdict": "verified", "checks": [
            {"kind": "artifact", "severity": "verified", "ok": True}]}
        workspace = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(workspace) / "label.txt"
        path.write_text("BLUE\n")
        files = server.artifacts_mod.diff_manifest(
            {}, server.artifacts_mod.snapshot_workspace(workspace), "test", 0)
        question = "创建 label.txt，完成后只回复文件内容。"

        def render(text, prompt=question):
            return self.deliver(prompt, text, artifacts=files, workspace=workspace)["text"]

        self.assertEqual(render("BLUE"), "BLUE")
        self.assertEqual(render("OTHER"), "常规汇报")
        self.assertEqual(render("BLUE", "不要只回复文件内容。"), "常规汇报")
        self.assertEqual(render("BLUE", "只回复文件内容和理由。"), "常规汇报")
        path.write_text("BLUE\n\n")
        self.assertEqual(render("BLUE"), "常规汇报")

    def test_inbox_title_does_not_control_delivery(self):
        literal = self.deliver("只回复「已执行」", "已执行", source="local_inbox")
        self.assertEqual(literal["text"], "常规汇报")
        values = self.deliver("请核对图片", "045 234", source="local_inbox")
        self.assertEqual(values["text"], "045 234")
        self.router.orchestrate.assert_called_once()

    def test_followup_uses_current_format_only(self):
        task = self.engine.create("只回复编号", "one")
        self.engine.report(task.id, True, "92", round_request=task.text)
        for rid, text in (("two", "分析原因"), ("three", "只输出编号")):
            self.engine.append(task.id, text, rid)
            self.engine.claim_round(task.id)
            self.engine.report(task.id, True, "92", round_request=text)
            server.handle_worker_report(dict(task_id=task.id, round=task.round))
        self.assertEqual([json.loads(e["text"])["text"] for e in server._events
                          if e["kind"] == "delivery"], ["常规汇报", "92"])
