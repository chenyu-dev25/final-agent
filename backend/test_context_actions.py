"""Preserve the user's request and a resolved object across a router-to-worker handoff."""
import unittest
from unittest.mock import patch

from engine import Engine
from orchestrator_tools import OrchestratorHost
from router_llm import RouterLLM


class ContextActionTests(unittest.TestCase):
    def setUp(self):
        self.engine = Engine()
        self.started = []

    def host(self, text, **kw):
        return OrchestratorHost(
            engine=self.engine, enqueue_launch=self.started.append,
            relay_fn=lambda *a: None, emit_delivery_fn=lambda *a: None, stop_fn=lambda *a: None,
            current_trigger_id="current", current_text=text, **kw,
        )

    def route(self, host, kind="accept", **kw):
        return host.execute("orchestrator_route", {"decisions": [{"kind": kind, **kw}]})["results"][0]

    def test_short_command_must_be_resolved_before_accept(self):
        host = self.host("配置下")
        for note in ("", "配置一下", "配置下"):
            self.assertIn("refused", self.route(host, title="设置", note=note))
        self.assertEqual(self.started, [])
        note = "仅调整当前项目的显示字号，保留系统设置"
        res = self.route(host, note=note, tier="fast")
        task = self.engine.get(res["ticket_id"])
        self.assertEqual(task.text, f"配置下\n\n【补充上下文】\n{note}")
        self.assertEqual(task.round_request_ids[0], ["current"])
        self.assertEqual(self.started, [task.id])

    def test_implicit_attach_after_direct_answer_passes_object_to_worker(self):
        task = self.engine.create("检查文件")
        host = self.host("那就改一下吧")
        self.assertIn("refused", self.route(host, "attach", ticket_id=task.id))
        with patch("runtime_policy.needs_handoff", return_value=False), patch("runtime_policy.allowed", return_value=True):
            result = self.route(host, "attach", ticket_id=task.id, note="只改项目的字体")
        self.assertEqual(result["ticket_id"], task.id)
        self.assertIn("只改项目的字体", self.engine.get(task.id).appends[0])

    def test_cannot_use_generated_title_as_another_requests_prompt(self):
        host = self.host("查一下磁盘空间")
        res = self.route(host, trigger_id="stale", title="删除缓存")
        self.assertIn("refused", res)
        self.assertEqual(self.started, [])
        task = self.engine.get(self.route(host, title="生成的标题")["ticket_id"])
        self.assertEqual(task.text, "查一下磁盘空间")

    def test_no_history_does_not_imply_no_executor(self):
        data = {"sessions": [], "agents": [{"agent": "codex", "available": False, "session_count": 0}]}
        with patch("agent_sessions.search_sessions", return_value=data):
            result = self.host("核对上次执行结果").execute("orchestrator_read", {"resource": "sessions"})
        self.assertNotIn("available", result["agents"][0])
        self.assertFalse(result["agents"][0]["history_directory_exists"])
        self.assertIn("未查项目文件", result["scope"])
        self.assertEqual(self.started, [])

    def test_router_can_recover_missing_note_without_reasking_user(self):
        host = self.host("设置一下")
        def chat(messages, tools):
            attempt = len(messages) > 3
            args = {"kind": "accept"}
            if attempt:
                self.assertIn("note", messages[-1]["content"])
                args["note"] = "把当前项目的字号调大一级"
            return {"tool_calls": [{"id": str(attempt), "function": {
                "name": "orchestrator_route", "arguments": {"decisions": [args]}
            }}]}
        llm = RouterLLM(tool_chat_fn=chat)
        result = llm.orchestrate("设置一下", host.execute,
                                 history=[{"role": "user", "content": "当前项目的字号怎么调大一级？"}])
        self.assertTrue(result.ok)
        self.assertEqual(result.steps, 2)
        self.assertEqual(len(self.started), 1)
        self.assertIn("字号", self.engine.get(self.started[0]).text)

    def test_route_evidence_survives_handoff_without_backfilling_missing_receipts(self):
        task = self.engine.create("检查历史记录", tier="fast", model="planned", runtime="pi",
                                  routing_mode="squilla", routing_reason="SquillaRouter C0")
        self.engine.report(task.id, True, "第一次", actual_model="observed")
        host = self.host("查看历史执行")
        with patch("runtime_policy.allowed", return_value=True):
            self.engine.switch_runtime(task.id, "codex", "继续", replacement_model="different",
                                       replacement_tier="pro")
        pending = host.execute("orchestrator_read", {"resource": "ticket", "ticket_id": task.id})
        self.assertEqual(pending["actual_model"], "")
        self.assertEqual(self.engine.claim_round(task.id), "继续")
        self.engine.report(task.id, True, "第二次")
        detail = host.execute("orchestrator_read", {"resource": "ticket", "ticket_id": task.id})
        first, second = [r["execution"] for r in detail["rounds"]]
        self.assertEqual(first, dict(tier="fast", model="planned", actual_model="observed",
                                    runtime="pi", routing_mode="squilla", routing_reason="SquillaRouter C0"))
        self.assertEqual(self.engine.finished_round(task.id, 0).tier, "fast")
        self.assertEqual((second["runtime"], second["tier"], second["model"]), ("codex", "pro", "different"))
        self.assertNotIn("actual_model", second)
        self.assertEqual(detail["actual_model"], "")
        self.assertNotIn("output", first)
