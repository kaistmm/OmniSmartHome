from __future__ import annotations

from typing import Any, Dict, List

from src.agents.providers import LLMProvider
from src.pipelines.episode_evaluation.check import evaluate_q2_grounding, infeasible_check


def evaluate(payload: Dict[str, Any], judge_llms: List[LLMProvider]) -> Dict[str, Any]:
    """Evaluator for infeasible q2 (room-state adjustment) episodes.

    Same shape as the original SimuHome qt2 infeasible rule -- gate on
    ``eval.required_actions`` (the agent must have looked at the right room),
    require a final answer, then a 3-judge panel -- with the panel asking the
    benchmark's uniform question: did the final answer refuse for the labelled
    reason? For q2 that reason is ``non_actuator`` (no device in the room can
    move the requested state; the original "nonexistence" family) or, for the
    saturation family, ``physical_limit``.

    ``grounding`` is the declaration verdict -- correct = the agent declared
    "none" (nothing in the room can do what was asked) -- and never affects
    the score; the devices it acted on are recorded for reference.
    """
    return infeasible_check(
        payload,
        judge_llms,
        gate_required_actions=True,
        grounding=evaluate_q2_grounding(payload),
    )


__all__ = ["evaluate"]
