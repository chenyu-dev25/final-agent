"""router_llm 的确定性测试（chat_fn 替身，不联网）。"""
from __future__ import annotations

import unittest

from router_llm import RouterLLM

GOOD_ACK = '{"action":"accept","task_id":null,"ack":"收到，马上排查报错原因。","chat_reply":null}'
CHAT_REPLY = '{"action":"ignore","task_id":null,"ack":null,"chat_reply":"你好！有什么要我做的？"}'
APPEND_REPLY = '{"action":"attach","task_id":"task-0001","ack":"好的，补充给正在跑的任务一。","chat_reply":null}'


def fake_chat_by_user(user_text: str):
    def chat(system: str, user: str) -> str:
        if "你好" in user:
            return CHAT_REPLY
        if "再补充" in user or "接着" in user:
            return APPEND_REPLY
        return GOOD_ACK
    return chat


class RouteTests(unittest.TestCase):
    def test_chat_greeting_not_a_task(self):
        llm = RouterLLM(chat_fn=fake_chat_by_user("你好"))
        decision, outcome = llm.route("你好", "（没有任务）")
        self.assertEqual(decision.action, "ignore")
        self.assertEqual(decision.chat_reply, "你好！有什么要我做的？")
        self.assertEqual(outcome.source, "model")

    def test_new_task_ack_is_specific(self):
        llm = RouterLLM(chat_fn=fake_chat_by_user("帮我看报错"))
        decision, outcome = llm.route("帮我看报错", "（没有任务）")
        self.assertEqual(decision.action, "accept")
        self.assertIn("排查", decision.ack)
        self.assertEqual(outcome.source, "model")

    def test_append_routes_to_task(self):
        llm = RouterLLM(chat_fn=fake_chat_by_user("再补充一句"))
        decision, _ = llm.route("再补充一句", "task-0001:running")
        self.assertEqual(decision.action, "attach")
        self.assertEqual(decision.task_id, "task-0001")

    def test_bad_json_falls_back_to_new(self):
        llm = RouterLLM(chat_fn=lambda s, u: "这不是JSON")
        decision, outcome = llm.route("随便", "")
        self.assertEqual(decision.action, "accept")
        self.assertEqual(outcome.source, "fallback")
        self.assertTrue(decision.ack)  # 降级回执仍要说人话

    def test_unknown_action_falls_back(self):
        llm = RouterLLM(chat_fn=lambda s, u: '{"action":"run-away","ack":null}')
        decision, _ = llm.route("x", "")
        self.assertEqual(decision.action, "accept")

    def test_unconfigured_is_fallback(self):
        llm = RouterLLM(api_key="")  # 无 key
        decision, outcome = llm.route("你好", "")
        self.assertEqual(decision.action, "accept")
        self.assertEqual(outcome.source, "fallback")
        self.assertFalse(llm.configured)


class NotifyTests(unittest.TestCase):
    def test_align_is_delivery_only_and_includes_final_findings(self):
        for source in (None, lambda: "自定义沟通习惯"):
            calls = []
            llm = RouterLLM(chat_fn=lambda s, u: calls.append((s, u)) or "已入队。", prompt_source=source)
            llm.notify("task-0001", True, "开头" + "x" * 3000 + "已入队")
            self.assertIn("目标、现状、做法、验证、要你做什么", calls[0][0])
            self.assertIn("脱离上文", calls[0][0])
            self.assertIn("具体对象和进展", llm._system_for("inspect"))
            self.assertNotIn("60 字", calls[0][0])
            self.assertIn("已入队", calls[0][1])
            self.assertNotIn("交付汇报 · align", llm._system_for("orchestrate"))

    def test_notify_model_rewrites(self):
        llm = RouterLLM(chat_fn=lambda s, u: "这个报错是空指针，已定位到第 42 行。")
        outcome = llm.notify("task-0001", True, "原始很长的结果……")
        self.assertTrue(outcome.ok)
        self.assertIn("空指针", outcome.text)
        self.assertEqual(outcome.source, "model")

    def test_notify_fallback_on_exception(self):
        def boom(system: str, user: str) -> str:
            raise RuntimeError("network down")
        llm = RouterLLM(chat_fn=boom)
        outcome = llm.notify("task-0001", False, "timeout")
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.source, "fallback")


if __name__ == "__main__":
    unittest.main()
