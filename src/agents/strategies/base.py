from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Protocol

from src.agents.types import ChatMessage


class AgentExecutionError(RuntimeError):
    """Raised when an episode run fails.

    Raise sites that already collected steps may attach them as
    ``partial_steps`` / ``partial_tool_calls`` so callers can record what the
    agent was doing before the failure (e.g. a run that exhausted max_steps
    without an explicit finish).
    """

    def __init__(self, message: str, *, partial_steps=None, partial_tool_calls=None):
        super().__init__(message)
        self.partial_steps = list(partial_steps or [])
        self.partial_tool_calls = list(partial_tool_calls or [])


@dataclass(slots=True)
class AgentStep:
    step: int
    thought: Optional[str]
    action: Optional[str]
    action_input: Optional[Dict[str, Any]]
    observation: Optional[Any]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "step": self.step,
            "thought": self.thought,
            "action": self.action,
            "action_input": self.action_input,
            "observation": self.observation,
        }


@dataclass(slots=True)
class ToolInvocation:
    tool: str
    params: Dict[str, Any]
    observation: Any

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tool": self.tool,
            "params": self.params,
            "observation": self.observation,
        }


@dataclass(slots=True)
class AgentResult:
    steps: List[AgentStep]
    tool_calls: List[ToolInvocation]
    final_answer: str
    raw_responses: List[str]
    events: List[Dict[str, Any]] = field(default_factory=list)


class AgentStrategy(Protocol):
    def run(
        self,
        user_query: str,
        *,
        user_location: Optional[str] = None,
        current_time: Optional[str] = None,
        image_path: Optional[str] = None,
        audio_path: Optional[str] = None,
    ) -> AgentResult: ...


__all__ = [
    "AgentStrategy",
    "AgentResult",
    "AgentStep",
    "ToolInvocation",
    "ChatMessage",
    "AgentExecutionError",
]
