"""Integration checks for quiet failures, decisions and safe same-ticket continuation."""
import json
import socket
import tempfile
import unittest
import urllib.error
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import adapters
import notices
import server
from engine import Engine, FAILED, WAITING
from orchestrator_tools import OrchestratorHost
from router_llm import RouterLLM
from prompt_settings import PromptSettings
from hermes_memory import HermesMemory
from state_store import StateStore


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = self.enterContext(closing(StateStore(self.root / "state.sqlite3")))
        self.engine = Engine(store=self.store)
        self.model = Mock(return_value={"content": "不应出现的成功总结"})
        self.enterContext(patch.multiple(server, _engine=self.engine, _state_store=self.store,
            _router_llm=RouterLLM(tool_chat_fn=self.model), _events=[], _event_seq=0, _desk=None,
            _portrait=None, _effects=Mock(), _live_output={}))
        self.enterContext(patch.object(server.threading, "Thread"))
        self.enterContext(patch.object(server.runtime_policy, "allowed", return_value=True))
        self.task = self.engine.create("只读检查最近三次 Git 提交", "first",
                                       runtime="dsh", workspace=str(self.root))
        self.tid = self.task.id

    def host(self, text):
        return OrchestratorHost(engine=self.engine, enqueue_launch=Mock(), relay_fn=Mock(),
                                emit_delivery_fn=Mock(), stop_fn=Mock(),
                                current_trigger_id="next", current_text=text, task_hint=self.tid)

    def test_bound_report_limits_context_and_preserves_saved_overrides(self):
        settings = PromptSettings(self.store)
        memory = HermesMemory(base_dir=self.root / "memory")
        desk = Mock()
        desk.context.return_value = "不相干的另一件工作"
        self.enterContext(patch.multiple(server, _prompt_settings=settings, _desk=desk,
                                         _get_memory=lambda: memory))
        self.enterContext(patch.object(memory, "read_user_md", return_value="答复请用中文"))
        self.enterContext(patch.object(memory, "read_memory_md", return_value="以前的另一个项目"))
        router = RouterLLM(prompt_source=server._main_prompt_with_memory,
                           report_source=lambda: server._main_prompt_with_memory(report_only=True))
        full = router._system_for("orchestrate")
        short = router._system_for("report")
        self.assertLess(len(short), len(full) // 2)
        self.assertIn(settings.full_values()["replies"].strip(), short)
        self.assertNotIn(settings.full_values()["dispatch"].strip(), short)
        self.assertIn("答复请用中文", short)
        for other in ["不相干的另一件工作", "以前的另一个项目"]:
            self.assertIn(other, full)
            self.assertNotIn(other, short)
        settings.save(0, {"communication": "简要说明改动", "policy": "保留版本 {version}"})
        current = router._system_for("report")
        self.assertIn("简要说明改动", current)
        self.assertIn("保留版本 FA-local", current)
        self.assertIn("只问一个", current)

    def test_timeout_once_even_after_restart_and_late_report(self):
        self.engine.report(self.tid, False, "timeout after 240s", artifacts=[])
        for _ in range(2):
            server.handle_worker_report(dict(task_id=self.tid, round=0))
        server._engine = Engine(store=self.store)
        server._recover_deliveries()
        self.model.assert_not_called()
        event, = server._events
        self.assertEqual(event["kind"], "delivery")
        payload = json.loads(event["text"])
        self.assertEqual((payload["ok"], payload["source"], payload["request_id"]), (False, "local", "first"))
        self.assertIn("DSH", payload["text"])
        self.assertIn("240 秒", payload["text"])
        self.assertIn("原任务", payload["text"])
        stored = server._engine.get(self.tid)
        self.assertEqual((stored.state, stored.error, stored.appends), (FAILED, "timeout after 240s", []))

    def test_partial_artifacts_reported_without_claiming_who_modified_them(self):
        self.engine.report(self.tid, False, "timeout after 90s", artifacts=[{"name": "partial.txt"}])
        text = notices.delivery_text(self.task)
        self.assertIn("1 个文件", text)
        self.assertIn("避免重复", text)
        self.assertNotIn("已生成", text)
        self.assertNotIn("已重试", text)
        self.assertEqual(self.task.error, "timeout after 90s")

    def test_known_provider_faults_do_not_leak_raw_responses(self):
        for fault, hint in [("401 private", "身份验证"), ("429 private", "受限"),
                            ("model_not_found", "模型"), ("network error", "连不上")]:
            task = self.engine.create("核对报告", runtime="codex")
            error = "exit 1: " + adapters._runtime_issue("codex", fault)
            self.engine.report(task.id, False, error)
            text = notices.failure_guidance(task)
            self.assertIn(hint, text)
            self.assertNotIn("private", text)
            self.assertNotIn("exit", text)
        self.engine.report(self.tid, True, "timeout after 90s")
        self.assertEqual(notices.failure_guidance(self.task), "")

    def test_worker_plain_provider_error_is_not_passed_to_router_or_next_worker(self):
        worker = Mock()
        worker.run.return_value = adapters.PiResult(True, "API Error: 401 private", actual_model="demo-model")
        self.engine.mark_running(self.tid)
        with patch.multiple(server, _adapter=worker, _mark_runtime_unhealthy=Mock(),
                            _local_dispatch=lambda: False, _router_loop_running=Mock(is_set=lambda: False)):
            self.assertTrue(server._run_one_round(self.tid, "检查提交", 0, "first"))
        worker.run.assert_called_once()
        self.model.assert_not_called()
        self.assertEqual(self.task.state, FAILED)
        self.assertEqual(self.task.round_reports[0]["actual_model"], "demo-model")
        self.assertNotIn("private", self.task.error + json.dumps(server._events))
        self.engine.append(self.tid, "继续", "next")
        self.engine.claim_round(self.tid)
        self.assertNotIn("private", self.task.followup_prompt("继续", include_history=True))

    def test_failed_followup_keeps_correction_and_drops_stale_success(self):
        original_session = self.task.session_id
        self.engine.report(self.tid, True, "旧版本处理成功", artifacts=[])
        edit = "改查预发，不能修改代码"
        self.engine.append(self.tid, edit, "correction")
        self.engine.claim_round(self.tid)
        self.engine.report(self.tid, False, "timeout after 90s", round_request=edit, artifacts=[])
        self.assertEqual(self.task.result, "")
        self.assertNotIn("旧版本", self.task.detail())
        self.engine.append(self.tid, "继续", "retry")
        self.engine.claim_round(self.tid)
        prompt = self.task.followup_prompt("继续", include_history=True)
        self.assertIn("预发", prompt)
        self.assertIn("上轮未完成", prompt)
        self.assertIn("90s", prompt)
        self.assertIn("不要重复", prompt)
        self.assertNotIn("旧版本", prompt)
        self.assertEqual(self.engine.finished_round(self.tid, 0).result, "旧版本处理成功")
        self.assertEqual(self.engine.finished_round(self.tid, 1).error, "timeout after 90s")
        self.assertEqual(self.engine.get(self.tid).session_id, original_session)

    def test_question_follows_answer_to_worker_and_back_to_router(self):
        self.engine.report(self.tid, True, "有两个分支", artifacts=[])
        question = "检查 release 分支吗？"
        self.assertTrue(self.engine.await_answer(self.tid, 0, question, "建议先检查 release 分支。"))
        self.assertEqual(self.task.state, WAITING)
        self.engine.append(self.tid, "对", "yes", only_waiting=True, waiting_round=0)
        self.engine.claim_round(self.tid)
        for include in (True, False):
            prompt = self.task.followup_prompt("对", include_history=include)
            self.assertIn(question, prompt)
            self.assertTrue(prompt.endswith("对"))
        self.engine.report(self.tid, True, "有三次改动", artifacts=[], round_request="对")
        server.handle_worker_report(dict(task_id=self.tid, round=1))
        messages = self.model.call_args.args[0]
        self.assertIn(question, messages[-1]["content"])
        self.assertIn("本轮追加输入：对", messages[-1]["content"])
        self.assertEqual(self.task.round_reports[1]["request"], "对")
        self.assertEqual(self.task.round_reports[1]["output"], "有三次改动")

    def test_retry_respects_intent_and_preserves_user_limits(self):
        self.engine.report(self.tid, False, "timeout after 90s")
        for text in ("为什么失败了", "不要重试", "重试有风险吗？", "先别重跑", "只解释怎么重试", "重试 task-0002"):
            host = self.host(text)
            self.assertIn("refused", host.execute("orchestrator_ticket_retry", {"ticket_id": self.tid}))
            host._enqueue_launch.assert_not_called()
        note = "重试，只看最近一条，不要改文件"
        host = self.host(note)
        for _ in range(2):
            host.execute("orchestrator_ticket_retry", {"ticket_id": self.tid})
        self.assertEqual(self.task.appends, [note])
        host._enqueue_launch.assert_called_once_with(self.tid)
        host._relay.assert_called_once()
        self.assertTrue(host.turn.has_user_action)

    def test_one_direct_answer_per_turn_bound_to_real_request(self):
        host = self.host("为什么需要调整表结构")
        for text in ("列范围不够。", "重复"):
            host.execute("orchestrator_reply", {"purpose": "answer", "text": text, "trigger_id": "forged"})
        host._relay.assert_called_once_with("列范围不够。", "router", "next")


class RouterConnectionTests(unittest.TestCase):
    def test_router_uses_system_trust_on_first_attempt_and_stops_on_tls_error(self):
        import ssl
        router = RouterLLM(base_url="https://invalid.test/v1", api_key="fixture")
        error = urllib.error.URLError(ssl.SSLCertVerificationError("certificate rejected"))
        with patch("router_llm.tls_context", wraps=ssl.create_default_context) as tls, \
                patch("urllib.request.urlopen", side_effect=error) as send:
            with self.assertRaises(urllib.error.URLError):
                router._open_chat_completions({})
            send.assert_called_once()
            tls.assert_called_once()
            context = send.call_args.kwargs["context"]
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(context.check_hostname)

    def test_only_retry_before_any_request_was_accepted(self):
        router = RouterLLM(base_url="https://invalid.test/v1", api_key="fixture")
        for transient in (ConnectionRefusedError(), socket.gaierror(socket.EAI_AGAIN, "temporary")):
            with patch("urllib.request.urlopen", side_effect=[urllib.error.URLError(transient), "ok"]) as send, \
                    patch("router_llm.time.sleep"):
                self.assertEqual(router._open_chat_completions({}), "ok")
                self.assertEqual(send.call_count, 2)
                self.assertEqual(send.call_args_list[0], send.call_args_list[1])
        for failure in (urllib.error.URLError(TimeoutError()), urllib.error.URLError(ConnectionResetError()),
                        urllib.error.HTTPError("url", 429, "limited", {}, None)):
            with patch("urllib.request.urlopen", side_effect=failure) as send:
                with self.assertRaises(urllib.error.URLError):
                    router._open_chat_completions({})
                send.assert_called_once()

    def test_decision_guidance_does_not_replace_user_prompt(self):
        router = RouterLLM(prompt_source=lambda: "用简短中文")
        for phase in ("report", "orchestrate"):
            prompt = router._system_for(phase)
            self.assertIn("用简短中文", prompt)
            self.assertIn("先给首选做法", prompt)
            self.assertIn("只问一个", prompt)
            self.assertIn("不得重试", prompt)
        call = Mock(return_value="只完成前半段")
        router = RouterLLM(chat_fn=call)
        router.inspect_answer("进度怎么样", "订阅" + "x" * 3000 + "最新一轮失败")
        self.assertIn("最新一轮失败", call.call_args.args[1])
