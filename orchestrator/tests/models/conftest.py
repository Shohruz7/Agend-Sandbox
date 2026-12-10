from __future__ import annotations

import json
import random
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from agentsandbox.models.openai_compat import DEEPSEEK_FLASH, OpenAICompatibleModel
from agentsandbox.models.prices import PriceTable

KEY = "sk-REDACT-TEST-0123456789abcdef"
# Saturday: DeepSeek off-peak all day.
OFF_PEAK = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", KEY)


def completion(
    *,
    content: str | None = "ok",
    tool_calls: list[dict[str, Any]] | None = None,
    reasoning: str | None = "thinking...",
    finish: str = "stop",
    model: str = "deepseek-v4.1-flash-1017",
    hit: int = 100,
    miss: int = 20,
    out: int = 30,
    reasoning_tokens: int = 10,
) -> dict[str, Any]:
    msg: dict[str, Any] = {"role": "assistant", "content": content}
    if reasoning is not None:
        msg["reasoning_content"] = reasoning
    if tool_calls is not None:
        msg["tool_calls"] = tool_calls
    return {
        "id": "x",
        "object": "chat.completion",
        "model": model,
        "choices": [{"index": 0, "message": msg, "finish_reason": finish}],
        "usage": {
            "prompt_tokens": hit + miss,
            "completion_tokens": out,
            "total_tokens": hit + miss + out,
            "prompt_cache_hit_tokens": hit,
            "prompt_cache_miss_tokens": miss,
            "completion_tokens_details": {"reasoning_tokens": reasoning_tokens},
        },
    }


def ok(data: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, content=json.dumps(data).encode())


class Recorder:
    """A MockTransport handler that replies from a list and keeps every request."""

    def __init__(self, replies: list[httpx.Response | Exception | Callable[[], Any]]) -> None:
        self.replies = list(replies)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if callable(reply):
            result = reply()
            assert isinstance(result, httpx.Response)
            return result
        return reply

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests]


class Sleeps:
    def __init__(self) -> None:
        self.waits: list[float] = []

    async def __call__(self, s: float) -> None:
        self.waits.append(s)


def make_model(handler: Any, *, sleeps: Sleeps | None = None, **kw: Any) -> OpenAICompatibleModel:
    transport = (
        handler if isinstance(handler, httpx.AsyncBaseTransport) else httpx.MockTransport(handler)
    )
    return OpenAICompatibleModel(
        DEEPSEEK_FLASH,
        PriceTable.load(),
        transport=transport,
        sleep=sleeps or Sleeps(),
        rng=random.Random(7),  # noqa: S311 - jitter, seeded for tests
        now=lambda: OFF_PEAK,
        **kw,
    )
