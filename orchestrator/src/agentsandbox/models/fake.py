"""A scripted model for tests and chaos runs (SPEC §6.7, ADR 0008).

It replays a fixed list of steps, so the whole pipeline runs deterministically and
for free. A script that runs out raises `ScriptExhausted` instead of improvising.

Script file (JSON):
    {"version": 1, "steps": [
        {"tool_calls": [{"name": "read_file", "arguments": {"path": "a.py"}}]},
        {"text": "done", "expect_messages": 4, "usage": {"input_cache_miss": 10, "output": 5}}
    ]}
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agentsandbox.models.errors import ModelError
from agentsandbox.models.prices import PriceTable
from agentsandbox.models.types import (
    AssistantMessage,
    Message,
    Params,
    Response,
    ToolCall,
    ToolSpec,
    Usage,
)

SCRIPT_VERSION = 1
_USAGE_KEYS = ("input_cache_hit", "input_cache_miss", "output", "reasoning")


class ScriptExhausted(ModelError):
    """The model was asked for more steps than its script has."""


class ScriptMismatch(ModelError):
    """The loop drifted from what the script expects (wrong message count, unknown tool)."""


@dataclass(frozen=True)
class FakeToolCall:
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class FakeStep:
    text: str | None = None
    tool_calls: tuple[FakeToolCall, ...] = ()
    usage: Usage = field(default_factory=lambda: Usage(0, 0, 0))
    # If set, the request must carry exactly this many messages; catches a script
    # that has drifted from the loop it drives.
    expect_messages: int | None = None


class FakeModel:
    def __init__(
        self,
        script: Sequence[FakeStep],
        *,
        name: str = "fake",
        prices: PriceTable | None = None,
        label: str = "script",
    ) -> None:
        if not script:
            raise ValueError("a fake model needs at least one step")
        self.name = name
        self._steps = tuple(script)
        self._prices = prices
        self._label = label
        self._next = 0

    @classmethod
    def from_file(cls, path: Path, **kw: Any) -> FakeModel:
        data = json.loads(path.read_text())
        kw.setdefault("label", str(path))
        return cls(parse_script(data), **kw)

    @property
    def steps_used(self) -> int:
        return self._next

    def remaining(self) -> int:
        return len(self._steps) - self._next

    async def complete(
        self, messages: Sequence[Message], tools: Sequence[ToolSpec], params: Params
    ) -> Response:
        n = self._next
        if n >= len(self._steps):
            raise ScriptExhausted(
                f"{self._label}: asked for step {n + 1} but the script has {len(self._steps)}"
            )
        step = self._steps[n]
        if step.expect_messages is not None and len(messages) != step.expect_messages:
            raise ScriptMismatch(
                f"{self._label}: step {n + 1} expects {step.expect_messages} messages, "
                f"got {len(messages)}"
            )
        known = {t.name for t in tools}
        for c in step.tool_calls:
            if known and c.name not in known:
                raise ScriptMismatch(f"{self._label}: step {n + 1} calls unknown tool {c.name!r}")
        self._next += 1
        calls = tuple(
            ToolCall(
                id=f"fake-{n + 1}-{i + 1}",
                name=c.name,
                arguments=dict(c.arguments),
                raw_arguments=json.dumps(c.arguments, sort_keys=True),
            )
            for i, c in enumerate(step.tool_calls)
        )
        prices = self._prices or PriceTable.load()
        cost, window = prices.cost(self.name, step.usage, datetime.now(UTC))
        return Response(
            message=AssistantMessage(text=step.text, tool_calls=calls),
            stop_reason="tool_calls" if calls else "end_turn",
            usage=step.usage,
            cost_usd=cost,
            price_window=window,
            model_requested=self.name,
            model_returned=self.name,
            latency_s=0.0,
        )


def parse_script(data: Any) -> list[FakeStep]:
    if not isinstance(data, Mapping) or data.get("version") != SCRIPT_VERSION:
        raise ValueError(f"fake script must be an object with version {SCRIPT_VERSION}")
    raw_steps = data.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise ValueError("fake script needs a non-empty steps list")
    return [_step(i + 1, s) for i, s in enumerate(raw_steps)]


def _step(n: int, s: Any) -> FakeStep:
    if not isinstance(s, Mapping):
        raise ValueError(f"step {n} must be an object")
    unknown = set(s) - {"text", "tool_calls", "usage", "expect_messages"}
    if unknown:
        raise ValueError(f"step {n}: unknown keys {sorted(unknown)}")
    text = s.get("text")
    if text is not None and not isinstance(text, str):
        raise ValueError(f"step {n}: text must be a string")
    calls = []
    for c in s.get("tool_calls", []):
        if (
            not isinstance(c, Mapping)
            or not isinstance(c.get("name"), str)
            or not isinstance(c.get("arguments", {}), Mapping)
        ):
            raise ValueError(f"step {n}: each tool call needs a name and an arguments object")
        calls.append(FakeToolCall(c["name"], dict(c.get("arguments", {}))))
    if text is None and not calls:
        raise ValueError(f"step {n}: needs text or tool_calls")
    u = s.get("usage", {})
    if not isinstance(u, Mapping) or set(u) - set(_USAGE_KEYS):
        raise ValueError(f"step {n}: usage keys are {_USAGE_KEYS}")
    usage = Usage(**{k: int(u.get(k, 0)) for k in _USAGE_KEYS})
    expect = s.get("expect_messages")
    if expect is not None and (not isinstance(expect, int) or expect < 1):
        raise ValueError(f"step {n}: expect_messages must be a positive integer")
    return FakeStep(text=text, tool_calls=tuple(calls), usage=usage, expect_messages=expect)
