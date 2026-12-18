from __future__ import annotations

from dataclasses import dataclass
from typing import Any


ChatContent = str | list[dict[str, Any]]


@dataclass(slots=True)
class ChatMessage:
    """Unified chat message model shared by providers and agent strategies."""

    role: str
    content: ChatContent


__all__ = ["ChatContent", "ChatMessage"]
