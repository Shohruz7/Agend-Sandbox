from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from conftest import KEY, OFF_PEAK, Recorder, completion, make_model, ok

from agentsandbox.models import (
    AssistantMessage,
    MissingApiKey,
    ModelResponseError,
    Params,
    PriceTable,
    SystemMessage,
    ToolCall,
    ToolResultMessage,
    ToolSpec,
    Usage,
    UserMessage,
)
from agentsandbox.models.openai_compat import DEEPSEEK_FLASH, ProviderConfig

TOOLS = [
    ToolSpec(
        "read_file",
        "Read a file",
        {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
    )
]


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def conversation() -> list[Any]:
    return [
        SystemMessage("you are a coder"),
        UserMessage("<issue>fix</issue>"),
        AssistantMessage(
            text=None,
            tool_calls=(ToolCall("call_1", "read_file", {"path": "a.py"}, '{"path": "a.py"}'),),
            reasoning_content="I should read a.py",
        ),
        ToolResultMessage("call_1", "print(1)"),
        AssistantMessage(text="trying", reasoning_content="no tools this turn"),
        ToolResultMessage("call_2", "no such file", is_error=True),
    ]


def test_request_body_and_headers_match_the_openai_format_with_deepseek_extras() -> None:
    rec = Recorder([ok(completion())])
    run(make_model(rec).complete(conversation(), TOOLS, Params(max_tokens=1234, effort="low")))
    req = rec.requests[0]
    assert req.method == "POST"
    assert str(req.url) == "https://api.deepseek.com/chat/completions"
    assert req.headers["authorization"] == f"Bearer {KEY}"
    body = json.loads(req.content)
    assert body == {
        "model": "deepseek-flash",
        "max_tokens": 1234,
        "reasoning_effort": "low",
        "stream": False,
        "thinking": {"type": "enabled"},
        "tool_choice": "auto",
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "description": "Read a file",
                    "parameters": TOOLS[0].parameters,
                },
            }
        ],
        "messages": [
            {"role": "system", "content": "you are a coder"},
            {"role": "user", "content": "<issue>fix</issue>"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": '{"path": "a.py"}'},
                    }
                ],
                "reasoning_content": "I should read a.py",
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "print(1)"},
            # reasoning_content goes back even on a turn without tool calls (DeepSeek rule).
            {"role": "assistant", "content": "trying", "reasoning_content": "no tools this turn"},
            {"role": "tool", "tool_call_id": "call_2", "content": "[tool error] no such file"},
        ],
    }


def test_no_tools_means_no_tools_or_tool_choice_keys() -> None:
    rec = Recorder([ok(completion())])
    run(make_model(rec).complete([UserMessage("hi")], [], Params()))
    body = rec.bodies()[0]
    assert "tools" not in body and "tool_choice" not in body


def test_extra_body_may_not_override_core_keys() -> None:
    with pytest.raises(ValueError, match="model"):
        ProviderConfig("x", "http://x", "m", "K", "m", extra_body={"model": "other"})


def test_text_response_with_usage_cost_and_returned_model() -> None:
    rec = Recorder(
        [ok(completion(content="all done", hit=1000, miss=200, out=300, reasoning_tokens=120))]
    )
    r = run(make_model(rec).complete([UserMessage("hi")], TOOLS, Params()))
    assert r.message == AssistantMessage(text="all done", reasoning_content="thinking...")
    assert r.stop_reason == "end_turn"
    assert r.usage == Usage(input_cache_hit=1000, input_cache_miss=200, output=300, reasoning=120)
    expected, window = PriceTable.load().cost("deepseek-flash", r.usage, OFF_PEAK)
    assert (r.cost_usd, r.price_window) == (expected, window) and window == "off_peak"
    assert r.model_requested == "deepseek-flash"
    assert r.model_returned == "deepseek-v4.1-flash-1017"
    assert len(r.attempts) == 1 and r.attempts[0].status == 200


def test_tool_calls_are_parsed_and_malformed_arguments_kept_raw() -> None:
    calls = [
        {
            "id": "c1",
            "type": "function",
            "function": {"name": "read_file", "arguments": '{"path":"a.py"}'},
        },
        {
            "id": "c2",
            "type": "function",
            "function": {"name": "read_file", "arguments": '{"path": '},
        },
        {"id": "c3", "type": "function", "function": {"name": "read_file", "arguments": "[1, 2]"}},
        {"id": "c4", "type": "function", "function": {"name": "list_dir", "arguments": ""}},
    ]
    rec = Recorder([ok(completion(content=None, tool_calls=calls, finish="tool_calls"))])
    r = run(make_model(rec).complete([UserMessage("hi")], TOOLS, Params()))
    c1, c2, c3, c4 = r.message.tool_calls
    assert r.stop_reason == "tool_calls" and r.message.text is None
    assert c1.arguments == {"path": "a.py"} and c1.error is None
    assert (
        c2.arguments is None
        and c2.raw_arguments == '{"path": '
        and "not valid JSON" in (c2.error or "")
    )
    assert c3.arguments is None and c3.error == "arguments must be a JSON object"
    assert c4.arguments == {}


@pytest.mark.parametrize(
    ("finish", "stop"),
    [
        ("stop", "end_turn"),
        ("tool_calls", "tool_calls"),
        ("length", "max_tokens"),
        ("content_filter", "content_filter"),
    ],
)
def test_finish_reasons_map(finish: str, stop: str) -> None:
    rec = Recorder([ok(completion(finish=finish))])
    assert run(make_model(rec).complete([UserMessage("hi")], [], Params())).stop_reason == stop


def test_unknown_finish_reason_is_a_response_error() -> None:
    rec = Recorder([ok(completion(finish="mystery"))])
    with pytest.raises(ModelResponseError, match="mystery"):
        run(make_model(rec).complete([UserMessage("hi")], [], Params()))


def test_body_with_leading_keepalive_blank_lines_parses() -> None:
    body = b"\n\n\n" + json.dumps(completion(content="late")).encode()
    rec = Recorder([httpx.Response(200, content=body)])
    assert run(make_model(rec).complete([UserMessage("hi")], [], Params())).message.text == "late"


def test_plain_openai_usage_shape_is_understood() -> None:
    data = completion()
    data["usage"] = {
        "prompt_tokens": 50,
        "completion_tokens": 5,
        "prompt_tokens_details": {"cached_tokens": 40},
    }
    r = run(make_model(Recorder([ok(data)])).complete([UserMessage("hi")], [], Params()))
    assert r.usage == Usage(input_cache_hit=40, input_cache_miss=10, output=5, reasoning=0)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.pop("usage"),
        lambda d: d.pop("model"),
        lambda d: d["choices"].clear(),
        lambda d: d["choices"][0].pop("message"),
        lambda d: d["usage"].pop("completion_tokens"),
        lambda d: d["choices"][0]["message"].__setitem__("tool_calls", [{"id": "x"}]),
    ],
)
def test_missing_required_fields_are_response_errors(mutate: Any) -> None:
    data = completion()
    mutate(data)
    with pytest.raises(ModelResponseError):
        run(make_model(Recorder([ok(data)])).complete([UserMessage("hi")], [], Params()))


def test_non_json_200_is_a_response_error() -> None:
    rec = Recorder([httpx.Response(200, content=b"<html>oops</html>")])
    with pytest.raises(ModelResponseError, match="not JSON"):
        run(make_model(rec).complete([UserMessage("hi")], [], Params()))


def test_missing_key_names_the_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY")
    rec = Recorder([])
    with pytest.raises(MissingApiKey, match="DEEPSEEK_API_KEY"):
        run(make_model(rec).complete([UserMessage("hi")], [], Params()))
    assert rec.requests == []


def test_reasoning_content_can_be_turned_off_for_other_providers() -> None:
    from dataclasses import replace

    from agentsandbox.models.openai_compat import OpenAICompatibleModel

    cfg = replace(DEEPSEEK_FLASH, send_reasoning_content=False, extra_body={})
    rec = Recorder([ok(completion())])
    m = OpenAICompatibleModel(
        cfg, PriceTable.load(), transport=httpx.MockTransport(rec), now=lambda: OFF_PEAK
    )
    run(m.complete(conversation(), TOOLS, Params()))
    assert all("reasoning_content" not in msg for msg in rec.bodies()[0]["messages"])


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        # Only the hit count: miss is derived from prompt_tokens, never assumed 0.
        ({"prompt_tokens": 120, "completion_tokens": 3, "prompt_cache_hit_tokens": 100}, (100, 20)),
        ({"prompt_tokens": 120, "completion_tokens": 3, "prompt_cache_miss_tokens": 20}, (100, 20)),
    ],
)
def test_a_missing_cache_count_is_derived(usage: dict[str, Any], expected: tuple[int, int]) -> None:
    data = completion()
    data["usage"] = usage
    r = run(make_model(Recorder([ok(data)])).complete([UserMessage("hi")], [], Params()))
    assert (r.usage.input_cache_hit, r.usage.input_cache_miss) == expected


@pytest.mark.parametrize(
    "usage",
    [
        {"prompt_tokens": 120, "completion_tokens": "3"},
        {"prompt_tokens": 120, "completion_tokens": True},
        {"prompt_tokens": 120, "completion_tokens": -1},
        {
            "prompt_tokens": 10,
            "completion_tokens": 3,
            "prompt_cache_hit_tokens": 8,
            "prompt_cache_miss_tokens": 9,
        },
        {"completion_tokens": 3, "prompt_cache_hit_tokens": 8},
        {"prompt_tokens": 10, "completion_tokens": 3, "completion_tokens_details": "x"},
        {"prompt_tokens": 10, "completion_tokens": 3, "prompt_tokens_details": 5},
    ],
)
def test_bad_usage_is_a_response_error(usage: dict[str, Any]) -> None:
    data = completion()
    data["usage"] = usage
    with pytest.raises(ModelResponseError) as ei:
        run(make_model(Recorder([ok(data)])).complete([UserMessage("hi")], [], Params()))
    assert len(ei.value.attempts) == 1 and ei.value.attempts[0].status == 200


@pytest.mark.parametrize(
    "call",
    [
        {"id": None, "type": "function", "function": {"name": "read_file", "arguments": "{}"}},
        {"id": "c1", "type": "function", "function": {"name": 5, "arguments": "{}"}},
        {"id": "", "type": "function", "function": {"name": "read_file"}},
        {"id": "c1", "type": "function", "function": "read_file"},
    ],
)
def test_tool_calls_need_string_ids_and_names(call: dict[str, Any]) -> None:
    rec = Recorder([ok(completion(tool_calls=[call], finish="tool_calls"))])
    with pytest.raises(ModelResponseError):
        run(make_model(rec).complete([UserMessage("hi")], TOOLS, Params()))


def test_an_unpriced_model_is_refused_before_any_call() -> None:
    from dataclasses import replace

    from agentsandbox.models import UnknownModelPrice
    from agentsandbox.models.openai_compat import OpenAICompatibleModel

    with pytest.raises(UnknownModelPrice, match="deepseek-typo"):
        OpenAICompatibleModel(
            replace(DEEPSEEK_FLASH, price_model="deepseek-typo"), PriceTable.load()
        )
