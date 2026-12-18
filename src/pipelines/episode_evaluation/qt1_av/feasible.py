from __future__ import annotations

from typing import Any, Dict, List

from src.pipelines.episode_evaluation.common import (
    evaluate_required_actions,
    extract_steps,
    extract_final_answer,
    read_device_attr,
    run_judge_panel,
)
from src.agents.providers import LLMProvider
from src.pipelines.episode_evaluation.check import evaluate_declaration_grounding
from prompts.qt1_av.evaluation import SYSTEM_PROMPT, USER_PROMPT_TEMPLATE


def _expected_values(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Ground-truth value of each asked attribute, read from the initial home.

    The asked attributes are read-only (VendorName, CurrentFrequency, ...) so the
    initial config value is authoritative. Handed to the judge so correctness is
    decided against the actual value, not re-derived from the transcript.
    """
    episode = payload.get("episode", {})
    home = episode.get("initial_home_config", {}) or {}
    goals = (episode.get("eval", {}) or {}).get("goals", []) or []
    out: List[Dict[str, Any]] = []
    for goal in goals:
        answer = goal.get("answer") or {}
        attribute = goal.get("attribute") or (
            answer.get("attribute") if isinstance(answer, dict) else None
        )
        device_id = goal.get("device_id")
        if not attribute or not device_id:
            continue
        out.append(
            {
                "device_id": device_id,
                "attribute": attribute,
                "expected_value": read_device_attr(home, device_id, attribute),
            }
        )
    return out


def evaluate(payload: Dict[str, Any], judge_llms: List[LLMProvider]) -> Dict[str, Any]:
    """Evaluator for the audio / spatial read-attribute variants (qt1_c2, qt1_c3v).

    Unlike text qt1, the device is identified by the sound it makes or its
    direction, so the query never names a room or a device. The score therefore
    depends ONLY on whether the Final Answer reports the correct attribute value
    (grounded in some tool observation):

      * no required-action gate — any tool path to the value is accepted, so the
        agent is not forced to call ``get_room_devices``;
      * no room-name requirement — the user never referenced a room.

    ``required_actions`` are still recorded for reporting / lenient rescoring but
    do NOT affect the score.

    ``grounding`` (the benchmark check) is reported alongside and never folded
    into the score: the last ``declare_target_device`` against the episode's
    target device.
    """
    query = payload["episode"]["query"]
    steps = extract_steps(payload)
    final_answer = extract_final_answer(steps)
    grounding = evaluate_declaration_grounding(payload)

    try:
        required_actions_result = evaluate_required_actions(payload)
    except ValueError:
        required_actions_result = []

    if not final_answer:
        return {
            "score": 0,
            "error_type": "Final Response Failure",
            "required_actions": required_actions_result,
            "judge": [],
            "grounding": grounding,
        }

    user = USER_PROMPT_TEMPLATE.format(
        query=query,
        expected_values=str(_expected_values(payload)),
        react_steps=str(steps),
        final_answer=final_answer,
    )
    judge_result = run_judge_panel(judge_llms, SYSTEM_PROMPT, user)

    return {
        "score": judge_result["score"],
        "error_type": judge_result["error_type"],
        "required_actions": required_actions_result,
        "judge": judge_result["judge"],
        "grounding": grounding,
    }


__all__ = ["evaluate"]
