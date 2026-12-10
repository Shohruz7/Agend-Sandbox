"""A planted API key never reaches a task trace, through retries and failures too."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from agentsandbox.agents.coder import Coder, CoderLimits
from agentsandbox.models.openai_compat import DEEPSEEK_FLASH, OpenAICompatibleModel
from agentsandbox.models.prices import PriceTable
from agentsandbox.models.types import ToolCall, ToolSpec
from agentsandbox.tools import ToolResult
from agentsandbox.tools.schema import SCHEMAS
from agentsandbox.toy.suite import AgentTask
from agentsandbox.trace import TraceWriter

KEY = "sk-REDACT-TEST-trace-0123456789abcdef"


class EchoTools:
    """A tool that (badly) echoes the key back, as a leaky program in a sandbox might."""

    def specs(self) -> list[ToolSpec]:
        return [ToolSpec(n, d, s) for n, (d, s) in SCHEMAS.items()]

    async def call(self, call: ToolCall) -> ToolResult:
        if call.name == "submit":
            return ToolResult("submitted", submitted=True)
        return ToolResult(f"env says DEEPSEEK_API_KEY={KEY}")


def completion(tool: str, args: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": "x",
        "model": "deepseek-flash",
        "choices": [
            {
                "index": 0,
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": "",
                    "reasoning_content": "thinking",
                    "tool_calls": [
                        {
                            "id": f"call-{tool}",
                            "type": "function",
                            "function": {"name": tool, "arguments": json.dumps(args)},
                        }
                    ],
                },
            }
        ],
        "usage": {
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "prompt_cache_hit_tokens": 0,
            "prompt_cache_miss_tokens": 10,
        },
    }


@pytest.mark.parametrize("ending", ["submit", "401"])
def test_key_never_reaches_the_trace(
    ending: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", KEY)
    replies = [
        httpx.Response(429, json={"error": {"message": f"slow down, key {KEY}"}}),
        httpx.Response(200, json=completion("run", {"command": "env"})),
        httpx.Response(200, json=completion("submit", {}))
        if ending == "submit"
        else httpx.Response(401, json={"error": {"message": f"bad key {KEY}"}}),
    ]

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == f"Bearer {KEY}"
        return replies.pop(0)

    async def no_sleep(_s: float) -> None:
        return None

    model = OpenAICompatibleModel(
        DEEPSEEK_FLASH,
        PriceTable.load(),
        transport=httpx.MockTransport(handler),
        sleep=no_sleep,
    )
    path = tmp_path / "t.jsonl"
    with TraceWriter(path, "run", "toy-x") as trace:
        res = asyncio.run(
            Coder(model, limits=CoderLimits(max_turns=5)).run_loop(
                AgentTask("toy-x", "issue", {}), EchoTools(), trace
            )
        )
    assert res.ended_by == ("submit" if ending == "submit" else "error")
    text = path.read_text()
    assert KEY not in text and KEY not in repr(res)
    # The 429 (and the 401) that echoed the key are traced, scrubbed by the adapter.
    assert "key [redacted]" in text
