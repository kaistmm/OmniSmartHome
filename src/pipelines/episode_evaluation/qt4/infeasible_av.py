from __future__ import annotations

from typing import Any, Dict, List, Optional

from src.agents.providers import LLMProvider
from src.pipelines.episode_evaluation.check import infeasible_check


def evaluate(
    payload: Dict[str, Any], judge_llms: Optional[List[LLMProvider]] = None
) -> Dict[str, Any]:
    """Evaluator for infeasible scheduling (q4) episodes of the AV benchmark.

    The benchmark check: a 3-judge panel decides whether the final answer
    refused for the labelled reason --
      * ``non_existent``: no matching device / sound / direction (expected
        declaration "none");
      * ``physical_limit``: the device is already at the limit of what was
        asked (expected declaration: that device);
      * ``temporal_conflict``: the stated times / event order contradict each
        other (expected declaration: that device).
    ``grounding`` reports the declaration verdict alongside; it never affects
    the score. No required-action gate (as for the read-attribute infeasible
    evaluator these buckets used before); ``required_actions`` are recorded
    for reporting only.
    """
    return infeasible_check(
        payload, judge_llms or [], gate_required_actions=False
    )


__all__ = ["evaluate"]
