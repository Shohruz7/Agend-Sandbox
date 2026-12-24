from __future__ import annotations

import pytest

from agentsandbox.models.types import ToolCall
from agentsandbox.workflow.budgets import (
    Budgets,
    Used,
    after_model,
    before_model,
    before_tool,
    outcome,
)
from agentsandbox.workflow.loops import NO_PROGRESS_TURNS, LoopDetector

B = Budgets(turns=3, tool_calls=5, tokens=100, cost_usd=1.0, time_s=10.0, run_cost_usd=2.0)


def test_defaults_match_adr_0007() -> None:
    d = Budgets()
    assert (d.turns, d.tool_calls, d.tokens, d.cost_usd, d.time_s, d.run_cost_usd) == (
        40,
        200,
        10_000_000,
        0.25,
        3600.0,
        None,
    )


@pytest.mark.parametrize(
    ("used", "kind"),
    [
        (Used(), None),
        (Used(turns=3), "turns"),
        (Used(tokens=100), None),  # at the budget: still allowed
        (Used(tokens=101), "tokens"),
        (Used(cost_usd=1.01), "cost"),
        (Used(active_s=10.0), "time"),
        (Used(run_cost_usd=2.0), "run_cost"),  # reached: no more calls
        (Used(turns=3, run_cost_usd=2.0), "run_cost"),  # the run cap wins
    ],
)
def test_before_a_model_call(used: Used, kind: str | None) -> None:
    assert before_model(B, used) == kind


@pytest.mark.parametrize(
    ("used", "kind"),
    [
        (Used(turns=99), None),  # turns don't end a call that already returned
        (Used(tokens=101), "tokens"),
        (Used(cost_usd=1.5), "cost"),
        (Used(run_cost_usd=2.0), None),  # crossed, not reached
        (Used(run_cost_usd=2.01), "run_cost"),
    ],
)
def test_after_a_model_call(used: Used, kind: str | None) -> None:
    assert after_model(B, used) == kind


def test_before_a_tool_call() -> None:
    assert before_tool(B, Used(tool_calls=4)) is None
    assert before_tool(B, Used(tool_calls=5)) == "tool_calls"
    assert before_tool(B, Used(active_s=11)) == "time"


def test_no_run_cap_means_no_run_cost_check() -> None:
    assert before_model(Budgets(), Used(run_cost_usd=1e9)) is None


def test_outcome_names() -> None:
    assert outcome("tokens") == "budget_exceeded:tokens"
    with pytest.raises(ValueError):
        outcome("vibes")


def call(name: str, **args: object) -> ToolCall:
    return ToolCall("id", name, dict(args), "")


def test_three_identical_calls_in_a_row_stall() -> None:
    d = LoopDetector("base")
    assert not d.observe_call(call("read_file", path="a"))
    assert not d.observe_call(call("read_file", path="a"))
    assert d.observe_call(call("read_file", path="a"))
    assert d.stalled_by == "repeated_call"


def test_a_different_call_in_between_resets_the_count() -> None:
    d = LoopDetector("base")
    for c in ["a", "a", "b", "a", "a"]:
        assert not d.observe_call(call("read_file", path=c))
    # Argument order doesn't make calls different.
    d2 = LoopDetector("base")
    d2.observe_call(ToolCall("i", "search", {"pattern": "x", "path": "."}, ""))
    d2.observe_call(ToolCall("i", "search", {"path": ".", "pattern": "x"}, ""))
    assert d2.observe_call(ToolCall("i", "search", {"pattern": "x", "path": "."}, ""))


def test_malformed_calls_are_compared_by_their_raw_text() -> None:
    d = LoopDetector("base")
    bad = ToolCall("i", "read_file", None, '{"path": ', "bad json")
    d.observe_call(bad)
    d.observe_call(bad)
    assert d.observe_call(bad)
    other = LoopDetector("base")
    other.observe_call(bad)
    other.observe_call(ToolCall("i", "read_file", None, '{"pa', "bad json"))
    assert not other.observe_call(bad)


def test_too_many_turns_without_a_change_stall_counting_from_the_first() -> None:
    d = LoopDetector("base")
    for _ in range(NO_PROGRESS_TURNS - 1):
        assert not d.observe_turn("base")
    assert d.observe_turn("base")
    assert d.stalled_by == "no_progress"


def test_a_change_resets_the_no_progress_count() -> None:
    d = LoopDetector("base")
    for _ in range(NO_PROGRESS_TURNS - 1):
        d.observe_turn("base")
    assert not d.observe_turn("edited")
    assert d.unchanged_turns == 0
    for _ in range(NO_PROGRESS_TURNS - 1):
        assert not d.observe_turn("edited")
    assert d.observe_turn("edited")


def test_rebuilding_by_replaying_observations_gives_the_same_state() -> None:
    history = [("read_file", "a"), ("read_file", "a")]
    live = LoopDetector("base")
    for n, p in history:
        live.observe_call(call(n, path=p))
    rebuilt = LoopDetector("base")
    for n, p in history:
        rebuilt.observe_call(call(n, path=p))
    assert live.observe_call(call("read_file", path="a")) == rebuilt.observe_call(
        call("read_file", path="a")
    )
