"""A scripted model for tests and chaos runs (SPEC §6.7, ADR 0008).

It replays a fixed list of steps, so the whole pipeline runs deterministically and
for free. A script that runs out raises `ScriptExhausted` instead of improvising.

The step is picked by the turn, not by a counter: a request carrying k assistant
messages gets step k+1 (ADR 0003). A task resumed after a crash asks again for the
turn it was on and gets the same reply, so a resumed run matches a crash-free one.

Script file (JSON):
    {"version": 1, "steps": [
        {"tool_calls": [{"name": "read_file", "arguments": {"path": "a.py"}}]},
        {"text": "done", "expect_messages": 4, "usage": {"input_cache_miss": 10, "output": 5}}
    ]}

Failure paths can be scripted too: a tool call with `raw_arguments` (sent as is, even
if it isn't valid JSON), a `stop_reason` such as `max_tokens`, `reasoning_content`,
and `allow_unknown_tool` for a call to a tool the loop doesn't offer.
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
    StopReason,
    ToolCall,
    ToolSpec,
    Usage,
    parse_tool_arguments,
    turn_of,
)

SCRIPT_VERSION = 1
_USAGE_KEYS = ("input_cache_hit", "input_cache_miss", "output", "reasoning")
_STOP_REASONS = ("end_turn", "tool_calls", "max_tokens", "content_filter")
_STEP_KEYS = {
    "text",
    "tool_calls",
    "usage",
    "expect_messages",
    "stop_reason",
    "reasoning_content",
    "allow_unknown_tool",
}


class ScriptExhausted(ModelError):
    """The model was asked for more steps than its script has."""


class ScriptMismatch(ModelError):
    """The loop drifted from what the script expects (wrong message count, unknown tool)."""


@dataclass(frozen=True)
class FakeToolCall:
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    # If set, sent exactly as written instead of `arguments` (for malformed-JSON paths).
    raw_arguments: str | None = None


@dataclass(frozen=True)
class FakeStep:
    text: str | None = None
    tool_calls: tuple[FakeToolCall, ...] = ()
    usage: Usage = field(default_factory=lambda: Usage(0, 0, 0))
    # If set, the request must carry exactly this many messages; catches a script
    # that has drifted from the loop it drives.
    expect_messages: int | None = None
    stop_reason: StopReason | None = None  # default: tool_calls if any, else end_turn
    reasoning_content: str | None = None
    allow_unknown_tool: bool = False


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
        self._prices = prices or PriceTable.load()
        self._label = label
        self._served: set[int] = set()

    @classmethod
    def from_file(cls, path: Path, **kw: Any) -> FakeModel:
        data = json.loads(path.read_text())
        kw.setdefault("label", str(path))
        return cls(parse_script(data), **kw)

    @property
    def steps_used(self) -> int:
        """How many distinct steps have been served at least once."""
        return len(self._served)

    def remaining(self) -> int:
        return len(self._steps) - len(self._served)

    async def complete(
        self, messages: Sequence[Message], tools: Sequence[ToolSpec], params: Params
    ) -> Response:
        n = turn_of(messages)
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
            if known and c.name not in known and not step.allow_unknown_tool:
                raise ScriptMismatch(f"{self._label}: step {n + 1} calls unknown tool {c.name!r}")
        self._served.add(n)
        calls = tuple(_call(f"fake-{n + 1}-{i + 1}", c) for i, c in enumerate(step.tool_calls))
        cost, window = self._prices.cost(self.name, step.usage, datetime.now(UTC))
        return Response(
            message=AssistantMessage(
                text=step.text, tool_calls=calls, reasoning_content=step.reasoning_content
            ),
            stop_reason=step.stop_reason or ("tool_calls" if calls else "end_turn"),
            usage=step.usage,
            cost_usd=cost,
            price_window=window,
            model_requested=self.name,
            model_returned=self.name,
            latency_s=0.0,
        )


def _call(call_id: str, c: FakeToolCall) -> ToolCall:
    if c.raw_arguments is not None:
        args, error = parse_tool_arguments(c.raw_arguments)
        return ToolCall(call_id, c.name, args, c.raw_arguments, error)
    raw = json.dumps(c.arguments, sort_keys=True)
    return ToolCall(call_id, c.name, dict(c.arguments), raw)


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
    unknown = set(s) - _STEP_KEYS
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
            or not isinstance(c.get("raw_arguments", ""), str)
        ):
            raise ValueError(f"step {n}: each tool call needs a name and an arguments object")
        calls.append(FakeToolCall(c["name"], dict(c.get("arguments", {})), c.get("raw_arguments")))
    if text is None and not calls:
        raise ValueError(f"step {n}: needs text or tool_calls")
    u = s.get("usage", {})
    if not isinstance(u, Mapping) or set(u) - set(_USAGE_KEYS):
        raise ValueError(f"step {n}: usage keys are {_USAGE_KEYS}")
    usage = Usage(**{k: int(u.get(k, 0)) for k in _USAGE_KEYS})
    expect = s.get("expect_messages")
    if expect is not None and (not isinstance(expect, int) or expect < 1):
        raise ValueError(f"step {n}: expect_messages must be a positive integer")
    stop = s.get("stop_reason")
    if stop is not None and stop not in _STOP_REASONS:
        raise ValueError(f"step {n}: stop_reason must be one of {_STOP_REASONS}")
    reasoning = s.get("reasoning_content")
    if reasoning is not None and not isinstance(reasoning, str):
        raise ValueError(f"step {n}: reasoning_content must be a string")
    allow = s.get("allow_unknown_tool", False)
    if not isinstance(allow, bool):
        raise ValueError(f"step {n}: allow_unknown_tool must be true or false")
    return FakeStep(
        text=text,
        tool_calls=tuple(calls),
        usage=usage,
        expect_messages=expect,
        stop_reason=stop,
        reasoning_content=reasoning,
        allow_unknown_tool=allow,
    )
