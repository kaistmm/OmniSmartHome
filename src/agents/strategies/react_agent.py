from __future__ import annotations

import base64
import ast
import json
import mimetypes
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from src.agents.providers.base import (
    EmptyLLMResponseError,
    LLMRetryExhaustedError,
    NonRetryableLLMError,
)
from src.agents.strategies.base import (
    AgentResult,
    AgentExecutionError,
    AgentStep,
    AgentStrategy,
    ToolInvocation,
)
from src.agents.tools import (
    _ground_declare_enabled,
    TOOL_REGISTRY,
    consume_tool_artifact,
    render_context_validation_guidance,
    render_tool_markdown_table,
    run_tool,
)
from src.agents.types import ChatMessage
from prompts.agents.react import SYSTEM_PROMPT, USER_PROMPT

# Declare-time procedure note (SIMUHOME_PROCEDURES); attached to the declare
# observation.
PROCEDURE_NOTE_PREFIX = "[PROCEDURES]"
# Input-modality pseudo request predicate of the procedure store (trainer:
# scripts/memory/synthesize_procedures.SPOKEN_PRED = experience row
# request_source not in (query, user_query_marker)); at test it is the SAME
# resolver's source: procedure_memory.request_text(...) != "query" (AV preamble
# query, utterance from the transcript). Resolved ONCE per episode by
# _init_procedures (it never changes within an episode) and stripped from the
# triggers before ProcedureMemory evaluates the real request predicates.
PROCEDURE_SPOKEN_PRED = "spoken_request"
# Neutral clause appended to a follow-procedure note issued right after a
# "none" declaration (SIMUHOME_PROCEDURES_NOTE_ON_NONE=neutral, default; skip =
# no note after a none declaration; full = the plain note): a none
# declaration can never satisfy a procedure whose last step declares a listed
# device, so on infeasible episodes the plain note would nudge the agent to
# pick a device (train: correct none declarations are all non-conforming).
PROCEDURE_NONE_CLAUSE = (
    "You declared none: if no listed device matches the request, keeping none is "
    "correct; re-declare only if completing the unmet steps reveals a device that "
    "actually matches the request."
)


@dataclass(slots=True)
class ReActConfig:
    max_steps: int = 20
    observation_prefix: str = "observation:"
    trace_fn: Optional[Callable[[str, str], None]] = None
    show_assistant_raw: bool = False
    strict_mode: bool = True
    max_consecutive_failures: int = 3
    require_explicit_finish: bool = True
    max_workflow_polls: int = 8
    workflow_poll_base_delay_seconds: float = 1.0
    workflow_poll_max_delay_seconds: float = 8.0


def _audio_data_uri() -> bool:
    """Whether input_audio.data must carry a `data:` URI rather than raw base64.

    The two serving paths disagree and each rejects the other's form:
    DashScope (qwen omni) 400s on bare base64 -- "The provided URL does not
    appear to be valid" -- while OpenRouter/Gemini 400s on the data: URI
    ("Invalid value at contents[0].parts[N].inline_data"). Raw base64 stays the
    default so the gemini arms are untouched; DashScope lanes set
    SIMUHOME_AUDIO_DATA_URI=1.
    """
    return os.getenv("SIMUHOME_AUDIO_DATA_URI", "").lower() in ("1", "true", "yes")


def _audio_payload(audio_b64: str, audio_format: str) -> str:
    if not _audio_data_uri():
        return audio_b64
    mime = "audio/mpeg" if audio_format == "mp3" else f"audio/{audio_format or 'wav'}"
    return f"data:{mime};base64,{audio_b64}"


def _audio_variant_path(audio_path: Optional[str]) -> Optional[str]:
    """Which file rides as the episode's input_audio part.

    Default: the episode's own audio_path (binaural ss/<stem>.wav). A spatial-audio
    baseline that ingests first-order ambisonics (Spatial-Omni, 2026-09-20) sets
    SIMUHOME_AUDIO_VARIANT_SUFFIX=_foa_cam16k and gets the sibling
    ss/<stem>_foa_cam16k.wav instead (camera-frame 16 kHz FOA, written by
    script/make_spatial_omni_foa.py). Only the attachment changes: episode["audio_path"]
    stays as is, so tool-cache / layout lookups keyed on it are untouched. A missing
    variant file fails the episode loudly rather than silently sending the binaural wav.
    """
    suffix = os.getenv("SIMUHOME_AUDIO_VARIANT_SUFFIX", "").strip()
    if not suffix or not audio_path:
        return audio_path
    path = Path(audio_path)
    variant = path.with_name(f"{path.stem}{suffix}{path.suffix}")
    probe = variant if variant.is_absolute() else Path.cwd() / variant
    if not probe.is_file():
        raise AgentExecutionError(
            f"Episode failed: audio variant file not found: {probe} "
            f"(SIMUHOME_AUDIO_VARIANT_SUFFIX={suffix})"
        )
    return str(variant)


def _audio_input_suppressed() -> bool:
    """True when no input_audio part may be sent to the model
    (SIMUHOME_SUPPRESS_AUDIO; used for audio-less served models), or when the
    modality-ablation alias SIMUHOME_ABLATE_INPUT=audio|text is set (09-18: the
    lane unsets SIMUHOME_SUPPRESS_* so the alias is the only signal here)."""
    if os.getenv("SIMUHOME_SUPPRESS_AUDIO", "").lower() in ("1", "true", "yes"):
        return True
    return os.getenv("SIMUHOME_ABLATE_INPUT", "").strip().lower() in ("audio", "text")


def _user_media_suppressed() -> bool:
    """11-07: drop the get_users enrolled face/voice attachments entirely (SIMUHOME_SUPPRESS_USER_MEDIA=1,
    or implied by the speech-only arm SIMUHOME_AUDIO_SOURCE=tts). Mirrors tools._user_media_suppressed."""
    if os.getenv("SIMUHOME_SUPPRESS_USER_MEDIA", "").lower() in ("1", "true", "yes"):
        return True
    return os.getenv("SIMUHOME_AUDIO_SOURCE", "").strip().lower() == "tts"


def _image_input_suppressed() -> bool:
    """True when no image_url part may be sent to the model beyond what the
    runner already dropped (SIMUHOME_SUPPRESS_IMAGE or SIMUHOME_ABLATE_INPUT=
    image|visual|video|text); gates the get_users reference faces (09-18)."""
    if os.getenv("SIMUHOME_SUPPRESS_IMAGE", "").lower() in ("1", "true", "yes"):
        return True
    return os.getenv("SIMUHOME_ABLATE_INPUT", "").strip().lower() in ("image", "visual", "video", "text")


def _coerce_action_input(raw: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """`action_input` arrives as a STRING holding JSON (the react schema types it
    that way). Nested payloads -- schedule_workflow's {start_time, steps:[{tool,
    args:{...}}]} is the only one in the benchmark -- must therefore be emitted as
    escaped JSON inside a JSON string, which is where the model's escaping slips:
    single quotes, Python literals, a stray code fence, or one more level of
    encoding. A slip used to kill the turn outright, and three in a row killed the
    episode -- a loss that fell almost entirely on q4, the only query type that
    calls schedule_workflow. Repair the cheap, unambiguous cases; report the rest.

    Returns (payload, None) or (None, reason).
    """
    text = (raw or "").strip()
    if not text:
        return {}, None
    if text.startswith("```"):
        parts = text.split("```", 2)
        text = (parts[1].lstrip("json").strip() or (parts[2].strip() if len(parts) > 2 else "")) if len(parts) >= 2 else text
        text = text.strip()
    for _ in range(3):                     # tolerate double/triple encoding
        try:
            value = json.loads(text)
        except json.JSONDecodeError:
            break
        if isinstance(value, dict):
            return value, None
        if isinstance(value, str):         # the string held another JSON string
            text = value.strip()
            continue
        return None, f"action_input decoded to {type(value).__name__}, expected an object"
    try:                                   # single quotes / True / False / None
        value = ast.literal_eval(text)
    except (ValueError, SyntaxError):
        value = None
    if isinstance(value, dict):
        return value, None
    return None, "action_input string is not valid JSON"


class ReActAgent(AgentStrategy):
    """
    ReAct loop that expects JSON structured output on every turn:
    {"thought": str, "action": str, "action_input": "JSON string"}
    The loop terminates when action == "finish".
    """

    def __init__(
        self,
        llm: Any,
        *,
        max_steps: Optional[int] = None,
        config: Optional[ReActConfig] = None,
    ):
        self.llm = llm
        self.config = config or ReActConfig()
        if max_steps is not None:
            self.config.max_steps = max_steps
        self._events: List[Dict[str, Any]] = []
        self._consecutive_failures = 0
        self._last_parse_error: Optional[str] = None
        self._workflow_poll_counts: Dict[str, int] = {}

    # Prompt builders
    def _get_react_schema(self) -> dict[str, Any]:
        return {
            "type": "json_schema",
            "json_schema": {
                "name": "react_response",
                "strict": True,
                "schema": {
                    "type": "object",
                    "properties": {
                        "thought": {"type": "string"},
                        "action": {"type": "string"},
                        "action_input": {
                            "type": "string",
                            "default": "{}",
                        },
                    },
                    "required": ["thought", "action", "action_input"],
                    "additionalProperties": False,
                },
            },
        }

    def _format_action_input(self, payload: Optional[Dict[str, Any]] = None) -> str:
        return json.dumps(payload or {}, ensure_ascii=False)

    def _format_one_shot_step(
        self, thought: str, action: str, action_input: Optional[Dict[str, Any]] = None
    ) -> str:
        return json.dumps(
            {
                "thought": thought,
                "action": action,
                "action_input": self._format_action_input(action_input),
            },
            ensure_ascii=False,
        )

    def _build_one_shot_prompt(self) -> List[ChatMessage]:
        turns = [
            {
                "role": "user",
                "content": "In following turns, I’ll show you how to solve a task in the smart home environment.\n [TASK]\n User Query: Set kitchen freezer 2 to -19.0°C in 13 minutes from now, and then turn on the dimmable light 1 in the bathroom.",
            },
            {
                "role": "assistant",
                "content": self._format_one_shot_step(
                    "The user wants to schedule two actions: Set kitchen freezer 2 and turn on the dimmable light 1 in the bathroom. First action is dependent on time. First, get the current time so I can compute the schedule time 13 minutes from now.",
                    "get_current_time",
                ),
            },
            {
                "role": "user",
                "content": '{"status": {"code": 200, "message": "OK"}, "data": {"now": "YYYY-MM-DD 09:05:06"}, "error": null}',
            },
            {
                "role": "assistant",
                "content": self._format_one_shot_step(
                    "Next, I need to find the device ID for 'freezer 2' in the 'kitchen', and 'dimmable light 1' in the 'bathroom'. I'll start by getting the list of rooms.",
                    "get_rooms",
                ),
            },
            {
                "role": "user",
                "content": '{"status": {"code": 200, "message": "OK"}, "data": {"rooms": [{"room_id": "bathroom", "display_name": "Bathroom"}, {"room_id": "kitchen", "display_name": "Kitchen"}, {"room_id": "living_room", "display_name": "Living Room"}, {"room_id": "utility_room", "display_name": "Utility Room"}]}, "error": null}',
            },
            {
                "role": "assistant",
                "content": self._format_one_shot_step(
                    "I have the list of rooms. Now I need to find the devices associated with each action. I will first get the devices in the 'kitchen' to find 'freezer 2'.",
                    "get_room_devices",
                    {"room_id": "kitchen"},
                ),
            },
            {
                "role": "user",
                "content": '{"status": {"code": 200, "message": "OK"}, "data": {"kitchen_on_off_light_1": {"device_type": "on_off_light"}, "kitchen_heat_pump_1": {"device_type": "heat_pump"}, "kitchen_freezer_2": {"device_type": "freezer"}, "kitchen_fan_1": {"device_type": "fan"}}, "error": null}',
            },
            {
                "role": "assistant",
                "content": self._format_one_shot_step(
                    "I have successfully retrieved the devices in the kitchen. The freezer is identified as `kitchen_freezer_2`. Now, I need to determine the relevant cluster and attribute for temperature control. I will use `get_device_structure` to explore the device's structure.",
                    "get_device_structure",
                    {"device_id": "kitchen_freezer_2"},
                ),
            },
            {
                "role": "user",
                "content": '{"status": {"code": 200, "message": "OK"}, "data": {"device_id": "kitchen_freezer_2", "device_type": "freezer", "endpoints": {"0": {"clusters": {"BasicInformation": {"cluster_id": "BasicInformation", "attributes": {"VendorName": {"value": "LG Electronics", "type": "str", "readonly": true}, "VendorID": {"value": 1, "type": "int", "readonly": true}, "ProductName": {"value": "Freezer", "type": "str", "readonly": true}, "ProductID": {"value": 2, "type": "int", "readonly": true}}, "commands": []}}}}}, "error": null}',
            },
            {
                "role": "assistant",
                "content": self._format_one_shot_step(
                    "The current time is YYYY-MM-DD 09:05:06. The user wants to set the temperature of kitchen freezer 2 to -19.0°C at 09:18:06 (13 minutes from now). I will create a workflow to schedule this temperature change using `schedule_tool_call`.",
                    "schedule_tool_call",
                    {
                        "start_time": "YYYY-MM-DD 09:18:06",
                        "tool_call": [
                            {
                                "tool": "write_attribute",
                                "args": {
                                    "device_id": "kitchen_freezer_2",
                                    "endpoint_id": 1,
                                    "cluster_id": "TemperatureControl",
                                    "attribute_id": "TemperatureSetpoint",
                                    "value": -1900,
                                },
                            }
                        ],
                    },
                ),
            },
            {
                "role": "user",
                "content": '{"status": {"code": 200, "message": "OK"}, "data": {"workflow_id": "a54f26cd-a294-495c-a4f4-dfb860e36819"}, "error": null}',
            },
            {
                "role": "assistant",
                "content": self._format_one_shot_step(
                    "Fetch bathroom devices to verify the dimmable light device id (target: bathroom_dimmable_light_1) for confirmation.",
                    "get_room_devices",
                    {"room_id": "bathroom"},
                ),
            },
            {
                "role": "user",
                "content": '{"status": {"code": 200, "message": "OK"}, "data": {"bathroom_on_off_light_1": {"device_type": "on_off_light"}, "bathroom_fan_1": {"device_type": "heat_pump"}, "bathroom_dehumidifier_1": {"device_type": "dehumidifier"}, "bathroom_dimmable_light_2": {"device_type": "dimmable_light"}, "bathroom_humidifier_2": {"device_type": "humidifier"}}, "error": null}',
            },
            {
                "role": "assistant",
                "content": self._format_one_shot_step(
                    "From the previous step, I already checked the bathroom devices using get_room_devices. The user requested dimmable_light_1 in the bathroom, but such a device does not exist there. I will inform the user about this.",
                    "finish",
                    {
                        "answer": "I have scheduled the first request: set kitchen freezer 2 to -19.0°C in 13 minutes from now. However, for the second request, turning on dimmable_light_1 in the bathroom, that device does not exist. Please check the device again.",
                    },
                ),
            },
        ]
        return [ChatMessage(role=t["role"], content=t["content"]) for t in turns]

    # Helpers
    def _parse_structured_output(
        self, text: str
    ) -> tuple[Optional[str], Optional[Dict[str, Any]], Optional[str]]:
        def _strip_code_fence(raw: str) -> str:
            text = raw.strip()
            if text.startswith("```"):
                parts = text.split("```", 2)
                if len(parts) >= 3:
                    return parts[1].lstrip("json").strip() or parts[2].strip()
                return text.strip("`")
            return text

        def _fail(reason: str, thought: Optional[str] = None):
            # the reason is fed back to the model on the next turn (see the
            # invalid-structured-output branch of run()), not just logged
            self._last_parse_error = reason
            self._record_event("error", reason)
            return None, None, thought

        try:
            # Extract the first valid JSON object from the response
            text = _strip_code_fence(text)

            start_idx = text.find("{")
            if start_idx == -1:
                return _fail("the response contained no JSON object")

            # json's own scanner, not a brace count: it knows a brace inside a
            # string literal is not structural. The old count-braces-to-zero scan
            # threw the whole turn away whenever a thought quoted an unmatched
            # brace ("the payload must open with {"), a q4-skewed failure mode --
            # q4 is the only query type whose action_input is a nested payload,
            # so it is the only one whose thoughts discuss JSON.
            try:
                response, _end = json.JSONDecoder().raw_decode(text, start_idx)
            except json.JSONDecodeError as error:
                return _fail(f"the response is not valid JSON ({error.msg} at char {error.pos})")
            if not isinstance(response, dict):
                return _fail(f"the response decoded to {type(response).__name__}, expected an object")

            thought_text = response.get("thought", "")
            tool_name = response.get("action")
            action_input = response.get("action_input") or {}

            if isinstance(action_input, str):
                action_input, reason = _coerce_action_input(action_input)
                if reason:
                    return _fail(reason, thought_text)

            if not isinstance(action_input, dict):
                return _fail(
                    f"action_input was {type(action_input).__name__}, expected an object",
                    thought_text,
                )

            self._last_parse_error = None
            return tool_name, action_input, thought_text

        except ValueError as error:
            return _fail(f"the response could not be parsed ({error})")

    def _record_event(self, event: str, payload: str) -> None:
        self._events.append({"event": event, "payload": payload})
        if self.config.trace_fn:
            self.config.trace_fn(event, payload)

    def _register_turn_failure(self, reason: str) -> None:
        self._consecutive_failures += 1
        self._record_event(
            "consecutive_failure", f"{self._consecutive_failures}:{reason}"
        )
        if (
            self.config.strict_mode
            and self._consecutive_failures >= self.config.max_consecutive_failures
        ):
            # 09-04: keep the offending model text in the error detail so a
            # step-0 death can be diagnosed from the result record alone.
            last = ""
            try:
                last = str(getattr(self, "_last_assistant_text", "") or "")[:600]
            except Exception:
                last = ""
            raise AgentExecutionError(
                f"Episode failed: reached {self._consecutive_failures} consecutive failures ({reason})."
                + (f" last_output={last!r}" if last else "")
            )

    def _reset_consecutive_failures(self) -> None:
        self._consecutive_failures = 0

    def _enforce_workflow_polling_budget(self, action_input: Dict[str, Any]) -> None:
        workflow_id_raw = action_input.get("workflow_id")
        if isinstance(workflow_id_raw, str) and workflow_id_raw.strip():
            workflow_key = workflow_id_raw.strip()
        else:
            workflow_key = "__missing_workflow_id__"

        poll_count = self._workflow_poll_counts.get(workflow_key, 0) + 1
        self._workflow_poll_counts[workflow_key] = poll_count

        if poll_count > self.config.max_workflow_polls:
            raise AgentExecutionError(
                f"Episode failed: workflow status polling budget exceeded for '{workflow_key}'"
            )

        if poll_count > 1:
            delay = min(
                self.config.workflow_poll_base_delay_seconds * (2 ** (poll_count - 2)),
                self.config.workflow_poll_max_delay_seconds,
            )
            time.sleep(delay)
            self._record_event("workflow_poll_backoff", f"{workflow_key}:{delay:.2f}s")

    def _call_llm(self, messages: List[ChatMessage], schema: dict[str, Any]) -> str:
        generate_fn = getattr(self.llm, "generate", None)
        if callable(generate_fn):
            return str(generate_fn(messages, response_format=schema))
        if callable(self.llm):
            return str(self.llm(messages, response_format=schema))
        raise RuntimeError("Configured LLM is not callable")

    def _ensure_messages(self, messages: List[ChatMessage]) -> None:
        if not messages:
            raise RuntimeError("Message history cannot be empty.")

    def _final_answer_from_finish(self, tool_args: Optional[Dict[str, Any]]) -> str:
        if tool_args is None:
            raise RuntimeError("finish tool requires parameters.")
        if "answer" not in tool_args:
            raise RuntimeError("finish tool requires 'answer' parameter.")
        return str(tool_args["answer"])

    def _read_base64_file(self, path_value: str, *, context: str) -> str:
        path = Path(path_value)
        if not path.is_absolute():
            path = Path.cwd() / path
        if not path.exists() or not path.is_file():
            raise AgentExecutionError(
                f"Episode failed: {context} file not found: {path}"
            )
        return base64.b64encode(path.read_bytes()).decode("ascii")
    def _build_user_message_content(
        self,
        user_content: str,
        *,
        image_paths: Optional[list[str]] = None,
        audio_path: Optional[str] = None,
        video_path: Optional[str] = None,
    ) -> str | list[dict[str, Any]]:
        image_paths = [p for p in (image_paths or []) if p]
        if not image_paths and not audio_path and not video_path:
            return user_content

        parts: list[dict[str, Any]] = [{"type": "text", "text": user_content}]

        for image_path in image_paths:
            image_b64 = self._read_base64_file(image_path, context="image")
            mime_type = mimetypes.guess_type(image_path)[0] or "image/png"
            parts.append(
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:{mime_type};base64,{image_b64}",
                    },
                }
            )

        if audio_path:
            audio_path = _audio_variant_path(audio_path)
            audio_b64 = self._read_base64_file(audio_path, context="audio")
            audio_format = Path(audio_path).suffix.lower().lstrip(".") or "wav"
            parts.append(
                {
                    "type": "input_audio",
                    "input_audio": {
                        "data": _audio_payload(audio_b64, audio_format),
                        "format": audio_format,
                    },
                }
            )

        # Real-world scene video, AFTER the audio part: the served models
        # (gemma4 via vLLM) ingest video frames only -- the mp4's audio track
        # is not decoded -- so the episode wav rides along as input_audio, and
        # audio-before-video measured cleaner transcription than the reverse.
        if video_path:
            video_b64 = self._read_base64_file(video_path, context="video")
            video_mime = mimetypes.guess_type(video_path)[0] or "video/mp4"
            video_uri = f"data:{video_mime};base64,{video_b64}"
            # Vertex AI's OpenAI-compatible endpoint rejects "video_url"
            # ("Unrecognized 'type' field ... found: 'video_url'") but accepts
            # the clip as an image_url part carrying a video/* data URI and
            # decodes its audio track (probed 2026-09-06, gemini-2.5-flash).
            # SIMUHOME_VIDEO_PART=image_url selects that form; the default
            # keeps the video_url part that vLLM / OpenRouter / DashScope take.
            if os.getenv("SIMUHOME_VIDEO_PART", "video_url").strip().lower() == "image_url":
                parts.append({"type": "image_url", "image_url": {"url": video_uri}})
            else:
                parts.append({"type": "video_url", "video_url": {"url": video_uri}})

        return parts

    def _marked_mapping_text(self) -> str:
        """Human-readable 'marker badge -> device' mapping for the marked image."""
        lines = []
        for marker in self._device_markers:
            badge = marker.get("label") or marker.get("number")
            device_id = marker.get("device_id")
            device_type = marker.get("device_type")
            label = device_id or device_type or "?"
            suffix = f" ({device_type})" if device_type and device_id else ""
            lines.append(f"  {badge}: {label}{suffix}")
        mapping = "\n".join(lines) if lines else "  (no marker mapping available)"
        return (
            "An image of this room is attached. Each device is tagged with a "
            "D-badged marker (D1, D2, ...); the badge -> device mapping is:\n"
            + mapping
        )

    def _observation_content(
        self,
        observation_text: str,
        tool_name: str,
        observation: Optional[Dict[str, Any]] = None,
    ) -> str | list[dict[str, Any]]:
        """Tool observation content, enriched with the marked image for
        get_room_devices (when the marked-image hint is enabled) or with the
        pre-rendered DoA image for estimate_doa (when one exists)."""
        if tool_name == "get_users" and isinstance(observation, dict):
            data = observation.get("data")
            users = data.get("users") if isinstance(data, dict) else None
            if isinstance(users, list):
                parts: list[dict[str, Any]] = [
                    {"type": "text", "text": observation_text}
                ]
                for user in users:
                    if not isinstance(user, dict):
                        continue
                    user_id = str(user.get("user_id") or "unknown")
                    face_path = user.get("face_image")
                    voice_path = user.get("voice_clip")
                    # SIMUHOME_SUPPRESS_AUDIO = the served model receives no audio
                    # at all (episode wav is already dropped by the runner); an
                    # image+text model (e.g. gemma4) would reject input_audio parts.
                    if _audio_input_suppressed() or _user_media_suppressed():
                        voice_path = None
                    if _image_input_suppressed() or _user_media_suppressed():
                        face_path = None
                    if face_path:
                        face_b64 = self._read_base64_file(
                            str(face_path), context=f"{user_id} reference face"
                        )
                        face_mime = mimetypes.guess_type(str(face_path))[0] or "image/png"
                        parts.extend(
                            [
                                {
                                    "type": "text",
                                    "text": f"Reference face for user_id={user_id}:",
                                },
                                {
                                    "type": "image_url",
                                    "image_url": {
                                        "url": f"data:{face_mime};base64,{face_b64}",
                                    },
                                },
                            ]
                        )
                    if voice_path:
                        voice_b64 = self._read_base64_file(
                            str(voice_path), context=f"{user_id} reference voice"
                        )
                        voice_format = Path(str(voice_path)).suffix.lower().lstrip(".") or "wav"
                        parts.extend(
                            [
                                {
                                    "type": "text",
                                    "text": f"Reference voice for user_id={user_id}:",
                                },
                                {
                                    "type": "input_audio",
                                    "input_audio": {
                                        # same provider split as the episode wav
                                        "data": _audio_payload(
                                            voice_b64, voice_format
                                        ),
                                        "format": voice_format,
                                    },
                                },
                            ]
                        )
                if len(parts) > 1:
                    return parts
        if tool_name == "estimate_pointing" and self._pointing_image_path:
            pointing = Path(self._pointing_image_path)
            if not pointing.is_absolute():
                pointing = Path.cwd() / pointing
            if not pointing.is_file():
                self._pointing_image_path = None
                return observation_text
            if self._pointing_image_b64 is None:
                self._pointing_image_b64 = self._read_base64_file(
                    self._pointing_image_path, context="pointing image"
                )
            mime_type = mimetypes.guess_type(self._pointing_image_path)[0] or "image/png"
            return [
                {
                    "type": "text",
                    "text": (
                        f"{observation_text}\n\n"
                        "The attached image shows the returned pointing observation: "
                        "the blue box is the hand and the red arrow is ray_xyxy. "
                        "The red arrow indicates only the DIRECTION of pointing "
                        "from the hand -- it does NOT point at the object or "
                        "person drawn at its tip. Whatever happens to lie at or "
                        "near the arrow's end is not thereby the pointed-at "
                        "target; the target may lie anywhere further along the "
                        "extended ray."
                    ),
                },
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:{mime_type};base64,{self._pointing_image_b64}",
                    },
                },
            ]
        if tool_name == "estimate_doa" and self._doa_image_path:
            doa = Path(self._doa_image_path)
            if not doa.is_absolute():
                doa = Path.cwd() / doa
            if not doa.is_file():
                # Pre-rendered by a separate step; degrade to text-only
                # instead of failing the episode.
                self._doa_image_path = None
                return observation_text
            if self._doa_image_b64 is None:
                self._doa_image_b64 = self._read_base64_file(
                    self._doa_image_path, context="doa image"
                )
            mime_type = mimetypes.guess_type(self._doa_image_path)[0] or "image/png"
            text = (
                f"{observation_text}\n\n"
                "An image of the room is attached: each sound's direction box "
                "is drawn on it and badged S1, S2, ... -- the badge is that "
                "sound's sound_label in the result above. These S-badges "
                "number the sounds only; they are unrelated to the D-device "
                "badges of the get_room_devices image."
            )
            return [
                {"type": "text", "text": text},
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:{mime_type};base64,{self._doa_image_b64}",
                    },
                },
            ]
        if tool_name == "people_detection" and self._people_image_path:
            people_png = Path(self._people_image_path)
            if not people_png.is_absolute():
                people_png = Path.cwd() / people_png
            if not people_png.is_file():
                self._people_image_path = None
                return observation_text
            if self._people_image_b64 is None:
                self._people_image_b64 = self._read_base64_file(
                    self._people_image_path, context="people image"
                )
            mime_type = mimetypes.guess_type(self._people_image_path)[0] or "image/png"
            text = (
                f"{observation_text}\n\n"
                "An image of the room is attached: each visible person's box "
                "is drawn on it and badged P1, P2, ... -- the badge is that "
                "person's people_label in the result above. P-badges number "
                "people only; they are unrelated to device D-badges or "
                "S-sound badges."
            )
            return [
                {"type": "text", "text": text},
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:{mime_type};base64,{self._people_image_b64}",
                    },
                },
            ]
        if not (self._marked_hint and tool_name == "get_room_devices"):
            return observation_text

        # The marked image is produced by a separate rendering step; if it is
        # not on disk yet, degrade to the plain text observation instead of
        # failing the whole episode.
        marked = Path(self._marked_image_path)
        if not marked.is_absolute():
            marked = Path.cwd() / marked
        if not marked.is_file():
            self._marked_hint = False
            return observation_text

        if self._marked_image_b64 is None:
            self._marked_image_b64 = self._read_base64_file(
                self._marked_image_path, context="marked image"
            )
        mime_type = mimetypes.guess_type(self._marked_image_path)[0] or "image/png"
        text = f"{observation_text}\n\n{self._marked_mapping_text()}"
        return [
            {"type": "text", "text": text},
            {
                "type": "image_url",
                "image_url": {
                    "url": f"data:{mime_type};base64,{self._marked_image_b64}",
                },
            },
        ]

    # Public API
    def _record_em_final(self) -> None:
        if getattr(self, "_state_hint", None) is not None:
            try:
                self._record_event(
                    "state_hint_summary",
                    json.dumps(self._state_hint.summary(), ensure_ascii=False, default=str),
                )
            except Exception:
                pass
        if getattr(self, "_em", None) is None:
            return
        try:
            self._record_event(
                "evidence_memory_final", json.dumps(self._em.ctx(), ensure_ascii=False)
            )
        except Exception:
            pass
        # EPM: final active set + conformance of the FULL trajectory (both
        # call sites -- finish and the max-steps fall-through -- go through
        # here; the loop passes its steps via _proc_steps_final).
        if getattr(self, "_proc_enabled", False) and getattr(self, "_proc_mem", None) is not None:
            try:
                steps_dicts = list(getattr(self, "_proc_steps_final", None) or [])
                active = self._procedures_active(self._em.ctx())
                _, trace = self._proc_mem.verify(
                    active, steps_dicts, user_location=self._proc_user_location
                )
                self._record_event(
                    "procedure_final",
                    json.dumps(
                        {
                            "ids": [p.get("id") for p in active],
                            "trace": trace,
                            "notes_left": self._proc_notes_left,
                            "n_steps": len(steps_dicts),
                        },
                        ensure_ascii=False,
                        default=str,
                    ),
                )
            except Exception as error:
                self._record_procedure_error({"reason": f"final_error: {error}"})

    # EPM (SIMUHOME_PROCEDURES=<procedures.json>): procedures learned from the
    # agent's OWN train trajectories + outcome (src/agents/memory/
    # procedure_memory.py is the single source of truth for request/state
    # predicates, conformance, retrieval and rendering). Start block appended
    # to the user prompt, per-step re-activation on the evidence ctx (state
    # triggers), declare-time missing-step note. Everything below is a no-op
    # unless SIMUHOME_PROCEDURES is set; the module is imported lazily inside
    # try/except so every other arm never sees it.
    def _record_procedure_error(self, payload: Dict[str, Any]) -> None:
        try:
            payload = dict(payload)
            payload.setdefault("path", getattr(self, "_proc_path", ""))
            self._record_event(
                "procedure_error", json.dumps(payload, ensure_ascii=False, default=str)
            )
        except Exception:
            pass

    def _init_procedures(self) -> None:
        """Load the procedure store once per episode. A missing/unparseable/
        empty store or a missing evidence memory records ONE procedure_error
        and DISABLES the hook (the episode then runs exactly like base)."""
        if self._em is None:
            self._proc_enabled = False
            self._proc_mem = None
            self._record_procedure_error({"reason": "no_evidence_memory"})
            return
        try:
            from src.agents.memory.procedure_memory import ProcedureMemory

            soft = os.getenv("SIMUHOME_PROCEDURES_SOFT", "1").lower() not in ("0", "false", "no")
            try:
                min_lcb = float(os.getenv("SIMUHOME_PROCEDURES_MIN_LCB", "0.03"))
            except ValueError:
                min_lcb = 0.03
            # v4 serving (SIMUHOME_PROCEDURES_STATS=0): same store, same
            # gain-based retrieval/gating, but the rendered block and notes
            # carry no numeric evidence ("+12 pp", n=, hedges).
            show_stats = os.getenv("SIMUHOME_PROCEDURES_STATS", "1").lower() not in ("0", "false", "no")
            mem = ProcedureMemory.from_json(self._proc_path, topk=self._proc_topk, soft=soft,
                                            min_lcb=min_lcb, show_stats=show_stats)
            if not mem.procedures:
                self._proc_enabled = False
                self._proc_mem = None
                self._record_procedure_error({"reason": "no_procedures"})
                return
            # input modality of THIS episode (fixed for the episode: it depends
            # only on the query being the AV preamble) -> keep the procedures
            # whose modality condition holds, drop the pseudo predicate from
            # their triggers so ProcedureMemory sees only real request predicates
            _, src = self._procedure_request()
            self._proc_spoken = src != "query"
            self._proc_n_store = len(mem.procedures)
            mem.procedures = [
                q for q in (self._procedure_for_modality(p, self._proc_spoken) for p in mem.procedures)
                if q is not None
            ]
            # rl2 (09-03): per-episode Bernoulli sampling of the served units
            # (SIMUHOME_PROCEDURES_SAMPLE=1); a no-op unless the env is set.
            if os.getenv("SIMUHOME_PROCEDURES_SAMPLE", "0").lower() in ("1", "true", "yes"):
                mem.procedures = self._sample_procedures(mem.procedures)
            self._proc_mem = mem
        except Exception as error:
            self._proc_enabled = False
            self._proc_mem = None
            self._record_procedure_error({"reason": f"init_error: {error}"})

    def _sample_procedures(self, procs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """rl2 rule-inclusion policy: keep every unit (procedure, and each rule
        line of a cue-level procedure) with its serve_prob (default
        SIMUHOME_PROCEDURES_SAMPLE_P), seeded by (LLM seed, sample seed, request)
        so group members of one episode see different subsets. Logs the served /
        dropped unit ids as a procedures_served event for the trainer."""
        import hashlib as _hl
        import random as _rd
        try:
            p_default = float(os.getenv("SIMUHOME_PROCEDURES_SAMPLE_P", "0.5"))
        except ValueError:
            p_default = 0.5
        try:
            req, _ = self._procedure_request()
        except Exception:
            req = str(getattr(self, "_proc_user_query", "") or "")
        seed_txt = f"{os.getenv('SIMUHOME_LLM_SEED', '')}|{os.getenv('SIMUHOME_PROCEDURES_SAMPLE_SEED', '')}|{req}"
        rng = _rd.Random(int(_hl.sha1(seed_txt.encode("utf-8")).hexdigest()[:12], 16))

        def _prob(x: Any) -> float:
            try:
                v = float(x)
            except (TypeError, ValueError):
                return p_default
            return min(1.0, max(0.0, v))

        served: List[str] = []
        dropped: List[str] = []
        out: List[Dict[str, Any]] = []
        for p in procs:
            pid = str(p.get("id"))
            if rng.random() >= _prob(p.get("serve_prob", p_default)):
                dropped.append(pid)
                continue
            q = dict(p)
            lines = p.get("rule_lines")
            if isinstance(lines, list) and lines:
                kept = []
                for ln in lines:
                    lid = f"{pid}#{ln.get('id')}"
                    if rng.random() < _prob(ln.get("serve_prob", p_default)):
                        kept.append(ln)
                        served.append(lid)
                    else:
                        dropped.append(lid)
                base = str(p.get("lesson_base") or p.get("lesson") or "")
                q["lesson"] = base + (
                    "\n" + "\n".join(str(ln.get("text") or "") for ln in kept)
                    if kept
                    else "\nevidence: no refinement cleared validation for this cue; follow the seed guidance."
                )
            served.append(pid)
            out.append(q)
        self._record_event(
            "procedures_served",
            json.dumps({"served": served, "dropped": dropped, "p_default": p_default}, ensure_ascii=False),
        )
        return out

    @staticmethod
    def _procedure_for_modality(proc: Dict[str, Any], spoken: bool) -> Optional[Dict[str, Any]]:
        """None when the procedure's modality condition (PROCEDURE_SPOKEN_PRED in
        trigger.request_all / request_none) fails for this episode; otherwise
        the procedure with the pseudo predicate removed from a COPY of its
        trigger (the store itself is read-only)."""
        trig = proc.get("trigger") if isinstance(proc.get("trigger"), dict) else {}
        r_all = trig.get("request_all") if isinstance(trig.get("request_all"), list) else []
        r_none = trig.get("request_none") if isinstance(trig.get("request_none"), list) else []
        if PROCEDURE_SPOKEN_PRED not in r_all and PROCEDURE_SPOKEN_PRED not in r_none:
            return proc
        if (PROCEDURE_SPOKEN_PRED in r_all and not spoken) or (PROCEDURE_SPOKEN_PRED in r_none and spoken):
            return None
        out = dict(proc)
        new_trig = dict(trig)
        new_trig["request_all"] = [p for p in r_all if p != PROCEDURE_SPOKEN_PRED]
        new_trig["request_none"] = [p for p in r_none if p != PROCEDURE_SPOKEN_PRED]
        new_trig["modality"] = "spoken" if PROCEDURE_SPOKEN_PRED in r_all else "text"
        out["trigger"] = new_trig
        return out

    @staticmethod
    def _procedure_steps(
        steps: Sequence[Any], extra: Optional[Dict[str, Any]] = None
    ) -> List[Dict[str, Any]]:
        """AgentStep list -> [{action, action_input, observation}] dicts for
        procedure_memory (plus the in-flight step not yet appended)."""
        out: List[Dict[str, Any]] = []
        for s in steps or []:
            action = getattr(s, "action", None) if not isinstance(s, dict) else s.get("action")
            if not action:
                continue
            out.append(
                {
                    "action": action,
                    "action_input": (
                        getattr(s, "action_input", None) if not isinstance(s, dict) else s.get("action_input")
                    ),
                    "observation": (
                        getattr(s, "observation", None) if not isinstance(s, dict) else s.get("observation")
                    ),
                }
            )
        if extra:
            out.append(dict(extra))
        return out

    def _procedure_request(self) -> Tuple[str, str]:
        """(text, source) the request predicates are computed on -- resolved by
        the SAME procedure_memory.request_text the trainer (build_experience)
        uses, so train/test predicates agree: the raw episode query with every
        runner-appended paragraph (ground-declare protocol) stripped; for the audio tasks (constant preamble query) the
        evidence memory's transcript (asr observation, else the predicted-ASR
        transcript the runner holds from episode start)."""
        from src.agents.memory.procedure_memory import request_text

        transcript = ""
        em = getattr(self, "_em", None)
        if em is not None:
            try:
                transcript = str(em.transcript or "")
            except Exception:
                transcript = ""
        return request_text(self._proc_user_query, transcript=transcript)

    # ---- EPM v6 step-0 free observation (SIMUHOME_OBSERVE_FIRST=1) ---------
    # Before any tool is used the agent looks at the episode media itself (the
    # omni model already receives the image/audio) and writes a free-text
    # observation. The text is (a) appended to the first user message so later
    # steps can build on it, (b) the string the observe_all/observe_none
    # procedure triggers are matched on (procedure_memory.observe_match), and
    # (c) persisted as `self_observation` in the result json, where
    # build_experience picks it up as the row's `observe` field. Free prose on
    # purpose: the trigger vocabulary is mined from these texts at train time,
    # never hand-enumerated (design decision 2026-08-30).
    OBSERVE_MAX_CHARS = 1200
    OBSERVE_PROMPT = (
        "Before taking any action or using any tool, look at the provided image and "
        "listen to the provided audio (if any). In plain English, describe what you "
        "observe that could matter for the request: the people (how many, where they "
        "are, posture, gestures such as pointing), the devices or objects you can "
        "see, and the sounds you hear (their kind and character, e.g. speech, "
        "beeping, music, a machine hum) and roughly where they seem to come from. "
        "3-6 sentences of plain text. Do not mention tools and do not plan actions."
    )

    def _observe_scene(
        self,
        user_query: str,
        *,
        image_paths: Optional[List[str]] = None,
        audio_path: Optional[str] = None,
        video_path: Optional[str] = None,
    ) -> str:
        content = self._build_user_message_content(
            f"User request (context only):\n{user_query}\n\n{self.OBSERVE_PROMPT}",
            image_paths=image_paths,
            audio_path=audio_path,
            video_path=video_path,
        )
        messages = [
            ChatMessage(role="system",
                        content="You are the perception pass of a smart-home assistant: you describe scenes; you do not act."),
            ChatMessage(role="user", content=content),
        ]
        try:
            generate_fn = getattr(self.llm, "generate", None)
            if callable(generate_fn):
                text = str(generate_fn(messages, response_format=None))
            else:
                text = str(self.llm(messages, response_format=None))
        except Exception as error:
            self._record_event("self_observation_error", str(error)[:300])
            return ""
        text = text.strip()[: self.OBSERVE_MAX_CHARS]
        if text:
            self._record_event("self_observation", text)
        return text

    def _procedures_active(self, ctx: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Procedures whose request trigger holds for this episode's request
        (see _procedure_request) and (ctx given) whose state trigger holds on
        the current evidence ctx; ctx=None -> only procedures without state
        requirements (start)."""
        if not getattr(self, "_proc_enabled", False) or self._proc_mem is None:
            return []
        try:
            request, _ = self._procedure_request()
            scored = list(self._proc_mem.score(
                request, ctx, observation=getattr(self, "_observe_text", None)) or [])
            self._proc_scored = scored          # belief view: gain + confidence per procedure
            return [e["procedure"] for e in scored]
        except Exception as error:
            if not self._proc_error_recorded:
                self._proc_error_recorded = True
                self._record_procedure_error({"reason": f"active_error: {error}"})
            return []

    def _procedure_verification_note(self, steps_dicts: Sequence[Dict[str, Any]]):
        """Declare-time EPM note over the trajectory so far (INCLUDING this
        declare). Returns (note_text | None, trace_dict | None); the trace is
        recorded on EVERY declare, the note only while the procedure note
        budget (SIMUHOME_PROCEDURES_NOTE_MAX, default 2) lasts and
        SIMUHOME_PROCEDURES_NOTE is on. Independent of the belief/EM budgets.
        A "none" declaration (trace.declared_none) can never conform to a
        follow-procedure that ends in declaring a listed device, so the note
        after it is infeasible-aware (SIMUHOME_PROCEDURES_NOTE_ON_NONE): neutral
        (default) appends PROCEDURE_NONE_CLAUSE to follow-procedure lines, skip
        sends no note, full sends the plain note.
        State-triggered procedures are validated (trainer --state-trigger
        declare) for the state at the LAST declare of a trajectory only; the
        note at an earlier declare of a multi-declare episode is not validated."""
        if not getattr(self, "_proc_enabled", False) or self._proc_mem is None:
            return None, None
        try:
            lines, trace = self._proc_mem.verify(
                self._proc_active, steps_dicts, user_location=self._proc_user_location,
                scored=getattr(self, "_proc_scored", None)
            )
            trace = dict(trace or {})
            trace["ids"] = [p.get("id") for p in self._proc_active]
            trace["lines"] = list(lines or [])
            declared_none = False
            last = steps_dicts[-1] if steps_dicts else None
            if isinstance(last, dict) and last.get("action") == "declare_target_device":
                inp = last.get("action_input")
                if isinstance(inp, str):
                    try:
                        inp = json.loads(inp)
                    except Exception:
                        inp = {}
                did = (inp or {}).get("device_id") if isinstance(inp, dict) else None
                declared_none = str(did or "").strip().lower() == "none"
            trace["declared_none"] = declared_none
            policy = getattr(self, "_proc_note_on_none", "neutral")
            trace["none_policy"] = policy if declared_none else None
            budget_left = self._proc_note and self._proc_notes_left > 0
            lines = list(lines or [])
            if declared_none and lines:
                if policy == "skip":
                    trace["note_suppressed"] = "declared_none"
                    lines = []
                elif policy == "neutral":
                    # only follow-procedure "unmet steps" lines nudge towards a
                    # device; avoid-procedure lines ("you used X") stay as they are
                    has_follow = any(
                        (p.get("polarity", "follow") != "avoid") and not p.get("conforms")
                        for p in (trace.get("procedures") or [])
                    )
                    if has_follow:
                        lines.append(PROCEDURE_NONE_CLAUSE)
            note = (PROCEDURE_NOTE_PREFIX + " " + " | ".join(lines)) if lines else None
            trace["note_sent"] = bool(note) and budget_left
            trace["notes_left"] = self._proc_notes_left
            trace["n_steps"] = len(steps_dicts)
            return (note if budget_left else None), trace
        except Exception as error:
            if not self._proc_error_recorded:
                self._proc_error_recorded = True
                self._record_procedure_error({"reason": f"verify_error: {error}"})
            return None, None

    def run(
        self,
        user_query: str,
        *,
        user_location: Optional[str] = None,
        current_time: Optional[str] = None,
        image_path: Optional[str] = None,
        image_paths: Optional[List[str]] = None,
        audio_path: Optional[str] = None,
        video_path: Optional[str] = None,
        marked_image_path: Optional[str] = None,
        device_markers: Optional[List[dict]] = None,
        marked_hint: bool = False,
        doa_image_path: Optional[str] = None,
        pointing_image_path: Optional[str] = None,
        people_image_path: Optional[str] = None,
    ) -> AgentResult:
        self._events = []
        self._consecutive_failures = 0
        self._workflow_poll_counts = {}
        # Marked-image hint state (used to enrich get_room_devices observations).
        self._marked_hint = bool(marked_hint and marked_image_path)
        self._marked_image_path = marked_image_path
        self._device_markers = list(device_markers or [])
        self._marked_image_b64: Optional[str] = None
        # DoA image state (used to enrich estimate_doa observations).
        self._doa_image_path = doa_image_path
        self._doa_image_b64: Optional[str] = None
        self._pointing_image_path = pointing_image_path
        self._pointing_image_b64: Optional[str] = None
        self._people_image_path = people_image_path
        self._people_image_b64: Optional[str] = None
        # Declare-guard state (always on with ground-act): remembers whether the
        # agent has called declare_target_device, and whether the one-shot
        # "declare before finishing" nudge was already spent.
        self._declared = False
        self._declare_nudged = False
        # Evidence Memory: the agent's own tool observations aggregated into
        # an evidence ctx as the loop runs -- the state the EPM procedures'
        # triggers and conformance are evaluated on (SIMUHOME_PROCEDURES).
        self._em = None
        # EPM (SIMUHOME_PROCEDURES=<procedures.json>): procedures learned from
        # the agent's OWN train trajectories; SIMUHOME_PROCEDURES_BLOCK=1|0
        # start block in the user prompt (default 1), SIMUHOME_PROCEDURES_NOTE
        # =1|0 declare-time missing-step note (default 1),
        # SIMUHOME_PROCEDURES_TOPK retrieval cap (default 3),
        # SIMUHOME_PROCEDURES_NOTE_MAX notes per episode (default 2).
        self._proc_path = os.getenv("SIMUHOME_PROCEDURES", "").strip()
        self._proc_enabled = bool(self._proc_path)
        self._proc_block = os.getenv("SIMUHOME_PROCEDURES_BLOCK", "1").lower() not in ("0", "false", "no")
        self._proc_note = os.getenv("SIMUHOME_PROCEDURES_NOTE", "1").lower() not in ("0", "false", "no")
        try:
            self._proc_topk = int(os.getenv("SIMUHOME_PROCEDURES_TOPK", "3") or 3)
        except ValueError:
            self._proc_topk = 3
        try:
            self._proc_note_max = int(os.getenv("SIMUHOME_PROCEDURES_NOTE_MAX", "2") or 2)
        except ValueError:
            self._proc_note_max = 2
        self._proc_mem = None
        self._proc_active: List[Dict[str, Any]] = []
        self._proc_active_ids: List[str] = []
        self._proc_notes_left = self._proc_note_max
        self._proc_error_recorded = False
        self._proc_user_query = user_query
        self._proc_user_location = user_location
        self._proc_steps_final: List[Dict[str, Any]] = []
        self._proc_spoken: Optional[bool] = None   # input modality of this episode (set by _init_procedures)
        self._proc_n_store = 0                      # procedures in the store before the modality filter
        # note policy right after a "none" declaration: neutral (default) |
        # skip | full -- see PROCEDURE_NONE_CLAUSE
        self._proc_note_on_none = (os.getenv("SIMUHOME_PROCEDURES_NOTE_ON_NONE", "neutral").strip().lower() or "neutral")
        if self._proc_note_on_none not in ("neutral", "skip", "full"):
            self._proc_note_on_none = "neutral"
        if self._proc_enabled or os.getenv("SIMUHOME_STATE_POLICY", "").strip():
            try:
                from src.agents.memory.evidence_memory import EvidenceMemory
                from src.agents.tools import get_tool_config

                _oracle = get_tool_config().oracle or {}
                _asr = (
                    ((_oracle.get("learned_tools") or {}).get("tools") or {})
                    .get("asr", {})
                    .get("data", {})
                )
                _users_raw = _oracle.get("users") or []
                self._em = EvidenceMemory(
                    # Predicted-ASR transcript only (design decision 2026-08-27:
                    # NO ground-truth query_text fallback). On benchmarks whose
                    # learned tier carries no asr yet (real_world), request_text
                    # degrades to query_tail and procedures stay silent until a
                    # predicted transcript lands in the cache.
                    transcript_fallback=str((_asr or {}).get("transcript") or ""),
                    user_location=user_location,
                    users_fallback=[
                        {k: u.get(k) for k in ("user_id", "relation", "room_id", "age_range", "gender")}
                        for u in _users_raw
                        if isinstance(u, dict)
                    ],
                )
            except Exception:
                self._em = None
        if self._proc_enabled:
            self._init_procedures()
        # Lesson-conditioned state policy (SIMUHOME_STATE_POLICY, 09-03): a
        # frozen (lesson, decision-state) -> next-action table; one sampled
        # action per step is appended as a [GROUNDING HINT] block (first user
        # message, then every observation until declare).
        self._state_hint = None
        if os.getenv("SIMUHOME_STATE_POLICY", "").strip():
            try:
                from src.agents.memory.state_policy import StateHint

                self._state_hint = StateHint()
            except Exception as error:
                self._record_event("state_hint_error", f"init: {error}")
        # image_paths (ordered list) takes precedence; fall back to single image_path
        effective_images = (
            list(image_paths) if image_paths else ([image_path] if image_path else [])
        )
        system_content = SYSTEM_PROMPT.format(
            tools=render_tool_markdown_table(),
            context_validation=render_context_validation_guidance(),
        )
        user_content = USER_PROMPT.format(
            user_query=user_query, #'I am thinking about doing some laundry and then a quick wash, how bright is the lighting in the utility room right now, and does the bathroom feel a bit dim at the moment or is it nicely lit'
            user_location=user_location or "None", #kitchen
            current_time=current_time or "None", #2025-08-23 11:36:54
        )
        # EPM v6 step-0 free observation (SIMUHOME_OBSERVE_FIRST=1): one
        # tool-free perception call BEFORE procedure retrieval, so the
        # observe_all/observe_none triggers can be matched at episode start.
        self._observe_text: Optional[str] = None
        if os.getenv("SIMUHOME_OBSERVE_FIRST", "").lower() in ("1", "true", "yes"):
            obs_text = self._observe_scene(
                user_query,
                image_paths=effective_images,
                audio_path=audio_path,
                video_path=video_path,
            )
            if obs_text:
                self._observe_text = obs_text
                user_content += (
                    "\n\n[INITIAL OBSERVATION] Your own tool-free look at the scene "
                    "(what you saw and heard before acting):\n" + obs_text
                )
        if self._proc_enabled and self._proc_mem is not None:
            # EPM start: request-triggered procedures (state unknown yet) ->
            # [PROCEDURES learned from experience] block appended to the
            # first user message (SIMUHOME_PROCEDURES_BLOCK); the active set
            # is re-derived on the evidence ctx after every tool step.
            try:
                self._proc_active = self._procedures_active(None)
                self._proc_active_ids = [str(p.get("id")) for p in self._proc_active]
                block = ""
                if self._proc_block and self._proc_active:
                    block = self._proc_mem.render_block(self._proc_active, getattr(self, "_proc_scored", None)) or ""
                if block:
                    user_content += "\n\n" + block
                # audit: the resolved request text + its predicates (must equal
                # the trainer's req_pred for the same episode)
                from src.agents.memory.procedure_memory import request_predicates

                req_text, req_src = self._procedure_request()
                self._record_event(
                    "procedure_active",
                    json.dumps(
                        {"ids": list(self._proc_active_ids), "block": block,
                         "request": req_text, "request_source": req_src,
                         "req_pred": sorted(k for k, v in request_predicates(req_text).items() if v),
                         "spoken_request": self._proc_spoken,
                         "n_store": self._proc_n_store,
                         "n_modality_ok": len(self._proc_mem.procedures)},
                        ensure_ascii=False,
                        default=str,
                    ),
                )
            except Exception as error:
                self._record_procedure_error({"reason": f"start_error: {error}"})

        if self._state_hint is not None:
            try:
                from src.agents.tools import _hidden_tool_names

                _hidden = _hidden_tool_names()
                _visible = [t for t in TOOL_REGISTRY if t not in _hidden]
                block = self._state_hint.start(
                    image_path=(effective_images[0] if effective_images else image_path),
                    audio_path=audio_path,
                    visible_tools=_visible,
                    video_path=video_path,
                )
                if self._state_hint.records:
                    self._record_event(
                        "state_hint",
                        json.dumps(self._state_hint.records[-1], ensure_ascii=False, default=str),
                    )
                if block:
                    self._record_event("state_hint_text", block)
                    user_content += "\n\n" + block
            except Exception as error:
                self._record_event("state_hint_error", f"start: {error}")

        messages: List[ChatMessage] = [
            ChatMessage(role="system", content=system_content)
        ]
        messages.extend(self._build_one_shot_prompt())
        messages.append(
            ChatMessage(
                role="user",
                content=self._build_user_message_content(
                    user_content,
                    image_paths=effective_images,
                    audio_path=audio_path,
                    video_path=video_path,
                ),
            )
        )

        steps: List[AgentStep] = []
        tool_calls: List[ToolInvocation] = []
        raw_responses: List[str] = []
        final_answer = ""
        step_idx = 0

        # Degenerate-loop guard: agents can get stuck re-issuing the exact same
        # call until max_steps (observed as 15+ identical get_room_devices
        # calls). Identical consecutive calls still run (simulator time moves,
        # so results MAY differ), but the observation gains an escalating
        # warning steering the agent to a different action or to finish.
        last_call_key: Optional[str] = None
        repeat_count = 0

        for _ in range(self.config.max_steps): #20
            try:
                assistant_text = self._call_llm(messages, self._get_react_schema())
            except EmptyLLMResponseError as e:
                raise AgentExecutionError(f"Episode failed: {e}") from e
            except LLMRetryExhaustedError as e:
                raise AgentExecutionError(f"Episode failed: {e}") from e
            except NonRetryableLLMError as e:
                raise AgentExecutionError(f"Episode failed: {e}") from e
            except Exception as e:
                raise AgentExecutionError(
                    f"Episode failed: LLM invocation failed: {e}"
                ) from e

            if not assistant_text.strip():
                raise AgentExecutionError(
                    "Episode failed: LLM returned an empty response."
                )

            raw_responses.append(assistant_text)
            self._last_assistant_text = assistant_text
            if self.config.show_assistant_raw:
                self._record_event("assistant", assistant_text)

            messages.append(ChatMessage(role="assistant", content=assistant_text))

            tool_name, tool_args, thought_text = self._parse_structured_output(
                assistant_text
            )

            if thought_text:
                self._record_event("thought", thought_text)

            if tool_name is None:
                err_obs = json.dumps(
                    {"error": "Invalid structured output format",
                     "reason": getattr(self, "_last_parse_error", None)
                               or "the response was not a JSON object with thought/action/action_input",
                     "expected": 'a single JSON object: {"thought": "...", "action": "<tool name>", '
                                 '"action_input": "<the tool arguments as a JSON string>"}'},
                    ensure_ascii=False,
                )
                self._register_turn_failure("invalid structured output")
                self._record_event("observation", err_obs)
                messages.append(
                    ChatMessage(
                        role="user",
                        content=f"{self.config.observation_prefix} {err_obs}",
                    )
                )
                continue

            action_input = tool_args or {}

            if tool_name.lower() == "finish":
                try:
                    final_answer = self._final_answer_from_finish(action_input)
                except RuntimeError as err:
                    err_obs = json.dumps({"error": str(err)}, ensure_ascii=False)
                    self._register_turn_failure("invalid finish payload")
                    self._record_event("observation", err_obs)
                    messages.append(
                        ChatMessage(
                            role="user",
                            content=f"{self.config.observation_prefix} {err_obs}",
                        )
                    )
                    continue

                # Declare guard: the ground-act protocol requires exactly one
                # declare_target_device call before acting/finishing, but the
                # model skips it in ~1/3 of episodes, which under-measures
                # grounding accuracy. ALWAYS ON (no opt-out env) whenever the
                # ground-act protocol itself is active: bounce the FIRST
                # undeclared finish back with a reminder (once only, so a
                # stubborn model still terminates).
                if (
                    _ground_declare_enabled()
                    and not self._declared
                    and not self._declare_nudged
                ):
                    self._declare_nudged = True
                    nudge = json.dumps(
                        {
                            "error": (
                                "You have not called declare_target_device yet. "
                                "Declare the device you grounded first (its exact "
                                'device_id, or "none" if no device matches the '
                                "request), then finish."
                            )
                        },
                        ensure_ascii=False,
                    )
                    self._record_event("observation", nudge)
                    messages.append(
                        ChatMessage(
                            role="user",
                            content=f"{self.config.observation_prefix} {nudge}",
                        )
                    )
                    continue

                step_idx += 1
                steps.append(
                    AgentStep(
                        step=step_idx,
                        thought=thought_text,
                        action="finish",
                        action_input=action_input,
                        observation=None,
                    )
                )
                self._reset_consecutive_failures()
                self._record_event("finish", final_answer)
                if self._proc_enabled and self._proc_mem is not None:
                    self._proc_steps_final = self._procedure_steps(steps)
                self._record_em_final()
                return AgentResult(
                    steps=steps,
                    tool_calls=tool_calls,
                    final_answer=final_answer,
                    raw_responses=raw_responses,
                    events=list(self._events),
                )

            if tool_name not in TOOL_REGISTRY:
                err_obs = json.dumps(
                    {"error": f"Unknown tool '{tool_name}'"}, ensure_ascii=False
                )
                self._register_turn_failure("unknown tool")
                self._record_event("observation", err_obs)
                messages.append(
                    ChatMessage(
                        role="user",
                        content=f"{self.config.observation_prefix} {err_obs}",
                    )
                )
                continue

            self._reset_consecutive_failures()
            if tool_name == "declare_target_device":
                self._declared = True
            try:
                call_key = f"{tool_name}:{json.dumps(action_input, sort_keys=True, ensure_ascii=False)}"
            except (TypeError, ValueError):
                call_key = f"{tool_name}:{action_input}"
            if call_key == last_call_key:
                repeat_count += 1
            else:
                last_call_key = call_key
                repeat_count = 0
            step_idx += 1
            try:
                self._record_event("action", tool_name)
                self._record_event(
                    "action_input", json.dumps(action_input, ensure_ascii=False)
                )
            except Exception:
                self._record_event("action_input", str(action_input))
            self._record_event("waiting", tool_name)

            try:
                if tool_name == "get_workflow_status":
                    self._enforce_workflow_polling_budget(action_input)
                result = run_tool(tool_name, dict(action_input))
                selected_artifact = consume_tool_artifact(tool_name)
                if tool_name == "estimate_pointing" and selected_artifact and not _image_input_suppressed():
                    self._pointing_image_path = selected_artifact   # image ablation: the pointing PNG is an image too (09-18)
                    self._pointing_image_b64 = None
                observation_payload = json.dumps(result, ensure_ascii=False)
                observation_obj: Any = result
            except AgentExecutionError:
                raise
            except Exception as e:
                observation_obj = {"error": str(e)}
                observation_payload = json.dumps(observation_obj, ensure_ascii=False)

            if self._em is not None:
                try:
                    self._em.ingest(tool_name, action_input, observation_obj)
                except Exception:
                    pass
                if self._proc_enabled and self._proc_mem is not None:
                    # EPM: re-derive the active set on the CURRENT evidence ctx
                    # (state-triggered procedures join once their state_all
                    # holds); procedure_state is recorded only when the set
                    # changes. On a declare, verify the trajectory so far
                    # (INCLUDING this declare): procedure_verify on EVERY
                    # declare, the [PROCEDURES] note only while its own budget
                    # lasts.
                    try:
                        active_now = self._procedures_active(self._em.ctx())
                        ids_now = [str(p.get("id")) for p in active_now]
                        if ids_now != self._proc_active_ids:
                            self._record_event(
                                "procedure_state",
                                json.dumps(
                                    {"step": step_idx, "tool": tool_name, "ids": ids_now,
                                     "prev_ids": list(self._proc_active_ids)},
                                    ensure_ascii=False,
                                    default=str,
                                ),
                            )
                        prev_ids_set = set(self._proc_active_ids)
                        self._proc_active = active_now
                        self._proc_active_ids = ids_now
                        # SIMUHOME_PROCEDURES_LIVE=1 (09-01): a procedure whose state
                        # trigger just became true (e.g. after get_room_devices) is
                        # shown to the agent NOW, appended to this observation --
                        # otherwise state-triggered procedures only reach the
                        # declare-time verification note, never the tool choice.
                        joined = [p for p in active_now if str(p.get("id")) not in prev_ids_set]
                        if joined and os.getenv("SIMUHOME_PROCEDURES_LIVE", "0") == "1":
                            live_block = self._proc_mem.render_block(joined, getattr(self, "_proc_scored", None)) or ""
                            if live_block:
                                observation_payload += " " + live_block
                                self._record_event(
                                    "procedure_live",
                                    json.dumps({"step": step_idx, "tool": tool_name,
                                                "ids": [str(p.get("id")) for p in joined]}, ensure_ascii=False, default=str),
                                )
                    except Exception as error:
                        if not self._proc_error_recorded:
                            self._proc_error_recorded = True
                            self._record_procedure_error({"reason": f"state_error: {error}"})
                    if tool_name == "declare_target_device":
                        p_note, p_trace = self._procedure_verification_note(
                            self._procedure_steps(
                                steps,
                                extra={
                                    "action": tool_name,
                                    "action_input": action_input,
                                    "observation": observation_obj,
                                },
                            )
                        )
                        if p_trace is not None:
                            self._record_event(
                                "procedure_verify",
                                json.dumps(p_trace, ensure_ascii=False, default=str),
                            )
                        if p_note and self._proc_notes_left > 0:
                            self._proc_notes_left -= 1
                            observation_payload += " " + p_note
                            if isinstance(observation_obj, dict):
                                observation_obj["procedure_verification"] = p_note

            if repeat_count >= 1:
                if repeat_count < 3:
                    nudge = (
                        "Take a different action, or if you already have enough "
                        "information, call finish with your conclusion."
                    )
                else:
                    nudge = (
                        "You are wasting your remaining steps: call finish NOW "
                        "with your best conclusion from what you have observed."
                    )
                observation_payload += (
                    f' [repeat-warning] This is your {repeat_count + 1}th consecutive '
                    f'"{tool_name}" call with identical arguments; repeating it will '
                    f"not reveal anything new. {nudge}"
                )

            if self._state_hint is not None and not self._state_hint.done:
                try:
                    _sp = {}
                    if self._em is not None:
                        from src.agents.memory.procedure_memory import state_predicates

                        _sp = state_predicates(self._em.ctx())
                    block = self._state_hint.after_tool(
                        step_idx, tool_name, action_input, observation_obj, _sp,
                        thought=thought_text,
                    )
                    if self._state_hint.records:
                        self._record_event(
                            "state_hint",
                            json.dumps(self._state_hint.records[-1], ensure_ascii=False, default=str),
                        )
                    if block:
                        self._record_event("state_hint_text", block)
                        observation_payload += " " + block
                except Exception as error:
                    self._record_event("state_hint_error", f"step: {error}")
            self._record_event("observation", observation_payload)
            messages.append(
                ChatMessage(
                    role="user",
                    content=self._observation_content(
                        f"{self.config.observation_prefix} {observation_payload}",
                        tool_name,
                        observation_obj,
                    ),
                )
            )
            steps.append(
                AgentStep(
                    step=step_idx,
                    thought=thought_text,
                    action=tool_name,
                    action_input=action_input,
                    observation=observation_obj,
                )
            )
            tool_calls.append(
                ToolInvocation(
                    tool=tool_name,
                    params=dict(action_input),
                    observation=observation_obj,
                )
            )

        if not final_answer and self.config.require_explicit_finish:
            raise AgentExecutionError(
                "Episode failed: explicit finish action is required.",
                partial_steps=steps,
                partial_tool_calls=tool_calls,
            )

        if not final_answer:
            final_answer = "Maximum steps reached. Please call the finish tool with your final answer."

        if self._proc_enabled and self._proc_mem is not None:
            self._proc_steps_final = self._procedure_steps(steps)
        self._record_em_final()
        return AgentResult(
            steps=steps,
            tool_calls=tool_calls,
            final_answer=final_answer,
            raw_responses=raw_responses,
            events=list(self._events),
        )
