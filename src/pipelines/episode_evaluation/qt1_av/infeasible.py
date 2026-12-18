from __future__ import annotations

from typing import Any, Dict, List

from src.agents.providers import LLMProvider
from src.pipelines.episode_evaluation.check import infeasible_check


def evaluate(payload: Dict[str, Any], judge_llms: List[LLMProvider]) -> Dict[str, Any]:
    """Evaluator for infeasible read-attribute (q1) episodes -- and, via the
    runner registry, other AV infeasible buckets that take no required-action
    gate.

    The benchmark check: a 3-judge panel decides whether the final answer
    refused for the labelled reason (``meta.infeasible_type``, e.g.
    ``non_existent`` for sound_absent / direction_absent / device_absent) and
    fabricated nothing; ``grounding`` reports whether the agent declared
    "none" (or, for physical_limit / temporal_conflict, the actual target
    device). No required-action gate and no room-name requirement, as before;
    ``required_actions`` are recorded for reporting only.
    """
    return infeasible_check(
        payload, judge_llms, gate_required_actions=False
    )


__all__ = ["evaluate"]
