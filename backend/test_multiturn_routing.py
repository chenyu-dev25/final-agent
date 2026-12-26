"""Thread ownership, provider binding and persistent per-round routing."""
from contextlib import closing
from pathlib import Path
import json
import tempfile
import unittest
from unittest.mock import Mock, patch

from engine import Engine
import runtime_policy as policy
import server
from state_store import StateStore
import tier_router as tiers


MODELS = dict(fast="demo/small", standard="demo/medium", pro="demo/large", flagship="demo/xlarge")


def profile(name, models):
    value = dict(id=name, url="https://example.test/v1", name=name, key="dummy",
                 agents=["pi"], models=models, checks=[
                     dict(agent="pi", model=model, status="ok") for model in models])
    value["fingerprint"] = policy._fingerprint(value)
    return value


def prediction(intent="new_task", next_code="C0"):
    return tiers.SquillaPrediction("C0", "fast", intent, 0.9, 1,
                                   {"C0": .9, "C1": .05, "C2": .04, "C3": .01},
                                   next_code=next_code)


class MultiTurnTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = self.enterContext(closing(StateStore(root / "state.sqlite")))
        self.e = Engine(store=self.store)
        self.policy = dict(allowed=["pi"], profiles=[profile("local", list(MODELS.values()))], linked=None)
        self.enterContext(patch.object(policy, "read", return_value=self.policy))
        self.enterContext(patch.multiple(server, _engine=self.e, _state_store=None, _effects=Mock(),
            _router_llm=None, _portrait=None, _events=[], _event_seq=0, _local_dispatch=lambda: True))

    def task(self, mode="squilla", ok=True, source="manual"):
        task = self.e.create("第一问", "a", tier="fast", runtime="pi", model=MODELS["fast"],
                             tier_models=MODELS, routing_mode=mode, source_type=source,
                             dispatch={"binding": policy.binding("pi", MODELS["fast"])},
                             route_meta={"user_text": "第一问", "code": "C0"})
        self.e.report(task.id, ok, "首轮原文", round_request="第一问\n【补充上下文】额外材料",
                      actual_model=MODELS["fast"])
        return task

    def claim(self, task):
        return self.e.claim_round(task.id, session_id=task.session_id, plan_route=server._plan_followup)

    def test_local_tier_beats_role_and_cloud_but_not_user(self):
        text = "给这份代码审查报告起个标题"
        d = tiers.resolve_tier_and_model(text, llm_tier="pro", tier_models={**MODELS, "key": "ignore"},
                                        squilla_pred=prediction("continue", "C2"))
        self.assertEqual((d.tier, d.model, d.tier_models), ("fast", MODELS["fast"], MODELS))
        self.assertEqual(d.route_meta["intent"], "new_task")
        self.assertAlmostEqual(d.route_meta["margin"], .85)
        pinned = tiers.resolve_tier_and_model(text, tier_preference="standard", squilla_pred=prediction())
        self.assertEqual((pinned.mode, pinned.tier), ("fixed", "standard"))

    def test_selected_correction_cannot_be_swallowed_by_assistant(self):
        task = self.task()
        session = task.session_id
        server._router_llm = Mock(supports_tools=True)
        redo = prediction("redo", "C1")
        with patch.object(server, "classify_with_squilla", return_value=redo), \
                patch.object(tiers, "classify_with_squilla", return_value=redo) as infer:
            server.handle_line("不对，重新翻译", "b", task_hint=task.id)
            server._router_llm.orchestrate.assert_not_called()
            self.assertEqual(self.claim(task), "不对，重新翻译")
            ctx = infer.call_args.kwargs["context"]
            self.assertEqual(ctx["history_user"], ["第一问"])
            self.assertEqual(ctx["previous_answer"], "首轮原文")
            self.assertEqual(ctx["active_route_tier"], "C0")
        self.assertEqual((task.session_id, task.session_model), (session, MODELS["fast"]))
        self.assertEqual((task.tier, task.model), ("standard", MODELS["standard"]))
        self.assertEqual(task.round_request_ids, {0: ["a"], 1: ["b"]})
        self.e.report(task.id, True, "修正版", actual_model=task.model)
        self.e = Engine(store=self.store)
        task = self.e.get(task.id)
        self.assertEqual(tiers.intent_context(task)["history_user"], ["第一问", "不对，重新翻译"])
        self.assertEqual(task.session_id, session)
        for i, tier in enumerate(("pro", "flagship", "flagship"), 2):
            self.e.append(task.id, "再试", redo=True)
            self.claim(task)
            self.assertEqual((task.round, task.tier, task.session_model), (i, tier, MODELS["fast"]))
            self.e.report(task.id, True, "已更正", actual_model=task.model)
        for i, tier in enumerate(("fast", "standard", "pro", "flagship", "flagship")):
            self.assertEqual(task.round_reports[i]["actual_model"], MODELS[tier])
            self.assertEqual(task.round_reports[i]["tier"], tier)
        self.assertEqual(task.route_meta["code"], "C3")
        self.assertEqual(task.round_reports[2]["route_meta"]["code"], "C2")
        self.assertEqual(task.round_reports[3]["route_meta"]["code"], "C3")
        self.assertEqual(task.session_id, session)
        self.assertIn("已在最高档", task.routing_reason)
        self.e = Engine(store=self.store)
        restored = self.e.get(task.id)
        self.assertEqual((restored.tier, restored.model), ("flagship", MODELS["flagship"]))
        self.assertEqual(restored.view()["tier_label"], "L4 旗舰")
        self.assertIn("L4旗舰", restored.card())
        self.assertEqual(tiers.intent_context(restored)["active_route_tier"], "C3")

    def test_old_c3_record_preserves_legacy_pro_binding(self):
        old_models = dict(fast=MODELS["fast"], standard=MODELS["standard"], pro=MODELS["pro"])
        task = self.e.create("旧任务", "old", tier="pro", model=old_models["pro"], runtime="pi",
                             tier_models=old_models, routing_mode="squilla", route_meta={"code": "C3"},
                             dispatch={"binding": policy.binding("pi", old_models["pro"])})
        self.e.report(task.id, True, "旧结果", actual_model=task.model)
        self.e = Engine(store=self.store)
        restored = self.e.get(task.id)
        self.assertEqual(tiers.intent_context(restored)["active_route_tier"], "C3")
        self.e.append(restored.id, "补充说明")
        self.claim(restored)
        self.assertEqual(tiers.intent_context(restored)["active_route_tier"], "C3")
        self.e.report(restored.id, True, "澄清结果", actual_model=restored.model)
        for redo in (False, True):
            self.e.append(restored.id, "继续", tier_models=MODELS, redo=redo)
            self.claim(restored)
            self.assertEqual((restored.tier, restored.model), ("pro", old_models["pro"]))
            self.assertEqual(restored.route_meta["code"], "C3")
            self.assertNotIn("→", restored.routing_reason)
            self.e.report(restored.id, True, "新结果", actual_model=restored.model)

    def test_attachment_owns_session_even_if_intent_predicts_new(self):
        task = self.task()
        self.e.append(task.id, "接着做", route_request="接着做", tier_models={"fast":"demo/changed"})
        with patch.object(tiers, "classify_with_squilla", return_value=prediction()):
            self.claim(task)
        self.assertEqual((task.model, task.route_meta["intent"]), (MODELS["fast"], "continue"))
        self.assertFalse(task.pending_route)

    def test_explicit_new_request_never_reuses_prior_task(self):
        task = self.task()
        with patch.object(server, "classify_with_squilla", return_value=prediction()) as infer, \
                patch.object(server, "_select_smart_runtime", return_value="pi"):
            server.handle_line("新任务：重新翻译", "b", task_hint=task.id, tier_models=MODELS)
        infer.assert_called_once_with("新任务：重新翻译")
        self.assertEqual(len(self.e.snapshot()), 2)
        self.assertFalse(task.appends)

    def test_regenerate_matches_one_verified_manual_answer_once(self):
        task = self.task()
        server.append_event("user", "第一问", request_id="a")

        def redo(expected=0, text="第一问"):
            server.handle_line(text, "repeat", task.id, explicit_control="redo", expected_round=expected)
        redo()
        self.assertFalse(task.appends)
        self.e.record_verification(task.id, 0, {"verdict":"verified"})
        redo(1)
        redo(False)
        redo(text="篡改原文")
        self.assertFalse(task.appends)
        redo()
        redo()
        self.assertEqual(task.appends, ["第一问"])
        self.assertEqual(self.claim(task), "第一问")
        self.assertEqual(task.tier, "standard")
        self.e.report(task.id, True, "第二版")
        self.e.record_verification(task.id, 1, {"verdict":"verified"})
        redo()
        redo(1)
        self.assertFalse(task.appends)
        task = self.task(source="local_inbox")
        self.e.record_verification(task.id, 0, {"verdict":"verified"})
        redo()
        self.assertFalse(task.appends)

    def test_no_switch_when_fixed_failed_or_internal_retry(self):
        for mode, ok, request, explicit in (("fixed", True, "重做", True),
                ("squilla", False, "继续", False), ("squilla", True, "", False)):
            with self.subTest(mode=mode, ok=ok), patch.object(tiers, "classify_with_squilla") as infer:
                task = self.task(mode=mode, ok=ok)
                self.e.append(task.id, "继续", route_request=request, redo=explicit)
                self.claim(task)
                infer.assert_not_called()
                self.assertEqual((task.tier, task.model), ("fast", MODELS["fast"]))

    def test_missing_weights_retain_model_until_explicit_redo(self):
        task = self.task()
        self.e.append(task.id, "普通追问", route_request="普通追问")
        with patch.object(tiers, "_get_squilla_model", return_value=None):
            self.claim(task)
            self.assertEqual(task.tier, "fast")
            self.e.report(task.id, True, "答复")
            self.e.append(task.id, "重做", redo=True)
            self.claim(task)
        self.assertEqual(task.tier, "standard")

    def test_missing_check_or_other_profile_cannot_upgrade(self):
        for split in (True, False):
            task = self.task()
            first = profile("local", [MODELS["fast"]])
            other = profile("other", [MODELS["standard"]])
            self.policy["profiles"] = [first, other] if split else [first]
            self.e.append(task.id, "重做", redo=True)
            self.claim(task)
            self.assertEqual((task.tier, task.model), ("fast", MODELS["fast"]))
            self.assertEqual(tiers.intent_context(task)["active_route_tier"], "C0")
            self.assertIn("沿用原模型", task.routing_reason)

    def test_replan_merged_batch_and_stop_during_lookup(self):
        task = self.task()
        self.e.append(task.id, "一", "b")
        def merge(snapshot):
            if len(snapshot.appends) == 1:
                self.e.append(task.id, "二", "c", redo=True)
            return server._plan_followup(snapshot)
        self.assertEqual(self.e.claim_round(task.id, plan_route=merge), "一\n二")
        self.assertEqual((task.round_request_ids[1], task.tier), (["b", "c"], "standard"))
        self.e.report(task.id, True, "第二轮")
        self.e.append(task.id, "三", redo=True)
        def stop(snapshot):
            self.e.begin_stop(snapshot.id)
            return server._plan_followup(snapshot)
        self.assertIsNone(self.e.claim_round(task.id, plan_route=stop))
        self.assertEqual((task.tier, task.round, task.pending_route), ("standard", 1, {}))

    @unittest.skipUnless(tiers.default_squilla_asset_root().is_dir(), "local Squilla model unavailable")
    def test_real_intent_head_is_separate_from_fresh_tier(self):
        ctx = dict(task_anchor="查一下当前仓库的分支名称", history_user=["查一下当前仓库的分支名称"],
                   previous_answer="当前分支是 main。", previous_outcome="success", active_route_tier="C1")
        for text, intent, code in (("继续", "continue", "C1"),
                                   ("说错了，重新查，应该是另一个分支。", "redo", "C2"),
                                   ("帮我整理周报", "new_task", "")):
            with self.subTest(text=text):
                p = tiers.classify_with_squilla(text, context=ctx)
                self.assertIsNotNone(p)
                self.assertEqual((p.intent, p.next_code), (intent, code or p.tier_code))
                self.assertEqual(p.tier_code, tiers.classify_with_squilla(text).tier_code)

    def test_ambiguous_prior_does_not_authorize_continuation(self):
        self.task()
        self.task()
        server.append_event("user", "第一问", request_id="a")
        server.append_event("user", "不对，重新翻译", request_id="b")
        self.assertIsNone(server._previous_task("b"))
        self.assertTrue(all(not t.appends for t in self.e.snapshot()))

    def test_exact_text_delivery_without_router_preserves_worker_once(self):
        task = self.e.create("把“晚安”翻译成英文，只返回译文。", "q", model="small")
        self.e.report(task.id, True, "Good night.", round_request=task.text, actual_model="small")
        server._router_llm = Mock(supports_tools=False)
        for _ in range(2):
            server.handle_worker_report(dict(task_id=task.id, round=0, request_id="q"))
        self.assertEqual([json.loads(e["text"])["text"] for e in server._events
                          if e["kind"] == "delivery"], ["Good night."])
        server._router_llm.orchestrate.assert_not_called()
        self.assertFalse(server.supervision.inline_transform("把项目中所有文档翻译成英文", task.text))
        self.assertFalse(server.supervision.inline_transform("把这段内容润色后写入输出文件", task.text))
        self.assertTrue(server.supervision.inline_transform("把译文转成大写", task.text))

    def test_transform_reuses_report_check_and_keeps_native_result(self):
        task = self.e.create("把“星星”翻译成英文，只返回译文。", "q", runtime="claude")
        self.e.report(task.id, True, "前缀</think>星星", round_request=task.text)
        server._router_llm = Mock(supports_tools=True)
        server._router_llm.orchestrate.return_value = Mock(ok=True, final_text="Stars")
        server.handle_worker_report(dict(task_id=task.id, round=0, request_id="q"))
        prompt = server._router_llm.orchestrate.call_args.args[0]
        self.assertIn("核对本轮结果", prompt)
        self.assertNotIn("前缀", prompt)
        self.assertNotIn("第一句用业务对象", prompt)
        self.assertEqual(task.round_reports[0]["output"], "前缀</think>星星")
        self.assertEqual([json.loads(e["text"])["text"] for e in server._events
                          if e["kind"] == "delivery"], ["Stars"])

    def test_text_only_cli_options_do_not_change_the_next_run(self):
        adapter = server.adapters.PiAdapter()
        with patch.object(server.adapters, "resolve_runtime_bin", return_value="/tmp/cli"), \
                patch.object(policy, "configure", return_value=None), \
                patch.object(adapter, "_run_command") as run:
            for rt, flags in (("pi", ["--no-tools"]), ("claude", ["--tools", ""])):
                for enabled in (True, False):
                    adapter.run("转换文本", "sess", runtime=rt, cwd="/tmp", text_only=enabled)
                    argv = run.call_args.args[0]
                    self.assertEqual(flags[0] in argv, enabled)
                    if enabled:
                        self.assertEqual(argv[1:1+len(flags)], flags)
                    self.assertEqual(argv[-1], "转换文本")
        for request in ("把“你好”翻译并保存到指定文件", "翻译附件 “报告”", "翻译“你好”并使用 @mcp:lookup"):
            self.assertFalse(server.supervision.inline_transform(request))
