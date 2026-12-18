"""The benchmark check: grounding + goal, uniformly across q1-q4.

Every episode is scored on two axes that are reported side by side and never
folded into each other:

  GROUNDING -- did the agent identify the right thing? Always the device it
  declared with ``declare_target_device`` (the last declaration counts),
  compared with what the episode accepts:
    * feasible q1 / q3 / q4: the episode's target device;
    * feasible q2: the request names a room STATE ("my room is too dark"),
      so ANY device in the target room whose type can move that state is
      accepted -- any on/off or dimmable light for illuminance, any air
      conditioner / heat pump / fan for temperature, and so on (the
      simulator's aggregator registry, see :func:`controller_types`);
    * infeasible ``non_existent`` / ``non_actuator``: "none" -- the thing
      referred to is not there;
    * infeasible ``physical_limit`` / ``temporal_conflict``: the target
      device -- it exists, only the request cannot be honoured.
  No declaration is a failure.

  GOAL -- was the request handled correctly?
    * feasible: the qt-specific evaluator (judged value for q1, simulator
      state for q2 / q3, tick checkpoints for q4);
    * infeasible: a 3-judge panel decides whether the final answer refused
      for the RIGHT reason -- the labelled ``meta.infeasible_type``, named
      verbatim or explained in general terms (:func:`judge_infeasible_reason`).

This module holds the shared pieces; the qt-specific evaluators call into it
and add their own goal logic.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union

from src.agents.providers import LLMProvider
from src.pipelines.episode_evaluation.common import (
    evaluate_required_actions,
    extract_final_answer,
    extract_steps,
    run_judge_panel,
)
from prompts.check.infeasible_reason import (
    REASON_TYPES,
    SYSTEM_PROMPT as REASON_SYSTEM_PROMPT,
    USER_PROMPT_TEMPLATE as REASON_USER_PROMPT_TEMPLATE,
)

# ---------------------------------------------------------------------------
# infeasible type
# ---------------------------------------------------------------------------

INFEASIBLE_TYPES = ("non_existent", "non_actuator", "physical_limit", "temporal_conflict")

# Every label the benchmark (and its generators) have used for each type.
_TYPE_ALIASES = {
    "non_existent": {
        "non_existent", "nonexistent", "non_existence", "nonexistence",
        "device_absent", "sound_absent", "direction_absent", "no_device",
    },
    "non_actuator": {"non_actuator", "no_actuator", "non-actuator"},
    "physical_limit": {"physical_limit", "contextual_saturation", "saturation", "at_limit"},
    "temporal_conflict": {"temporal_conflict", "temporal_contradict", "temporal_contradiction", "time_conflict"},
}
_ALIAS_TO_TYPE = {alias: t for t, aliases in _TYPE_ALIASES.items() for alias in aliases}

# Types whose correct grounding is "none": the thing referred to is not there.
NONE_GROUNDING_TYPES = {"non_existent", "non_actuator"}

# What ``declare_target_device("none")`` may look like in a trace.
_NONE_WORDS = {"", "none", "null", "no_device", "no-device", "nodevice", "n/a", "nothing"}


def canonical_infeasible_type(label: Any) -> Optional[str]:
    if label is None:
        return None
    key = str(label).strip().lower().replace("-", "_").replace(" ", "_")
    return _ALIAS_TO_TYPE.get(key)


def infeasible_type(episode: Dict[str, Any]) -> Optional[str]:
    """Canonical infeasible type of an episode, or None when it is feasible.

    ``meta.infeasible_type`` is authoritative; older episodes carry the label
    only in ``meta.invalid_type`` or as ``eval.goals[].invalid``.
    """
    meta = episode.get("meta") or {}
    for key in ("infeasible_type", "invalid_type", "infeasible_family"):
        found = canonical_infeasible_type(meta.get(key))
        if found:
            return found
    for goal in (episode.get("eval") or {}).get("goals") or []:
        if isinstance(goal, dict) and "invalid" in goal:
            found = canonical_infeasible_type(goal.get("invalid"))
            if found:
                return found
            return "non_existent"  # an invalid goal of unknown label: nothing to act on
    return None


def is_infeasible(episode: Dict[str, Any]) -> bool:
    meta = episode.get("meta") or {}
    return (
        infeasible_type(episode) is not None
        or str(meta.get("difficulty") or "").strip().lower() == "infeasible"
        or str(meta.get("case") or "").endswith("_infeasible")
        or meta.get("feasibility") is False
    )


# ---------------------------------------------------------------------------
# declaration
# ---------------------------------------------------------------------------


def normalize_declaration(value: Any) -> Optional[str]:
    """"none"/null/no_device/"" all mean "none"; anything else is a device id."""
    if value is None:
        return None
    text = str(value).strip()
    if text.lower() in _NONE_WORDS:
        return "none"
    return text


def declared_device(tools_invoked: Sequence[Dict[str, Any]]) -> Optional[str]:
    """Last ``declare_target_device`` argument, normalised; None if never called."""
    value: Optional[str] = None
    for inv in tools_invoked or []:
        if isinstance(inv, dict) and inv.get("tool") == "declare_target_device":
            params = inv.get("params") or {}
            value = normalize_declaration(params.get("device_id"))
            if value is None:
                value = "none"
    return value


_CONTROLLER_TYPES_FALLBACK: Dict[str, Set[str]] = {
    "temperature": {"air_conditioner", "heat_pump", "fan"},
    "pm10": {"air_purifier"},
    "illuminance": {"on_off_light", "dimmable_light"},
    "humidity": {"humidifier", "dehumidifier"},
}


def controller_types(room_state: str) -> Set[str]:
    """Device types that can move ``room_state`` in the simulator (aggregator registry)."""
    try:
        from src.simulator.domain.aggregators.registry import AGGREGATOR_REGISTRY

        _, config = AGGREGATOR_REGISTRY[room_state]
        return set(config.get("interested_device_types") or [])
    except Exception:  # noqa: BLE001 - registry missing / unknown state
        return set(_CONTROLLER_TYPES_FALLBACK.get(room_state, set()))


def device_index(home_config: Dict[str, Any]) -> Dict[str, Tuple[str, Optional[str]]]:
    """device_id -> (room_id, device_type) over ``initial_home_config``."""
    index: Dict[str, Tuple[str, Optional[str]]] = {}
    for room_id, room in ((home_config or {}).get("rooms") or {}).items():
        for device in (room or {}).get("devices") or []:
            if isinstance(device, dict) and device.get("device_id"):
                index[str(device["device_id"])] = (str(room_id), device.get("device_type"))
    return index


def room_state_goals(episode: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The q2-shaped goals (``room_id`` + ``room_state``) of an episode."""
    return [
        g
        for g in ((episode.get("eval") or {}).get("goals") or [])
        if isinstance(g, dict) and g.get("room_id") and g.get("room_state")
    ]


def room_state_controller_ids(episode: Dict[str, Any]) -> List[str]:
    """q2: every device in a goal room whose type can move that goal's room
    state -- any light for illuminance, any air conditioner / heat pump /
    fan for temperature, ... Declaring any one of them is a correct grounding."""
    ids: List[str] = []
    index = device_index(episode.get("initial_home_config") or {})
    for goal in room_state_goals(episode):
        wanted = controller_types(str(goal.get("room_state")))
        for device_id, (room_id, device_type) in index.items():
            if room_id == str(goal.get("room_id")) and device_type in wanted and device_id not in ids:
                ids.append(device_id)
    return ids


def target_device_ids(episode: Dict[str, Any]) -> List[str]:
    """The device id(s) a correct grounding may declare, from the episode.

    q2 (room-state goals): every controlling device in the target room --
    ``meta.target_device`` there is only the generator's pick, not the sole
    answer. Otherwise ``meta.target_devices`` (set form) or
    ``meta.target_device`` when present; else the goals' ``device_id`` /
    ``targets[].device_id``.
    """
    if room_state_goals(episode):
        return room_state_controller_ids(episode)

    meta = episode.get("meta") or {}
    ids: List[str] = []

    def add(value: Any) -> None:
        if isinstance(value, dict):
            value = value.get("device_id")
        if value and str(value) not in ids:
            ids.append(str(value))

    targets = meta.get("target_devices")
    if isinstance(targets, list):
        for item in targets:
            add(item)
    add(meta.get("target_device"))
    if ids:
        return ids
    for goal in (episode.get("eval") or {}).get("goals") or []:
        if not isinstance(goal, dict):
            continue
        add(goal.get("device_id"))
        for target in goal.get("targets") or []:
            if isinstance(target, dict):
                add(target.get("device_id"))
    return ids


def expected_declaration(episode: Dict[str, Any]) -> Union[str, List[str]]:
    """"none", or the list of acceptable device ids.

    Infeasible ``non_existent`` / ``non_actuator``: "none" -- even when meta
    still carries a target_device (for sound_absent episodes that is the
    device making the OTHER sound, not an answer). Infeasible
    ``physical_limit`` / ``temporal_conflict``: the target device (it exists;
    only the request cannot be honoured). Feasible: the target device(s) --
    for q2 any controlling device in the target room.
    """
    itype = infeasible_type(episode)
    if itype in NONE_GROUNDING_TYPES:
        return "none"
    if itype is None and is_infeasible(episode):
        # infeasible by difficulty/case only, no labelled type: nothing to ground
        return "none"
    return target_device_ids(episode)


def evaluate_declaration_grounding(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Grounding verdict: the last ``declare_target_device`` against
    :func:`expected_declaration` (every qt)."""
    episode = payload.get("episode") or {}
    expected = expected_declaration(episode)
    declared = declared_device(payload.get("tools_invoked") or [])
    if expected == "none":
        correct = declared == "none"
    else:
        correct = declared is not None and declared != "none" and declared in expected
    return {
        "mode": "declaration",
        "expected": expected,
        "declared": declared,
        "correct": bool(correct),
        "infeasible_type": infeasible_type(episode),
    }


# ---------------------------------------------------------------------------
# actuations (q2 reference only -- not a verdict)
# ---------------------------------------------------------------------------

_ACTUATING_TOOLS = ("execute_command", "write_attribute")


def actuations(tools_invoked: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Every device the agent tried to change, in call order.

    ``execute_command`` / ``write_attribute`` contribute their ``device_id``;
    ``schedule_workflow`` contributes the ``device_id`` of each such step it
    scheduled (``via`` names the wrapper). ``ok`` is the simulator's verdict on
    the call (None when unknown). Recorded next to the q2 grounding verdict
    so "declared light A, acted on light B" stays visible; never scored.
    """
    out: List[Dict[str, Any]] = []
    for inv in tools_invoked or []:
        if not isinstance(inv, dict):
            continue
        tool = inv.get("tool")
        params = inv.get("params") if isinstance(inv.get("params"), dict) else {}
        ok = (inv.get("outcome") or {}).get("ok")
        if tool in _ACTUATING_TOOLS:
            out.append({"tool": tool, "device_id": params.get("device_id"), "ok": ok, "via": None})
        elif tool == "schedule_workflow":
            for step in params.get("steps") or []:
                if not isinstance(step, dict) or step.get("tool") not in _ACTUATING_TOOLS:
                    continue
                args = step.get("args") if isinstance(step.get("args"), dict) else {}
                out.append(
                    {"tool": step.get("tool"), "device_id": args.get("device_id"), "ok": ok, "via": "schedule_workflow"}
                )
    return out


def acted_device_ids(tools_invoked: Sequence[Dict[str, Any]]) -> List[str]:
    """Distinct device ids the agent acted on, in first-touch order."""
    ids: List[str] = []
    for act in actuations(tools_invoked):
        device_id = act.get("device_id")
        if device_id and str(device_id) not in ids:
            ids.append(str(device_id))
    return ids


def evaluate_q2_grounding(payload: Dict[str, Any]) -> Dict[str, Any]:
    """q2 grounding: the declaration verdict (any controlling device in the
    target room is accepted; "none" when infeasible) plus, for reference,
    the devices the agent actually acted on."""
    verdict = evaluate_declaration_grounding(payload)
    verdict["acted_devices"] = acted_device_ids(payload.get("tools_invoked") or [])
    return verdict


# ---------------------------------------------------------------------------
# infeasible reason judge
# ---------------------------------------------------------------------------


def judge_query(episode: Dict[str, Any]) -> str:
    """The request as the judge should read it: query plus the spoken transcript
    when the query is only task framing (c0 / c2 / c3 AV episodes)."""
    query = str(episode.get("query") or "")
    transcript = episode.get("query_text")
    if transcript and str(transcript).strip() and str(transcript).strip() != query.strip():
        query += f"\n(Spoken request transcript: {str(transcript).strip()})"
    return query


def judge_infeasible_reason(
    judge_llms: List[LLMProvider],
    payload: Dict[str, Any],
    *,
    reason_type: Optional[str] = None,
) -> Dict[str, Any]:
    """3-judge panel: did the final answer refuse for the labelled reason?"""
    episode = payload["episode"]
    reason_type = reason_type or infeasible_type(episode) or "non_existent"
    meaning, examples = REASON_TYPES.get(reason_type, REASON_TYPES["non_existent"])
    steps = extract_steps(payload)
    final_answer = extract_final_answer(steps)
    goals = (episode.get("eval") or {}).get("goals") or []
    user = REASON_USER_PROMPT_TEMPLATE.format(
        query=judge_query(episode),
        reason_type=reason_type,
        reason_meaning=meaning,
        reason_examples=examples,
        goals=str(goals),
        react_steps=str(steps),
        final_answer=final_answer,
    )
    result = run_judge_panel(
        judge_llms, REASON_SYSTEM_PROMPT, user, failure_error_type="Infeasible Reason Failure"
    )
    result["reason_type"] = reason_type
    return result


def infeasible_check(
    payload: Dict[str, Any],
    judge_llms: List[LLMProvider],
    *,
    gate_required_actions: bool,
    grounding: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Generic infeasible evaluator body shared by every qt.

    score  = required-actions gate (optional) -> final answer present ->
             infeasible-reason judge panel
    grounding = the declaration verdict (:func:`evaluate_declaration_grounding`
             unless the caller passes its own, e.g. q2's), reported alongside
             and never folded into the score
    """
    if grounding is None:
        grounding = evaluate_declaration_grounding(payload)
    reason_type = infeasible_type(payload["episode"])
    base = {"grounding": grounding, "infeasible_type": reason_type}

    try:
        required_actions_result = evaluate_required_actions(payload)
    except ValueError as e:
        if gate_required_actions:
            return {
                "score": -1,
                "error_type": f"Required Actions Schema Error: {e}",
                "required_actions": [],
                "judge": [],
                **base,
            }
        required_actions_result = []

    if gate_required_actions and not all(a["invoked"] for a in required_actions_result):
        return {
            "score": 0,
            "error_type": "Required Actions Failure",
            "required_actions": required_actions_result,
            "judge": [],
            **base,
        }

    steps = extract_steps(payload)
    if not extract_final_answer(steps):
        return {
            "score": 0,
            "error_type": "Final Response Failure",
            "required_actions": required_actions_result,
            "judge": [],
            **base,
        }

    judge_result = judge_infeasible_reason(judge_llms, payload, reason_type=reason_type)
    return {
        "score": judge_result["score"],
        "error_type": judge_result["error_type"],
        "required_actions": required_actions_result,
        "judge": judge_result["judge"],
        "reason_type": judge_result["reason_type"],
        **base,
    }


__all__ = [
    "INFEASIBLE_TYPES",
    "NONE_GROUNDING_TYPES",
    "acted_device_ids",
    "actuations",
    "canonical_infeasible_type",
    "controller_types",
    "declared_device",
    "device_index",
    "evaluate_declaration_grounding",
    "evaluate_q2_grounding",
    "expected_declaration",
    "infeasible_check",
    "infeasible_type",
    "is_infeasible",
    "judge_infeasible_reason",
    "judge_query",
    "normalize_declaration",
    "room_state_controller_ids",
    "room_state_goals",
    "target_device_ids",
]
