"""The one interface every model (real adapter or fake) implements (SPEC §6.7)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from agentsandbox.models.types import Message, Params, Response, ToolSpec


class Model(Protocol):
    """`complete` returns the assistant's next message with usage and cost."""

    name: str

    async def complete(
        self, messages: Sequence[Message], tools: Sequence[ToolSpec], params: Params
    ) -> Response: ...
