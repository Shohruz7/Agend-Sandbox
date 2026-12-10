"""Provider-neutral message, tool and response types (ADR 0008).

Adapters convert these to and from the provider's wire format; nothing outside
an adapter sees provider JSON.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

StopReason = Literal["end_turn", "tool_calls", "max_tokens", "content_filter"]
Effort = Literal["low", "high", "max"]
PriceWindow = Literal["peak", "off_peak", "flat"]


@dataclass(frozen=True)
class ToolSpec:
    """A function the model may call. `parameters` is a JSON schema object."""

    name: str
    description: str
    parameters: dict[str, Any]


@dataclass(frozen=True)
class ToolCall:
    """A tool call from the model.

    `arguments` is None, and `error` says why, when the model sent arguments that
    aren't a JSON object. The loop returns that to the model as a tool error.
    """

    id: str
    name: str
    arguments: dict[str, Any] | None
    raw_arguments: str
    error: str | None = None


@dataclass(frozen=True)
class SystemMessage:
    text: str


@dataclass(frozen=True)
class UserMessage:
    text: str


@dataclass(frozen=True)
class AssistantMessage:
    """What the model said. `reasoning_content` is kept so it can be sent back:
    DeepSeek returns 400 if it's missing from later requests when tools are used."""

    text: str | None
    tool_calls: tuple[ToolCall, ...] = ()
    reasoning_content: str | None = None


@dataclass(frozen=True)
class ToolResultMessage:
    tool_call_id: str
    content: str
    is_error: bool = False


Message = SystemMessage | UserMessage | AssistantMessage | ToolResultMessage


@dataclass(frozen=True)
class Params:
    max_tokens: int = 16000
    effort: Effort = "high"


@dataclass(frozen=True)
class Usage:
    """Token counts for one call. `reasoning` is part of `output`, not extra."""

    input_cache_hit: int
    input_cache_miss: int
    output: int
    reasoning: int = 0

    @property
    def input(self) -> int:
        return self.input_cache_hit + self.input_cache_miss


@dataclass(frozen=True)
class Attempt:
    """One HTTP attempt. `wait_s` is the backoff slept after it (0 for the last)."""

    started_at: datetime
    latency_s: float
    status: int | None
    error: str | None
    wait_s: float = 0.0


@dataclass(frozen=True)
class Response:
    message: AssistantMessage
    stop_reason: StopReason
    usage: Usage
    cost_usd: float
    price_window: PriceWindow
    model_requested: str
    model_returned: str
    latency_s: float
    attempts: tuple[Attempt, ...] = field(default=())
