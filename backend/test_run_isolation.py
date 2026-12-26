"""Delayed worker reports, durable human input and versioned artifact reads."""
import io
import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import urlencode

import artifacts
import server
from engine import Engine, RUNNING, WAITING
from router_llm import RouterLLM
from state_store import StateStore


class RunIsolation(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = self.enterContext(closing(StateStore(self.root / "state.sqlite3")))
        self.engine = Engine(store=self.store)
        self.enterContext(patch.multiple(server, _engine=self.engine, _events=[], _event_seq=0,
            _portrait=None, _state_store=self.store, _router_llm=None, _effects=Mock()))
        self.enterContext(patch.object(server.verifier, "verify_task_result", return_value={}))
        self.enterContext(patch.object(server.threading, "Thread"))
        self.task = self.engine.create("first request", "one", workspace=str(self.root))
        self.tid = self.task.id

    def router(self, purpose):
        def chat(messages, tools):
            if messages[-1]["role"] == "tool":
                return {"content": "", "tool_calls": []}
            args = dict(purpose=purpose, ticket_id=self.tid, trigger_id="forged",
                        text="A or B?", human_action="Choose A or B")
            return {"tool_calls": [{"type": "function", "id": "call-1", "function": {
                "name": "orchestrator_reply", "arguments": json.dumps(args)}}]}
        server._router_llm = RouterLLM(tool_chat_fn=chat)

    def test_early_append_does_not_skip_first_and_resume_does_not_replay(self):
        seen = []
        def run(tid, text, r, rid):
            seen.append((text, r, rid))
            self.engine.report(tid, True, "done", artifacts=[], round_no=r)
            return True
        with patch.object(server, "_run_one_round", side_effect=run):
            self.engine.append(self.tid, "early", "two")
            self.engine.mark_running(self.tid)
            server.run_task_rounds(self.tid)
            self.engine.append(self.tid, "later", "three")
            server.run_task_rounds(self.tid)
            server.run_task_rounds(self.tid)
        self.assertEqual(seen, [("first request", 0, "one"), ("early", 1, "two"), ("later", 2, "three")])

    def test_preparing_reply_is_ephemeral_and_cleared_on_router_error(self):
        self.engine.mark_running(self.tid)
        self.engine.report(self.tid, True, "done", round_no=0)
        report = dict(task_id=self.tid, round=0, request_id="one")
        handler = object.__new__(server.Handler)
        handler.path, handler.headers = "/api/tasks.json", {}
        handler._json = Mock()

        def respond(*args):
            handler.do_GET()
            self.assertTrue(handler._json.call_args.args[0]["tasks"][0]["reporting"])
            self.assertNotIn("reporting", self.engine.get(self.tid).view())
            server.handle_worker_report(report)
            raise RuntimeError("interrupted")

        with patch.object(server, "_finish_worker_report", side_effect=respond) as finish:
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                server.handle_worker_report(report)
            finish.assert_called_once()
        handler.do_GET()
        self.assertNotIn("reporting", handler._json.call_args.args[0]["tasks"][0])

    def test_cancelled_acp_permission_is_not_a_live_approval(self):
        for runtime, bound in (("antigravity", True), ("antigravity", False), ("gemini", True), ("dsh", True)):
            with self.subTest(runtime=runtime, bound=bound):
                task = self.engine.create("查找文件", "req", runtime=runtime)
                if bound:
                    self.store.bind_runtime_session(task.session_id, task.runtime, "a0f511a2-af31-41c9-8f42-0f1aec8620c0")
                error = server.adapters._runtime_issue(task.runtime, "FA_ACP_PERMISSION")
                self.engine.report(task.id, False, "exit 1: " + error)
                for _ in range(2):
                    server.handle_worker_report(dict(task_id=task.id, round=0))
                server._recover_deliveries()
                event, = [e for e in server._events if e.get("task_id") == task.id]
                self.assertEqual(task.state, WAITING)
                self.assertEqual(event["purpose"], "attention")
                self.assertIn("已取消本次授权请求", event["text"])
                self.assertEqual("确认新请求" in event["text"], bound)
                self.assertEqual("终端" in event["text"], bound and runtime != "dsh")

    def test_old_permission_does_not_pause_followup(self):
        task = self.engine.create("查找文件", "req", runtime="antigravity")
        self.engine.report(task.id, False, server.adapters._runtime_issue(task.runtime, "FA_ACP_PERMISSION"))
        self.engine.append(task.id, "换个问题", "next")
        self.engine.claim_round(task.id)
        for _ in range(2):
            server.handle_worker_report(dict(task_id=task.id, round=0))
        event, = [e for e in server._events if e.get("task_id") == task.id]
        self.assertEqual(task.state, RUNNING)
        self.assertEqual(event["kind"], "delivery")
        result = json.loads(event["text"])
        self.assertEqual((result["round"], result["ok"]), (0, False))
        self.assertNotIn("打开原生会话", result["text"])

    def test_screenshot_summary_keeps_inference_distinct_from_observation(self):
        task = self.engine.create("这是做什么的", "req", images=["/test/ui.png"])
        self.engine.report(task.id, True, "功能默认关闭，现状未知")
        calls = []
        def chat(messages, tools):
            calls.append(messages[-1]["content"])
            return {"content": "当前状态未知。"}
        server._router_llm = RouterLLM(tool_chat_fn=chat)
        server.handle_worker_report(dict(task_id=task.id, round=0))
        self.assertIn("不能将默认值当作当前状态", calls[0])
        self.assertIn("统计周期", calls[0])

    def test_report_during_new_round_and_recovery(self):
        self.engine.report(self.tid, True, "first", artifacts=[{"name": "one.md"}])
        self.engine.append(self.tid, "next", "two")
        self.engine.claim_round(self.tid)
        server.handle_worker_report(dict(task_id=self.tid, round=0, request_id="two"))
        self.assertEqual(self.task.state, RUNNING)
        self.assertEqual(self.task.verification, {})
        self.engine.report(self.tid, False, "oops", artifacts=[], round_request="next")
        server._engine = Engine(store=self.store)
        server._recover_deliveries()
        server._recover_deliveries()
        items = [json.loads(e["text"]) for e in server._events]
        self.assertEqual([(i["round"], i["request_id"], i["ok"], i["artifacts"]) for i in items],
                         [(0, "one", True, [{"name": "one.md"}]), (1, "two", False, [])])
        self.assertIn("first", items[0]["text"])
        self.assertIn("oops", items[1]["text"])
        self.assertEqual(self.store.load_task_runs(self.tid)[1]["instruction"], "next")

    def test_delayed_model_result_bound_to_original_round(self):
        self.engine.report(self.tid, True, "first", artifacts=[{"name": "one.md"}])
        self.engine.append(self.tid, "next", "two")
        self.engine.claim_round(self.tid)
        self.engine.report(self.tid, True, "second", artifacts=[{"name": "two.md"}])
        self.router("result")
        for r in [1, 0, 0]:
            server.handle_worker_report(dict(task_id=self.tid, round=r))
        items = [json.loads(e["text"]) for e in server._events]
        self.assertEqual([(i["round"], i["request_id"], i["source"], i["artifacts"][0]["name"])
                          for i in items], [(1, "two", "model", "two.md"), (0, "one", "model", "one.md")])

    def test_itemized_request_keeps_each_result_separate(self):
        raw = "a1b2c3d 更新摘要" + "x" * 1200 + "d4e5f6a 修复显示" + "x" * 1600
        self.engine.report(self.tid, True, raw,
                           artifacts=[], round_request="只用 git log --stat 看两次提交分别改了什么？")
        calls = []
        def chat(messages, tools):
            calls.append(messages[-1]["content"])
            return {"content": "已核实两次改动。"}
        server._router_llm = RouterLLM(tool_chat_fn=chat)
        server.handle_worker_report(dict(task_id=self.tid, round=0))
        self.assertIn("每项单独一行", calls[0])
        self.assertIn("d4e5f6a 修复显示", calls[0])
        self.assertIn("不能断定新增或删除了文件", calls[0])

    def test_report_align_preserves_tail_and_limits_tools_to_this_round(self):
        raw = "前文" + "x" * 4200 + "处理尚未结束"
        self.engine.report(self.tid, True, raw, artifacts=[], round_request="请确认 JOB-358 的处理进度")
        calls = []
        def chat(messages, tools):
            calls.append((messages[:], tools))
            return {"tool_calls": [{"type": "function", "id": "result", "function": {
                "name": "orchestrator_reply", "arguments": json.dumps(dict(
                    purpose="result", ticket_id=self.tid, text="文件已上传，处理尚未结束。"))}}]}
        server._router_llm = RouterLLM(tool_chat_fn=chat, prompt_source=lambda: "自定义回复规则")
        server.handle_worker_report(dict(task_id=self.tid, round=0))
        self.assertEqual(len(calls), 1)
        messages, tools = calls[0]
        self.assertIn("自定义回复规则", messages[0]["content"])
        self.assertIn("目标、现状、做法、验证、要你做什么", messages[0]["content"])
        self.assertIn("本轮对象编号 JOB-358", messages[-1]["content"])
        self.assertNotIn("每项单独一行", messages[-1]["content"])
        self.assertIn("前文", messages[-1]["content"])
        self.assertIn("处理尚未结束", messages[-1]["content"])
        self.assertNotIn(raw, messages[-1]["content"])
        exposed = {t["function"]["name"]: t["function"]["parameters"] for t in tools}
        self.assertEqual(set(exposed), {"orchestrator_read", "orchestrator_reply"})
        self.assertFalse({"limitation", "evidence"} & exposed["orchestrator_reply"]["properties"].keys())
        self.assertEqual(json.loads(server._events[0]["text"])["text"], "文件已上传，处理尚未结束。")
        self.assertEqual(self.engine.get(self.tid).result, raw)
        host = server._make_orchestrator_host(current_trigger_id="one")
        host.bind_report(self.task)
        for resource in ("tickets", "sessions", "ticket", "task_output"):
            self.assertIn("refused", host.execute("orchestrator_read", dict(resource=resource, ticket_id="other")))

    def test_interleaved_followup_keeps_subject_without_borrowing_other_results(self):
        task = self.engine.create("核对预发环境的名单导入", "upload")
        self.engine.report(task.id, True, "上一次等待写入", artifacts=[])
        self.engine.append(task.id, "现在呢？", "again")
        self.engine.claim_round(task.id)
        self.engine.report(task.id, True, "已写入 12 行", artifacts=[], round_request="现在呢？")
        server._events.extend([dict(kind="user", text="你好", request_id="chat"),
                               dict(kind="delivery", text=json.dumps(
                                   dict(task_id=self.tid, round=0, text="unrelated-job")))])
        seen = []
        def chat(messages, tools):
            seen.extend(messages)
            return {"tool_calls": [{"type": "function", "id": "answer", "function": {
                "name": "orchestrator_reply", "arguments": json.dumps(dict(
                    purpose="result", ticket_id=task.id, text="预发名单导入已写入 12 行。"))}}]}
        server._router_llm = RouterLLM(tool_chat_fn=chat)
        server.handle_worker_report(dict(task_id=task.id, round=1))
        self.assertEqual([m["role"] for m in seen], ["system", "user"])
        self.assertIn("脱离上文", seen[0]["content"])
        self.assertIn("只用原文已有的名称", seen[0]["content"])
        self.assertIn("核对预发环境的名单导入", seen[1]["content"])
        self.assertIn("本轮追加输入：现在呢？", seen[1]["content"])
        self.assertIn("已写入 12 行", seen[1]["content"])
        for unrelated in ("你好", "unrelated-job", "上一次等待写入"):
            self.assertNotIn(unrelated, seen[1]["content"])
        self.assertEqual(json.loads(server._events[-1]["text"])["request_id"], "again")

    def test_blocking_question_is_displayed_once(self):
        self.engine.report(self.tid, True, "缺少范围", artifacts=[])
        host = server._make_orchestrator_host(current_trigger_id="one")
        host.bind_report(self.task)
        host.execute("orchestrator_reply", dict(purpose="attention", ticket_id=self.tid,
                     text="建议先在预发验证。", human_action="使用预发环境吗？"))
        self.assertEqual(server._events[0]["text"], "建议先在预发验证。\n\n使用预发环境吗？")
        self.assertEqual(len(server._events), 1)
        self.assertEqual(self.task.state, WAITING)

    def test_attention_restart_reattach_once(self):
        self.engine.report(self.tid, True, "missing choice", artifacts=[])
        self.router("attention")
        server.handle_worker_report(dict(task_id=self.tid, round=0))
        server._engine = Engine(store=self.store)
        t = server._engine.get(self.tid)
        self.assertEqual((t.state, t.view()["question"]), (WAITING, "Choose A or B"))
        server._recover_deliveries()
        self.assertEqual(len(server._events), 1)
        self.assertEqual(server._events[0]["task_id"], t.id)
        self.assertEqual(server._events[0]["request_id"], "one")
        self.assertEqual(server._engine.archive_completed(), [])
        with self.assertRaises(ValueError):
            server._engine.set_archived(self.tid)
        host = server._make_orchestrator_host(current_trigger_id="two", current_text="A")
        choice = dict(kind="attach", ticket_id=self.tid, trigger_id="two")
        host.execute("orchestrator_route", {"decisions": [choice, choice]})
        self.assertEqual((t.state, t.question, t.appends), (RUNNING, "", ["A"]))
        self.assertIsNone(server._engine.append(self.tid, "B", only_waiting=True))
        self.assertEqual(server._engine.claim_round(self.tid), "A")
        self.assertEqual(self.store.load_task_runs(self.tid)[0]["state"], WAITING)
        server._recover_deliveries()
        self.assertFalse(any(e["kind"] == "delivery" for e in server._events))

    def test_stale_preview_and_open_refused(self):
        f = self.root / "report.txt"
        f.write_text("first")
        manifest = artifacts.diff_manifest({}, {"report.txt": (f.stat().st_mtime_ns, 5)}, self.tid, 0)
        self.engine.report(self.tid, True, "first", artifacts=manifest)
        args = dict(task=self.tid, name=f.name, round=0, revision=manifest[0]["revision"])
        h = object.__new__(server.Handler)
        h._json = Mock()
        h.path = "/api/artifacts?" + urlencode(args)
        h.do_GET()
        self.assertEqual(h._json.call_args.args[0]["text"], "first")
        f.write_text("updated")
        h.do_GET()
        self.assertEqual(h._json.call_args.args[1], 409)
        h._json.reset_mock()
        h.path = "/api/file"
        body = json.dumps(args).encode()
        h.headers = {"Content-Length": str(len(body))}
        h.rfile = io.BytesIO(body)
        with patch.object(server.subprocess, "Popen") as popen:
            h.do_POST()
            popen.assert_not_called()
        self.assertEqual(h._json.call_args.args[1], 409)
