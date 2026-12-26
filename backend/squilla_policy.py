# SPDX-License-Identifier: Apache-2.0
"""OpenSquilla four-tier intent policy, adapted for FA.

Source: TokenRhythm/opensquilla @ 96ad3e4017253f3791f343b508b886942e877e8d
src/opensquilla/engine/routing/model_policy.py (license in squilla_local/LICENSE).

FA supplies one precomputed prediction and the last committed tier. We retain
the upstream probability checks, intent thresholds and tier transitions, and
omit inference, audit serialization, prompt controls and session persistence.
"""
from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

INTENTS = ("continue", "redo", "new_task")
TIERS = ("c0", "c1", "c2", "c3")
_NEW_CONTROLS = frozenset({"new", "new_task", "new-task", "create_task", "create-task"})
_REDO_CONTROLS = frozenset({"redo", "regenerate", "retry_response", "retry-response"})


@dataclass(frozen=True)
class TierDecision:
    intent: str
    tier: str
    reason: str


@dataclass(frozen=True)
class _Head:
    final: str
    reason: str


def _probability_winner(
    probabilities: Mapping[str, float],
    labels: tuple[str, ...],
) -> tuple[str, float]:
    """Validate one classifier boundary and apply its fixed-order argmax."""
    if (
        not isinstance(probabilities, Mapping)
        or set(probabilities) != set(labels)
        or any(
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or not 0 <= value <= 1
            for value in probabilities.values()
        )
        or not math.isclose(sum(probabilities.values()), 1.0, rel_tol=1e-6, abs_tol=1e-6)
    ):
        raise ValueError("invalid classifier probability evidence")
    winner = max(labels, key=probabilities.__getitem__)
    return winner, probabilities[winner]


def _threshold_intent(probabilities: Mapping[str, float]) -> str:
    """Apply the v1 intent thresholds without changing the classifier evidence."""
    p_new, p_redo = probabilities["new_task"], probabilities["redo"]
    if p_redo >= 0.25 and p_redo > p_new:
        return "redo"
    return "new_task" if p_new >= 0.01 else "continue"


def _read(value: Any, field_name: str, default: Any = None) -> Any:
    return (
        value.get(field_name, default)
        if isinstance(value, Mapping)
        else getattr(value, field_name, default)
    )


def _prediction_audit(result: Any, *, head: str, fallback: str) -> _Head:
    labels = INTENTS if head == "intent" else TIERS
    raw = _read(result, f"{head}_probabilities")
    probabilities: dict[str, float] = {}
    try:
        if not isinstance(raw, Mapping):
            raise ValueError("missing probabilities")
        for label, number in raw.items():
            name = str(label).lower()
            if name in probabilities:
                raise ValueError("invalid probability")
            probabilities[name] = number
        winner, confidence = _probability_winner(probabilities, labels)
        probabilities = {name: float(number) for name, number in probabilities.items()}
        confidence = float(confidence)
        reported = _read(result, f"{head}_decision")
        if reported is not None and probabilities.get(str(reported).lower()) != confidence:
            raise ValueError("reported decision is not an argmax")
        reported_confidence = _read(result, f"{head}_confidence", confidence)
        if (
            isinstance(reported_confidence, bool)
            or not isinstance(reported_confidence, (int, float))
            or not math.isclose(float(reported_confidence), confidence, rel_tol=1e-6, abs_tol=1e-6)
        ):
            raise ValueError("reported confidence differs from selected probability")
    except (TypeError, ValueError, OverflowError):
        return _Head(fallback, "invalid_classifier_result")
    final = _threshold_intent(probabilities) if head == "intent" else winner
    reason = "intent_thresholds_v1" if final != winner else "classifier_selected"
    return _Head(final, reason)


def decide_model_tier(
    prediction: Any,
    previous_tier: str = "",
    explicit_control: str = "",
) -> TierDecision:
    """Apply OpenSquilla's policy to one prediction, before FA model binding.

    A missing prediction keeps the active tier or defaults to C1 on a new
    conversation. Explicit redo is independent of inference availability.
    """
    previous = (previous_tier or "").lower()
    if previous and previous not in TIERS:
        raise ValueError("invalid previous tier")
    event = str(explicit_control or "").strip().casefold()
    explicit_intent = (
        "new_task" if event in _NEW_CONTROLS else "redo" if event in _REDO_CONTROLS else None
    )
    if explicit_intent == "redo" and not previous:
        intent_audit = _Head("new_task", "redo_without_active_task")
    elif explicit_intent is not None:
        intent_audit = _Head(explicit_intent, f"explicit_{explicit_intent}_control")
    elif not previous:
        intent_audit = _Head("new_task", "no_active_task")
    else:
        intent_audit = _prediction_audit(prediction, head="intent", fallback="continue")
    intent = intent_audit.final
    if previous and intent in {"continue", "redo"}:
        raw_tier = TIERS[min(TIERS.index(previous) + (intent == "redo"), 3)]
        reason = (
            "model_continue_keeps_previous_tier"
            if intent == "continue"
            else "model_redo_upgrades_previous_tier"
        )
        tier = _Head(raw_tier, reason)
    else:
        tier = _prediction_audit(prediction, head="tier", fallback=previous or "c1")

    reason = (intent_audit.reason if intent_audit.reason == "invalid_classifier_result"
              else tier.reason)
    return TierDecision(intent, tier.final.upper(), reason)
