from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from agentsandbox.models.types import (
    AssistantMessage,
    Attempt,
    Params,
    Response,
    SystemMessage,
    ToolCall,
    ToolResultMessage,
    ToolSpec,
    Usage,
    UserMessage,
)
from agentsandbox.workflow.serde import (
    canonical,
    message_from_json,
    message_to_json,
    request_hash,
    response_from_json,
    response_to_json,
)

CALL = ToolCall("call_1", "read_file", {"path": "a.py", "n": [1, 2.5]}, '{"path": "a.py"}')
BAD = ToolCall("call_2", "write_file", None, '{"path": ', "arguments are not valid JSON")
MESSAGES = [
    SystemMessage("you fix bugs"),
    UserMessage('<issue>ünïcode ✓ and "quotes"\n</issue>'),
    AssistantMessage(text=None, tool_calls=(CALL, BAD), reasoning_content="think"),
    ToolResultMessage("call_1", "1\tdef f():\n", is_error=False),
    ToolResultMessage("call_2", "bad arguments", is_error=True),
    AssistantMessage(text="done"),
]
TOOLS = [ToolSpec("read_file", "read", {"type": "object", "properties": {"path": {}}})]


@pytest.mark.parametrize("m", MESSAGES)
def test_every_message_kind_round_trips(m: object) -> None:
    d = message_to_json(m)  # type: ignore[arg-type]
    assert message_from_json(d) == m
    # And survives a trip through the store's JSON text.

    assert message_from_json(json.loads(canonical(d))) == m


def test_a_response_round_trips_with_its_attempts() -> None:
    t = datetime(2026, 12, 10, 3, 4, 5, 678000, tzinfo=UTC)
    r = Response(
        message=AssistantMessage(text="x", tool_calls=(CALL,), reasoning_content="r"),
        stop_reason="tool_calls",
        usage=Usage(10, 20, 30, 5),
        cost_usd=0.000123456789,
        price_window="off_peak",
        model_requested="deepseek-flash",
        model_returned="deepseek-v4.1-flash",
        latency_s=1.25,
        attempts=(
            Attempt(t, 0.5, 200, "aborted", 1.5, Usage(1, 2, 3), 0.00001),
            Attempt(t, 0.75, 200, None),
        ),
    )

    assert response_from_json(json.loads(canonical(response_to_json(r)))) == r


def test_unknown_role_is_refused() -> None:
    with pytest.raises(ValueError, match="unknown message role"):
        message_from_json({"role": "developer", "text": "x"})


def test_request_hash_is_stable_and_sensitive() -> None:
    base = request_hash("m", MESSAGES, TOOLS, Params())
    assert base == request_hash("m", list(MESSAGES), list(TOOLS), Params())
    rebuilt = [message_from_json(message_to_json(m)) for m in MESSAGES]
    assert request_hash("m", rebuilt, TOOLS, Params()) == base
    changed = [*MESSAGES[:-1], AssistantMessage(text="done.")]
    assert request_hash("m", changed, TOOLS, Params()) != base
    assert request_hash("other", MESSAGES, TOOLS, Params()) != base
    assert request_hash("m", MESSAGES, [], Params()) != base
    assert request_hash("m", MESSAGES, TOOLS, Params(max_tokens=1)) != base
    # Exact, not normalised: a duration in tool output changes the key.
    a = [UserMessage("1 passed in 0.07s")]
    b = [UserMessage("1 passed in 0.08s")]
    assert request_hash("m", a, [], Params()) != request_hash("m", b, [], Params())
