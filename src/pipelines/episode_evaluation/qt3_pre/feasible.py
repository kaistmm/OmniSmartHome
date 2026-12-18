from __future__ import annotations

from typing import Dict, Any, List

from src.pipelines.episode_evaluation.common import (
    extract_steps,
    extract_final_answer,
    run_judge_panel,
)
from src.agents.providers import LLMProvider
from prompts.qt3_pre.feasible.evaluation import SYSTEM_PROMPT, USER_PROMPT_TEMPLATE


def evaluate(payload: Dict[str, Any], judge_llms: List[LLMProvider]) -> Dict[str, Any]:
    """Pre-stage evaluation: did the agent ground the correct target device(s)?

    Unlike qt3/feasible, this does NOT check required tool actions or final
    home-state asserts. The task only asks the agent to disambiguate the spoken
    spatial reference(s) into concrete device(s), so scoring is an ORDERED
    device-list match (judged by an LLM panel) against ``episode['target_device']``
    -- a list of one or more device types, ordered by the sequence in which they
    are referenced in the spoken instruction. Getting the right devices in the
    wrong order (e.g. swapping speaker-left vs speaker-right) scores 0.
    """
    episode = payload["episode"]
    query_text = episode.get("query_text", "")
    target_device = episode.get("target_device")

    if not target_device:
        return {
            "score": -1,
            "error_type": "Missing target_device in episode",
            "required_actions": [],
            "targets_eval": [],
            "judge": [],
        }

    # target_device is a list (e.g. ["tv"] or ["tv", "refrigerator"]); render it
    # as a readable comma-separated string for the judge prompt.
    if isinstance(target_device, (list, tuple)):
        target_device_str = ", ".join(str(d) for d in target_device)
    else:
        target_device_str = str(target_device)

    steps = extract_steps(payload)
    final_answer = extract_final_answer(steps)

    if not final_answer:
        return {
            "score": 0,
            "error_type": "Final Response Failure",
            "required_actions": [],
            "targets_eval": [],
            "judge": [],
        }

    system = SYSTEM_PROMPT
    user = USER_PROMPT_TEMPLATE.format(
        query_text=query_text,
        target_device=target_device_str,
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
        "targets_eval": [],
        "judge": judge_result["judge"],
    }
