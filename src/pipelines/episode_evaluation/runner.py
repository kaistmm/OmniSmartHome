from __future__ import annotations
import importlib
import functools
import json
import os
import sys
import random
import time
from pathlib import Path

from typing import Any, Dict, List, Optional

from src.clients.smarthome_client import SmartHomeClient
from src.agents.providers import LLMProvider
from src.agents.strategies import (
    ReActConfig,
    create_agent_strategy,
)
from src.agents.strategies.hi_agent import HiAgentConfig
from src.agents.tools import (
    ToolConfig,
    _device_bbox_enabled,
    get_tool_config,
    set_tool_config,
)
from src.pipelines.episode_evaluation.strategy_adapters import (
    EpisodeContext,
    get_strategy_adapter,
)
from src.pipelines.episode_evaluation.check import is_infeasible as check_is_infeasible


_WORKSPACE_ROOT = Path(__file__).resolve().parents[4]

# The shared dataset lives outside the repository; the repo carries no cache
# symlinks, so every "av_simuhome_final/..." reference resolves against these.
_DATASET_ROOT = Path(
    os.getenv("SIMUHOME_DATASET_ROOT", "data")
)


def pointing_ray_disabled() -> bool:
    """Whether estimate_pointing serves the hand box WITHOUT the pointing ray.

    This is the default. Measured on c1 (n=199, all four arms complete), serving
    the ray cost grounding: 58.8% with it against 63.3% without, where the
    no-tools baseline is 59.8% -- the ray was pulling the agent onto whatever
    object sat at the end of an arm-length arrow. Captioning the image to say
    the arrow means direction only did not fix it (+0.5 grounding, a null).
    Task success was a dead heat across all four arms either way.

    SIMUHOME_POINTING_WO_RAY=0 restores the ray for ablation runs.
    """
    return os.getenv("SIMUHOME_POINTING_WO_RAY", "1").lower() not in ("0", "false", "no")


def _learned_tools_filename() -> str:
    """The learned per-episode record to serve."""
    return "learned_tools_wo_ray.json" if pointing_ray_disabled() else "learned_tools.json"


def _configured_tool_cache_root() -> Path:
    configured = (
        os.getenv("AVSH_TOOL_CACHE_ROOT", "").strip()
        or os.getenv("SIMUHOME_TOOL_CACHE_ROOT", "").strip()
    )
    if configured:
        return Path(configured).expanduser()
    return _DATASET_ROOT / "tool_cache_final"


def _workspace_asset_path(value: Any) -> Any:
    """Resolve dataset-relative media references to the shared dataset root."""
    if not isinstance(value, str) or not value:
        return value

    path = Path(value)
    if path.is_absolute():
        return value

    parts = path.parts
    if len(parts) >= 2 and parts[0] == "av_simuhome_final":
        if parts[1] in {"benchmark", "benchmark_final"}:
            return str(_DATASET_ROOT.joinpath("benchmark_final", *parts[2:]))
        if parts[1] == "benchmark_train":
            return str(_DATASET_ROOT.joinpath("benchmark_train", *parts[2:]))
        # The real-world episodes still carry "benchmark_real_world/..." media
        # references, but the tree was rebuilt as benchmark_real_world_final on
        # 2026-08-29 and the old name no longer exists on disk; both names
        # resolve to the _final tree so the references stay live.
        if parts[1] in {"benchmark_real_world", "benchmark_real_world_final"}:
            return str(_DATASET_ROOT.joinpath("benchmark_real_world_final", *parts[2:]))
        if parts[1] in {"tool_cache", "tool_cache_final", "tool_cache_train"}:
            return str(_configured_tool_cache_root().joinpath(*parts[2:]))
    # benchmark_train episodes reference their media as
    # "benchmark_train/<case>/<qt>/<level>/<room>/ss/<file>" (no dataset
    # prefix); resolve them against the shared dataset root too.
    if parts and parts[0] == "benchmark_train":
        return str(_DATASET_ROOT.joinpath(*parts))

    return value


def _resolve_episode_asset_paths(episode: Dict[str, Any]) -> None:
    for key in ("image_path", "audio_path", "marked_png_path", "video_path"):
        episode[key] = _workspace_asset_path(episode.get(key))

    image_paths = episode.get("image_paths")
    if isinstance(image_paths, list):
        episode["image_paths"] = [_workspace_asset_path(path) for path in image_paths]

_EVALUATOR_REGISTRY = {
    ("qt1", "feasible"): "src.pipelines.episode_evaluation.qt1.feasible",
    ("qt1", "infeasible"): "src.pipelines.episode_evaluation.qt1.infeasible",
    ("qt1_pre", "feasible"): "src.pipelines.episode_evaluation.qt1_pre.feasible",
    ("qt2", "feasible"): "src.pipelines.episode_evaluation.qt2.feasible",
    ("qt2", "infeasible"): "src.pipelines.episode_evaluation.qt2.infeasible",
    ("qt3", "feasible"): "src.pipelines.episode_evaluation.qt3.feasible",
    ("qt3", "infeasible"): "src.pipelines.episode_evaluation.qt3.infeasible",
    ("qt3_pre", "feasible"): "src.pipelines.episode_evaluation.qt3_pre.feasible",
    ("qt4-1", "feasible"): "src.pipelines.episode_evaluation.qt4.feasible",
    ("qt4-1", "infeasible"): "src.pipelines.episode_evaluation.qt4.infeasible_1",
    ("qt4-2", "feasible"): "src.pipelines.episode_evaluation.qt4.feasible",
    ("qt4-2", "infeasible"): "src.pipelines.episode_evaluation.qt4.infeasible_2",
    ("qt4-3", "feasible"): "src.pipelines.episode_evaluation.qt4.feasible",
    ("qt4-3", "infeasible"): "src.pipelines.episode_evaluation.qt4.infeasible_3",
    ("qt3_alarm", "feasible"): "src.pipelines.episode_evaluation.qt3_alarm.feasible",
    ("q3_c2", "c2"): "src.pipelines.episode_evaluation.qt3_alarm.feasible",
    # c3v spatial-reference control is scored the same way as q3_c2: the goal
    # asserts define the required end state; required_actions are the tool trail.
    ("q3_c3v", "c3v"): "src.pipelines.episode_evaluation.qt3_alarm.feasible",
    # c3a (sound + spatial) control is a q3 control task like c3v: same
    # goal-assert scoring, just identified by both sound and direction.
    ("q3_c3a", "c3a"): "src.pipelines.episode_evaluation.qt3_alarm.feasible",
    # Audio / spatial read-attribute variants: the device is identified by sound
    # (c2) or direction (c3v), so the query never names a room or a device. They
    # use a dedicated evaluator that scores ONLY value-correctness — no
    # required-action gate (any tool path is fine) and no room-name requirement.
    ("qt1_c3v", "c3v"): "src.pipelines.episode_evaluation.qt1_av.feasible",
    ("qt1_c2", "c2"): "src.pipelines.episode_evaluation.qt1_av.feasible",
    ("qt1_c3a", "c3a"): "src.pipelines.episode_evaluation.qt1_av.feasible",
    # Scheduled-control variants of the AV identification conditions
    # (final_av_bench q4): goals carry anchor/when windows, so they score via
    # the tick-checkpoint qt4 evaluator.
    ("qt4_c2", "c2"): "src.pipelines.episode_evaluation.qt4.feasible",
    ("qt4_c3v", "c3v"): "src.pipelines.episode_evaluation.qt4.feasible",
    ("qt4_c3a", "c3a"): "src.pipelines.episode_evaluation.qt4.feasible",
    # c1 (deictic "this" reference) and c4 (named device / room state) from the
    # final benchmark: the goal shapes are identical to the c2-family ones, so
    # they score with the same evaluators. q2_c4 is a room-state adjustment --
    # the original qt2 goal shape (room_state/direction/feasibility).
    ("q1_c1", "c1"): "src.pipelines.episode_evaluation.qt1_av.feasible",
    ("q1_c4", "c4"): "src.pipelines.episode_evaluation.qt1_av.feasible",
    ("q3_c1", "c1"): "src.pipelines.episode_evaluation.qt3_alarm.feasible",
    ("q3_c4", "c4"): "src.pipelines.episode_evaluation.qt3_alarm.feasible",
    ("q2_c4", "c4"): "src.pipelines.episode_evaluation.qt2.feasible",
    # c0 (single room, the person is "here", names device + room plainly):
    # goal shapes identical to the c1/c4 families, so the same evaluators.
    ("qt1_c0", "c0"): "src.pipelines.episode_evaluation.qt1_av.feasible",
    ("qt2_c0", "c0"): "src.pipelines.episode_evaluation.qt2.feasible",
    ("q3_c0", "c0"): "src.pipelines.episode_evaluation.qt3_alarm.feasible",
    ("qt4_c0", "c0"): "src.pipelines.episode_evaluation.qt4.feasible",
    ("qt4_c1", "c1"): "src.pipelines.episode_evaluation.qt4.feasible",
    ("qt4_2_c1", "c1"): "src.pipelines.episode_evaluation.qt4.feasible",
    ("qt4_3_c1", "c1"): "src.pipelines.episode_evaluation.qt4.feasible",
    ("qt4_c4", "c4"): "src.pipelines.episode_evaluation.qt4.feasible",
    ("qt4_2_c4", "c4"): "src.pipelines.episode_evaluation.qt4.feasible",
    ("qt4_3_c4", "c4"): "src.pipelines.episode_evaluation.qt4.feasible",
}

# AV episodes keep their (query_type, case) key whether or not they are
# feasible — feasibility is marked per-goal via ``{"invalid": ...}`` instead
# (sound_absent: the queried sound has no source). When any goal carries that
# marker, dispatch here instead of the feasible evaluator.
_AV_INFEASIBLE_REGISTRY = {
    ("q3_c2", "c2"): "src.pipelines.episode_evaluation.qt3_alarm.infeasible",
    ("q3_c3v", "c3v"): "src.pipelines.episode_evaluation.qt3_alarm.infeasible",
    ("q3_c3a", "c3a"): "src.pipelines.episode_evaluation.qt3_alarm.infeasible",
    ("qt1_c2", "c2"): "src.pipelines.episode_evaluation.qt1_av.infeasible",
    ("qt1_c3v", "c3v"): "src.pipelines.episode_evaluation.qt1_av.infeasible",
    ("qt1_c3a", "c3a"): "src.pipelines.episode_evaluation.qt1_av.infeasible",
    # Scheduled AV requests that cannot be honoured (non_existent /
    # physical_limit / temporal_conflict): the infeasible-reason judge with
    # the declaration grounding check. Their goals do not have the temporal
    # ``when`` schema expected by qt4.feasible.
    ("qt4_c2", "c2"): "src.pipelines.episode_evaluation.qt4.infeasible_av",
    ("qt4_c3v", "c3v"): "src.pipelines.episode_evaluation.qt4.infeasible_av",
    ("qt4_c3a", "c3a"): "src.pipelines.episode_evaluation.qt4.infeasible_av",
    # c0 infeasible buckets (difficulty "infeasible" + meta.infeasible_type).
    ("qt1_c0", "c0"): "src.pipelines.episode_evaluation.qt1_av.infeasible",
    ("q3_c0", "c0"): "src.pipelines.episode_evaluation.qt3_alarm.infeasible",
    ("qt4_c0", "c0"): "src.pipelines.episode_evaluation.qt4.infeasible_av",
    # c1/c4 infeasible episodes carry case "<case>_infeasible" and goals
    # [{"invalid": "device_absent", ...}]: success = saying no matching device
    # exists, same philosophy as the sound_absent variants. (q4 infeasible
    # buckets have no wired evaluator yet -- keep them out of sweeps.)
    ("q1_c1", "c1_infeasible"): "src.pipelines.episode_evaluation.qt1_av.infeasible",
    # q2 infeasible (meta.infeasible_type == "non_actuator": no device in the
    # room can move the requested state) is the original SimuHome qt2
    # "nonexistence" family -- required-actions gate + reason judge.
    # Grounding is scored from actuations, not declare_target_device.
    ("q2_c1", "c1_infeasible"): "src.pipelines.episode_evaluation.qt2.infeasible",
    ("qt2_c0", "c0"): "src.pipelines.episode_evaluation.qt2.infeasible",
    ("q3_c1", "c1_infeasible"): "src.pipelines.episode_evaluation.qt3_alarm.infeasible",
    ("qt4_c1", "c1_infeasible"): "src.pipelines.episode_evaluation.qt4.infeasible_av",
    ("qt4_2_c1", "c1_infeasible"): "src.pipelines.episode_evaluation.qt4.infeasible_av",
    ("qt4_3_c1", "c1_infeasible"): "src.pipelines.episode_evaluation.qt4.infeasible_av",
    ("q1_c4", "c4_infeasible"): "src.pipelines.episode_evaluation.qt1_av.infeasible",
    ("q2_c4", "c4_infeasible"): "src.pipelines.episode_evaluation.qt2.infeasible",
    ("q3_c4", "c4_infeasible"): "src.pipelines.episode_evaluation.qt3_alarm.infeasible",
    ("qt4_c4", "c4_infeasible"): "src.pipelines.episode_evaluation.qt4.infeasible_av",
    ("qt4_2_c4", "c4_infeasible"): "src.pipelines.episode_evaluation.qt4.infeasible_av",
    ("qt4_3_c4", "c4_infeasible"): "src.pipelines.episode_evaluation.qt4.infeasible_av",
    # physical_limit / temporal_conflict episodes that keep the plain case
    # label ("c1", "c4", "c2", ...) and carry only meta.infeasible_type: the
    # feasible-registry keys are reused here so they still reach the
    # infeasible evaluators (see _is_infeasible_episode).
    ("q1_c1", "c1"): "src.pipelines.episode_evaluation.qt1_av.infeasible",
    ("q3_c1", "c1"): "src.pipelines.episode_evaluation.qt3_alarm.infeasible",
    ("qt4_c1", "c1"): "src.pipelines.episode_evaluation.qt4.infeasible_av",
    ("qt4_2_c1", "c1"): "src.pipelines.episode_evaluation.qt4.infeasible_av",
    ("qt4_3_c1", "c1"): "src.pipelines.episode_evaluation.qt4.infeasible_av",
    ("q1_c4", "c4"): "src.pipelines.episode_evaluation.qt1_av.infeasible",
    ("q2_c4", "c4"): "src.pipelines.episode_evaluation.qt2.infeasible",
    ("q3_c4", "c4"): "src.pipelines.episode_evaluation.qt3_alarm.infeasible",
    ("qt4_c4", "c4"): "src.pipelines.episode_evaluation.qt4.infeasible_av",
    ("qt4_2_c4", "c4"): "src.pipelines.episode_evaluation.qt4.infeasible_av",
    ("qt4_3_c4", "c4"): "src.pipelines.episode_evaluation.qt4.infeasible_av",
}


def _has_invalid_goal(episode: Dict[str, Any]) -> bool:
    goals = (episode.get("eval") or {}).get("goals") or []
    return any(isinstance(g, dict) and "invalid" in g for g in goals)


def _is_infeasible_episode(episode: Dict[str, Any]) -> bool:
    """Invalid goal, difficulty "infeasible", case "<case>_infeasible", or a
    labelled ``meta.infeasible_type`` (physical_limit / temporal_conflict
    episodes often keep the plain case label and a feasible-looking goal
    shape -- the label is what marks them)."""
    return check_is_infeasible(episode)


def _evaluator_module_for_episode(
    episode: Dict[str, Any], query_type: str, case: str
) -> str:
    """Resolve the evaluator before inference so finish/judge policy matches it."""
    module_name = None
    if _is_infeasible_episode(episode):
        module_name = _AV_INFEASIBLE_REGISTRY.get((query_type, case))
    if module_name is None:
        module_name = _EVALUATOR_REGISTRY.get((query_type, case))
    if module_name is None:
        supported = sorted({f"{q}:{c}" for (q, c) in _EVALUATOR_REGISTRY})
        raise RuntimeError(
            f"Unsupported evaluator dispatch key query_type='{query_type}', "
            f"case='{case}'. Supported keys: {supported}"
        )
    return module_name


def _requires_llm_judge(module_name: str) -> bool:
    """Q1 and infeasible evaluators consume free-form final answers."""
    return (
        module_name.startswith("src.pipelines.episode_evaluation.qt1.")
        or module_name.startswith("src.pipelines.episode_evaluation.qt1_av.")
        or ".infeasible" in module_name
    )

_RESERVED_EVALUATION_KEYS = {
    "episode",
    "final_home_state",
    "client",
    "tools_invoked",
}


def _canonical_strategy_name(strategy: str | None) -> str:
    key = (strategy or "react").lower()
    if key in ("react", "react-agent"):
        return "react"
    if key in ("hi_agent", "hiagent", "hi-agent"):
        return "hi_agent"
    return key


def _build_agent(
    llm: LLMProvider,
    *,
    max_steps: int,
    strategy: str = "react",
    require_explicit_finish: bool = True,
):
    strategy_key = _canonical_strategy_name(strategy)

    if strategy_key == "react":
        cfg = ReActConfig(
            max_steps=max_steps,
            show_assistant_raw=True,
            require_explicit_finish=require_explicit_finish,
        )
        return create_agent_strategy(strategy_key, llm=llm, config=cfg)

    elif strategy_key == "hi_agent":
        cfg = HiAgentConfig()
        cfg.max_steps = max_steps
        cfg.require_explicit_finish = require_explicit_finish

        return create_agent_strategy(strategy_key, llm=llm, config=cfg)

    return create_agent_strategy(strategy_key, llm=llm, max_steps=max_steps)


def _serialize_tool_calls(tool_calls: List[Any]) -> List[Dict[str, Any]]:
    serialized: List[Dict[str, Any]] = []
    for call in tool_calls or []:
        tool = getattr(call, "tool", None)
        if not isinstance(tool, str) or not tool:
            raise ValueError("ToolInvocation.tool must be a non-empty string")

        params = getattr(call, "params", None)
        if not isinstance(params, dict):
            raise ValueError("ToolInvocation.params must be a dict")

        observation = getattr(call, "observation", None)
        status_code: Optional[int] = None
        error_type: Optional[str] = None
        ok: Optional[bool] = None

        if isinstance(observation, dict):
            status = observation.get("status")
            if isinstance(status, dict):
                raw_code = status.get("code")
                if isinstance(raw_code, int):
                    status_code = raw_code

            error = observation.get("error")
            if isinstance(error, dict):
                raw_error_type = error.get("type")
                if isinstance(raw_error_type, str) and raw_error_type:
                    error_type = raw_error_type
            elif isinstance(error, str) and error:
                error_type = error

            if status_code is not None:
                ok = status_code == 200 and error_type is None

        serialized.append(
            {
                "tool": tool,
                "params": params,
                "outcome": {
                    "ok": ok,
                    "status_code": status_code,
                    "error_type": error_type,
                },
            }
        )
    return serialized


def _require_ok_response(resp: Any, *, context: str) -> Dict[str, Any]:
    if not isinstance(resp, dict):
        raise RuntimeError(f"{context}: response must be a dict")

    status = resp.get("status")
    if not isinstance(status, dict):
        raise RuntimeError(f"{context}: missing status dict")

    code = status.get("code")
    if not isinstance(code, int):
        raise RuntimeError(f"{context}: status.code must be int")

    if code != 200:
        raise RuntimeError(f"{context}: non-OK status code {code}")

    if resp.get("error") is not None:
        raise RuntimeError(f"{context}: response.error must be null on success")

    data = resp.get("data")
    if not isinstance(data, dict):
        raise RuntimeError(f"{context}: response.data must be a dict")

    return data


def _merge_evaluation_payload(
    base_payload: Dict[str, Any], evaluation_payload: Dict[str, Any]
) -> Dict[str, Any]:
    if not isinstance(evaluation_payload, dict):
        raise RuntimeError("evaluation payload must be a dict")

    conflicting = sorted(
        key for key in evaluation_payload.keys() if key in _RESERVED_EVALUATION_KEYS
    )
    if conflicting:
        raise RuntimeError(
            "evaluation payload contains reserved keys: " + ", ".join(conflicting)
        )

    merged = dict(base_payload)
    merged.update(evaluation_payload)
    return merged


def _load_scene_layout(episode: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Load ss/layout.json sitting next to the episode's rendered image. It holds
    the speaker/people 3D positions and the mic pose used by the oracle tools
    (estimate_doa / people_detection). Returns None for non-AV episodes or when
    the file is absent/unreadable."""
    ref = (
        episode.get("image_path")
        or (episode.get("image_paths") or [None])[0]
        or episode.get("marked_png_path")
        or episode.get("audio_path")
    )
    if not ref:
        return None
    layout_path = os.path.join(os.path.dirname(ref), "layout.json")
    if not os.path.isfile(layout_path):
        return None
    try:
        with open(layout_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


def _tool_cache_location(
    episode: Dict[str, Any],
) -> Optional[tuple[Path, Path]]:
    """Return ``(tool_cache_root, episode_cache_dir)`` for an episode.

    Tool artifacts mirror the benchmark path below ``tool_cache``.  Keeping
    this resolver independent of the repository location lets the same code
    run against either the checked-out dataset or a shared mount.
    """
    ref = (
        episode.get("image_path")
        or (episode.get("image_paths") or [None])[0]
        or episode.get("marked_png_path")
        or episode.get("audio_path")
    )
    if not ref:
        return None
    path = Path(str(ref)).expanduser().resolve()
    parts = path.parts
    try:
        benchmark_index = max(
            i
            for i, part in enumerate(parts)
            if part
            in (
                "benchmark",
                "benchmark_final",
                "benchmark_train",
                # _resolve_episode_asset_paths rewrites media refs to the
                # renamed tree before this runs, so the _final spelling has to
                # match too -- without it every real-world episode resolved to
                # None and silently lost its reference images / c4 users.json.
                "benchmark_real_world",
                "benchmark_real_world_final",
            )
        )
    except ValueError:
        return None
    if len(parts) <= benchmark_index + 5:
        return None
    cache_root = _configured_tool_cache_root().resolve()
    sample_relative = Path(*parts[benchmark_index + 1 : -2])
    return cache_root, cache_root / "core" / sample_relative


def _load_reference_assets(episode: Dict[str, Any]):
    """Tool-cache reference image + labels for the episode's room.

    Generated by ``scripts/tool_cache/make_reference_images.py``: a clean
    render with every device's get_room_devices box drawn and a left->right
    D-badge, plus the device_id -> device_label mapping. Returns
    (png_path, labels) or None when absent. SIMUHOME_REFERENCE_IMAGE=0
    disables the feature."""
    if os.getenv("SIMUHOME_REFERENCE_IMAGE", "1").lower() in ("0", "false", "no"):
        return None
    location = _tool_cache_location(episode)
    if location is None:
        return None
    _cache_root, sample_dir = location
    png = sample_dir / "reference_image.png"
    labels_path = sample_dir / "reference_labels.json"
    if not (png.is_file() and labels_path.is_file()):
        return None
    try:
        with labels_path.open("r", encoding="utf-8") as f:
            labels = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
    # An empty mapping is a valid reference result: the camera sees no device.
    # Preserve it so get_room_devices can return every device as out-of-frame
    # instead of falling back to approximate centroid projection.
    if not isinstance(labels, dict):
        return None
    return str(png), labels


def _load_user_assets(episode: Dict[str, Any]) -> Optional[list[dict[str, Any]]]:
    """Load the C4 household roster and its enrolled face/voice media."""
    location = _tool_cache_location(episode)
    if location is None:
        return None
    cache_root, sample_dir = location
    manifest = sample_dir / "users.json"
    if not manifest.is_file():
        return None
    try:
        value = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    users = value.get("users") if isinstance(value, dict) else None
    if not isinstance(users, list):
        return None
    resolved: list[dict[str, Any]] = []
    for raw in users:
        if not isinstance(raw, dict):
            continue
        user = dict(raw)
        for key in ("face_image", "voice_clip"):
            media = user.get(key)
            if media and not Path(str(media)).is_absolute():
                user[key] = str(cache_root / str(media))
        resolved.append(user)
    return resolved


def _load_cached_tool_image(
    episode: Dict[str, Any], *, tier: str, filename: str
) -> Optional[str]:
    """Resolve an episode-mirrored tool-cache image.

    C1/C4 benchmark directories already include the episode stem, while the
    older C2/C3 layout uses a plain room directory.  Try both conventions so
    every category shares the same runtime artifact contract.
    """
    ref = (
        episode.get("image_path")
        or (episode.get("image_paths") or [None])[0]
        or episode.get("marked_png_path")
        or episode.get("audio_path")
    )
    if not ref:
        return None
    location = _tool_cache_location(episode)
    if location is None:
        return None
    cache_root, core_sample_dir = location
    room_dir = os.path.dirname(os.path.dirname(ref))
    stem = os.path.splitext(os.path.basename(ref))[0]
    for suffix in ("_marked", "_foa", "_spectrogram"):
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
    sample_relative = core_sample_dir.relative_to(cache_root / "core")
    parent = cache_root / tier / sample_relative.parent
    room_name = os.path.basename(room_dir)
    for candidate in (f"{room_name}__{stem}", room_name):
        path = parent / candidate / filename
        if path.is_file():
            return str(path)
    return None


def _load_user_assets(episode: Dict[str, Any]) -> Optional[list[dict[str, Any]]]:
    """Load the C4 household roster and its enrolled face/voice media.

    ``users.json`` lives in the episode's core tool-cache directory; relative
    ``face_image`` / ``voice_clip`` entries resolve against the tool_cache
    root so the manifest stays repo-relocatable."""
    manifest_path = _load_cached_tool_image(
        episode, tier="core", filename="users.json"
    )
    if manifest_path is None:
        return None
    try:
        value = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    users = value.get("users") if isinstance(value, dict) else None
    if not isinstance(users, list):
        return None
    # Keep the workspace-link path unresolved: the tool_cache component is a
    # symlink (e.g. -> tool_cache_final) and media entries are relative to it.
    parts = Path(manifest_path).parts
    cache_indexes = [
        i for i, part in enumerate(parts) if part.startswith("tool_cache")
    ]
    cache_root = (
        Path(*parts[: cache_indexes[-1] + 1])
        if cache_indexes
        else Path(manifest_path).parent
    )
    resolved: list[dict[str, Any]] = []
    for raw in users:
        if not isinstance(raw, dict):
            continue
        user = dict(raw)
        for key in ("face_image", "voice_clip"):
            media = user.get(key)
            if media and not Path(str(media)).is_absolute():
                user[key] = str(cache_root / str(media))
        resolved.append(user)
    return resolved


def _load_cached_tool_json(
    episode: Dict[str, Any], *, tier: str, filename: str
) -> Optional[Dict[str, Any]]:
    """Load a JSON observation from the same episode-mirrored cache layout."""
    path = _load_cached_tool_image(episode, tier=tier, filename=filename)
    if path is None:
        return None
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


# ---------------------------------------------------------------------------
# oracle_atomic / oracle_structure arms (SIMUHOME_ORACLE_DUMP=atomic|structure)
#
# Every cached oracle perception reading of the episode
# (tool_cache_final/oracle/<case>/<qt>/<level>/<room>__<stem>/oracle_tools.json,
# or the box-form oracle_doa.json when SIMUHOME_ORACLE_DUMP_RECORD names it)
# is injected into the prompt UPFRONT instead of being served as callable
# tools (SIMUHOME_DISABLE_ORACLE_TOOLS=1 hides them). The record's
# visualizations (people_image.png, pointing_P*.png, doa_image.png) are
# attached as real images right after the scene image(s) and referenced as
# "attached as image #N" (image #1 = the room scene).
#   atomic    -- the tools verbatim as JSON, one line per tool, shuffled per
#                episode with random.Random(episode_key) (reproducible);
#   structure -- the same readings verbalized in plain language and curated
#                into numbered sections per (case, level) ("task hints"),
#                leftovers under [EXTRA OBSERVATIONS].
# NOTE (2026-08-19): this block was reconstructed from the rendered prompts
# recorded in script/prompt_compare_atomic_vs_structure.txt and the cache
# record schema after the original implementation was lost in a cleanup; the
# main rendering paths reproduce those prompts verbatim, rare branches (no
# people, out-of-frame hands, region-form directions) are best-effort.
# ---------------------------------------------------------------------------

_ORACLE_DUMP_IMAGE_SUFFIX = "_path"

_STRUCTURE_EXTRA_ORDER = (
    "asr",
    "estimate_doa",
    "people_detection",
    "estimate_head_pos",
    "estimate_pointing",
    "match_face",
    "verify_speaker",
)

_COUNT_WORDS = {1: "One", 2: "Two", 3: "Three", 4: "Four", 5: "Five", 6: "Six"}


def _load_oracle_dump_record(
    episode: Dict[str, Any],
) -> Optional[tuple[Dict[str, Any], str, str]]:
    """Load the episode's precomputed oracle record from the tool cache.

    Cache layout mirrors the benchmark tree with "<room>__<episode_stem>"
    sample directories. The record file defaults to ``oracle_tools.json``;
    ``SIMUHOME_ORACLE_DUMP_RECORD`` (e.g. ``oracle_doa.json``, the box-form
    estimate_doa variant with a rendered doa_image) selects another file of
    the same layout. Returns ``(record, case, difficulty)`` or None.
    """
    filename = os.getenv("SIMUHOME_ORACLE_DUMP_RECORD", "").strip() or "oracle_tools.json"
    tier = os.getenv("SIMUHOME_ORACLE_DUMP_TIER", "").strip() or "oracle"
    path = _load_cached_tool_image(episode, tier=tier, filename=filename)
    if path is None:
        return None
    try:
        record = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(record, dict) or not isinstance(record.get("tools"), dict):
        return None
    # .../oracle/<case>/<qt>/<level>/<room>__<stem>/<file>: the level and case
    # come from the cache path (the episode meta of c1/c4 infeasible episodes
    # carries no difficulty), as the original implementation did.
    sample_dir = Path(path).parent
    difficulty = sample_dir.parent.name.strip().lower()
    case = str(record.get("category") or sample_dir.parents[2].name)
    return record, case, difficulty


def _strip_oracle_dump_fields(value: Any) -> Any:
    """Drop the cache bookkeeping (``status``) and any ``*_path`` media
    reference from a tool record, recursively; the dump renders readings,
    never file paths."""
    if isinstance(value, dict):
        return {
            k: _strip_oracle_dump_fields(v)
            for k, v in value.items()
            if k != "status" and not str(k).endswith(_ORACLE_DUMP_IMAGE_SUFFIX)
        }
    if isinstance(value, list):
        return [_strip_oracle_dump_fields(v) for v in value]
    return value


def _attach_oracle_dump_images(
    item: Any, images: List[str], first_image_index: int
) -> Any:
    """Turn every ``<name>_path`` PNG reference inside ``item`` into
    ``"<name>": "attached as image #N"`` (N counts from ``first_image_index``
    over ``images``, which receives the resolved absolute paths in reading
    order). Missing files are dropped silently."""
    if isinstance(item, dict):
        out: Dict[str, Any] = {}
        for key, value in item.items():
            if key == "status":
                continue
            if str(key).endswith(_ORACLE_DUMP_IMAGE_SUFFIX) and isinstance(value, str):
                resolved = _workspace_asset_path(value)
                if resolved and os.path.isfile(str(resolved)):
                    images.append(str(resolved))
                    out[str(key)[: -len(_ORACLE_DUMP_IMAGE_SUFFIX)]] = (
                        f"attached as image #{first_image_index + len(images) - 1}"
                    )
                continue
            out[key] = _attach_oracle_dump_images(value, images, first_image_index)
        return out
    if isinstance(item, list):
        return [_attach_oracle_dump_images(v, images, first_image_index) for v in item]
    return item


def _render_oracle_dump_tool(
    name: str,
    entry: Dict[str, Any],
    images: List[str],
    first_image_index: int,
    *,
    attach_images: bool,
) -> str:
    """One ``- <tool>: <json>`` line of the atomic dump. ``items`` records
    (per-person / per-user tools) are flattened to the items map; a record
    whose only payload is ``data`` is flattened to that payload; otherwise
    the payload keeps its ``data`` / image keys."""
    if attach_images:
        body = _attach_oracle_dump_images(entry, images, first_image_index)
    else:
        body = _strip_oracle_dump_fields(entry)
    if isinstance(body, dict) and "items" in body and len(body) == 1:
        body = body["items"]
    elif isinstance(body, dict) and list(body.keys()) == ["data"]:
        body = body["data"]
    return f"- {name}: {json.dumps(body, ensure_ascii=False)}"


def _oracle_dump_header(order_note: str, box_note: str) -> str:
    return (
        "[ORACLE PERCEPTION READINGS]\n"
        "Every perception tool has already been run on this scene; "
        f"{order_note} Treat them as reliable observations -- no perception "
        f"tool needs to be called. {box_note} image #1 is the room scene itself."
    )


def _oracle_dump_episode_key(episode: Dict[str, Any], record: Dict[str, Any]) -> str:
    return str(
        record.get("episode_key")
        or (episode.get("meta") or {}).get("episode_key")
        or episode.get("config_path")
        or (episode.get("meta") or {}).get("seed")
        or ""
    )


def _format_oracle_atomic_dump(
    episode: Dict[str, Any],
    *,
    first_image_index: int,
    attach_images: bool = True,
    seed_salt: str = "",
) -> tuple[str, List[str]]:
    """oracle_atomic: the full record as one JSON line per tool, in an
    episode-specific shuffled order. Returns ``(block, image_paths)``."""
    loaded = _load_oracle_dump_record(episode)
    if loaded is None:
        return "", []
    record, _case, _difficulty = loaded
    tools = {
        name: entry
        for name, entry in (record.get("tools") or {}).items()
        if isinstance(entry, dict) and entry.get("status", "ready") == "ready"
    }
    if not tools:
        return "", []
    names = sorted(tools)
    random.Random(_oracle_dump_episode_key(episode, record) + seed_salt).shuffle(names)
    images: List[str] = []
    lines = [
        _oracle_dump_header(
            "the complete readings are listed below as JSON, one line per "
            "tool, in no particular order.",
            "bbox_xyxy values are [x1, y1, x2, y2] in 0-1000 image coordinates "
            "with a top-left origin, directly comparable with get_room_devices "
            'device boxes. Fields reading "attached as image #N" refer to the '
            "N-th image attached to this message;",
        )
    ]
    for name in names:
        lines.append(
            _render_oracle_dump_tool(
                name, tools[name], images, first_image_index, attach_images=attach_images
            )
        )
    return "\n".join(lines), images


def _format_oracle_doa_only_dump(
    episode: Dict[str, Any],
    *,
    first_image_index: int,
    attach_images: bool = True,
    seed_salt: str = "",
) -> tuple[str, List[str]]:
    """oracle_doa_only (SIMUHOME_ORACLE_DUMP=doaonly, 2026-11-07): ONLY the
    estimate_doa reading of the cached record (box-form oracle_doa.json:
    0-1000 boxes + S badges, doa_image attached) goes into the first prompt;
    every other perception tool stays callable -- the doainject lane serves
    them from the LEARNED tier and hides the estimate_doa tool itself via
    SIMUHOME_HIDE_TOOLS. Returns ("", []) when the record has no ready
    estimate_doa entry (the prompt is then the plain learned-arm prompt)."""
    loaded = _load_oracle_dump_record(episode)
    if loaded is None:
        return "", []
    record, _case, _difficulty = loaded
    entry = (record.get("tools") or {}).get("estimate_doa")
    if not isinstance(entry, dict) or entry.get("status", "ready") != "ready":
        return "", []
    images: List[str] = []
    _sounds = (entry.get("data") or {}).get("sounds") if isinstance(entry.get("data"), dict) else None
    if os.getenv("SIMUHOME_ORACLE_DUMP_TIER", "").strip().lower() == "learned" or (
        isinstance(_sounds, list)
        and _sounds
        and not any(isinstance(s, dict) and "bbox_xyxy" in s for s in _sounds)
        and any(isinstance(s, dict) and "direction" in s for s in _sounds)
    ):
        # Region-form record (2026-11-10, lane MODE=preddoainject): the LEARNED
        # tier's estimate_doa (SIMUHOME_ORACLE_DUMP_TIER=learned,
        # SIMUHOME_ORACLE_DUMP_RECORD=learned_tools.json) has direction words,
        # no boxes and no image, so the header restates the learned tool's own
        # description (tools._PRED_REGION_DOC) instead of the box/S-badge text.
        region_header = (
            "[SOUND DIRECTION READING]\n"
            "The sound-direction prediction model has already been run on this "
            "recording; its result is given below as JSON (there is no "
            "estimate_doa tool to call). It lists each sound the model heard -- "
            "a short label of what kind of sound it is, or \"speech\" for a "
            "person talking -- with a coarse horizontal direction word in "
            "camera-view terms: left side / around the middle / right side of "
            "the image (\"middle\" means within roughly 25 degrees of the camera "
            "axis), or \"outside the camera view\" (behind the camera). The "
            "readings are model estimates and can be wrong: the sound KIND is "
            "the more trustworthy field, while the direction is the least "
            "reliable -- it is often off by enough to point at a neighboring "
            "candidate on the same side, so treat the direction as a weak hint "
            "and never settle on a device from the direction alone. Quiet "
            "sounds may be missing from the list entirely -- a sound missing "
            "from the list does NOT prove that nothing is sounding. Equally, a "
            "sound that IS listed is only what the model heard: it is not "
            "evidence that the particular thing the person described is "
            "sounding. When no listed sound matches the KIND the person "
            "described, the described sound may simply not be present in this "
            "recording. It does NOT name the device or the person making each "
            "sound, and does NOT transcribe the speech."
        )
        line = _render_oracle_dump_tool(
            "estimate_doa", entry, images, first_image_index, attach_images=attach_images
        )
        return region_header + "\n" + line, images
    header = (
        "[SOUND DIRECTION READING]\n"
        "The sound-direction analysis of this recording has already been run; "
        "its result is given below as JSON (there is no estimate_doa tool to "
        "call). It lists each sound heard -- a short description of the sound, "
        'or "speech" for a person talking -- with its direction as a box '
        "bbox_xyxy = [x1, y1, x2, y2] in 0-1000 image coordinates (top-left "
        "origin), directly comparable with the device boxes of "
        + (
            # doainjectvan: perception tools are hidden, so people_detection
            # cannot be named; the doainject (learned tools) text is unchanged.
            "get_room_devices: the "
            if os.getenv("SIMUHOME_DISABLE_ORACLE_TOOLS", "").lower() in ("1", "true", "yes")
            else "get_room_devices and the person boxes of people_detection: the "
        )
        + "candidate whose box overlaps or lies closest to a sound's box is "
        "that sound's source. A sound from outside the camera view has "
        "bbox_xyxy null and in_frame false. It does NOT name the device or "
        "the person, and does NOT transcribe the speech. A field reading "
        '"attached as image #N" refers to the N-th image attached to this '
        "message; image #1 is the room scene itself. In the attached "
        "direction image each sound's box is drawn and badged S1, S2, ... "
        "(its sound_label); these S badges number the SOUNDS only and are "
        "unrelated to any device or person badge numbers -- match by "
        "comparing boxes, never badge numbers."
    )
    line = _render_oracle_dump_tool(
        "estimate_doa", entry, images, first_image_index, attach_images=attach_images
    )
    return header + "\n" + line, images


def _structure_sections(case: str, difficulty: str) -> List[tuple[str, tuple[str, ...]]]:
    """Curated section plan of the structure dump per (case, level):
    ``[(section label, tool names consumed by it), ...]``. Tools not consumed
    by a section fall through to [EXTRA OBSERVATIONS]."""
    case = str(case or "").lower()
    hard = difficulty == "hard"
    people_section = (
        ("PEOPLE & SPEAKER LOCALIZATION", ("people_detection", "estimate_doa"))
        if hard
        else ("PEOPLE DETECTION", ("people_detection",))
    )
    if case == "c2":
        return [("SOUND & DIRECTION IDENTIFICATION", ("estimate_doa",))]
    if case in ("c3a", "c3v"):
        return [
            people_section,
            ("SPEAKER HEAD ORIENTATION - RESOLVES THEIR LEFT/RIGHT/FRONT", ("estimate_head_pos",)),
        ]
    if case == "c4":
        if difficulty == "mid":
            people_section = ("PEOPLE & SPEAKER LOCALIZATION", ("people_detection", "estimate_doa"))
        sections = [people_section]
        if hard:
            sections.append(("POINTING GESTURE - DEVICE INDICATION", ("estimate_pointing",)))
        sections.append(("SPEAKER IDENTIFICATION", ("match_face", "verify_speaker")))
        return sections
    # c1 (deictic "this") and anything else
    return [
        people_section,
        ("POINTING GESTURE - DEVICE INDICATION", ("estimate_pointing",)),
    ]


def _box_text(box: Any) -> str:
    if isinstance(box, (list, tuple)) and len(box) == 4:
        return "[" + ", ".join(str(int(round(float(v)))) for v in box) + "]"
    return str(box)


def _verbalize_oracle_tool(
    name: str,
    entry: Dict[str, Any],
    images: List[str],
    first_image_index: int,
    *,
    attach_images: bool,
) -> List[str]:
    """Plain-language lines for one tool record (structure dump). Image
    references are attached in reading order exactly like the atomic dump."""
    body = (
        _attach_oracle_dump_images(entry, images, first_image_index)
        if attach_images
        else _strip_oracle_dump_fields(entry)
    )
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    items = body.get("items") if isinstance(body.get("items"), dict) else {}
    lines: List[str] = []

    def _img(ref: Any) -> str:
        return f" in the attached image #{str(ref).rsplit('#', 1)[-1]}" if ref else ""

    if name == "asr":
        transcript = str((data or {}).get("transcript") or "").strip()
        if transcript:
            lines.append(f'The speaker says: "{transcript}"')
    elif name == "people_detection":
        people = [p for p in (data.get("people") or []) if isinstance(p, dict)]
        ref = body.get("people_image")
        if not people:
            lines.append("No person is visible in the scene.")
        else:
            count = _COUNT_WORDS.get(len(people), str(len(people)))
            who = ", ".join(
                f"{p.get('people_label') or 'P?'} at box {_box_text(p.get('bbox_xyxy'))}"
                for p in people
            )
            noun = "person is" if len(people) == 1 else "people are"
            lines.append(
                f"{count} {noun} visible: {who}. Each person's box is drawn with "
                f"its P-badge{_img(ref)}." if ref else f"{count} {noun} visible: {who}."
            )
    elif name == "estimate_doa":
        ref = body.get("image")
        for sound in data.get("sounds") or []:
            if not isinstance(sound, dict):
                continue
            kind = str(sound.get("sound") or "")
            subject = (
                "The speech (the speaker's voice)"
                if kind.lower() == "speech"
                else f'A sound described as "{kind}"'
            )
            if sound.get("bbox_xyxy") is not None:
                where = f"from around box {_box_text(sound.get('bbox_xyxy'))}"
                label = sound.get("sound_label")
                tail = f" - labeled {label}{_img(ref)}" if label and ref else (f" - labeled {label}" if label else "")
                if sound.get("in_frame") is False:
                    tail += " (outside the camera view)"
                lines.append(f"{subject} is coming {where}{tail}.")
            else:
                direction = str(sound.get("direction") or "an unknown direction")
                lines.append(f"{subject} is coming from the {direction}." if not direction.startswith(("the ", "an ", "outside")) else f"{subject} is coming from {direction}.")
    elif name == "estimate_head_pos":
        for label, pose in items.items():
            if not isinstance(pose, dict):
                continue
            lines.append(
                f"{label}'s front faces {pose.get('front_toward')}; their right side "
                f"points {pose.get('their_right_toward')}; their left side points "
                f"{pose.get('their_left_toward')}."
            )
    elif name == "estimate_pointing":
        for label, hand in items.items():
            if not isinstance(hand, dict):
                continue
            ref = hand.get("image")
            where = f"at box {_box_text(hand.get('hand_bbox_xyxy'))}"
            if hand.get("in_frame") is False:
                where += " (outside the camera view)"
            shown = f"; the pointing observation is shown{_img(ref)}" if ref else ""
            lines.append(f"{label}'s pointing hand is {where}{shown}.")
        failure = body.get("failure_image")
        if not items and failure:
            lines.append(f"No pointing hand was detected; see the attached image #{str(failure).rsplit('#', 1)[-1]}.")
    elif name == "match_face":
        for label, match in items.items():
            if not isinstance(match, dict):
                continue
            scores = match.get("scores") if isinstance(match.get("scores"), dict) else {}
            # confidences only: the leading member is the reading, the rest
            # stay visible so the agent can see how close the call was
            ranked = sorted(
                ((str(u), float(v or 0.0)) for u, v in scores.items()), key=lambda kv: -kv[1]
            )
            if not ranked or ranked[0][1] <= 0.0:
                lines.append(f"{label}'s face matches no household member.")
                continue
            best, best_score = ranked[0]
            others = ranked[1:]
            if others and all(v == 0.0 for _, v in others):
                rest = "every other member scores 0.00"
            elif others:
                rest = "other members: " + ", ".join(f'"{u}" {v:.2f}' for u, v in others)
            else:
                rest = "no other member enrolled"
            lines.append(
                f'{label}\'s face matches household member "{best}" (score {best_score:.2f}; {rest}).'
            )
    elif name == "verify_speaker":
        # confidences only, so the leading candidate is the reading and the
        # runners-up are reported with their scores
        scored = sorted(
            (
                (str(u), float((v or {}).get("score", 0.0) or 0.0))
                for u, v in items.items()
                if isinstance(v, dict)
            ),
            key=lambda kv: -kv[1],
        )
        accepted = [(u, s) for u, s in scored if s > 0.0]
        if accepted:
            u, score = accepted[0]
            others = [(x, s) for x, s in scored if x != u]
            if others and all(s == 0.0 for _, s in others):
                tail = "; every other household member is rejected"
            elif others:
                tail = "; other candidates: " + ", ".join(f'"{x}" {s:.2f}' for x, s in others)
            else:
                tail = ""
            lines.append(
                f'Voice verification confirms the speech is from "{u}" (score {score:.2f}){tail}.'
            )
        else:
            lines.append("Voice verification matches the speech to no household member.")
    else:
        payload = body.get("items") if items else (data if data else body)
        lines.append(f"{name}: {json.dumps(payload, ensure_ascii=False)}")
    return lines


def _format_oracle_structure_dump(
    episode: Dict[str, Any],
    *,
    first_image_index: int,
    attach_images: bool = True,
    necessary_only: bool = False,
) -> tuple[str, List[str]]:
    """oracle_structure: the readings verbalized and curated into numbered
    sections per (case, level); [0. INSTRUCTION RECOGNITION] carries the asr
    transcript, leftovers go under [EXTRA OBSERVATIONS]. Returns
    ``(block, image_paths)``.

    ``necessary_only`` (SIMUHOME_ORACLE_DUMP=structurenecessary, 2026-09-05):
    only the readings the case actually needs -- the transcript plus the
    curated sections; no [EXTRA OBSERVATIONS]. c0 carries a plain instruction
    with no grounding cue, so it keeps the transcript alone."""
    loaded = _load_oracle_dump_record(episode)
    if loaded is None:
        return "", []
    record, case, difficulty = loaded
    tools = {
        name: entry
        for name, entry in (record.get("tools") or {}).items()
        if isinstance(entry, dict) and entry.get("status", "ready") == "ready"
    }
    if not tools:
        return "", []
    images: List[str] = []
    lines = [
        _oracle_dump_header(
            "the readings are written out below in plain language, grouped "
            "into numbered sections in a suggested reading order.",
            "Boxes are [x1, y1, x2, y2] in 0-1000 image coordinates with a "
            "top-left origin, directly comparable with get_room_devices device "
            'boxes. "Attached as image #N" refers to the N-th image attached to '
            "this message;",
        )
    ]

    def attach(name: str) -> List[str]:
        return _verbalize_oracle_tool(
            name, tools.pop(name), images, first_image_index, attach_images=attach_images
        )

    if "asr" in tools:
        for text in attach("asr"):
            lines.append(f"[0. INSTRUCTION RECOGNITION] {text}")
    number = 0
    sections = _structure_sections(case, difficulty)
    if necessary_only and str(case or "").lower() == "c0":
        sections = []
    for label, section_names in sections:
        present = [n for n in section_names if n in tools]
        if not present:
            continue
        number += 1
        lines.append(f"[{number}. {label}]")
        for n in present:
            for text in attach(n):
                lines.append(f"  - {text}")
    leftovers = [name for name in _STRUCTURE_EXTRA_ORDER if name in tools]
    leftovers += [name for name in sorted(tools) if name not in leftovers]
    if necessary_only:
        leftovers = []
    if leftovers:
        lines.append("[EXTRA OBSERVATIONS]")
        for n in leftovers:
            for text in attach(n):
                lines.append(f"  - {text}")
    return "\n".join(lines), images



# ---------------------------------------------------------------------------
# oracle_tool_call_hint arm (SIMUHOME_ORACLE_HINT=1, lane MODE=oraclecallhint, 2026-09-06):
# the oracle tool-calling surface plus a hand-written procedure hint per (case, level)
# appended to the first prompt. Uses the case and difficulty labels -- an oracle-procedure
# upper bound, not a deployable method. infeasible episodes get the easy/mid procedure.
# ---------------------------------------------------------------------------
_HINT_TAIL = " Then call get_room_devices and pick the device whose box matches, and declare it."


def _oracle_tool_call_hint(case: str, level: str) -> str:
    case = str(case or "").lower(); level = str(level or "").lower()
    hard = level == "hard"
    if case == "c0":
        body = "Call asr to transcribe the request; the device and room are named in it."
    elif case == "c1":
        body = ("Call estimate_doa to locate the speech source, call people_detection and take the person whose "
                "box overlaps that location as the speaker, then call estimate_pointing for that person to see "
                "which device they point at." if hard else
                "Call people_detection to find the person, then call estimate_pointing for that person to see "
                "which device they point at.")
    elif case == "c2":
        body = "Call estimate_doa to locate the device that is making the sound."
    elif case in ("c3a", "c3v"):
        body = ("Call estimate_doa to locate the speech source, call people_detection and take the person whose "
                "box overlaps that location as the speaker, then call estimate_head_pos for that person to "
                "resolve their left/right/front." if hard else
                "Call people_detection to find the speaker, then call estimate_head_pos for that person to "
                "resolve their left/right/front.")
    elif case == "c4":
        body = ("Call get_users to learn the household members, call people_detection to find the people, and "
                "call match_face to identify who is who; the request refers to that person's room.")
    else:
        return ""
    return "[PROCEDURE HINT] " + body + _HINT_TAIL


def _load_directmhp(episode: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Load the DirectMHP head-pose prediction record for the episode image.

    The predictions live at <episode_root>/tool/directmhp/<image_stem>.json,
    where the image itself sits in <episode_root>/ss/. Used by the predicted
    people_head_pose tool (SIMUHOME_PRED_HEAD_TOOL); returns None when absent
    so the tool degrades to "no people detected"."""
    ref = (
        episode.get("image_path")
        or (episode.get("image_paths") or [None])[0]
        or episode.get("marked_png_path")
    )
    if not ref:
        return None
    stem = os.path.splitext(os.path.basename(ref))[0]
    for suffix in ("_marked", "_foa"):
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
    episode_root = os.path.dirname(os.path.dirname(ref))
    pred_path = os.path.join(episode_root, "tool", "directmhp", f"{stem}.json")
    if not os.path.isfile(pred_path):
        return None
    try:
        with open(pred_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


def _load_ovseld(episode: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Load the OpenVocabularySELD prediction record for the episode audio.

    The predictions live at <episode_root>/tool/ovseld/<audio_stem>_foa.json
    (built from the yaw-rotation-corrected FOA clip), where the audio itself
    sits in <episode_root>/ss/. Used by the SELD-backed
    estimate_doa pair (SIMUHOME_PRED_AUDIO_TOOL); returns None when absent so
    those tools degrade to "no audio scene"."""
    ref = episode.get("audio_path") or episode.get("image_path")
    if not ref:
        return None
    stem = os.path.splitext(os.path.basename(ref))[0]
    for suffix in ("_marked", "_foa"):
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
    episode_root = os.path.dirname(os.path.dirname(ref))
    pred_path = os.path.join(episode_root, "tool", "ovseld", f"{stem}_foa.json")
    if not os.path.isfile(pred_path):
        return None
    try:
        with open(pred_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


def run_single_config(
    *,
    cfg_path: str,
    base_url: str,
    timeout: float,
    max_steps: int,
    agent_strategy: str = "react",
    main_llm: LLMProvider,
    judge_llms: List[LLMProvider],
) -> Dict[str, Any]:
    with open(cfg_path, "r", encoding="utf-8") as f:
        episode = json.load(f)
    _resolve_episode_asset_paths(episode)

    qt = episode["meta"]["query_type"]
    case = episode["meta"]["case"]
    conflict_type = episode["meta"].get("conflict_type")

    # Standalone inference can defer only the API-backed judge while retaining
    # deterministic state scoring. Existing callers keep the historical rule
    # that every ReAct episode must explicitly call finish.
    defer_llm_judge = os.getenv("SIMUHOME_DEFER_LLM_JUDGE", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    module_name = (
        _evaluator_module_for_episode(episode, qt, case) if defer_llm_judge else None
    )

    canonical_strategy = _canonical_strategy_name(agent_strategy)

    # A missing explicit finish voids the episode (-1, re-rolled on resume)
    # only where the final answer itself is scored: q1 (the judge reads it)
    # and infeasible episodes (the declared reason is the deliverable).
    # Everywhere else scoring reads the simulator state / declarations, so a
    # trajectory that used up max_steps is evaluated as it stands.
    #
    # An alternative formulation expresses the same set through the evaluator module name
    # (_requires_llm_judge: qt1.*, qt1_av.*, *.infeasible*), which is the more
    # direct statement of it -- but module_name is only resolved when
    # defer_llm_judge is on, and that env is off by default, so taking that
    # branch unconditionally would make finish mandatory for EVERY episode and
    # silently change scoring against every run measured so far. Keep the
    # qt-token rule as the defer_llm_judge=0 fallback; the two agree.
    qt_token = str(qt).split("_")[0].split("-")[0].lower()
    require_finish = qt_token in ("q1", "qt1") or _is_infeasible_episode(episode)

    agent = _build_agent(
        main_llm,
        max_steps=max_steps,
        strategy=agent_strategy,
        require_explicit_finish=(
            _requires_llm_judge(module_name or "") if defer_llm_judge else require_finish
        ),
    )
    adapter = get_strategy_adapter(canonical_strategy)

    client = SmartHomeClient(base_url=base_url, timeout=timeout)
    if not client.health():
        raise RuntimeError(
            "Server health check failed. Ensure 'python server.py' is running."
        )

    reset_resp = client.reset_simulation(episode["initial_home_config"])
    _require_ok_response(reset_resp, context="reset_simulation")
    # Oracle payload = episode meta + the scene layout (ss/layout.json, sibling of
    # the rendered image, carrying speaker/people positions and the mic pose) +
    # the spoken transcript. Read by the oracle tools: asr /
    # estimate_doa / people_detection.
    oracle_payload = dict(episode.get("meta") or {})
    scene_layout = _load_scene_layout(episode)
    if scene_layout is not None:
        oracle_payload["layout"] = scene_layout
    # DirectMHP head-pose predictions (tool/directmhp/, sibling of ss/): the
    # data source of the predicted people_head_pose tool. Harmless when the
    # pred tool is off -- nothing reads it then.
    directmhp = _load_directmhp(episode)
    if directmhp is not None:
        oracle_payload["directmhp"] = directmhp
    # OpenVocabularySELD audio predictions (tool/ovseld/, sibling of ss/): the
    # data source of the SELD-backed estimate_doa readings.
    # Harmless when the pred audio tool is off -- nothing reads it then.
    ovseld = _load_ovseld(episode)
    if ovseld is not None:
        oracle_payload["ovseld"] = ovseld
    # Spoken-question transcript, served verbatim by the asr tool.  The final
    # benchmark stores it under ``query``; older AV exports used
    # ``query_text``.  Supporting both is part of the union-schema contract.
    transcript = episode.get("query_text") or episode.get("query")
    if transcript:
        oracle_payload["query_text"] = transcript
    # Household roster (c4-style episodes): read by the get_users tool so the
    # agent can resolve "my room" / "Grandpa's room" to a room_id. The tool
    # stays hidden for episodes without one.
    # C4 enrollment media are tool artifacts, not raw episode observations.
    # Prefer the self-contained tool-cache roster; retain the embedded roster
    # as a compatibility fallback for older datasets.
    users = _load_user_assets(episode)
    if users is None:
        users = (episode.get("initial_home_config") or {}).get("users")
    if users:
        oracle_payload["users"] = users
    # Numbered get_room_devices observation from the episode's core tool cache.
    # The labels go into the oracle so get_room_devices can list devices in the
    # image's left->right badge order and tag each with its device_label.
    reference_image_path = None
    reference_labels = None
    reference_assets = _load_reference_assets(episode)
    if reference_assets is not None:
        reference_image_path, reference_labels = reference_assets
        oracle_payload["reference_labels"] = reference_labels
    pointing_cache = _load_cached_tool_json(
        episode, tier="oracle", filename="pointing_labels.json"
    )
    if pointing_cache is not None:
        pointing_cache_path = _load_cached_tool_image(
            episode, tier="oracle", filename="pointing_labels.json"
        )
        cache_dir = Path(pointing_cache_path).parent if pointing_cache_path else None
        for candidate in pointing_cache.get("candidates") or []:
            image_value = candidate.get("image_path")
            if image_value and cache_dir is not None and not os.path.isabs(str(image_value)):
                candidate["image_path"] = str(cache_dir / str(image_value))
        failure_image = pointing_cache.get("failure_image_path")
        if failure_image and cache_dir is not None and not os.path.isabs(str(failure_image)):
            pointing_cache["failure_image_path"] = str(cache_dir / str(failure_image))
        oracle_payload["pointing_cache"] = pointing_cache

    current_tool_config = get_tool_config()
    set_tool_config(
        ToolConfig(
            base_url=base_url,
            timeout=int(timeout),
            db=current_tool_config.db,
            oracle=oracle_payload,
        )
    )

    # Marked-image hint: when the episode carries a marked room image, the
    # get_room_devices tool also shows that image + the marker->device mapping.
    # Defaults on whenever a marked image is present; set "marked_hint": false in
    # the episode to fall back to the plain (image-free) behavior.
    marked_image_path = episode.get("marked_png_path")
    marked_hint = bool(episode.get("marked_hint", bool(marked_image_path)))
    # SIMUHOME_DEVICE_BBOX makes get_room_devices report each device's box in the
    # image instead. The two ways of pointing at a device are alternatives, not
    # layers: leaving the markers on would let the agent read the answer off the
    # picture and never exercise the box matching this condition is testing.
    if _device_bbox_enabled():
        marked_image_path = None
        marked_hint = False

    # Oracle-tier runs replace raw perception with tools: drop the audio (and
    # optionally the image) from the model input so the agent must ground the
    # device via the oracle tools (asr / estimate_doa / ...) instead of hearing it.
    suppress_audio = os.getenv("SIMUHOME_SUPPRESS_AUDIO", "").lower() in ("1", "true", "yes")
    suppress_image = os.getenv("SIMUHOME_SUPPRESS_IMAGE", "").lower() in ("1", "true", "yes")
    # 09-08 input-ablation arms: SIMUHOME_ABLATE_INPUT=audio|image is an alias the lane preamble does not
    # strip (run_ga_q3_lane.sh unsets SIMUHOME_SUPPRESS_* for every lane), so drivers can request the
    # ablation without editing the lane. "image" drops image/video/reference images; "audio" drops the wav
    # and appends the spoken request's transcript as text (the request itself must stay knowable).
    # 09-18 "text" = both: no image/video AND no audio; the spoken request is given as text (query_text),
    # i.e. the text-only lower bound of the modality ablation (transcript injected below, non-strict).
    _ablate = os.getenv("SIMUHOME_ABLATE_INPUT", "").strip().lower()
    suppress_audio = suppress_audio or _ablate in ("audio", "text")
    suppress_image = suppress_image or _ablate in ("image", "visual", "video", "text")
    audio_path = None if suppress_audio else episode.get("audio_path")
    # 11-07 speech-only audio arm: SIMUHOME_AUDIO_SOURCE=tts swaps the rendered scene wav (speech mixed
    # with device sounds, room acoustics, spatialization) for the clean MOSS-TTSD utterance that the
    # scene was rendered from -- <episode dir>/moss_ttsd/<same stem>.wav (24 kHz mono, 1360/1360 present
    # on benchmark_final). Combined with SIMUHOME_ABLATE_INPUT=image this isolates "what the person said"
    # from every other audio-visual cue. Synthetic only: real-world episodes have no TTS source.
    _audio_source = os.getenv("SIMUHOME_AUDIO_SOURCE", "").strip().lower()
    if audio_path and _audio_source == "tts":
        _ap = Path(audio_path)
        _tts = _ap.parent.parent / "moss_ttsd" / _ap.name
        if not _tts.is_file():
            raise RuntimeError(f"SIMUHOME_AUDIO_SOURCE=tts: no TTS source for {audio_path} (expected {_tts})")
        audio_path = str(_tts)
        print(f"[audio-source] tts: {audio_path}", file=sys.stderr, flush=True)
    image_path = None if suppress_image else episode.get("image_path")
    if suppress_image:  # legacy marked room image (used when SIMUHOME_DEVICE_BBOX=0) is an image too
        marked_image_path = None
        marked_hint = False
        # 11-07: the reference render's labels (D-badges, bbox_xyxy, in_frame, image left-to-right
        # order) are image-derived evidence; without the image they must not reach get_room_devices.
        # The tool also gates on the same env vars (tools._image_input_suppressed); this keeps the
        # oracle payload honest for anything else that reads it.
        oracle_payload.pop("reference_labels", None)
        reference_labels = None
    # Real-world episodes (meta.real_world): the scene is a video clip; the
    # episode wav still rides along as input_audio because the served models
    # do not decode the mp4's audio track (react_agent attaches audio first,
    # then the video).
    video_path = None if suppress_image else episode.get("video_path")
    # audio ablation on real-world: the mp4 carries the audio track, so swap in the silent copy
    # (benchmark_real_world_silent/, made with `ffmpeg -an -c:v copy` on 2026-09-08) when it exists.
    if video_path and _ablate == "audio":
        _silent = str(video_path).replace("benchmark_real_world_final", "benchmark_real_world_silent")
        if _silent != video_path and os.path.isfile(_silent):
            video_path = _silent
    # The real-world mp4 carries the episode audio INSIDE the clip (AAC stereo,
    # same duration as the standalone wav -- checked across all 272 episodes).
    # gemma4 via vLLM does not decode that track, so the wav is attached
    # separately by default; a model that DOES decode it (gemini via
    # OpenRouter: measured audio_tokens>0 and a verbatim transcript from the
    # clip alone) sets SIMUHOME_VIDEO_HAS_AUDIO=1 and takes the speech from the
    # video, so the same utterance is not presented to it twice.
    video_has_audio = bool(video_path) and os.getenv(
        "SIMUHOME_VIDEO_HAS_AUDIO", ""
    ).lower() in ("1", "true", "yes")
    if video_has_audio:
        audio_path = None
    image_paths = None if suppress_image else episode.get("image_paths")
    # Perception visualizations always come from the selected runtime cache;
    # benchmark/ss owns only the raw episode observations.
    doa_image_path = (
        None
        if suppress_image
        else _load_cached_tool_image(
            episode, tier="oracle", filename="doa_image.png"
        )
    )
    pointing_image_path = (
        None
        if suppress_image
        else _load_cached_tool_image(
            episode, tier="oracle", filename="pointing_image.png"
        )
    )
    # Person-conditioned caches choose their image only after the model passes
    # speaker_bbox_xyxy. Never preload the compatibility alias, which may show
    # a different person's hand when the selected person has no valid ray.
    if isinstance(pointing_cache, dict) and pointing_cache.get("candidates"):
        pointing_image_path = None
    people_image_path = (
        None
        if suppress_image
        else _load_cached_tool_image(
            episode, tier="oracle", filename="people_image.png"
        )
    )
    # Learned-prediction backend (SIMUHOME_LEARNED_AUDIO_TOOL): C2/C3 use the
    # legacy DoA-only cache, while C1/C4 use learned_tools.json for the full
    # learned perception tool set (including estimate_doa).
    if os.getenv("SIMUHOME_LEARNED_AUDIO_TOOL", "").lower() in ("1", "true", "yes"):
        ref = (
            episode.get("image_path")
            or (episode.get("image_paths") or [None])[0]
            or episode.get("marked_png_path")
            or episode.get("audio_path")
        )
        doa_image_path = None
        if ref:
            learned_tools_path = _load_cached_tool_image(
                episode, tier="learned", filename=_learned_tools_filename()
            )
            if learned_tools_path is None and pointing_ray_disabled():
                # A cache tier built before the ray-free variant existed still
                # serves; it just keeps the ray in estimate_pointing.
                learned_tools_path = _load_cached_tool_image(
                    episode, tier="learned", filename="learned_tools.json"
                )
            doa_labels_path = _load_cached_tool_image(
                episode, tier="learned", filename="doa_labels.json"
            )
            selected_cache_file = learned_tools_path or doa_labels_path
            cache_dir = (
                os.path.dirname(selected_cache_file)
                if selected_cache_file is not None
                else None
            )
            if cache_dir:
                try:
                    # learned_tools_path already resolved which variant exists.
                    with open(
                        learned_tools_path
                        or os.path.join(cache_dir, _learned_tools_filename()),
                        "r",
                        encoding="utf-8",
                    ) as f:
                        learned_tools = json.load(f)
                    # Candidate images are stored either as workspace-style
                    # paths ("av_simuhome_final/tool_cache_final/...") or as
                    # learned-root-relative paths; resolve both forms.
                    def _pointing_image_abspath(image_value: str) -> str:
                        mapped = _workspace_asset_path(image_value)
                        if mapped != image_value or os.path.isabs(mapped):
                            return mapped
                        return str(
                            _configured_tool_cache_root() / "learned" / image_value
                        )

                    pointing = (learned_tools.get("tools") or {}).get("estimate_pointing") or {}
                    for candidate in pointing.get("candidates") or []:
                        image_value = candidate.get("image_path")
                        if image_value and not os.path.isabs(str(image_value)):
                            candidate["image_path"] = _pointing_image_abspath(
                                str(image_value)
                            )
                    failure_value = pointing.get("failure_image_path")
                    if failure_value and not os.path.isabs(str(failure_value)):
                        pointing["failure_image_path"] = _pointing_image_abspath(
                            str(failure_value)
                        )
                    oracle_payload["learned_tools"] = learned_tools
                    pointing_image_path = None
                except (OSError, json.JSONDecodeError, AttributeError):
                    pass
                try:
                    with open(os.path.join(cache_dir, "doa_labels.json"), "r", encoding="utf-8") as f:
                        oracle_payload["learned_sounds"] = json.load(f)
                except (OSError, json.JSONDecodeError):
                    pass
                # DirectMHP people predictions (c2/c3 caches): without this a
                # learned run's people_detection would fall through to the
                # layout ground truth -- a GT leak. Missing file => tool
                # reports no people, never the oracle answer.
                try:
                    with open(os.path.join(cache_dir, "people_labels.json"), "r", encoding="utf-8") as f:
                        oracle_payload["learned_people"] = json.load(f)
                except (OSError, json.JSONDecodeError):
                    pass
                # Region-form estimate_doa records (direction words, no
                # boxes) must not ship the bbox-drawn doa_image -- the words
                # and the drawing would contradict each other.
                _rec_sounds = (
                    ((oracle_payload.get("learned_tools") or {}).get("tools") or {})
                    .get("estimate_doa", {})
                    .get("data", {})
                    .get("sounds")
                )
                _region_doa = isinstance(_rec_sounds, list) and any(
                    isinstance(s, dict) and "direction" in s for s in _rec_sounds
                )
                image_path_learned = os.path.join(cache_dir, "doa_image.png")
                if (
                    not suppress_image
                    and not _region_doa
                    and os.path.isfile(image_path_learned)
                ):
                    doa_image_path = image_path_learned
                people_image_learned = os.path.join(cache_dir, "people_image.png")
                if not suppress_image and os.path.isfile(people_image_learned):
                    people_image_path = people_image_learned

    # EPM request resolution (SIMUHOME_PROCEDURES) reads the PREDICTED asr
    # transcript from oracle_payload["learned_tools"]. On a vanilla tool
    # surface (SIMUHOME_LEARNED_AUDIO_TOOL unset, e.g. the real-world EPM
    # arm) the block above never runs, so load the learned record purely as
    # payload here -- no tool serving, no image channels, and NO ground-truth
    # fallback (design decision 2026-08-27: predicted transcript only).
    if "learned_tools" not in oracle_payload and os.getenv(
        "SIMUHOME_PROCEDURES", ""
    ).strip():
        _lt_path = _load_cached_tool_image(
            episode, tier="learned", filename=_learned_tools_filename()
        ) or _load_cached_tool_image(
            episode, tier="learned", filename="learned_tools.json"
        )
        if _lt_path:
            try:
                oracle_payload["learned_tools"] = json.loads(
                    Path(_lt_path).read_text(encoding="utf-8")
                )
            except (OSError, json.JSONDecodeError):
                pass

    # Reference image -> get_room_devices observation, via the marked-image
    # channel. Unlike the legacy *_marked.png (target/untarget highlighted,
    # hence withheld under bbox mode above), the reference render carries no
    # target information — every device gets the same box + number — so it
    # composes with bbox mode instead of leaking the answer.
    device_markers = episode.get("device_markers")
    if reference_image_path is not None and not suppress_image:
        marked_image_path = reference_image_path
        marked_hint = True
        def _label_num(info: Dict[str, Any]) -> float:
            text = str(info.get("device_label") or "")
            return int(text[1:]) if text[1:].isdigit() else float("inf")

        device_markers = [
            {"label": info.get("device_label"), "device_id": did}
            for did, info in sorted(
                (reference_labels or {}).items(), key=lambda kv: _label_num(kv[1])
            )
            if isinstance(info, dict) and info.get("device_label")
        ]

    # The AV audio carries BOTH the acoustic scene (for grounding) AND the
    # spoken question (the actual task). When audio is suppressed the question
    # would be lost, so fall back to its transcript (query_text) -- what ASR
    # would yield -- and let the oracle tools cover the acoustic scene.
    effective_query = episode["query"]
    if video_path:
        if video_has_audio:
            effective_query += (
                "\n\nNote: the room scene is provided as a short VIDEO clip "
                "(attached) rather than a still image. The clip's own AUDIO "
                "TRACK carries both the sounds in the room and the person's "
                "spoken request -- listen to the video itself; there is no "
                "separate audio file."
            )
        else:
            effective_query += (
                "\n\nNote: the room scene is provided as a short VIDEO clip "
                "(attached) rather than a still image; the audio recording is "
                "attached separately and carries the person's spoken request."
            )
        # The long episode prompt drowns the audio next to the video: gemma
        # answers a task invented from the visuals while transcribing the
        # same wav perfectly in a short prompt. Forcing a verbatim
        # transcription first re-anchors the request
        # (SIMUHOME_RW_TRANSCRIBE_FIRST=1).
        if os.getenv("SIMUHOME_RW_TRANSCRIBE_FIRST", "").lower() in ("1", "true", "yes"):
            effective_query += (
                "\n\nBEFORE ANYTHING ELSE: transcribe the person's spoken "
                "request from the attached video clip's own audio track "
                "word for word, "
                if video_has_audio
                else "request from the attached audio recording word for word, "
                "exactly as spoken, in your first thought. Everything you do "
                "afterwards must serve THAT transcribed request -- do not "
                "invent a different task from the video."
            )
    # Legacy SIMUHOME_SUPPRESS_AUDIO keeps the request knowable by appending the transcript; the 09-08
    # modality-ablation arm (SIMUHOME_ABLATE_INPUT=audio) must NOT -- the spoken request is simply gone.
    _ablate_audio_strict = os.getenv("SIMUHOME_ABLATE_INPUT", "").strip().lower() == "audio"
    if suppress_audio and episode.get("query_text") and not _ablate_audio_strict:
        effective_query = (
            f"{episode['query']}\n\n"
            f"The person's spoken question (transcript): {episode['query_text']}"
        )
    if _ablate in ("image", "visual", "video"):
        # no-image arm (11-07): say so explicitly, the base prompt still talks about an image
        if _audio_source == "tts":
            effective_query += (
                "\n\nNote: in this run NO image or video is attached. The attached audio contains ONLY the "
                "person's spoken request -- no other sounds from the room are included. "
                "Ground the device from what they say and the smart-home tools."
            )
        else:
            effective_query += (
                "\n\nNote: in this run NO image or video is attached; only the audio recording is. "
                "Ground the device from what you hear and the smart-home tools."
            )
    if _ablate == "text":
        # text-only arm: say so explicitly, the base prompt still talks about an image and a recording
        effective_query += (
            "\n\nNote: in this run NO image, video, or audio is attached; "
            + ("the transcript above is the only description of the person's request. " if episode.get("query_text") else "")
            + "Ground the device from the request text and the smart-home tools."
        )


    # Ground-then-act (the DEFAULT protocol; SIMUHOME_GROUND_DECLARE=0 turns it
    # off): the agent must first declare the exact device_id it grounded (via
    # declare_target_device, or "none") and only then act on the request.
    # Grounding accuracy is scored post-hoc from the declared id, independent
    # of goal success.
    ground_declare = os.getenv("SIMUHOME_GROUND_DECLARE", "1").lower() not in ("0", "false", "no")
    if ground_declare:
        effective_query += (
            "\n\nWork in two explicit steps.\n"
            "STEP 1 - GROUNDING: first work out exactly which device the person "
            "is referring to. "
            + ("You may read device states to decide. " if _ablate == "text"
               else "You may listen to the request and read device states to decide. " if _ablate in ("image", "visual", "video") and _audio_source == "tts"
               else "You may listen and read device states to decide. " if _ablate in ("image", "visual", "video")
               else "You may look, listen and read device states to decide. ")
            + "Keep in mind that the "
            "person may be mistaken: it is possible that NO device actually "
            "matches what they describe. A device that is audibly or visibly "
            "doing something DIFFERENT from what the person described is not "
            "the requested device. Then declare your decision by calling the "
            "declare_target_device tool with that device's exact device_id "
            '(e.g. "living_room_tv_1"), or with "none" if you concluded that '
            "no device matches the description. Declare exactly once, before "
            "acting on the request.\n"
            "STEP 2 - EXECUTION: after declaring, carry out the person's request "
            'on the declared device. If you declared "none", do not change the '
            "state of any device; instead state clearly in your final answer "
            "that no device in that room matches the request."
        )

    # SIMUHOME_ORACLE_DUMP=atomic|structure (oracle_atomic / oracle_structure
    # arms): the cached oracle readings go into the prompt upfront -- atomic
    # shuffles the FULL record per episode as JSON lines, structure verbalizes
    # it into curated numbered sections per (case, level) -- and the record's
    # visualizations are attached as real images right after the scene
    # image(s). The per-tool image channels are cleared so nothing
    # double-attaches at tool-call time. Combine with
    # SIMUHOME_DISABLE_ORACLE_TOOLS=1 so the same readings are not also
    # reachable as tools. SIMUHOME_ORACLE_DUMP_RECORD=oracle_doa.json serves
    # the box-form estimate_doa + doa_image (the *doa lane modes).
    oracle_dump_mode = os.getenv("SIMUHOME_ORACLE_DUMP", "").strip().lower()
    if oracle_dump_mode in ("atomic", "structure", "structurenecessary", "doaonly"):
        scene_images = (
            list(image_paths)
            if image_paths
            else ([image_path] if image_path else [])
        )
        dump_builder = {
            "atomic": _format_oracle_atomic_dump,
            "doaonly": _format_oracle_doa_only_dump,
            "structure": _format_oracle_structure_dump,
            "structurenecessary": functools.partial(
                _format_oracle_structure_dump, necessary_only=True
            ),
        }[oracle_dump_mode]
        dump_block, dump_images = dump_builder(
            episode,
            first_image_index=len(scene_images) + 1,
            attach_images=not suppress_image,
        )
        if dump_block:
            effective_query += "\n\n" + dump_block
        if dump_images:
            image_paths = scene_images + dump_images
            image_path = None
        doa_image_path = None
        if oracle_dump_mode != "doaonly":
            # doaonly injects only the DoA reading; the other perception
            # tools stay callable, so their image channels must survive.
            pointing_image_path = None
            people_image_path = None

    if os.getenv("SIMUHOME_ORACLE_HINT", "").strip().lower() in ("1", "true", "yes"):
        # level from the benchmark path .../<case>/<qt>/<level>/<room>/episodes_av/<file>.json
        _parts = os.path.normpath(cfg_path).split(os.sep)
        _level = _parts[-4] if len(_parts) >= 4 else ""
        _hint = _oracle_tool_call_hint(case, _level)
        if _hint:
            effective_query += "\n\n" + _hint

    ctx_kwargs: Dict[str, Any] = dict(
        user_location=episode.get("user_location"),
        current_time=episode["initial_home_config"].get("base_time"),
        image_path=image_path,
        image_paths=image_paths,
        audio_path=audio_path,
        video_path=video_path,
        marked_image_path=marked_image_path,
        device_markers=device_markers,
        marked_hint=marked_hint,
        doa_image_path=doa_image_path,
        pointing_image_path=pointing_image_path,
        people_image_path=people_image_path,
    )

    started_at = time.perf_counter()
    artifacts = adapter.run(
        agent,
        EpisodeContext(query=effective_query, **ctx_kwargs),
    )
    ended_at = time.perf_counter()
    duration_sec = float(ended_at - started_at)

    tools_invoked = _serialize_tool_calls(artifacts.agent_result.tool_calls)

    time.sleep(0.5)
    final_home_state_resp = client.get_home_state()
    final_home_state = _require_ok_response(
        final_home_state_resp, context="get_home_state"
    )

    payload_for_eval: Dict[str, Any] = {
        "episode": episode,
        "final_home_state": final_home_state,
        "client": client,
        "tools_invoked": tools_invoked,
    }
    payload_for_eval = _merge_evaluation_payload(
        payload_for_eval, artifacts.evaluation_payload
    )

    skip_judge = os.getenv("SIMUHOME_SKIP_JUDGE", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    if skip_judge or (
        defer_llm_judge and _requires_llm_judge(module_name or "")
    ):
        evaluation_result = {
            "score": None,
            "judge": [],
            "judge_skipped": True,
            "inference_complete": True,
            "detail": "Inference completed; external evaluation is pending.",
        }
    else:
        if module_name is None:
            module_name = _evaluator_module_for_episode(episode, qt, case)
        try:
            evaluator_module = importlib.import_module(module_name)
        except ModuleNotFoundError as e:
            raise RuntimeError(f"Evaluator module not found: {module_name}") from e

        if not hasattr(evaluator_module, "evaluate"):
            raise RuntimeError(
                f"Evaluator module '{module_name}' must expose function "
                "'evaluate(payload: dict, judge_llms: List[LLMProvider]) -> dict'"
            )

        try:
            evaluation_result = evaluator_module.evaluate(payload_for_eval, judge_llms)
        except Exception as exc:  # noqa: BLE001
            # An evaluator crash (e.g. a goal shape this evaluator does not
            # understand) must not discard the finished agent run: keep the record
            # with steps/tools_invoked so grounding stays scorable post-hoc, and
            # mark only the score as an evaluation failure.
            evaluation_result = {
                "score": -1,
                "error_type": "Evaluation Runtime Error",
                "error_category": "infra",
                "attempted": False,
                "required_actions": [],
                "judge": [],
                "detail": f"{type(exc).__name__}: {exc}",
            }
    out: Dict[str, Any] = {}
    # real-world episodes carry no meta.seed (their id is session/seg based)
    out["seed"] = episode["meta"].get("seed")
    out["query_type"] = qt
    out["case"] = case
    if conflict_type:
        out["conflict_type"] = conflict_type
    out["model"] = str(getattr(main_llm, "model", ""))
    out["strategy"] = canonical_strategy
    out["config_path"] = cfg_path
    out["query"] = episode["query"]
    out["duration"] = duration_sec
    # 11-07 provenance: the media the model actually received after ablation suppression/swaps,
    # so no-image / speech-only arms can be verified from the record itself.
    out["input_media"] = {
        "audio": audio_path, "image": image_path, "video": video_path, "image_paths": image_paths,
        "marked_image": marked_image_path, "ablate_input": _ablate or None, "audio_source": _audio_source or None,
    }
    out["evaluation_result"] = evaluation_result
    out["tools_invoked"] = tools_invoked
    out.update(artifacts.storage_payload)

    steps = artifacts.evaluation_payload.get("steps")
    if not isinstance(steps, list):
        raise RuntimeError("evaluation payload must include steps list")
    out["steps"] = steps
    # Agent event log (thoughts, observations, procedure/state-hint records):
    # needed offline for hint compliance and the executed-transition credit of
    # the state policy (SIMUHOME_STATE_POLICY). Skipped when empty.
    try:
        _events = list(getattr(artifacts.agent_result, "events", None) or [])
    except Exception:
        _events = []
    if _events:
        out["agent_events"] = _events

    trace_type = artifacts.evaluation_payload.get("trace_type")
    if not isinstance(trace_type, str) or not trace_type:
        raise RuntimeError("evaluation payload must include trace_type string")
    out["trace_type"] = trace_type

    return out
