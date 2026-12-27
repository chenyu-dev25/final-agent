"""Antigravity uses its own login and model even when FA has a verified API."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import adapters
from engine import Engine
import runtime_policy as policy
import server
from state_store import StateStore
from tier_router import normalize_runtime, resolve_tier_and_model


class NativeDispatch(unittest.TestCase):
    agent = "antigravity"
    sf = "deepseek-ai/DeepSeek-V4-Flash"

    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, HOME=root, FA_OUT_DIR=root))
        self.enterContext(patch.multiple(
            server, _adapter=adapters.PiAdapter(), _engine=Engine(), _effects=Mock(),
            _active_timers={}, _latest_timing={},
            _state_store=None, _router_llm=None, _events=[], _event_seq=0,
            _runtime_cooldown={}, _discover_workspaces=lambda: [], classify_with_squilla=lambda _: None))
        self.ready = self.enterContext(patch.object(server, "_ready_agents", return_value=[self.agent]))
        self.policy = self.save_profile()
        self.mapping = dict.fromkeys(server.TIER_ORDER, self.sf)

    def save_profile(self, **options):
        revision = policy.read()["revision"]
        profile = dict(name="SF", url="https://api.siliconflow.cn/v1", key="fixture",
                       models=[self.sf], agents=["pi", "dsh", "codex"])
        with patch("runtime_probe.check", return_value="ok"):
            receipts = [policy.probe(dict(probe="check", draft=profile, revision=revision, agent=rt,
                                          model=self.sf)) for rt in profile["agents"]]
        return policy.save(dict(revision=revision, allowed=[*profile["agents"], "opencode", self.agent],
                                add=profile, receipts=receipts, defaultRuntime=self.agent, **options),
                           adapters.AGENT_RUNTIMES)

    def test_directives(self):
        for alias in ("Antigravity", "agy", "Antigravity CLI"):
            self.assertEqual(normalize_runtime(alias), self.agent)
            self.assertEqual(server._runtime_directive("使用 " + alias + " 分析日志"), (self.agent, set()))
        self.assertEqual(server._select_smart_runtime("不要用 agy"), "blocked")
        self.assertEqual(server._runtime_directive("比较 agy 和 Codex"), ("", set()))

    def test_default_router_and_image_dispatch_bypass_api_without_rewriting_settings(self):
        settings = Path.home() / ".fa/runtime-policy.json"
        before = settings.read_bytes()
        host = server._make_orchestrator_host("text", "生成文档", tier_models=self.mapping)
        result, = host.execute("orchestrator_route", {"decisions": [
            {"kind": "accept", "target_runtime": "pi", "tier": "standard"}]})["results"]
        self.assertEqual(result["runtime"], self.agent)
        server.handle_line("检查这张图", request_id="image", images=["example.png"],
                           tier_preference="standard", tier_models=self.mapping)
        server._dispatch_automation_item(dict(prompt="生成今日报告"))
        self.assertEqual(len(server._engine.snapshot()), 3)
        for task in server._engine.snapshot():
            self.assertEqual((task.runtime, task.routing_mode, task.model), (self.agent, "runtime_default", ""))
            self.assertEqual(task.dispatch["binding"], {})
        self.assertEqual(settings.read_bytes(), before)
        self.assertEqual(policy.binding("pi", self.sf)["host"], "api.siliconflow.cn")

    def test_no_provider_binding_or_key_in_child(self):
        env = dict(HOME=str(Path.home()), FA_ROUTER_API_KEY="fixture", FA_EXECUTION_KEY="fixture",
                   FA_TASK_MODEL=self.sf, SILICONFLOW_API_KEY="fixture")
        self.assertIsNone(policy.configure(self.agent, "", {}, env, images=True))
        self.assertEqual(env, {"HOME": str(Path.home())})
        with self.assertRaises(policy.InvalidSetting):
            policy.configure(self.agent, self.sf, policy.binding("pi", self.sf), env)

    def test_inbox_image_and_redo_keep_native_mode_and_actual_model(self):
        store = StateStore(Path.home() / "state.sqlite3")
        self.addCleanup(store.close)
        self.enterContext(patch.multiple(server, _state_store=store, _engine=Engine(store=store), _live_output={}))
        sid = "a0698cab-72a2-4c12-9ae2-115d413328ae"
        models = ["native-first", "native-followup"]

        def worker(prompt, session_id, **kwargs):
            native = kwargs["native_session"]
            output = adapters._CLIOutput(self.agent, native, kwargs["on_session"], None, Mock())
            output.feed(json.dumps(dict(type="session", sessionId=sid, model=models[int(bool(native))])))
            output.feed(json.dumps(dict(type="final", text="完成")))
            return output.result(0, "", kwargs["cwd"])

        jm = Mock()
        jm.get_candidate.return_value = dict(id=1, text="分析截图", attachments=["example.png"])
        jm.find_session_task.return_value = None
        jm.build_execution_prompt.return_value = ("截图", "分析截图")
        jm.candidate_images.return_value = ["example.png"]
        jm.task_context.return_value = {}
        with patch.object(server, "_get_local_inbox", return_value=jm), patch.object(server, "handle_worker_report"), \
             patch.object(server._adapter, "run", side_effect=worker) as run:
            receipt = server._execute_local_inbox_candidate(1, tier_models=self.mapping, include_context=True)
            self.assertTrue(receipt["ok"])
            task = server._engine.mark_running(receipt["task_id"])
            server._run_one_round(task.id, task.text, 0, None)
            server._engine.append(task.id, "再分析一次", redo=True, tier_models=self.mapping)
            request = server._engine.claim_round(task.id, plan_route=server._plan_followup)
            server._run_one_round(task.id, request, 1, None)
            self.assertEqual(run.call_count, 2)
            for call in run.call_args_list:
                self.assertEqual((call.kwargs["runtime"], call.kwargs["model"]), (self.agent, ""))
                self.assertEqual(call.kwargs["images"], ["example.png"])
                self.assertNotIn("expected_binding", call.kwargs)
            self.assertEqual(run.call_args.kwargs["native_session"], sid)

        server._engine = Engine(store=store)
        handler = Mock(path="/api/tasks.json")
        server.Handler.do_GET(handler)
        row, = handler._json.call_args.args[0]["tasks"]
        self.assertEqual((row["native_id"], row["model"], row["actual_model"]), (sid, "", models[-1]))
        self.assertEqual(row["dispatch"]["binding"], {})
        restored = server._engine.get(task.id)
        for n, model in enumerate(models):
            execution = server._round_execution(restored.round_reports[n])
            self.assertEqual((execution["runtime"], execution["actual_model"]), (self.agent, model))
            self.assertNotIn("model", execution)
            self.assertNotIn("provider_host", execution)

    def test_no_sf_bypass_of_login_or_scope(self):
        self.ready.return_value = []
        with patch.object(adapters, "detect_runtimes", return_value=[dict(id=self.agent, available=True)]):
            for default in (True, False):
                decision = resolve_tier_and_model("test", tier_preference="standard", tier_models=self.mapping)
                self.assertFalse(server._pin_runtime(decision, self.agent, default=default))
                self.assertIn("Antigravity", decision.unavailable())
        self.ready.return_value = [self.agent]
        self.assertFalse(server._pin_runtime(decision, self.agent, required={"missing"}))
        policy.save(dict(revision=1, allowed=["pi"], defaultRuntime="pi"), adapters.AGENT_RUNTIMES)
        self.assertFalse(server._pin_runtime(decision, self.agent))
        with self.assertRaises(policy.InvalidSetting):
            policy.configure(self.agent, "", {}, {})

    def test_preview_and_handoff_use_native_model_without_dropping_fixed_model(self):
        public = policy.public(self.policy, adapters.AGENT_RUNTIMES, self.mapping, [self.agent], {})
        self.assertNotIn(self.agent, public["supported"])
        self.assertIn(self.agent, public["nativeOnly"])
        for tier in server.TIER_ORDER:
            row = public["tiers"][tier]
            self.assertEqual((row["selected"], row["model"], row["binding"]), (self.agent, "", {}))
        task = server._engine.create("分析日志", runtime="pi", model=self.sf,
                                     dispatch={"binding": policy.binding("pi", self.sf)})
        rt, dispatch, model, _, native = server._handoff_route(task, self.agent, "", self.mapping)
        self.assertEqual((rt, dispatch["binding"], model, native), (self.agent, {}, "", True))
        task.routing_mode = "fixed"
        with self.assertRaisesRegex(ValueError, "固定模型"):
            server._handoff_route(task, self.agent, "", self.mapping)

    def test_explicit_switch_back_to_verified_api_keeps_one_ticket_and_provider(self):
        with patch.object(server, "_ready_for_model", return_value=["dsh", "codex"]):
            for rt in ("dsh", "codex"):
                with self.subTest(rt=rt):
                    task = server._engine.create("分析日志", runtime=rt, tier="standard", model=self.sf,
                                                 dispatch={"binding": policy.binding(rt, self.sf)})
                    server._engine.report(task.id, True, "原任务")
                    self.assertTrue(server.handle_switch_runtime(task.id, self.agent))
                    server._engine.claim_round(task.id)
                    server._engine.report(task.id, True, "原生结果", actual_model="native")
                    server.handle_line("继续", "again", task_hint=task.id, runtime=rt)
                    self.assertEqual((task.runtime, task.model, task.routing_mode), (rt, self.sf, "auto"))
                    self.assertEqual(task.dispatch["binding"], policy.binding(rt, self.sf))
                    self.assertEqual(task.runtime_history[-1]["from_runtime"], self.agent)
                    self.assertEqual(task.round_reports[1]["actual_model"], "native")
            self.assertEqual(len(server._engine.snapshot()), 2)

    def test_native_start_requires_verified_selected_tier_and_refuses_changed_provider(self):
        task = server._engine.create("分析日志", runtime=self.agent, routing_mode="runtime_default")
        server._engine.report(task.id, True, "完成")
        with patch.object(server, "_ready_for_model", return_value=["pi", "opencode"]):
            self.assertIsNone(server.handle_switch_runtime(task.id, "opencode", tier_models=self.mapping))
            self.assertIsNone(server.handle_switch_runtime(task.id, "pi", tier_models={"standard": "other"}))
            self.assertEqual((task.runtime, task.runtime_history), (self.agent, []))
            self.assertTrue(server.handle_switch_runtime(task.id, "pi", tier_models=self.mapping))
            self.assertEqual((task.model, task.tier_models), (self.sf, self.mapping))
            self.assertTrue(server.handle_switch_runtime(task.id, self.agent))
            self.save_profile(remove=self.policy["profiles"][0]["id"])
            self.assertIsNone(server.handle_switch_runtime(task.id, "pi", tier_models=self.mapping))
            self.assertEqual(task.runtime, self.agent)
