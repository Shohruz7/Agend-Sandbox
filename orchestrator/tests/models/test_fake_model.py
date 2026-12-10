from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from agentsandbox.models import Params, ToolSpec, UserMessage
from agentsandbox.models.fake import (
    FakeModel,
    FakeStep,
    FakeToolCall,
    ScriptExhausted,
    ScriptMismatch,
    parse_script,
)
from agentsandbox.models.types import Usage

TOOLS = [
    ToolSpec("read_file", "read", {"type": "object"}),
    ToolSpec("submit", "s", {"type": "object"}),
]
MSG = [UserMessage("fix it")]


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def test_plays_steps_in_order_with_deterministic_ids() -> None:
    m = FakeModel(
        [
            FakeStep(
                tool_calls=(
                    FakeToolCall("read_file", {"path": "a.py"}),
                    FakeToolCall("read_file", {"path": "b.py"}),
                )
            ),
            FakeStep(text="done", usage=Usage(1, 2, 3)),
        ]
    )
    r1 = run(m.complete(MSG, TOOLS, Params()))
    r2 = run(m.complete(MSG, TOOLS, Params()))
    assert [c.id for c in r1.message.tool_calls] == ["fake-1-1", "fake-1-2"]
    assert r1.message.tool_calls[0].arguments == {"path": "a.py"}
    assert r1.stop_reason == "tool_calls"
    assert r2.message.text == "done" and r2.stop_reason == "end_turn"
    assert r2.usage == Usage(1, 2, 3)
    assert (r2.cost_usd, r2.price_window) == (0.0, "flat")
    assert m.remaining() == 0


def test_a_second_run_of_the_same_script_is_identical() -> None:
    script = [FakeStep(tool_calls=(FakeToolCall("submit", {}),))]
    a = run(FakeModel(script).complete(MSG, TOOLS, Params()))
    b = run(FakeModel(script).complete(MSG, TOOLS, Params()))
    assert a.message == b.message


def test_running_out_of_script_is_an_error_naming_the_step() -> None:
    m = FakeModel([FakeStep(text="x")], label="toy-01")
    run(m.complete(MSG, TOOLS, Params()))
    with pytest.raises(ScriptExhausted, match=r"toy-01: asked for step 2 but the script has 1"):
        run(m.complete(MSG, TOOLS, Params()))


def test_message_count_check_catches_drift() -> None:
    m = FakeModel([FakeStep(text="x", expect_messages=3)])
    with pytest.raises(ScriptMismatch, match="expects 3 messages, got 1"):
        run(m.complete(MSG, TOOLS, Params()))


def test_unknown_tool_in_script_is_caught() -> None:
    m = FakeModel([FakeStep(tool_calls=(FakeToolCall("rm_rf", {}),))])
    with pytest.raises(ScriptMismatch, match="unknown tool 'rm_rf'"):
        run(m.complete(MSG, TOOLS, Params()))


def test_from_file_round_trip(tmp_path: Path) -> None:
    p = tmp_path / "s.json"
    p.write_text(
        json.dumps(
            {
                "version": 1,
                "steps": [
                    {"tool_calls": [{"name": "read_file", "arguments": {"path": "x"}}]},
                    {
                        "text": "ok",
                        "expect_messages": 1,
                        "usage": {"input_cache_miss": 7, "output": 2},
                    },
                ],
            }
        )
    )
    m = FakeModel.from_file(p)
    assert run(m.complete(MSG, TOOLS, Params())).message.tool_calls[0].name == "read_file"
    r = run(m.complete(MSG, TOOLS, Params()))
    assert r.usage == Usage(0, 7, 2, 0)


@pytest.mark.parametrize(
    "data",
    [
        {"steps": [{"text": "x"}]},
        {"version": 1, "steps": []},
        {"version": 1, "steps": [{}]},
        {"version": 1, "steps": [{"text": "x", "bogus": 1}]},
        {"version": 1, "steps": [{"tool_calls": [{"arguments": {}}]}]},
        {"version": 1, "steps": [{"text": "x", "usage": {"tokens": 1}}]},
        {"version": 1, "steps": [{"text": "x", "expect_messages": 0}]},
    ],
)
def test_bad_scripts_are_refused(data: Any) -> None:
    with pytest.raises(ValueError):
        parse_script(data)


def test_empty_script_is_refused() -> None:
    with pytest.raises(ValueError):
        FakeModel([])


def test_failure_paths_can_be_scripted() -> None:
    steps = parse_script(
        {
            "version": 1,
            "steps": [
                {
                    "tool_calls": [{"name": "read_file", "raw_arguments": '{"path": '}],
                    "reasoning_content": "hmm",
                },
                {"tool_calls": [{"name": "rm_rf"}], "allow_unknown_tool": True},
                {"text": "cut off", "stop_reason": "max_tokens"},
            ],
        }
    )
    model = FakeModel(steps)
    r1 = run(model.complete(MSG, TOOLS, Params()))
    call = r1.message.tool_calls[0]
    assert call.arguments is None and call.raw_arguments == '{"path": ' and call.error
    assert r1.message.reasoning_content == "hmm"
    assert run(model.complete(MSG, TOOLS, Params())).message.tool_calls[0].name == "rm_rf"
    assert run(model.complete(MSG, TOOLS, Params())).stop_reason == "max_tokens"


@pytest.mark.parametrize(
    "step",
    [
        {"text": "x", "stop_reason": "done"},
        {"text": "x", "reasoning_content": 3},
        {"text": "x", "allow_unknown_tool": "yes"},
        {"tool_calls": [{"name": "a", "raw_arguments": 5}]},
    ],
)
def test_bad_failure_path_keys_are_refused(step: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        parse_script({"version": 1, "steps": [step]})
