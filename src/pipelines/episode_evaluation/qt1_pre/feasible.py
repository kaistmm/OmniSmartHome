from __future__ import annotations

from typing import Dict, Any, List

from src.pipelines.episode_evaluation.common import (
    extract_steps,
    extract_final_answer,
    run_judge_panel,
)
from src.agents.providers import LLMProvider
from prompts.qt1_pre.feasible.evaluation import SYSTEM_PROMPT, USER_PROMPT_TEMPLATE


def evaluate(payload: Dict[str, Any], judge_llms: List[LLMProvider]) -> Dict[str, Any]:
    """Pre-stage evaluation: did the agent identify the correct target device?

    Unlike qt1/feasible, this does NOT check required tool actions or attribute
    goals. The task only asks the agent to disambiguate the spoken reference into
    a concrete device, so scoring is purely a device-name match (judged by an
    LLM panel) against ``episode['target_device']``.
    """
    episode = payload["episode"]
    query_text = episode.get("query_text", "")
    target_device = episode.get("target_device")

    if not target_device:
        return {
            "score": -1,
            "error_type": "Missing target_device in episode",
            "required_actions": [],
            "judge": [],
        }

    steps = extract_steps(payload)
    final_answer = extract_final_answer(steps)

    if not final_answer:
        return {
            "score": 0,
            "error_type": "Final Response Failure",
            "required_actions": [],
            "judge": [],
        }

    system = SYSTEM_PROMPT
    user = USER_PROMPT_TEMPLATE.format(
        query_text=query_text,
        target_device=target_device,
        final_answer=final_answer,
    )

    judge_result = run_judge_panel(
        judge_llms,
        system,
        user,
        failure_error_type="Device Identification Failure",
    )

    return {
        "score": judge_result["score"],
        "error_type": judge_result["error_type"],
        "required_actions": [],
        "judge": judge_result["judge"],
    }
