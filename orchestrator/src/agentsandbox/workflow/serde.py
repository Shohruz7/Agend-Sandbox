"""Model messages and responses as JSON, for step outputs and the model-call cache.

A resumed task rebuilds its conversation from these, so a round trip must give back
an equal object: the next request is then byte-identical to the crash-free run's,
and its hash hits the cache (ADR 0003).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import asdict
from datetime import datetime
from typing import Any

from agentsandbox.models.types import (
    AssistantMessage,
    Attempt,
    Message,
    Params,
    Response,
    SystemMessage,
    ToolCall,
    ToolResultMessage,
    ToolSpec,
    Usage,
    UserMessage,
)


def canonical(value: Any) -> str:
    """Stable JSON. ASCII-only: model output is untrusted and may hold lone surrogates,
    which UTF-8 (hashlib, SQLite) refuses; escaped, they round-trip unchanged."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sha256(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def _call_to_json(c: ToolCall) -> dict[str, Any]:
    return {
        "id": c.id,
        "name": c.name,
        "arguments": c.arguments,
        "raw_arguments": c.raw_arguments,
        "error": c.error,
    }


def _call_from_json(d: dict[str, Any]) -> ToolCall:
    return ToolCall(d["id"], d["name"], d["arguments"], d["raw_arguments"], d["error"])


def message_to_json(m: Message) -> dict[str, Any]:
    if isinstance(m, SystemMessage):
        return {"role": "system", "text": m.text}
    if isinstance(m, UserMessage):
        return {"role": "user", "text": m.text}
    if isinstance(m, AssistantMessage):
        return {
            "role": "assistant",
            "text": m.text,
            "tool_calls": [_call_to_json(c) for c in m.tool_calls],
            "reasoning_content": m.reasoning_content,
        }
    return {
        "role": "tool",
        "tool_call_id": m.tool_call_id,
        "content": m.content,
        "is_error": m.is_error,
    }


def message_from_json(d: dict[str, Any]) -> Message:
    role = d["role"]
    if role == "system":
        return SystemMessage(d["text"])
    if role == "user":
        return UserMessage(d["text"])
    if role == "assistant":
        return assistant_from_json(d)
    if role == "tool":
        return ToolResultMessage(d["tool_call_id"], d["content"], d["is_error"])
    raise ValueError(f"unknown message role {role!r}")


def assistant_from_json(d: dict[str, Any]) -> AssistantMessage:
    return AssistantMessage(
        d["text"],
        tuple(_call_from_json(c) for c in d["tool_calls"]),
        d["reasoning_content"],
    )


def _usage_from_json(d: dict[str, Any]) -> Usage:
    return Usage(d["input_cache_hit"], d["input_cache_miss"], d["output"], d["reasoning"])


def _attempt_to_json(a: Attempt) -> dict[str, Any]:
    return {
        "started_at": a.started_at.isoformat(),
        "latency_s": a.latency_s,
        "status": a.status,
        "error": a.error,
        "wait_s": a.wait_s,
        "usage": asdict(a.usage) if a.usage is not None else None,
        "cost_usd": a.cost_usd,
    }


def _attempt_from_json(d: dict[str, Any]) -> Attempt:
    return Attempt(
        datetime.fromisoformat(d["started_at"]),
        d["latency_s"],
        d["status"],
        d["error"],
        d["wait_s"],
        _usage_from_json(d["usage"]) if d["usage"] is not None else None,
        d["cost_usd"],
    )


def response_to_json(r: Response) -> dict[str, Any]:
    return {
        "message": message_to_json(r.message),
        "stop_reason": r.stop_reason,
        "usage": asdict(r.usage),
        "cost_usd": r.cost_usd,
        "price_window": r.price_window,
        "model_requested": r.model_requested,
        "model_returned": r.model_returned,
        "latency_s": r.latency_s,
        "attempts": [_attempt_to_json(a) for a in r.attempts],
    }


def response_from_json(d: dict[str, Any]) -> Response:
    return Response(
        message=assistant_from_json(d["message"]),
        stop_reason=d["stop_reason"],
        usage=_usage_from_json(d["usage"]),
        cost_usd=d["cost_usd"],
        price_window=d["price_window"],
        model_requested=d["model_requested"],
        model_returned=d["model_returned"],
        latency_s=d["latency_s"],
        attempts=tuple(_attempt_from_json(a) for a in d["attempts"]),
    )


def request_hash(
    model: str, messages: Sequence[Message], tools: Sequence[ToolSpec], params: Params
) -> str:
    """The model-call cache key: the exact request, not the cassette-normalised one.
    Any change (a byte of tool output, a prompt edit, another model) misses."""
    return sha256(
        {
            "model": model,
            "messages": [message_to_json(m) for m in messages],
            "tools": [asdict(t) for t in tools],
            "params": asdict(params),
        }
    )
