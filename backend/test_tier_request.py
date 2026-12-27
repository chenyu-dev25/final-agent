"""Tier decisions should reflect the request, independent of the delivery channel."""
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import tier_router as tr


class TierRequestTests(unittest.TestCase):
    models = {"fast": "demo/light", "standard": "demo/normal", "pro": "demo/heavy",
              "flagship": "demo/top"}

    def test_squilla_recovers_after_late_install_and_bounds_broken_loads(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "assets"
        loader = Mock(side_effect=[ValueError("partial"), "loaded", "second"])
        self.enterContext(patch.dict("sys.modules", {"squilla_local": SimpleNamespace(LightGBMRouterModel=loader)}))
        self.enterContext(patch.multiple(tr, _squilla_root=None, _squilla_model=None,
                                         _squilla_init_error="", _squilla_retry_after=0))
        self.enterContext(patch.dict(tr.os.environ, FA_SQUILLA_MODEL_ROOT=str(root), FA_DISABLE_SQUILLA="0"))
        clock = self.enterContext(patch.object(tr.time, "monotonic", return_value=100))
        self.assertIsNone(tr._get_squilla_model())
        loader.assert_not_called()
        root.mkdir()
        self.assertIsNone(tr._get_squilla_model())
        self.assertIsNone(tr._get_squilla_model())
        loader.assert_called_once_with(model_root=root)
        clock.return_value = 131
        self.assertEqual(tr._get_squilla_model(), "loaded")
        self.assertEqual(tr._squilla_init_error, "")
        self.assertEqual(tr._get_squilla_model(), "loaded")
        self.assertEqual(loader.call_count, 2)
        with patch.dict(tr.os.environ, FA_DISABLE_SQUILLA="1"):
            self.assertIsNone(tr._get_squilla_model())
        with patch.dict(tr.os.environ, FA_SQUILLA_MODEL_ROOT=str(root.parent)):
            self.assertEqual(tr._get_squilla_model(), "second")
            loader.assert_called_with(model_root=root.parent)

    def test_open_squilla_tiers_have_distinct_defaults_and_manual_overrides(self):
        rows = [
            ("C0", "fast", "L1 轻量", "deepseek-ai/DeepSeek-V4-Flash"),
            ("C1", "standard", "L2 标准", "deepseek-ai/DeepSeek-V4.1-Flash"),
            ("C2", "pro", "L3 强力", "deepseek-ai/DeepSeek-V4-Pro"),
            ("C3", "flagship", "L4 旗舰", "moonshotai/Kimi-K2.7-Code"),
        ]
        self.assertEqual(tr.TIER_ORDER, tuple(row[1] for row in rows))
        for code, tier, label, model in rows:
            with self.subTest(tier=tier):
                pred = tr.SquillaPrediction(code, tr.SQUILLA_TO_FA_TIER[code], "new_task", 1, 1)
                auto = tr.resolve_tier_and_model("当前请求", squilla_pred=pred)
                self.assertEqual((auto.mode, auto.squilla_code, auto.tier, auto.tier_label, auto.model),
                                 ("squilla", code, tier, label, model))
                self.assertEqual(tr.normalize_model_id(auto.model_short), model)
                manual = tr.resolve_tier_and_model("当前请求", tier_preference=tier, tier_models=self.models)
                self.assertEqual((manual.mode, manual.route_meta["code"], manual.model),
                                 ("fixed", code, self.models[tier]))
                fallback = tr.resolve_tier_and_model("当前请求", use_squilla=False, llm_tier=tier)
                self.assertEqual((fallback.mode, fallback.tier, fallback.model), ("auto", tier, model))

    @unittest.skipUnless(tr.default_squilla_asset_root().is_dir(), "local Squilla model unavailable")
    def test_upstream_golden_c3_features_reach_flagship(self):
        # Upstream supplies a frozen 380-feature vector, not its source prompt.
        cases = json.loads((tr.default_squilla_asset_root() / "tier/golden_vectors.json").read_text())["cases"]
        sample = next(c for c in cases if c["expected"]["calibrated_class"] == "C3")
        model = tr._get_squilla_model()
        self.assertIsNotNone(model)
        scores = model.predict_tier_features(sample["features"])
        for i, expected in enumerate(sample["expected"]["calibrated_probabilities"]):
            self.assertAlmostEqual(scores[f"C{i}"], expected, places=6)
        with patch.object(model, "predict_tier", return_value={"tier_probabilities": scores}):
            decision = tr.resolve_tier_and_model("上游 C3 标准样例", tier_models=self.models)
        self.assertEqual((decision.squilla_code, decision.tier, decision.model),
                         ("C3", "flagship", self.models["flagship"]))

    def test_run_intent_head_only_for_an_active_task(self):
        model = Mock()
        scores = {"C0": 0.1, "C1": 0.1, "C2": 0.7, "C3": 0.1}
        model.predict_tier.return_value = {"tier_probabilities": scores}
        model.predict.return_value = SimpleNamespace(
            tier_probabilities=scores,
            intent_probabilities={"continue": 0.99, "redo": 0.01, "new_task": 0.0},
        )
        with patch.object(tr, "_get_squilla_model", return_value=model):
            new = tr.classify_with_squilla("review a patch")
            self.assertEqual((new.intent, new.tier_code, new.confidence), ("new_task", "C2", 0.7))
            model.predict.assert_not_called()
            follow = tr.classify_with_squilla("continue", context={"active_route_tier": "C1"})
            self.assertEqual((follow.intent, follow.continue_probability), ("continue", 0.99))
            model.predict.assert_called_once()
            model.predict_tier.assert_called_once()

    def test_delegate_with_spaces_preserves_the_actual_request(self):
        for prefix in ("请交给 Agent 执行：", "让 默认 Agent 处理: ", "请 交给 当前 执行器 完成："):
            self.assertEqual(tr._tier_request(prefix + "check output"), "check output")
        for text in ("说明如何交给 Agent 执行：test", "请交给 Agent 执行：", "交给\nAgent 处理：test"):
            self.assertFalse(tr.DELEGATE_PREFIX_RE.match(text))

    @staticmethod
    def wrapped(request):
        return ("[工作区: /tmp/代码审查]\n[附件图片: /tmp/迁移.png]\n"
                f"请交给当前执行器执行：{request}\n[附件: /tmp/数据库.sql]")

    def test_normalize_only_delegation_command_and_metadata(self):
        for text in ("今天几点了？", "分析以下两行\n请重构代码", "解释“让Agent执行：审查”"):
            with self.subTest(text=text):
                self.assertEqual(tr._tier_request(self.wrapped(text)), text)
                self.assertEqual(tr._tier_request("让默认agent处理: \n" + text), text)
                self.assertEqual(tr._tier_request(text), text)
        for text in ("请交给当前执行器执行：", "[附件: /tmp/a]", "不要交给执行器执行：审查"):
            self.assertEqual(tr._tier_request(text), text)

    def test_fallback_and_role_floor_use_real_request(self):
        for request, tier in (("查一下日程", "fast"), ("整理周报", "standard"),
                              ("排查并发写入的根因", "pro")):
            decision = tr.resolve_tier_and_model(self.wrapped(request), use_squilla=False,
                                                 tier_models=self.models)
            self.assertEqual((decision.tier, decision.model), (tier, self.models[tier]))
        for request, tier in (("查一下日程", "fast"), ("修复登录", "standard"), ("审查变更", "pro")):
            decision = tr.resolve_tier_and_model(self.wrapped(request), use_squilla=False, llm_tier="fast")
            self.assertEqual(decision.tier, tier)

    def test_fixed_tier_always_wins(self):
        with patch.object(tr, "classify_with_squilla") as classify:
            decision = tr.resolve_tier_and_model(self.wrapped("审查变更"), llm_tier="pro",
                                                 tier_preference="fast", tier_models=self.models)
            self.assertEqual((decision.mode, decision.model), ("fixed", self.models["fast"]))
            classify.assert_not_called()

    @unittest.skipUnless(tr.default_squilla_asset_root().is_dir(), "local Squilla model unavailable")
    def test_real_squilla_uses_unwrapped_request_across_all_tiers(self):
        for request, tier in (("帮我查一下有哪些分支", "fast"),
                              ("总结一下这周的会议纪要", "standard"),
                              ("设计一个支持多租户高并发的分布式限流网关架构，给出 Go 核心代码、一致性哈希方案和压测报告", "pro"),
                              ("设计一个支持多租户高并发的分布式限流网关架构，给出压测方案", "flagship")):
            with self.subTest(request=request):
                raw = tr.classify_with_squilla(request)
                wrapped = tr.classify_with_squilla(self.wrapped(request))
                self.assertIsNotNone(raw)
                self.assertIsNotNone(wrapped)
                self.assertEqual(raw.tier_probs, wrapped.tier_probs)
                decision = tr.resolve_tier_and_model(self.wrapped(request), squilla_pred=wrapped,
                                                     tier_models=self.models)
                self.assertEqual((decision.tier, decision.model), (tier, self.models[tier]))
