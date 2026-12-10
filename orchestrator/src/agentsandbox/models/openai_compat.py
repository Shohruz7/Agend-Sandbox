"""One adapter for OpenAI-compatible chat-completions APIs, over httpx (ADR 0008).

DeepSeek is the first configuration. Provider quirks live in `ProviderConfig` and in
this module only:
- `reasoning_content` goes back on every later assistant message (DeepSeek returns
  400 without it when tools are used);
- usage has cache-hit and cache-miss input counts;
- while a request waits, the server sends blank lines, so the per-attempt deadline is
  an overall `asyncio.timeout`, not a read timeout that each blank line would reset.

The API key is read from the environment when each attempt is built. It's never
stored on the object, logged, or put in an error message.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx

from agentsandbox.models.errors import (
    MissingApiKey,
    ModelAuthError,
    ModelBalanceError,
    ModelRequestError,
    ModelResponseError,
    ModelUnavailableError,
)
from agentsandbox.models.prices import PriceTable
from agentsandbox.models.types import (
    AssistantMessage,
    Attempt,
    Message,
    Params,
    Response,
    StopReason,
    SystemMessage,
    ToolCall,
    ToolResultMessage,
    ToolSpec,
    Usage,
    UserMessage,
)

log = logging.getLogger(__name__)

_CORE_KEYS = frozenset(
    {"model", "messages", "tools", "tool_choice", "max_tokens", "reasoning_effort", "stream"}
)
_FINISH: dict[str, StopReason] = {
    "stop": "end_turn",
    "tool_calls": "tool_calls",
    "length": "max_tokens",
    "content_filter": "content_filter",
}
# A 200 with one of these carries no answer; DeepSeek uses them for server-side trouble.
_RETRY_FINISH = frozenset({"insufficient_system_resource", "aborted"})
_KEY_LIKE = re.compile(r"sk-[A-Za-z0-9_\-]{8,}")
TOOL_ERROR_PREFIX = "[tool error] "


@dataclass(frozen=True)
class ProviderConfig:
    name: str
    base_url: str
    model: str
    api_key_env: str
    price_model: str
    extra_body: Mapping[str, Any] = field(default_factory=dict)
    send_reasoning_content: bool = True

    def __post_init__(self) -> None:
        clash = _CORE_KEYS & set(self.extra_body)
        if clash:
            raise ValueError(f"extra_body may not override {sorted(clash)}")


DEEPSEEK_FLASH = ProviderConfig(
    name="deepseek",
    base_url="https://api.deepseek.com",
    model="deepseek-flash",
    api_key_env="DEEPSEEK_API_KEY",
    price_model="deepseek-flash",
    extra_body={"thinking": {"type": "enabled"}},
)


class OpenAICompatibleModel:
    def __init__(
        self,
        config: ProviderConfig,
        prices: PriceTable,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: random.Random | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        attempt_deadline_s: float = 300.0,
        max_attempts: int = 5,
        base_wait_s: float = 1.0,
        max_wait_s: float = 60.0,
        require_key: bool = True,
    ) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        self.name = config.model
        self.config = config
        self._prices = prices
        self._transport = transport
        self._sleep = sleep
        self._rng = rng or random.Random()  # noqa: S311 - backoff jitter, not crypto
        self._now = now
        self._deadline = attempt_deadline_s
        self._max_attempts = max_attempts
        self._base_wait = base_wait_s
        self._max_wait = max_wait_s
        # False only for cassette replay, which never reaches the provider.
        self._require_key = require_key

    def request_body(
        self, messages: Sequence[Message], tools: Sequence[ToolSpec], params: Params
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self.config.model,
            "messages": [self._message(m) for m in messages],
            "max_tokens": params.max_tokens,
            "reasoning_effort": params.effort,
            "stream": False,
        }
        if tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.parameters,
                    },
                }
                for t in tools
            ]
            body["tool_choice"] = "auto"
        body.update(self.config.extra_body)
        return body

    async def complete(
        self, messages: Sequence[Message], tools: Sequence[ToolSpec], params: Params
    ) -> Response:
        body = self.request_body(messages, tools, params)
        attempts: list[Attempt] = []
        call_t0 = time.monotonic()
        async with httpx.AsyncClient(
            base_url=self.config.base_url,
            transport=self._transport,
            timeout=httpx.Timeout(self._deadline),
        ) as client:
            for n in range(1, self._max_attempts + 1):
                key = os.environ.get(self.config.api_key_env) or ""
                if not key:
                    if self._require_key:
                        raise MissingApiKey(self.config.api_key_env)
                    key = "replay-no-key"
                started = self._now()
                t0 = time.monotonic()
                retry_after: float | None = None
                try:
                    async with asyncio.timeout(self._deadline):
                        resp = await client.post(
                            "/chat/completions",
                            json=body,
                            headers={"Authorization": f"Bearer {key}"},
                        )
                except TimeoutError:
                    status, error = None, f"no response within {self._deadline:g}s"
                except httpx.TransportError as e:
                    status, error = None, _scrub(f"{type(e).__name__}: {e}", key)
                else:
                    status = resp.status_code
                    if status == 200:
                        data = _json(resp.content)
                        finish = _finish_reason(data)
                        if finish in _RETRY_FINISH:
                            error = f"finish_reason {finish}"
                        else:
                            latency = time.monotonic() - t0
                            attempts.append(Attempt(started, latency, 200, None))
                            return self._response(
                                data, finish, started, attempts, time.monotonic() - call_t0
                            )
                    elif status == 429 or status >= 500:
                        error = f"HTTP {status}: {_error_text(resp, key)}"
                        retry_after = _retry_after(resp)
                    else:
                        attempts.append(
                            Attempt(started, time.monotonic() - t0, status, _error_text(resp, key))
                        )
                        raise _client_error(self.config.name, status, _error_text(resp, key))
                latency = time.monotonic() - t0
                if n == self._max_attempts:
                    attempts.append(Attempt(started, latency, status, error))
                    raise ModelUnavailableError(
                        f"{self.config.name}: {n} attempts failed; last: {error}",
                        attempts=attempts,
                    )
                wait = self._wait(n, retry_after)
                attempts.append(Attempt(started, latency, status, error, wait))
                log.warning(
                    "%s attempt %d/%d failed (%s); retrying in %.1fs",
                    self.config.name,
                    n,
                    self._max_attempts,
                    error,
                    wait,
                )
                await self._sleep(wait)
        raise AssertionError("unreachable")  # pragma: no cover

    def _wait(self, attempt: int, retry_after: float | None) -> float:
        if retry_after is not None:
            return min(self._max_wait, max(0.0, retry_after))
        ceiling = min(self._max_wait, self._base_wait * 2 ** (attempt - 1))
        return self._rng.uniform(0.0, ceiling)

    def _message(self, m: Message) -> dict[str, Any]:
        if isinstance(m, SystemMessage):
            return {"role": "system", "content": m.text}
        if isinstance(m, UserMessage):
            return {"role": "user", "content": m.text}
        if isinstance(m, ToolResultMessage):
            content = TOOL_ERROR_PREFIX + m.content if m.is_error else m.content
            return {"role": "tool", "tool_call_id": m.tool_call_id, "content": content}
        out: dict[str, Any] = {"role": "assistant", "content": m.text or ""}
        if m.tool_calls:
            out["tool_calls"] = [
                {
                    "id": c.id,
                    "type": "function",
                    "function": {"name": c.name, "arguments": c.raw_arguments},
                }
                for c in m.tool_calls
            ]
        if self.config.send_reasoning_content and m.reasoning_content is not None:
            out["reasoning_content"] = m.reasoning_content
        return out

    def _response(
        self,
        data: dict[str, Any],
        finish: str,
        started: datetime,
        attempts: list[Attempt],
        latency: float,
    ) -> Response:
        stop = _FINISH.get(finish)
        if stop is None:
            raise ModelResponseError(f"unknown finish_reason {finish!r}")
        try:
            msg = data["choices"][0]["message"]
            model_returned = data["model"]
            usage = _usage(data["usage"])
        except (KeyError, IndexError, TypeError) as e:
            raise ModelResponseError(f"response is missing {e}: {_excerpt(data)}") from e
        if not isinstance(model_returned, str) or not isinstance(msg, dict):
            raise ModelResponseError(f"malformed response: {_excerpt(data)}")
        calls = tuple(_tool_call(c) for c in msg.get("tool_calls") or [])
        text = msg.get("content")
        reasoning = msg.get("reasoning_content")
        cost, window = self._prices.cost(self.config.price_model, usage, started)
        return Response(
            message=AssistantMessage(
                text=text if isinstance(text, str) else None,
                tool_calls=calls,
                reasoning_content=reasoning if isinstance(reasoning, str) else None,
            ),
            stop_reason=stop,
            usage=usage,
            cost_usd=cost,
            price_window=window,
            model_requested=self.config.model,
            model_returned=model_returned,
            latency_s=latency,
            attempts=tuple(attempts),
        )


def _json(content: bytes) -> dict[str, Any]:
    try:
        data = json.loads(content)  # skips the leading keep-alive blank lines
    except ValueError as e:
        raise ModelResponseError(f"response is not JSON: {content[:200]!r}") from e
    if not isinstance(data, dict):
        raise ModelResponseError(f"response is not a JSON object: {content[:200]!r}")
    return data


def _finish_reason(data: dict[str, Any]) -> str:
    try:
        finish = data["choices"][0]["finish_reason"]
    except (KeyError, IndexError, TypeError) as e:
        raise ModelResponseError(f"response has no finish_reason: {_excerpt(data)}") from e
    if not isinstance(finish, str):
        raise ModelResponseError(f"finish_reason is not a string: {_excerpt(data)}")
    return finish


def _usage(u: Any) -> Usage:
    if not isinstance(u, dict):
        raise TypeError("usage")
    output = int(u["completion_tokens"])
    if "prompt_cache_hit_tokens" in u or "prompt_cache_miss_tokens" in u:
        hit = int(u.get("prompt_cache_hit_tokens", 0))
        miss = int(u.get("prompt_cache_miss_tokens", 0))
    else:  # plain OpenAI shape
        prompt = int(u["prompt_tokens"])
        hit = int((u.get("prompt_tokens_details") or {}).get("cached_tokens", 0))
        miss = prompt - hit
    reasoning = int((u.get("completion_tokens_details") or {}).get("reasoning_tokens", 0))
    return Usage(input_cache_hit=hit, input_cache_miss=miss, output=output, reasoning=reasoning)


def _tool_call(c: Any) -> ToolCall:
    try:
        cid, fn = c["id"], c["function"]
        name, raw = fn["name"], fn.get("arguments", "")
    except (KeyError, TypeError) as e:
        raise ModelResponseError(f"malformed tool call: {str(c)[:200]}") from e
    if not isinstance(raw, str):
        raw = json.dumps(raw)
    if raw.strip() == "":
        return ToolCall(id=cid, name=name, arguments={}, raw_arguments=raw)
    try:
        args = json.loads(raw)
    except ValueError as e:
        return ToolCall(cid, name, None, raw, f"arguments are not valid JSON: {e}")
    if not isinstance(args, dict):
        return ToolCall(cid, name, None, raw, "arguments must be a JSON object")
    return ToolCall(cid, name, args, raw)


def _client_error(provider: str, status: int, text: str) -> ModelRequestError:
    msg = f"{provider}: HTTP {status}: {text}"
    if status == 401:
        return ModelAuthError(msg, status=status)
    if status == 402:
        return ModelBalanceError(msg, status=status)
    return ModelRequestError(msg, status=status)


def _error_text(resp: httpx.Response, key: str) -> str:
    try:
        data = json.loads(resp.content)
        err = data.get("error", data) if isinstance(data, dict) else data
        text = err.get("message", str(err)) if isinstance(err, dict) else str(err)
    except ValueError:
        text = resp.content[:300].decode("utf-8", "replace")
    return _scrub(str(text)[:300], key)


def _retry_after(resp: httpx.Response) -> float | None:
    value = resp.headers.get("retry-after")
    if value is None:
        return None
    try:
        return float(value)
    except ValueError:
        return None  # an HTTP date; fall back to our own backoff


def _scrub(text: str, key: str) -> str:
    """Remove the key, and anything that looks like one, from text bound for errors or logs."""
    if key:
        text = text.replace(key, "[redacted]")
    return _KEY_LIKE.sub("sk-[redacted]", text)


def _excerpt(data: Any) -> str:
    return json.dumps(data)[:300]
