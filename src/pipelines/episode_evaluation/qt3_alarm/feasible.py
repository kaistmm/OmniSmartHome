from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

from src.pipelines.episode_evaluation.common import (
    evaluate_required_actions,
    read_device_attr,
)
from src.agents.providers import LLMProvider
from src.pipelines.episode_evaluation.check import evaluate_declaration_grounding

# Accept stopping playback as satisfying the OnOff=false goal of media-sound
# episodes: silencing the music by MediaPlayback.Stop/Pause is as correct as
# powering the device off. Two acceptance paths:
#   * state-based — the episode starts with MediaPlayback.CurrentState=PLAYING
#     (builder + utils/patch_media_playing.py) and the final state is
#     PAUSED/NOT_PLAYING, i.e. the agent actually stopped playback;
#   * behavioral — legacy episodes start already-NOT_PLAYING (the simulator
#     drives media sound purely off OnOff), so a semantically correct Stop is
#     rejected with "400: Media is already in stopped state"; the attempt on
#     the target device still counts.
# Disable both with SIMUHOME_MEDIA_STOP_OK=0.
_MEDIA_STOP_OK = os.getenv("SIMUHOME_MEDIA_STOP_OK", "1") not in ("0", "false", "")
_MEDIA_STOP_COMMANDS = {"Stop", "Pause"}
_MEDIA_STATE_ATTR = "1.MediaPlayback.CurrentState"
_MEDIA_STATE_PLAYING = 1  # simulator PlaybackStateEnum: 0 NOT_PLAYING / 1 PLAYING / 2 PAUSED


def _episode_is_media(episode: Dict[str, Any]) -> bool:
    meta = episode.get("meta") or {}
    return "media" in (
        str(meta.get("target_sound_kind") or ""),
        str(meta.get("target_sound") or ""),
    )


def _media_stopped_in_state(
    payload: Dict[str, Any], device_id: str
) -> bool:
    """Initial state was PLAYING and the final state is not — playback stopped."""
    initial = (payload.get("episode") or {}).get("initial_home_config") or {}
    if read_device_attr(initial, device_id, _MEDIA_STATE_ATTR) != _MEDIA_STATE_PLAYING:
        return False
    final = read_device_attr(payload["final_home_state"], device_id, _MEDIA_STATE_ATTR)
    return final is not None and final != _MEDIA_STATE_PLAYING


def _media_stop_invoked(tools_invoked: List[Dict[str, Any]], device_id: str) -> bool:
    for inv in tools_invoked or []:
        params = inv.get("params") or {}
        if params.get("device_id") != device_id:
            continue
        if (
            inv.get("tool") == "execute_command"
            and params.get("cluster_id") == "MediaPlayback"
            and params.get("command_id") in _MEDIA_STOP_COMMANDS
        ):
            return True
        if inv.get("tool") == "write_attribute" and "MediaPlayback.CurrentState" in str(
            params.get("attribute") or ""
        ):
            return True
    return False


def evaluate(
    payload: Dict[str, Any], judge_llms: Optional[List[LLMProvider]] = None
) -> Dict[str, Any]:
    """Deterministic evaluator for alarm-control episodes (qt3_alarm/feasible).

    Success requires both:
      * every ``eval.required_actions`` entry was invoked (subset-matched
        against the agent's ``tools_invoked``), and
      * every ``eval.goals[].asserts`` attribute matches the final home state.

    Alarm semantics: the target device(s) start with the generic Alarm cluster
    sounding (``1.Alarm.AlarmActive == True``). The agent silences it with the
    ``Alarm.Silence`` command, so goal asserts target ``1.Alarm.AlarmActive``
    becoming ``False``.
    """

    if judge_llms is None:
        judge_llms = []

    goals = payload["episode"]["eval"]["goals"]
    final_home_state = payload["final_home_state"]
    # The benchmark check's grounding axis: last declare_target_device against
    # the target device. Reported alongside, never folded into the score.
    grounding = evaluate_declaration_grounding(payload)

    try:
        required_actions_result = evaluate_required_actions(payload)
    except ValueError as e:
        return {
            "score": -1,
            "error_type": f"Required Actions Schema Error: {e}",
            "required_actions": [],
            "targets_eval": [],
            "grounding": grounding,
        }

    tools_ok = all(action["invoked"] for action in required_actions_result)

    media_episode = _MEDIA_STOP_OK and _episode_is_media(payload["episode"])

    asserts_results = []
    for _, goal in enumerate(goals):
        device_id = goal["device_id"]
        asserts = goal["asserts"]
        diffs = []
        ok = True
        for a in asserts:
            attribute = a["attribute"]
            expected = a["value"]
            actual = read_device_attr(final_home_state, device_id, attribute)
            if actual != expected:
                if (
                    media_episode
                    and attribute == "1.OnOff.OnOff"
                    and expected is False
                    and (
                        _media_stopped_in_state(payload, device_id)
                        or _media_stop_invoked(payload.get("tools_invoked"), device_id)
                    )
                ):
                    diffs.append(
                        {
                            "attribute": attribute,
                            "expected": expected,
                            "actual": actual,
                            "media_stop_accepted": True,
                        }
                    )
                    continue
                diffs.append(
                    {"attribute": attribute, "expected": expected, "actual": actual}
                )
                ok = False
        asserts_results.append({"device_id": device_id, "ok": ok, "diffs": diffs})

    score = 1 if tools_ok and all(result["ok"] for result in asserts_results) else 0
    return {
        "score": score,
        "required_actions": required_actions_result,
        "targets_eval": asserts_results,
        "grounding": grounding,
    }
