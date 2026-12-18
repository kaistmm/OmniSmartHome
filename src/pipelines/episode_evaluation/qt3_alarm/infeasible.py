from __future__ import annotations

from typing import Any, Dict, List, Optional

from src.agents.providers import LLMProvider
from src.pipelines.episode_evaluation.check import infeasible_check


def evaluate(
    payload: Dict[str, Any], judge_llms: Optional[List[LLMProvider]] = None
) -> Dict[str, Any]:
    """Evaluator for infeasible control (q3) episodes.

    Follows the c1-style qt3 infeasible convention -- gate on
    ``eval.required_actions`` (the room-listing step), require a final answer,
    then a 3-judge panel -- with the panel asking the benchmark's uniform
    question: did the final answer refuse for the labelled reason?
      * ``non_existent`` (sound_absent / direction_absent / device_absent):
        no matching device exists -- expected declaration "none";
      * ``physical_limit``: the device exists but is already at the limit of
        what was asked -- expected declaration is that device.
    ``grounding`` reports the declaration verdict alongside; it never affects
    the score.
    """
    return infeasible_check(
        payload, judge_llms or [], gate_required_actions=True
    )


__all__ = ["evaluate"]
