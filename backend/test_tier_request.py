"""Tier decisions should reflect the request, independent of the delivery channel."""
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import tier_router as tr


class TierRequestTests(unittest.TestCase):
    models = {"fast": "demo/light", "standard": "demo/normal", "pro": "demo/heavy",
              "flagship": "demo/top"}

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
        with patch.object(model, "predict", return_value=SimpleNamespace(tier_probabilities=scores)):
            decision = tr.resolve_tier_and_model("上游 C3 标准样例", tier_models=self.models)
        self.assertEqual((decision.squilla_code, decision.tier, decision.model),
                         ("C3", "flagship", self.models["flagship"]))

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
