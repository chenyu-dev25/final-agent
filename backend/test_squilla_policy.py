"""Boundary cases for OpenSquilla's four-tier-intent-policy.v1 in FA."""
import unittest

from squilla_local import LightGBMPrediction
from squilla_policy import decide_model_tier


def prediction(new, redo, tier="C0"):
    intents = {"continue": 1 - new - redo, "redo": redo, "new_task": new}
    tiers = {f"C{i}": float(tier == f"C{i}") for i in range(4)}
    return LightGBMPrediction(
        intent_probabilities=intents,
        tier_probabilities=tiers,
        intent_decision=max(intents, key=intents.get),
        tier_decision=tier,
        feature_vector_hash="",
        identity={},
    )


class SquillaPolicyTests(unittest.TestCase):
    def test_first_turn_has_no_previous_task_to_redo(self):
        for event in ("", "redo", "new_task"):
            result = decide_model_tier(prediction(0, 1, "C2"), explicit_control=event)
            self.assertEqual((result.intent, result.tier), ("new_task", "C2"))

    def test_intent_thresholds_can_override_argmax(self):
        # Each row's raw winning intent is continue.
        for new, redo, expected in (
            (.009, .249, ("continue", "C1")),
            (.010, .249, ("new_task", "C0")),
            (.010, .250, ("redo", "C2")),
            (.250, .250, ("new_task", "C0")),
            (.249, .250, ("redo", "C2")),
        ):
            with self.subTest(new=new, redo=redo):
                raw = prediction(new, redo)
                self.assertEqual(raw.intent_decision, "continue")
                result = decide_model_tier(raw, "C1")
                self.assertEqual((result.intent, result.tier), expected)

    def test_reuse_and_saturating_redo_ignore_new_tier_scores(self):
        for i in range(4):
            previous = f"C{i}"
            with self.subTest(previous=previous):
                self.assertEqual(decide_model_tier(prediction(0, 0, "C3"), previous).tier, previous)
                result = decide_model_tier(prediction(0, 1, "C0"), previous)
                self.assertEqual((result.intent, result.tier), ("redo", f"C{min(i+1, 3)}"))

    def test_explicit_control_wins_even_with_missing_predictions(self):
        for event in ("redo", "regenerate", "retry_response", " Retry-Response "):
            for raw in (None, prediction(1, 0)):
                result = decide_model_tier(raw, "c1", event)
                self.assertEqual((result.intent, result.tier), ("redo", "C2"))
        result = decide_model_tier(prediction(0, 1), "C2", "new-task")
        self.assertEqual((result.intent, result.tier), ("new_task", "C0"))

    def test_no_classifier_or_unusable_evidence_keeps_active_tier(self):
        self.assertEqual(decide_model_tier(None).tier, "C1")
        for raw in (None, {}, {"intent_probabilities": {"redo": 1}},
                    {"intent_probabilities": {"redo": .6, "continue": .4, "new_task": 0},
                     "intent_decision": "continue"}):
            result = decide_model_tier(raw, "C2")
            self.assertEqual((result.intent, result.tier), ("continue", "C2"))

    def test_tier_validation_fallback_and_fixed_order_tie(self):
        scores = {"C3": .4, "C2": .1, "C1": .1, "C0": .4}
        self.assertEqual(decide_model_tier({"tier_probabilities": scores}).tier, "C0")
        for bad in (float("nan"), True, -1, .2, "0.4"):
            raw = {"tier_probabilities": {**scores, "C0": bad}}
            self.assertEqual(decide_model_tier(raw).tier, "C1")
            self.assertEqual(decide_model_tier(raw, "C3", "new").tier, "C3")

    def test_unrecognized_previous_tier_is_not_a_first_turn(self):
        with self.assertRaises(ValueError):
            decide_model_tier(None, "L2", "redo")
