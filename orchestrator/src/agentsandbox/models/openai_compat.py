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
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

import httpx

from agentsandbox.models.errors import (
    MissingApiKey,
    ModelAuthError,
    ModelBalanceError,
    ModelError,
    ModelRequestError,
    ModelResponseError,
    ModelUnavailableError,
    UnknownModelPrice,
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
    parse_tool_arguments,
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
# Retried, as ADR 0008 (and its M4a amendment) lists them. Other 5xx fail at once
# with ModelUnavailableError.
_RETRY_STATUS = frozenset({429, 500, 502, 503, 504})
# A 200 with one of these carries no answer: server-side trouble or a dropped request.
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
# The fallback model (ADR 0008): the same adapter, one config entry away.
DEEPSEEK_V4_PRO = replace(DEEPSEEK_FLASH, model="deepseek-v4-pro", price_model="deepseek-v4-pro")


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
        if config.price_model not in prices.models():
            # Checked up front: finding out after a paid call would lose its answer.
            raise UnknownModelPrice(f"no price for model {config.price_model!r} in the price table")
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
        attempts: list[Attempt] = []
        try:
            return await self._complete(self.request_body(messages, tools, params), attempts)
        except ModelError as e:
            if not e.attempts:
                e.attempts = tuple(attempts)
            raise

    async def _complete(self, body: dict[str, Any], attempts: list[Attempt]) -> Response:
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
                usage: Usage | None = None
                cost = 0.0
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
                except httpx.RequestError as e:  # decoding, redirects: not transient
                    attempts.append(Attempt(started, time.monotonic() - t0, None, type(e).__name__))
                    raise ModelResponseError(
                        _scrub(f"{self.config.name}: {type(e).__name__}: {e}", key)
                    ) from e
                else:
                    status = resp.status_code
                    latency = time.monotonic() - t0
                    if status == 200:
                        try:
                            data = _json(resp.content)
                            finish = _finish_reason(data)
                            if finish in _RETRY_FINISH:
                                usage = _usage_or_none(data)
                                if usage is not None:
                                    cost = self._prices.cost(
                                        self.config.price_model, usage, started
                                    )[0]
                                error = f"finish_reason {finish}"
                            else:
                                return self._response(
                                    data, finish, started, latency, attempts, call_t0
                                )
                        except ModelResponseError as e:
                            attempts.append(Attempt(started, latency, 200, str(e)[:200]))
                            raise
                    elif status in _RETRY_STATUS:
                        error = f"HTTP {status}: {_error_text(resp, key)}"
                        retry_after = _retry_after(resp)
                    else:
                        text = _error_text(resp, key)
                        attempts.append(Attempt(started, latency, status, text))
                        if status >= 500:
                            raise ModelUnavailableError(
                                f"{self.config.name}: HTTP {status} (not retried): {text}"
                            )
                        raise _client_error(self.config.name, status, text)
                latency = time.monotonic() - t0
                if n == self._max_attempts:
                    attempts.append(Attempt(started, latency, status, error, 0.0, usage, cost))
                    raise ModelUnavailableError(
                        f"{self.config.name}: {n} attempts failed; last: {error}",
                        attempts=attempts,
                    )
                wait = self._wait(n, retry_after)
                attempts.append(Attempt(started, latency, status, error, wait, usage, cost))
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
        latency: float,
        attempts: list[Attempt],
        call_t0: float,
    ) -> Response:
        """Parse a 200 answer. Appends the answering attempt to `attempts`."""
        stop = _FINISH.get(finish)
        if stop is None:
            raise ModelResponseError(f"unknown finish_reason {finish!r}")
        try:
            msg = data["choices"][0]["message"]
            model_returned = data["model"]
        except (KeyError, IndexError, TypeError) as e:
            raise ModelResponseError(f"response is missing {e}: {_excerpt(data)}") from e
        if not isinstance(model_returned, str) or not isinstance(msg, dict):
            raise ModelResponseError(f"malformed response: {_excerpt(data)}")
        usage = _usage(data.get("usage"))
        raw_calls = msg.get("tool_calls") or []
        if not isinstance(raw_calls, list):
            raise ModelResponseError(f"tool_calls is not a list: {_excerpt(data)}")
        calls = tuple(_tool_call(c) for c in raw_calls)
        text = msg.get("content")
        reasoning = msg.get("reasoning_content")
        cost, window = self._prices.cost(self.config.price_model, usage, started)
        attempts.append(Attempt(started, latency, 200, None, 0.0, usage, cost))
        return Response(
            message=AssistantMessage(
                text=text if isinstance(text, str) else None,
                tool_calls=calls,
                reasoning_content=reasoning if isinstance(reasoning, str) else None,
            ),
            stop_reason=stop,
            usage=usage,
            cost_usd=sum(a.cost_usd for a in attempts),
            price_window=window,
            model_requested=self.config.model,
            model_returned=model_returned,
            latency_s=time.monotonic() - call_t0,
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


def _count(d: dict[str, Any], key: str) -> int | None:
    v = d.get(key)
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, int) or v < 0:
        raise ModelResponseError(f"usage.{key} is not a token count: {v!r}")
    return v


def _details(d: dict[str, Any], key: str) -> dict[str, Any]:
    v = d.get(key)
    if v is None:
        return {}
    if not isinstance(v, dict):
        raise ModelResponseError(f"usage.{key} is not an object: {v!r}")
    return v


def _usage(u: Any) -> Usage:
    """Usage from DeepSeek's shape (cache hit/miss) or plain OpenAI's (cached_tokens).

    Input is never undercounted: a missing half is derived from prompt_tokens, and
    counts that don't add up are an error rather than a guess.
    """
    if not isinstance(u, dict):
        raise ModelResponseError("response has no usage object")
    output = _count(u, "completion_tokens")
    if output is None:
        raise ModelResponseError("usage.completion_tokens is missing")
    prompt = _count(u, "prompt_tokens")
    hit = _count(u, "prompt_cache_hit_tokens")
    miss = _count(u, "prompt_cache_miss_tokens")
    if hit is None and miss is None:
        hit = _count(_details(u, "prompt_tokens_details"), "cached_tokens") or 0
    if hit is None:
        if prompt is None or miss is None:
            raise ModelResponseError("usage has neither both cache counts nor prompt_tokens")
        hit = prompt - miss
    if miss is None:
        if prompt is None:
            raise ModelResponseError("usage has neither both cache counts nor prompt_tokens")
        miss = prompt - hit
    if hit < 0 or miss < 0 or (prompt is not None and hit + miss != prompt):
        raise ModelResponseError(
            f"usage doesn't add up: hit {hit} + miss {miss} != prompt_tokens {prompt}"
        )
    reasoning = _count(_details(u, "completion_tokens_details"), "reasoning_tokens") or 0
    return Usage(input_cache_hit=hit, input_cache_miss=miss, output=output, reasoning=reasoning)


def _usage_or_none(data: dict[str, Any]) -> Usage | None:
    try:
        return _usage(data.get("usage"))
    except ModelResponseError:
        return None


def _tool_call(c: Any) -> ToolCall:
    try:
        cid, fn = c["id"], c["function"]
        name, raw = fn["name"], fn.get("arguments", "")
    except (KeyError, TypeError, AttributeError) as e:
        raise ModelResponseError(f"malformed tool call: {str(c)[:200]}") from e
    if not (isinstance(cid, str) and cid and isinstance(name, str) and name):
        raise ModelResponseError(f"tool call needs a string id and name: {str(c)[:200]}")
    if not isinstance(raw, str):
        raw = json.dumps(raw)
    args, error = parse_tool_arguments(raw)
    return ToolCall(id=cid, name=name, arguments=args, raw_arguments=raw, error=error)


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
