from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Protocol

from src.agents.strategies import AgentResult, AgentStrategy


@dataclass(slots=True)
class EpisodeContext:
    query: str
    user_location: Optional[str]
    current_time: Optional[str]
    queries: Optional[list[str]] = None
    image_path: Optional[str] = None
    image_paths: Optional[list[str]] = None
    audio_path: Optional[str] = None
    # Real-world episodes (meta.real_world): the scene is a video clip whose
    # audio track carries the spoken request; attached instead of the
    # still-image + wav pair used by the synthetic benchmark.
    video_path: Optional[str] = None
    # When ``marked_hint`` is on, each get_room_devices result also shows the
    # marked room image plus the marker-number -> device mapping.
    marked_image_path: Optional[str] = None
    device_markers: Optional[list[dict]] = None
    marked_hint: bool = False
    # Pre-rendered DoA image (ss/doa_image.png): each estimate_doa result also
    # shows the room image with every sound's direction box drawn and badged
    # with its device_label badge.
    doa_image_path: Optional[str] = None
    # Image selected by estimate_pointing (oracle default or learned candidate).
    pointing_image_path: Optional[str] = None
    # Pre-rendered people image (tool_cache/oracle mirror): each
    # people_detection result also shows the room with P-badged person boxes.
    people_image_path: Optional[str] = None


@dataclass(slots=True)
class StrategyArtifacts:
    agent_result: AgentResult
    storage_payload: Dict[str, Any]
    evaluation_payload: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.evaluation_payload.setdefault("strategy_output", self.storage_payload)

        steps = self.evaluation_payload.get("steps")
        if not isinstance(steps, list):
            raise ValueError(
                "StrategyArtifacts.evaluation_payload.steps must be a list"
            )

        trace_type = self.evaluation_payload.get("trace_type")
        if not isinstance(trace_type, str) or not trace_type:
            raise ValueError(
                "StrategyArtifacts.evaluation_payload.trace_type must be a non-empty string"
            )

        final_answer = self.storage_payload.get("final_answer")
        if isinstance(final_answer, str):
            self.evaluation_payload.setdefault("final_answer", final_answer)


class StrategyAdapter(Protocol):
    def run(self, agent: AgentStrategy, ctx: EpisodeContext) -> StrategyArtifacts: ...


class ReActStrategyAdapter:
    def run(self, agent: AgentStrategy, ctx: EpisodeContext) -> StrategyArtifacts:
        result = agent.run(
            ctx.query,
            user_location=ctx.user_location,
            current_time=ctx.current_time,
            image_path=ctx.image_path,
            image_paths=ctx.image_paths,
            audio_path=ctx.audio_path,
            video_path=ctx.video_path,
            marked_image_path=ctx.marked_image_path,
            device_markers=ctx.device_markers,
            marked_hint=ctx.marked_hint,
            doa_image_path=ctx.doa_image_path,
            pointing_image_path=ctx.pointing_image_path,
            people_image_path=ctx.people_image_path,
        )

        steps = [step.to_dict() for step in result.steps]
        storage_payload = {
            "steps": steps,
            "trace_type": "react",
            "raw_responses": list(result.raw_responses),
            "final_answer": result.final_answer,
        }
        # EPM runs (SIMUHOME_PROCEDURES): persist the evidence-memory final
        # ctx and the procedure_active / procedure_state / procedure_verify /
        # procedure_final / procedure_error traces. Extra storage keys are
        # persisted verbatim by the runner.
        em_events = [
            event
            for event in result.events
            if str(event.get("event", "")).startswith(
                ("evidence_memory", "procedure_")
            )
        ]
        if em_events:
            storage_payload["evidence_memory"] = em_events
        # EPM v6 (SIMUHOME_OBSERVE_FIRST): the step-0 tool-free scene
        # observation -- persisted top-level so build_experience can read it
        # as the row's `observe` field.
        obs_events = [
            event for event in result.events
            if str(event.get("event", "")) == "self_observation"
        ]
        if obs_events:
            storage_payload["self_observation"] = str(obs_events[-1].get("payload") or "")
        evaluation_payload = {
            "steps": steps,
            "trace_type": "react",
        }

        return StrategyArtifacts(
            agent_result=result,
            storage_payload=storage_payload,
            evaluation_payload=evaluation_payload,
        )


class HiAgentAdapter:
    def run(self, agent: AgentStrategy, ctx: EpisodeContext) -> StrategyArtifacts:
        result = agent.run(
            ctx.query,
            user_location=ctx.user_location,
            current_time=ctx.current_time,
            image_path=ctx.image_path,
            audio_path=ctx.audio_path,
        )

        steps = [step.to_dict() for step in result.steps]
        logs = list(result.events)

        storage_payload = {
            "steps": steps,
            "trace_type": "hi_agent",
            "hi_agent_logs": logs,
            "hi_agent_raw_responses": list(result.raw_responses),
            "final_answer": result.final_answer,
        }
        evaluation_payload = {
            "hi_agent_logs": logs,
            "steps": steps,
            "trace_type": "hi_agent",
        }

        return StrategyArtifacts(
            agent_result=result,
            storage_payload=storage_payload,
            evaluation_payload=evaluation_payload,
        )


def get_strategy_adapter(strategy: Optional[str]) -> StrategyAdapter:
    key = (strategy or "react").lower()
    if key in ("react", "react-agent"):
        return ReActStrategyAdapter()
    if key in ("hi_agent", "hiagent", "hi-agent"):
        return HiAgentAdapter()

    raise ValueError(f"Unsupported strategy adapter for '{strategy}'.")
