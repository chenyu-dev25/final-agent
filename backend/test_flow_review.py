"""Offline integration checks for the main conversation. All state is ephemeral."""
import datetime
import io
import json
import queue
import tempfile
import threading
import unittest
import urllib.error
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import server
from automations import AutomationManager
from engine import Engine
from orchestrator_tools import ORCHESTRATOR_TOOLS, DSH_TOOL_HOST_PROTOCOL
from prompt_settings import PromptSettings
from router_llm import RouterLLM, FA_HOST_CAPABILITIES
from state_store import StateStore


def tool(name, **args):
    return {"content": "", "tool_calls": [{"id": "x", "function": {
        "name": "orchestrator_" + name, "arguments": json.dumps(args)}}]}


class Flow(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(server.runtime_policy, "_root", return_value=self.root / ".fa"))
        self.engine = Engine()
        self.effects = Mock()
        self.enterContext(patch.multiple(server, _engine=self.engine, _effects=self.effects,
            _router_llm=None, _input_q=queue.Queue(), _portrait=None, _events=[], _event_seq=0,
            _state_store=None, _discover_workspaces=lambda: [], classify_with_squilla=lambda _: None))
        self.probe = self.enterContext(patch.object(server.adapters, "probe_all_runtimes", return_value={}))

    def launches(self):
        return [c.args[1] for c in self.effects.enqueue.call_args_list if c.args[0] == "launch"]

    def test_chat_runtime_api_and_schema(self):
        route = next(t["function"] for t in ORCHESTRATOR_TOOLS if t["function"]["name"] == "orchestrator_route")
        props = route["parameters"]["properties"]["decisions"]["items"]["properties"]
        agents = ["pi", "claude", "codex", "dsh", "gemini", "opencode", "aider", "antigravity"]
        self.assertEqual(props["target_runtime"]["enum"], agents)
        for rt in agents:
            self.assertIn(f"`{rt}`", DSH_TOOL_HOST_PROTOCOL)
        with patch.object(server.threading, "Thread"), patch.object(server, "_record_request", return_value="new"):
            for rt in [*agents, "auto", "gh", "git-cli", "unknown"]:
                data = json.dumps({"runtime": rt, "text": "task"}).encode()
                handler = Mock(path="/api/send", headers={"Content-Length": str(len(data))}, rfile=io.BytesIO(data))
                server.Handler.do_POST(handler)
                if rt in agents or rt == "auto":
                    self.assertTrue(handler._json.call_args.args[0]["ok"])
                    self.assertEqual(server._input_q.get_nowait()["runtime"], "" if rt == "auto" else rt)
                else:
                    self.assertEqual(handler._json.call_args.args[1], 400)
                    self.assertTrue(server._input_q.empty())

    def test_failed_router_does_not_dispatch_or_leak_errors(self):
        for problem, hint in [
            (urllib.error.URLError(ConnectionRefusedError("private")), "连不上"),
            (urllib.error.URLError(TimeoutError("private")), "超时"),
            (urllib.error.HTTPError("private", 401, "private", {}, None), "认证失败"),
            (urllib.error.HTTPError("private", 429, "private", {}, None), "稍后重试"),
            ({"content": ""}, "没有返回有效回复"),
        ]:
            with self.subTest(hint=hint):
                model = Mock(side_effect=[problem])
                server._router_llm = RouterLLM(tool_chat_fn=model)
                server.handle_line("[工作区: demo]\nHi!")
                model.assert_called_once()
                answer = self.effects.enqueue.call_args.args[2]["text"]
                self.assertTrue(answer.startswith("你好，我在。"))
                self.assertIn(hint, answer)
                self.assertNotIn("private", answer)
        server._router_llm = RouterLLM(tool_chat_fn=Mock(side_effect=ConnectionRefusedError()))
        server.handle_line("帮我写周报")
        answer = self.effects.enqueue.call_args.args[2]["text"]
        self.assertIn("没有派发新任务", answer)
        self.assertIn("测试连接", answer)
        self.assertEqual(self.launches(), [])
        self.assertFalse(self.engine.snapshot())

    def test_no_certificate_retry_for_failed_authentication(self):
        model = RouterLLM(base_url="https://model.invalid", api_key="test")
        with patch("urllib.request.urlopen", side_effect=urllib.error.HTTPError(
                "private", 403, "private", {}, None)) as send:
            with self.assertRaises(urllib.error.HTTPError):
                model._open_chat_completions({})
            send.assert_called_once()

    def test_no_router_uses_local_agent_and_no_phantom_pi(self):
        self.enterContext(patch.multiple(server, _runtime_cooldown={}, _adapter=server.PiAdapter()))
        self.probe.return_value = {"runtimes": [{"id": "gh", "kind": "tool", "ready": True}]}
        server.handle_line("新建一份周报")
        self.assertEqual(self.launches(), [])
        host = server._make_orchestrator_host("offline", "写个脚本")
        res = host.execute("orchestrator_route", {"decisions": [{"kind": "accept"}]})
        self.assertIn("refused", res["results"][0])
        self.assertEqual(self.launches(), [])
        self.probe.return_value["runtimes"].append({"id": "dsh", "kind": "agent", "ready": True})
        # 仅安装了 CLI 不代表该 CLI 可以执行目标模型。
        server.handle_line("新建一份周报")
        self.assertEqual(self.launches(), [])
        self.assertFalse(self.engine.snapshot())
        with patch("model_catalog.model_arg", side_effect=lambda rt, model: model if rt == "dsh" else ""):
            server.handle_line("新建一份周报")
            self.assertEqual(self.launches(), [])
            server.runtime_policy.save(dict(allowed=["dsh"], revision=0), server.AGENT_RUNTIMES)
            server.handle_line("新建一份周报")
        task, = self.engine.snapshot()
        self.assertEqual((task.runtime, self.launches()), ("dsh", [task.id]))

    def test_pinned_auto_and_handoff_for_extra_agents(self):
        self.enterContext(patch.multiple(server, _runtime_cooldown={}, _adapter=Mock()))
        for rt in ("dsh", "gemini", "opencode", "aider", "antigravity"):
            with self.subTest(runtime=rt):
                self.probe.return_value = {"runtimes": [
                    {"id": rt, "ready": True}, {"id": "gh", "ready": True, "kind": "tool"},
                    {"id": "codex", "ready": False},
                ]}
                model = Mock(side_effect=[
                    tool("route", decisions=[{"kind": "accept", "trigger_id": rt, "target_runtime": "pi"}]),
                    {"content": "", "tool_calls": []},
                ])
                server._router_llm = RouterLLM(tool_chat_fn=model)
                server.runtime_policy.save(dict(allowed=list(server.AGENT_RUNTIMES),
                    defaultRuntime=rt, revision=server.runtime_policy.read()["revision"]), server.AGENT_RUNTIMES)
                server.handle_line("写个脚本", request_id=rt)
                context = model.call_args_list[0].args[0][1]["content"]
                self.assertIn(f"{rt}(", context)
                self.assertNotIn("gh(", context)
                task = self.engine.snapshot()[-1]
                self.assertEqual(task.runtime, rt)
                self.assertIn(task.id, self.launches())
                self.probe.return_value = {}
                pinned = server._make_orchestrator_host("pin", "写个脚本", runtime=rt)
                pinned.execute("orchestrator_route", {"decisions": [{"kind":"accept", "target_runtime":"pi"}]})
                self.assertEqual(self.engine.snapshot()[-1].runtime, rt)
                old = self.engine.create("draft", runtime="pi", workspace=str(self.root))
                session = old.session_id
                result = pinned.execute("orchestrator_route", {"decisions": [
                    {"kind":"switch_runtime", "ticket_id":old.id, "target_runtime":rt}]})["results"][0]
                self.assertEqual(result["runtime"], rt)
                self.assertEqual(old.workspace, str(self.root))
                self.assertNotEqual(old.session_id, session)
                self.assertIn(server.RUNTIME_LABELS[rt], result["handoff_brief"])
                self.assertEqual(self.launches()[-1], old.id)

    def dsh_only(self, *, original_ok=False, mode="squilla"):
        profile = dict(id="test", url="https://example.test/v1", name="test", key="dummy",
                       models=["demo/original", "demo/next"], agents=["pi", "dsh"],
                       checks=[dict(agent="dsh", model="demo/next", status="ok")])
        if original_ok:
            profile["checks"].append(dict(agent="dsh", model="demo/original", status="ok"))
        profile["fingerprint"] = server.runtime_policy._fingerprint(profile)
        policy = dict(allowed=["dsh"], profiles=[profile], linked=None)
        self.enterContext(patch.object(server.runtime_policy, "read", return_value=policy))
        self.enterContext(patch.object(server, "_local_dispatch", return_value=True))
        self.enterContext(patch.object(server.adapters, "detect_runtimes", return_value=[
            dict(id="pi", available=True), dict(id="dsh", available=True)]))
        return self.engine.create("原始任务", "r1", runtime="pi", model="demo/original",
                                  workspace=str(self.root), routing_mode=mode, tier="pro",
                                  dispatch={"binding": {"id":"test", "host":"example.test"}})

    def test_continue_hands_off_same_ticket_and_round_history(self):
        task = self.dsh_only()
        original = task.session_id
        self.engine.report(task.id, True, "第一轮结论")
        server.append_event("user", "原始任务", request_id="r1")
        server.append_event("user", "继续", request_id="r2")
        server.append_event("user", "稍后的其他请求", request_id="r3")
        server._router_llm = Mock()
        server.handle_line("继续", "r2", tier_models={"standard": "demo/next"})
        self.assertEqual([t.id for t in self.engine.snapshot()], [task.id])
        self.assertEqual(self.launches(), [task.id])
        self.assertNotEqual(original, task.session_id)
        self.assertEqual((task.runtime, task.tier, task.model), ("dsh", "standard", "demo/next"))
        self.assertEqual(task.workspace, str(self.root))
        self.assertIn("第一轮结论", self.engine.claim_round(task.id))
        self.assertEqual(task.round_request_ids, {0:["r1"], 1:["r2"]})
        self.assertEqual(task.round_reports[0]["runtime"], "pi")
        self.engine.report(task.id, True, "第二轮结论")
        self.assertEqual(server._round_execution(task.round_reports[1]),
                         dict(runtime="dsh", model="demo/next", provider_host="example.test",
                              tier="standard", routing_reason="交接时使用已验证的兼容模型"))
        session = task.session_id
        server.handle_line("继续", "r4", task_hint=task.id)
        self.assertEqual(self.engine.claim_round(task.id), "继续")
        self.assertEqual((session, task.round), (task.session_id, 2))
        server._router_llm.orchestrate.assert_not_called()

    def test_selected_followup_redirects_accept_and_deduplicates_handoff(self):
        task = self.dsh_only(original_ok=True)
        original = task.session_id
        self.engine.mark_running(task.id)
        with patch.object(server, "_task_busy", {task.id}), patch.object(server, "_adapter") as worker:
            host = server._make_orchestrator_host("r2", "补齐结论", task_hint=task.id)
            results = host.execute("orchestrator_route", {"decisions":[
                {"kind":"accept"}, {"kind":"attach", "ticket_id":task.id}]})["results"]
            worker.stop.assert_called_once_with(task.id)
        self.assertEqual(results[0]["runtime"], "dsh")
        self.assertEqual(results[0], results[1])
        self.assertEqual(self.launches(), [task.id])
        self.assertEqual(task.model, "demo/original")
        self.assertIsNone(self.engine.report(task.id, True, "旧输出", session_id=original))
        self.assertIn("补齐结论", self.engine.claim_round(task.id))
        self.assertEqual(len(self.engine.snapshot()), 1)

    def test_fixed_or_ambiguous_continuation_does_not_create_or_downgrade(self):
        task = self.dsh_only(mode="fixed")
        session = task.session_id
        self.engine.report(task.id, True, "结论")
        server.handle_line("继续", "r2", task_hint=task.id, tier_models={"standard":"demo/next"})
        self.assertIn("固定模型", self.effects.enqueue.call_args.args[2]["text"])
        server.append_event("user", "原始任务", request_id="r1")
        server.append_event("stream_clear", "")
        server.handle_line("继续", "r3")
        self.assertIn("选中", self.effects.enqueue.call_args.args[2]["text"])
        self.assertEqual((task.runtime, task.session_id), ("pi", session))
        self.assertEqual(len(self.engine.snapshot()), 1)
        self.assertEqual(self.launches(), [])

    def test_manual_switch_keeps_selected_task_and_interrupted_request(self):
        task = self.dsh_only(original_ok=True)
        with patch.object(server.runtime_policy, "allowed", return_value=True):
            self.engine.report(task.id, True, "第一轮结论")
            self.engine.append(task.id, "生成文件", request_id="r2")
            self.engine.claim_round(task.id)
        server.append_event("user", "生成文件", request_id="r2")
        other = self.engine.create("其他任务", "other", runtime="dsh")
        host = server._make_orchestrator_host("r3", "换 DSH", task_hint=task.id)
        result, = host.execute("orchestrator_route", {"decisions":[dict(
            kind="switch_runtime", ticket_id="latest", target_runtime="dsh")]})["results"]
        self.assertEqual(result["task_id"], task.id)
        self.assertEqual(other.runtime_history, [])
        self.assertIn("生成文件", self.engine.claim_round(task.id))
        self.assertEqual(task.round, 2)
        self.assertEqual(self.launches(), [task.id])

    def test_waiting_handoff_keeps_question_and_only_consumes_valid_answer(self):
        task = self.dsh_only(original_ok=True)
        self.engine.report(task.id, True, "等待确认")
        self.assertTrue(self.engine.await_answer(task.id, 0, "使用什么格式？", ""))
        server.handle_line("过期", "r2", task_hint=task.id, answer_waiting=True, waiting_round=1)
        self.assertFalse(self.launches())
        server.handle_line("Markdown", "r3", task_hint=task.id, answer_waiting=True, waiting_round=0)
        brief = self.engine.claim_round(task.id)
        self.assertIn("使用什么格式", brief)
        self.assertIn("Markdown", brief)
        self.assertNotIn("过期", brief)
        self.assertEqual(self.launches(), [task.id])

    def test_extra_agents_do_not_expand_automations_or_sources(self):
        git, jm = Mock(), Mock()
        for source in (git, jm):
            source.get_candidate.return_value = {"id": "1"}
            source.build_execution_prompt.return_value = ("title", "prompt")
        jm.find_session_task.return_value = None
        with patch.multiple(server, _get_git_source=lambda: git, _get_local_inbox=lambda: jm):
            for rt in ("dsh", "gemini", "opencode", "aider"):
                with self.assertRaises(ValueError):
                    server._dispatch_automation_item({"prompt":"task", "runtime":rt})
                self.assertFalse(server.handle_execute_git_candidate("gh-1", runtime=rt)["ok"])
                self.assertFalse(server.handle_execute_local_inbox_candidate("1", runtime=rt)["ok"])
        self.assertEqual(self.launches(), [])

    def test_verification_uses_user_text_and_ignores_generated_context(self):
        server._record_request("新增的给我", "list-check")
        self.assertEqual(server._original_request(["list-check"], "另存为 agent.md"), "新增的给我")
        self.assertEqual(server._original_request(["expired"], "新增的给我\n（补充上下文：保存为 a.md）"), "新增的给我")
        self.assertEqual(server._original_request(["a", "b"], "写入 a.md"), "")

    def test_explicit_delegation_runs_question_but_quoted_phrase_does_not(self):
        model = Mock(return_value=tool("reply", purpose="answer", text="直接回答"))
        server._router_llm = RouterLLM(tool_chat_fn=model)
        server.handle_line("解释“交给执行器执行：查询”是什么意思", request_id="before")
        self.assertEqual(self.launches(), [])
        server.handle_line("请交给当前执行器执行：这个字段为什么要改？", request_id="run", runtime="pi")
        self.assertEqual(model.call_count, 1)
        task, = self.engine.snapshot()
        self.assertEqual(self.launches(), [task.id])
        server.handle_line("交给执行器处理：一起核对数据", request_id="more", task_hint=task.id)
        self.assertEqual(model.call_count, 1)
        self.assertEqual(len(self.engine.snapshot()), 1)

    def test_pinned_dispatch_followed_by_timeout(self):
        model = Mock(side_effect=[tool("route", decisions=[
            {"kind":"accept", "trigger_id":"q", "target_runtime":"codex", "workspace":"/"}]),
            TimeoutError()])
        server._router_llm = RouterLLM(tool_chat_fn=model)
        server.handle_line("生成文档", request_id="q", runtime="pi", workspace=str(self.root))
        self.assertEqual(model.call_count, 2)
        t, = self.engine.snapshot()
        self.assertEqual((t.runtime, t.workspace, self.launches()), ("pi", str(self.root), [t.id]))

    def test_no_dispatch_on_model_error_or_offline_greeting(self):
        server.handle_line("你好！")
        server._router_llm = RouterLLM(tool_chat_fn=Mock(side_effect=TimeoutError()))
        server.handle_line("上次做得怎么样？")
        self.assertEqual(self.launches(), [])
        self.assertEqual(self.engine.snapshot(), [])

    def test_concurrent_duplicates(self):
        results = []
        threads = [threading.Thread(target=lambda: results.append(
            server._record_request("hello", "request"))) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results.count("new"), 1)
        self.assertEqual(results.count("duplicate"), 9)
        self.assertEqual(server._record_request("other", "request"), "conflict")
        self.assertEqual(len(server._events), 1)

    def test_input_and_report_are_independent_and_continuations_ordered(self):
        started, free, b, report = (threading.Event() for _ in range(4))
        order = []
        def handle(text, **kwargs):
            if text == "A":
                started.set()
                free.wait(4)
            order.append(text)
            if text == "B":
                b.set()
        self.enterContext(patch.multiple(server, handle_line=handle, handle_worker_report=lambda _: report.set()))
        loop = threading.Thread(target=server.router_loop, daemon=True)
        loop.start()
        try:
            server._input_q.put({"text":"A", "task_hint":"t"})
            self.assertTrue(started.wait(2))
            server._input_q.put({"text":"A2", "task_hint":"t"})
            server._input_q.put({"text":"B"})
            server._input_q.put({"type":"worker_report"})
            self.assertTrue(b.wait(2) and report.wait(2))
            self.assertEqual(order, ["B"])
        finally:
            free.set()
            server._input_q.put(None)
            loop.join(3)
        self.assertFalse(loop.is_alive())
        self.assertEqual(order, ["B", "A", "A2"])

    def test_saved_dsh_fields_resolve_and_refused_reply_can_recover(self):
        store = self.enterContext(closing(StateStore(self.root/"state.sqlite")))
        settings = PromptSettings(store)
        settings.save(0, {"communication": "用中文沟通"})
        self.enterContext(patch.multiple(server, _prompt_settings=settings, _get_memory=Mock()))
        model = Mock(side_effect=[tool("reply", purpose="result", text="错了"),
                                  tool("reply", purpose="answer", text="可以")])
        server._router_llm = RouterLLM(tool_chat_fn=model, prompt_source=server._main_prompt_with_memory)
        server.handle_line("你好", "q")
        system = model.call_args.args[0][0]["content"]
        self.assertIn("用中文沟通", system)
        self.assertIn(FA_HOST_CAPABILITIES, system)
        self.assertIn("{variables}", settings.full_values()["environment"])
        self.assertNotIn("{variables}", system)
        self.assertNotIn("{mode}", system)
        self.assertEqual(model.call_count, 2)
        self.assertEqual(self.effects.enqueue.call_args.args[2]["text"], "可以")

    def test_two_questions_resume_only_selected_ticket_once(self):
        for name in ["A", "B"]:
            t = self.engine.create(name, name)
            self.engine.mark_running(t.id)
            self.engine.report(t.id, True, "?", artifacts=[])
            self.assertTrue(self.engine.await_answer(t.id, 0, "choose", "?"))
        server.handle_line("stale", "old", task_hint=t.id, answer_waiting=True, waiting_round=7)
        self.assertEqual(self.launches(), [])
        for answer in ["yes", "no"]:
            server.handle_line(answer, answer, task_hint=t.id, answer_waiting=True)
        self.assertEqual(self.engine.get("task-0001").state, "waiting")
        self.assertEqual(t.appends, ["yes"])
        self.assertEqual(self.launches(), [t.id])

    def test_cron_restart_invalid_directory_and_manual_retry(self):
        path = self.root/"autos.json"
        autos = AutomationManager(path=path)
        item = autos.upsert(dict(name="日报", prompt="写报告", runtime="pi", workspace=str(self.root/"missing")))
        now = datetime.datetime(2026, 12, 13, 9)
        self.assertEqual(autos.tick(server._dispatch_automation_item, now=now), [])
        aid = item["id"]
        self.assertIn("工作区", autos.get(aid)["lastError"])
        autos.upsert(dict(item, workspace=str(self.root)))
        self.assertEqual(autos.tick(server._dispatch_automation_item, now=now+datetime.timedelta(days=1)), [aid])
        autos = AutomationManager(path=path)
        self.assertEqual(autos.tick(server._dispatch_automation_item, now=now+datetime.timedelta(days=1)), [])
        t, = self.engine.snapshot()
        self.assertEqual(t.workspace, str(self.root))
        self.assertEqual(t.source_type, "automation")
        self.assertEqual(autos.get(aid)["lastError"], "")
        self.assertEqual(autos.get(aid)["lastTaskId"], t.id)
        self.assertEqual(self.launches(), [t.id])

    def test_git_confirm_twice(self):
        git = Mock()
        candidate = {"source": "github"}
        git.get_candidate.return_value = candidate
        git.get_config.return_value = {"defaultRuntime":"pi"}
        git.build_execution_prompt.return_value = ("title", "full instructions")
        git.mark_confirmed.side_effect = lambda _, **kw: candidate.update(taskId=kw["task_id"])
        with patch.object(server, "_get_git_source", return_value=git):
            first = server.handle_execute_git_candidate("gh-one")
            second = server.handle_execute_git_candidate("gh-one")
        self.assertEqual(first["task_id"], second["task_id"])
        self.assertEqual(self.launches(), [first["task_id"]])
        self.assertIn("full instructions", self.engine.get(first["task_id"]).text)
