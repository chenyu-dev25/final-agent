"""Exercise the task list without opening a socket or starting an agent."""
import unittest
from unittest.mock import Mock, patch

import assistant_desk
import server
from engine import Engine


class DecisionAttentionTests(unittest.TestCase):
    def test_only_unanswered_questions_need_a_decision(self):
        waiting = dict(state="waiting", question="是否允许将草稿发给客户？")
        self.assertIs(assistant_desk.needs_decision(waiting), True)
        for invalid in (dict(archived=True), dict(appends=1), dict(question=" \n"),
                        dict(question=None), dict(question=["?"])):
            row = {**waiting, **invalid}
            with self.subTest(row=row):
                self.assertIs(assistant_desk.needs_decision(row), False)
                self.assertEqual(assistant_desk.attention(row), "")
        for state in ("queued", "running", "completed", "failed", "interrupted", "stopped", "stopping"):
            with self.subTest(state=state):
                row = dict(waiting, state=state, verification={"goal": "blocked"})
                self.assertIs(assistant_desk.needs_decision(row), False)
        self.assertEqual(assistant_desk.attention(dict(state="failed")), "执行失败")

    @patch("engine.runtime_policy.allowed", return_value=True)
    def test_tasks_endpoint_distinguishes_failure_question_and_answer(self, _allowed):
        engine = Engine()
        handler = Mock(path="/api/tasks.json")

        def row():
            with patch.object(server, "_engine", engine):
                server.Handler.do_GET(handler)
            return handler._json.call_args.args[0]["tasks"][0]

        task = engine.create("整理会议纪要", runtime="pi")
        engine.report(task.id, False, "需要确认收件人", artifacts=[])
        self.assertIs(row()["needs_decision"], False)
        self.assertTrue(engine.await_answer(task.id, 0, "收件人是张三吗？", "请确认收件人。"))
        waiting = row()
        self.assertEqual(waiting["attention"], "待答复")
        self.assertIs(waiting["needs_decision"], True)
        self.assertIsNone(engine.append(task.id, "过期输入", only_waiting=True, waiting_round=1))
        self.assertIs(row()["needs_decision"], True)
        self.assertIsNotNone(engine.append(task.id, "是", only_waiting=True, waiting_round=0))
        self.assertIs(row()["needs_decision"], False)
