"""The engine against the fake model and the in-memory world: every way a task ends,
ported from M4's coder-loop tests, plus replay, the model-call cache and restarts."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from harness import PRICED, RUN, TASK, Harness, priced
from memworld import Injector, MemWorld

from agentsandbox.agents.coder import NUDGE
from agentsandbox.eval.toy import deaths_during_tests
from agentsandbox.models.errors import ModelUnavailableError
from agentsandbox.models.fake import FakeModel, FakeStep, FakeToolCall
from agentsandbox.models.prices import PriceTable
from agentsandbox.models.types import (
    AssistantMessage,
    Attempt,
    Response,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from agentsandbox.tools import SandboxFailure
from agentsandbox.trace import validate_line
from agentsandbox.workflow.budgets import Budgets
from agentsandbox.workflow.engine import TaskOutcome, _outcome
from agentsandbox.workflow.loops import NO_PROGRESS_TURNS
from agentsandbox.workflow.store import LeaseLost


def step(*calls: tuple[str, dict[str, Any]], **kw: Any) -> FakeStep:
    return FakeStep(tool_calls=tuple(FakeToolCall(n, a) for n, a in calls), **kw)


FIX = step(("write_file", {"path": "app.py", "content": "def f():\n    return 2  # fixed\n"}))
SUBMIT = step(("submit", {"summary": "x"}))


def go(h: Harness) -> TaskOutcome:
    return asyncio.run(h.run())


def harness(tmp_path: Path, script: list[FakeStep], **kw: Any) -> Harness:
    return Harness(tmp_path, script=script, **kw)


# --- ported from M4's coder-loop tests ---


def test_submit_ends_the_loop_and_everything_is_traced(tmp_path: Path) -> None:
    h = harness(tmp_path, [step(("list_dir", {})), FIX, SUBMIT])
    out = go(h)
    r = out.result
    assert (r.outcome, r.ended_by, r.turns, r.error) == ("submitted", "submit", 3, None)
    assert out.grade is not None and out.grade["solved"] is True
    assert "fixed" in r.patch
    assert len(h.events("model_call")) == 3 and len(h.events("tool_call")) == 3
    assert all(validate_line(x) == [] for x in h.lines())
    assert h.events("model_call")[0]["prompt_version"] == "coder-v1"
    assert h.world.live() == []  # the coder sandbox was destroyed
    [pred] = h.sync.predictions(RUN)
    assert pred.patch == r.patch and pred.policy_case == "coder_only"
    assert h.sync.task(RUN, TASK.task_id).final_reason == "submitted"


def test_untrusted_text_is_wrapped_and_cannot_close_its_tag(tmp_path: Path) -> None:
    h = harness(tmp_path, [step(("list_dir", {})), SUBMIT])
    go(h)
    first, second = h.requests
    user = first[1]
    assert isinstance(user, UserMessage)
    assert user.text.startswith("<issue>\n") and "<\\/issue> is broken" in user.text
    assert user.text.count("</issue>") == 1
    result = second[-1]
    assert isinstance(result, ToolResultMessage)
    assert result.content.startswith('<tool_result tool="list_dir">')
    assert result.content.count("</tool_result>") == 1


def test_malformed_arguments_and_unknown_tools_go_back_as_tool_errors(tmp_path: Path) -> None:
    script = [
        FakeStep(tool_calls=(FakeToolCall("read_file", raw_arguments='{"path": '),)),
        FakeStep(tool_calls=(FakeToolCall("rm_rf"),), allow_unknown_tool=True),
        SUBMIT,
    ]
    h = harness(tmp_path, script)
    assert go(h).result.ended_by == "submit"
    errs = [x for x in h.events("tool_call") if x["is_error"]]
    assert [x["tool"] for x in errs] == ["read_file", "rm_rf"]
    assert errs[0]["arguments"] is None and errs[0]["raw_arguments"] == '{"path": '
    replies = [m for m in h.requests[1] if isinstance(m, ToolResultMessage)]
    assert replies[-1].is_error and "not valid JSON" in replies[-1].content


def test_a_text_reply_gets_one_nudge_then_the_loop_stops(tmp_path: Path) -> None:
    h = harness(tmp_path, [FakeStep(text="thinking"), FakeStep(text="done, I think")])
    r = go(h).result
    assert (r.ended_by, r.turns, r.outcome) == ("stopped", 2, "no_patch")
    assert h.requests[1][-1] == UserMessage(NUDGE)


def test_a_nudge_resets_after_a_tool_call(tmp_path: Path) -> None:
    script = [FakeStep(text="a"), step(("list_dir", {})), FakeStep(text="b"), SUBMIT]
    assert go(harness(tmp_path, script)).result.ended_by == "submit"


def test_turn_budget(tmp_path: Path) -> None:
    # Arguments vary, or the repeated-call rule (ADR 0007) would stall it first.
    script = [step(("list_dir", {"depth": d})) for d in (1, 2, 1, 2, 1)]
    h = harness(tmp_path, script, budgets=Budgets(turns=3))
    r = go(h).result
    assert (r.outcome, r.ended_by, r.turns) == ("budget_exceeded:turns", "budget", 3)


def test_token_budget_stops_before_acting_on_the_reply(tmp_path: Path) -> None:
    big = Usage(0, 600, 500)
    h = harness(
        tmp_path,
        [step(("list_dir", {}), usage=big), step(("submit", {}), usage=big)],
        budgets=Budgets(tokens=2000),
    )
    r = go(h).result
    assert (r.outcome, r.turns, r.input_tokens + r.output_tokens) == (
        "budget_exceeded:tokens",
        2,
        2200,
    )
    assert h.world.tool_calls == 1  # list_dir only; the submit was never run


def test_many_cheap_tokens_do_not_end_a_task(tmp_path: Path) -> None:
    """Cached input is almost free: past M8's 1,500,000 tokens the task goes on (ADR 0007)."""
    cached = Usage(900_000, 0, 0)
    script = [step(("list_dir", {"depth": d}), usage=cached) for d in (1, 2)]
    h = harness(tmp_path, [*script, step(("submit", {}), usage=cached)])
    r = go(h).result
    assert (r.ended_by, r.input_tokens) == ("submit", 2_700_000)


def test_cost_budget(tmp_path: Path) -> None:
    raw = PriceTable.load().as_dict()
    raw["models"]["fake"]["flat"] = {"input_cache_hit": 1.0, "input_cache_miss": 1.0, "output": 1.0}
    script = [step(("list_dir", {}), usage=Usage(0, 1_000_000, 0))] * 3
    h = Harness(
        tmp_path,
        model_factory=lambda: FakeModel(script, prices=PriceTable(raw)),
        budgets=Budgets(cost_usd=1.5, tokens=10**9),
    )
    r = go(h).result
    assert (r.outcome, r.turns, r.cost_usd) == ("budget_exceeded:cost", 2, 2.0)
    assert h.sync.run_spent(RUN) == 2.0


def test_time_budget_covers_slow_tools(tmp_path: Path) -> None:
    world = MemWorld(slow_tool_s=5)
    h = harness(
        tmp_path, [step(("run", {"command": "x"}))] * 3, world=world, budgets=Budgets(time_s=0.2)
    )
    r = go(h).result
    assert (r.outcome, r.ended_by) == ("budget_exceeded:time", "budget")
    (call,) = h.events("tool_call")
    assert call["is_error"] and call["error_text"].startswith("cancelled")


def test_time_budget_from_the_clock(tmp_path: Path) -> None:
    ticks = iter(range(0, 1_000_000, 100))
    h = harness(
        tmp_path,
        [step(("list_dir", {}))] * 5,
        budgets=Budgets(time_s=250),
        clock=lambda: float(next(ticks)),
    )
    r = go(h).result
    assert r.outcome == "budget_exceeded:time" and r.turns < 5


def test_a_script_that_runs_out_is_a_model_error(tmp_path: Path) -> None:
    h = harness(tmp_path, [step(("list_dir", {}))])
    r = go(h).result
    assert (r.outcome, r.ended_by) == ("error:model", "error")
    assert r.error and r.error.startswith("model: ")
    failed = h.events("model_call")[-1]
    assert failed["error"].startswith("ScriptExhausted") and failed["model_returned"] is None


def test_spend_of_a_failed_model_call_is_counted(tmp_path: Path) -> None:
    class Failing:
        name = "flaky"

        async def complete(self, *a: Any) -> Response:
            att = Attempt(
                datetime.now(UTC), 0.1, 200, "finish_reason aborted", 0.0, Usage(0, 10, 5), 0.25
            )
            raise ModelUnavailableError("5 attempts failed", attempts=[att] * 2)

    h = Harness(tmp_path, model_factory=lambda: Failing())  # type: ignore[arg-type,return-value]
    r = go(h).result
    assert r.outcome == "error:model" and r.cost_usd == 0.5 and r.turns == 1
    assert (r.input_tokens, r.output_tokens) == (20, 10)
    assert h.events("model_call")[0]["cost_usd"] == 0.5
    assert len(h.events("model_call")[0]["attempts"]) == 2


def test_a_sandbox_that_keeps_failing_ends_the_task_after_five_executions(tmp_path: Path) -> None:
    h = harness(
        tmp_path, [step(("run", {"command": "x"})), SUBMIT], world=MemWorld(fail_tool="run")
    )
    r = go(h).result
    assert r.outcome == "error:sandbox" and r.error and r.error.startswith("sandbox: ")
    restarts = h.events("step_restart")
    assert [x["execution"] for x in restarts] == [2, 3, 4, 5]
    assert "SandboxFailure" in restarts[0]["error"]
    [turn] = [s for s in h.sync.steps(RUN, TASK.task_id) if s.key.stage == "coder"]
    assert (turn.status, turn.executions) == ("failed", 5)
    assert len(h.requests) == 1  # the model was asked once; re-executions hit the cache
    assert h.world.live() == []


def test_calls_after_submit_in_the_same_turn_are_not_run(tmp_path: Path) -> None:
    h = harness(tmp_path, [step(("submit", {}), ("write_file", {"path": "a", "content": "b"}))])
    r = go(h).result
    assert r.ended_by == "submit" and h.world.tool_calls == 1
    assert h.events("tool_call")[1]["is_error"]


@pytest.mark.parametrize(
    ("end", "patch", "outcome"),
    [
        ({"ended_by": "submit"}, "diff", "submitted"),
        ({"ended_by": "submit"}, "  \n", "no_patch"),
        ({"ended_by": "stopped"}, "diff", "submitted"),
        ({"ended_by": "stopped"}, "", "no_patch"),
        ({"ended_by": "budget", "kind": "budget_exceeded:turns"}, "diff", "budget_exceeded:turns"),
        ({"ended_by": "stalled", "kind": "stalled"}, "diff", "stalled"),
        ({"ended_by": "error", "kind": "error:model"}, "diff", "error:model"),
        ({"ended_by": "error", "kind": "error:sandbox"}, "", "error:sandbox"),
    ],
)
def test_outcomes(end: dict[str, Any], patch: str, outcome: str) -> None:
    assert _outcome(end, patch) == outcome


def test_a_model_call_cut_off_by_the_time_budget_is_traced(tmp_path: Path) -> None:
    class Slow:
        name = "slow"

        async def complete(self, *a: Any) -> Response:
            await asyncio.sleep(5)
            raise AssertionError("unreachable")

    h = Harness(tmp_path, model_factory=lambda: Slow(), budgets=Budgets(time_s=0.05))  # type: ignore[arg-type,return-value]
    r = go(h).result
    assert (r.outcome, r.turns) == ("budget_exceeded:time", 1)
    (call,) = h.events("model_call")
    assert call["error"].startswith("cancelled") and validate_line(call) == []


def test_two_tool_calls_in_one_turn_both_answer_in_order(tmp_path: Path) -> None:
    script = [
        FakeStep(
            tool_calls=(FakeToolCall("list_dir", {}), FakeToolCall("read_file", {"path": "x"}))
        ),
        SUBMIT,
    ]
    h = harness(tmp_path, script)
    go(h)
    asked = h.requests[1][-3]
    answers = h.requests[1][-2:]
    assert isinstance(asked, AssistantMessage)
    assert all(isinstance(m, ToolResultMessage) for m in answers)
    assert [m.tool_call_id for m in answers] == [c.id for c in asked.tool_calls]  # type: ignore[union-attr]
    assert '<tool_result tool="read_file">' in answers[1].content  # type: ignore[union-attr]


def test_error_results_keep_their_text_in_the_trace(tmp_path: Path) -> None:
    script = [FakeStep(tool_calls=(FakeToolCall("rm_rf"),), allow_unknown_tool=True), SUBMIT]
    h = harness(tmp_path, script)
    go(h)
    assert h.events("tool_call")[0]["error_text"] == "unknown tool 'rm_rf'"
    assert h.events("tool_call")[1]["error_text"] is None


def test_a_failed_destroy_after_a_good_run_keeps_the_outcome(tmp_path: Path) -> None:
    h = harness(tmp_path, [FIX, SUBMIT], world=MemWorld(fail_destroy=True))
    r = go(h).result
    assert r.outcome == "submitted" and r.error is None
    assert h.world.reap() == []  # still alive: the reaper takes it once its lease runs out


# --- loop detection ---


def test_the_same_call_three_times_in_a_row_stalls(tmp_path: Path) -> None:
    read = step(("read_file", {"path": "app.py"}))
    h = harness(tmp_path, [read, read, read, SUBMIT])
    r = go(h).result
    assert (r.outcome, r.ended_by, r.turns) == ("stalled", "stalled", 3)


def test_too_many_turns_without_a_change_stall(tmp_path: Path) -> None:
    reads = [step(("read_file", {"path": p})) for p in ["app.py", "README", "x"] * 11]
    h = harness(tmp_path, [*reads, SUBMIT])
    r = go(h).result
    assert (r.outcome, r.turns) == ("stalled", NO_PROGRESS_TURNS)


def test_a_change_keeps_a_long_task_going(tmp_path: Path) -> None:
    reads = [step(("read_file", {"path": p})) for p in ["app.py", "README", "x"] * 4]
    h = harness(tmp_path, [*reads, FIX, *reads, SUBMIT])
    assert go(h).result.outcome == "submitted"


# --- durability ---


def test_resuming_a_finished_task_replays_without_model_or_sandbox_calls(tmp_path: Path) -> None:
    h = harness(tmp_path, [FIX, SUBMIT], injector=Injector({1}, only="before_release"))
    out = go(h)
    assert h.crashes == ["before_release"] and out.result.outcome == "submitted"
    assert len(h.requests) == 2  # both turns asked once, in the first session
    assert h.world.creates == 1  # the second session created nothing
    assert out.executions == 0 and out.restarts == 0
    resumed = h.events("resumed")
    assert len(resumed) == 1 and resumed[0]["from_step"] == "after the last step"


def test_a_resumed_turn_does_not_count_its_own_cached_call_against_the_budget(
    tmp_path: Path,
) -> None:
    """Found by the property test: the pre-call check of a re-executed turn saw the
    call's own (already recorded) tokens, and ended the task a turn early."""
    big = Usage(0, 600, 500)
    script = [step(("list_dir", {}), usage=big), step(("submit", {}), usage=big)]
    clean = go(harness(tmp_path / "clean", script, budgets=Budgets(tokens=2000))).result
    inj = Injector({2}, only="after_record_call")  # turn 2 crossed the budget, then crash
    h = harness(tmp_path / "crash", script, budgets=Budgets(tokens=2000), injector=inj)
    r = go(h).result
    assert h.crashes == ["after_record_call"]
    assert (r.outcome, r.turns) == (clean.outcome, clean.turns) == ("budget_exceeded:tokens", 2)
    assert r.input_tokens + r.output_tokens == 2200 and len(h.requests) == 2


def test_a_crash_after_the_response_is_cached_does_not_ask_the_model_again(
    tmp_path: Path,
) -> None:
    inj = Injector({2}, only="after_record_call")  # turn 2's response is cached, then crash
    h = harness(tmp_path, [step(("list_dir", {})), FIX, SUBMIT], injector=inj)
    out = go(h)
    assert out.result.outcome == "submitted" and "fixed" in out.result.patch
    assert len(h.requests) == 3  # one request per turn, never twice
    assert [c["cached"] for c in h.events("model_call")] == [False, False, True, False]
    restart = h.events("step_restart")
    assert [x["step"] for x in restart] == ["coder/1/2"]


def test_a_turn_served_from_the_cache_records_its_usage_flagged_cached(tmp_path: Path) -> None:
    """For the wasted-work report: the re-executed turn's row carries what the call cost
    when it was made, flagged, while the task's spend counts it once."""
    u = Usage(100, 20, 0)
    script = [step(("list_dir", {}), usage=u), step(("run", {"command": "ls"}), usage=u), SUBMIT]
    (tmp_path / "clean").mkdir()
    clean = Harness(tmp_path / "clean", model_factory=priced(script))
    go(clean)
    inj = Injector({2}, only="after_record_call")
    h = Harness(tmp_path, model_factory=priced(script), injector=inj)
    go(h)
    rows = {str(r.key): r for r in h.sync.steps(RUN, TASK.task_id)}
    turn2 = rows["coder/1/2"]
    assert turn2.cached and turn2.tokens_in + turn2.tokens_out > 0
    assert not rows["coder/1/1"].cached and not rows["coder/1/3"].cached
    got, want = h.sync.spend(RUN, TASK.task_id), clean.sync.spend(RUN, TASK.task_id)
    assert (got.tokens, got.usd) == (want.tokens, want.usd) and want.tokens > 0


def test_active_time_a_failed_renewal_did_not_book_is_kept(tmp_path: Path) -> None:
    h = harness(tmp_path, [SUBMIT])
    go(h)
    engine = h.engines[-1]  # its task is released: a renewal is refused
    engine.steps._unsent = 5.0
    with pytest.raises(LeaseLost):
        asyncio.run(engine.book_active())
    assert engine.steps._unsent >= 5.0


def test_a_sandbox_killed_mid_turn_restarts_the_turn_from_the_snapshot(tmp_path: Path) -> None:
    world = MemWorld(kill_at_tool_call={2})
    h = harness(tmp_path, [FIX, step(("run", {"command": "pytest"})), SUBMIT], world=world)
    out = go(h)
    assert out.result.outcome == "submitted" and "fixed" in out.result.patch
    assert out.restarts == 1 and h.world.creates >= 2
    assert h.world.reap() == [] and h.world.live() == []


def test_trace_appends_across_sessions(tmp_path: Path) -> None:
    h = harness(tmp_path, [FIX, SUBMIT], injector=Injector({3}))
    go(h)
    import json

    lines = [json.loads(x) for x in h.trace_path.read_text().splitlines()]
    sessions = {x["session"] for x in lines}
    assert sessions == {"s1", "s2"} and all(validate_line(x) == [] for x in lines)
    assert lines[0]["event"] == "task_start" and lines[-1]["event"] == "task_end"
    assert [x["event"] for x in lines].count("resumed") == 1


# --- from the M5a review ---


def test_a_lone_surrogate_from_the_model_is_stored_and_hashed(tmp_path: Path) -> None:
    """Untrusted model output can hold lone surrogates, which UTF-8 refuses. M4 turned
    them into a tool error; the store and the request hash must cope too."""
    h = harness(
        tmp_path,
        [
            step(("read_file", {"path": "bad\ud83d.py"})),
            FakeStep(text="thinking \udcff"),
            SUBMIT,
        ],
        injector=Injector({2}, only="after_record_call"),  # resume through the cache too
    )
    r = go(h).result
    assert r.outcome == "no_patch" and r.turns == 3 and h.crashes == ["after_record_call"]
    assert len(h.requests) == 3


def _billed_failure() -> Any:
    class Failing:
        name = "flaky"

        def __init__(self) -> None:
            self.calls = 0

        async def complete(self, messages: Any, *a: Any) -> Response:
            self.calls += 1
            if len(messages) <= 2:  # the first turn works
                return await FakeModel([step(("list_dir", {}))]).complete(messages, *a)
            att = Attempt(
                datetime.now(UTC), 0.1, 200, "finish_reason aborted", 0.0, Usage(0, 10, 5), 0.25
            )
            raise ModelUnavailableError("5 attempts failed", attempts=[att] * 2)

    return Failing()


def test_a_failed_model_call_is_replayed_not_paid_again_after_a_crash(tmp_path: Path) -> None:
    clean = go(Harness(tmp_path / "clean", model_factory=_billed_failure)).result
    inj = Injector({2}, only="before_completed:coder")  # turn 2 failed and was billed
    h = Harness(tmp_path / "crash", model_factory=_billed_failure, injector=inj)
    r = go(h).result
    assert h.crashes == ["before_completed:coder"]
    assert (r.outcome, r.turns, r.cost_usd) == (clean.outcome, clean.turns, clean.cost_usd)
    assert (r.outcome, r.cost_usd) == ("error:model", 0.5)
    assert len(h.requests) == 2  # the failed call was not made again
    assert [c["cached"] for c in h.events("model_call")] == [False, False, True]


def test_a_patch_lost_to_infrastructure_is_not_reported_as_no_patch(tmp_path: Path) -> None:
    h = harness(tmp_path, [FIX, SUBMIT], world=MemWorld(fail_capture=True))
    out = go(h)
    r = out.result
    assert r.outcome == "error:sandbox" and r.patch == "" and r.ended_by == "submit"
    assert r.error is not None and "capture" in r.error
    [pred] = h.sync.predictions(RUN)  # the (empty) prediction is still written once
    assert pred.patch == ""


def test_an_agent_that_breaks_its_repo_is_not_restarted_as_a_lost_sandbox(
    tmp_path: Path,
) -> None:
    h = harness(tmp_path, [FIX, SUBMIT], world=MemWorld(broken_git=True))
    out = go(h)
    r = out.result
    assert out.restarts == 0 and h.events("step_restart") == []
    assert r.outcome == "no_patch" and r.error is not None and "capture" in r.error


def test_the_grade_retry_is_told_why_the_previous_grading_failed(tmp_path: Path) -> None:
    """A grader sandbox that died mid-test restarts the grade step; each retry gets the
    previous execution's error, which carries the death count."""
    seen: list[str | None] = []

    async def dies_twice_then_grades(patch: str, previous_error: str | None) -> dict[str, Any]:
        seen.append(previous_error)
        n = deaths_during_tests(previous_error)
        if n < 2:
            raise SandboxFailure(f"grader sandbox died during the tests (death {n + 1}, x): gone")
        return {"solved": False, "applied": True, "error": "tests killed: oom"}

    h = harness(tmp_path, [FIX, SUBMIT], grader=dies_twice_then_grades)
    out = go(h)
    assert [deaths_during_tests(e) for e in seen] == [0, 1, 2]
    assert out.restarts == 2 and out.grade is not None
    assert out.grade["error"] == "tests killed: oom" and out.result.outcome == "submitted"


def test_a_grader_bug_keeps_the_patch_and_the_prediction(tmp_path: Path) -> None:
    async def broken(patch: str, previous_error: str | None) -> dict[str, Any]:
        raise KeyError("fail_to_pass")

    h = harness(tmp_path, [FIX, SUBMIT], grader=broken)
    out = go(h)
    assert out.result.outcome == "submitted" and "fixed" in out.result.patch
    assert out.grade is None
    [pred] = h.sync.predictions(RUN)
    assert pred.patch == out.result.patch


def test_the_run_cap_stops_new_model_calls(tmp_path: Path) -> None:
    usage = Usage(0, 400, 100)  # $0.60 a call at the PRICED rates
    script = [step(("list_dir", {"depth": d}), usage=usage) for d in (1, 2, 3)] + [SUBMIT]
    h = Harness(
        tmp_path,
        model_factory=lambda: FakeModel(script, name="priced", prices=PRICED),
        budgets=Budgets(cost_usd=100.0, run_cost_usd=1.0),
    )
    r = go(h).result
    # Call 2 takes the run to $1.20 (> $1.00): recorded, not acted on; no third call.
    assert r.outcome == "budget_exceeded:run_cost" and r.turns == 2
    assert len(h.requests) == 2 and h.sync.run_spent(RUN) == pytest.approx(1.2)


def test_active_time_booked_before_a_crash_counts_after_the_resume(tmp_path: Path) -> None:
    # Every turn changes the file, so neither loop rule ends the task first.
    writes = [("write_file", {"path": "app.py", "content": f"x = {i}\n"}) for i in range(30)]
    script = [step(w) for w in writes] + [SUBMIT]
    ticks = iter(range(0, 10**9, 10))

    def clock() -> float:
        return float(next(ticks))

    b = Budgets(time_s=2000)
    clean = go(harness(tmp_path / "clean", script, budgets=b, clock=clock)).result
    assert clean.outcome == "budget_exceeded:time" and 3 < clean.turns < 25
    inj = Injector({clean.turns - 1}, only="after_completed:coder")
    h = harness(tmp_path / "crash", script, budgets=b, clock=clock, injector=inj)
    out = go(h)
    assert h.crashes == ["after_completed:coder"]
    # Had the first session's time been dropped, the resumed one would run about as many
    # turns again as the clean run did in all.
    assert out.result.outcome == "budget_exceeded:time"
    assert out.result.turns <= clean.turns + 1
    assert out.active_s >= b.time_s


# --- M5b: snapshot cleanup, waits, stored results ---


def test_a_finished_task_deletes_its_snapshots(tmp_path: Path) -> None:
    h = harness(tmp_path, [FIX, SUBMIT])
    out = go(h)
    assert out.result.outcome == "submitted"
    refs = h.sync.snapshot_refs(RUN)
    assert len(refs) >= 2 and all(deleted for _, _, deleted in refs)  # base + a turn
    assert h.world.snapshots == {} and h.world.snapshot_deletes == len(refs)
    gc = h.sync.steps(RUN, TASK.task_id)[-1]
    assert str(gc.key) == "gc/1/0" and gc.output == {"deleted": len(refs), "left": 0}


def test_a_snapshot_another_unfinished_task_uses_is_kept(tmp_path: Path) -> None:
    """Content addressing: another task in the store with the same base keeps it."""
    h = harness(tmp_path, [FIX, SUBMIT])
    h.sync.add_tasks(RUN, ["other"])
    other = h.sync.claim(RUN, "w-other", 10**6, 0.0, "other")
    assert other is not None
    # A task that submits at once snapshots only the base: the same id this task gets.
    probe_h = harness(tmp_path / "probe", [SUBMIT])
    go(probe_h)
    probe = [s for _, s, _ in probe_h.sync.snapshot_refs(RUN)]
    base = probe[0]  # setup's snapshot: the same files, so the same content address
    h.sync.add_snapshot_ref(other, base, h.sync.gc_generation())
    go(h)
    assert list(h.world.snapshots) == [base]
    h.sync.release(other, "done", "submitted", 1.0)
    assert base in h.sync.claim_gc(RUN)[1]  # the end-of-run sweep gets it


def test_snapshot_cleanup_that_fails_does_not_change_the_outcome(tmp_path: Path) -> None:
    h = harness(tmp_path, [FIX, SUBMIT], world=MemWorld(fail_snapshot_delete=True))
    out = go(h)
    assert out.result.outcome == "submitted" and out.grade is not None
    gc = h.sync.steps(RUN, TASK.task_id)[-1]
    refs = h.sync.snapshot_refs(RUN)
    assert gc.output == {"deleted": 0, "left": len(refs)}
    # Stopped at the first failure (with sandboxd down each would wait out a window).
    assert h.world.snapshot_delete_attempts == 1
    assert not any(deleted for _, _, deleted in refs)
    assert len(h.sync.gc_candidates(RUN)) == len(h.world.snapshots)  # left for the sweep


def test_waiting_for_capacity_is_not_active_time(tmp_path: Path) -> None:
    now = [0.0]

    def advance(s: float) -> None:
        now[0] += s

    script = [FIX, SUBMIT]
    clean = go(harness(tmp_path / "clean", script, clock=lambda: now[0]))
    world = MemWorld(wait_on_create_s=500.0, advance=advance)
    h = harness(tmp_path / "wait", script, clock=lambda: now[0], world=world)
    out = go(h)
    assert out.result.outcome == clean.result.outcome == "submitted"
    waits = h.events("wait")
    assert [w["state"] for w in waits][:2] == ["started", "ended"]
    assert waits[1]["waited_s"] == 500.0 and waits[1]["reason"] == "capacity"
    assert out.active_s < 1.0  # the clock only moved while waiting
    assert h.sync.task(RUN, TASK.task_id).spend.active_s < 1.0
    assert all(not validate_line(x) for x in h.lines())


def test_a_missing_snapshot_on_restore_ends_the_task_error_sandbox(tmp_path: Path) -> None:
    """The sandbox dies mid-turn and the snapshot it would restore from is gone: every
    restore fails, the step gives up after its executions and nothing is left over."""
    world = MemWorld(kill_at_tool_call={2}, lose_snapshots_on_kill=True)
    h = harness(tmp_path, [FIX, FIX, SUBMIT], world=world)
    out = go(h)
    assert out.result.outcome == "error:sandbox"
    world.reap()
    assert world.live() == []
    assert h.sync.task(RUN, TASK.task_id).sandbox_id is None


def test_the_task_result_is_stored_with_its_release(tmp_path: Path) -> None:
    h = harness(tmp_path, [FIX, SUBMIT])
    out = go(h)
    row = h.sync.task(RUN, TASK.task_id)
    assert row.result is not None
    assert row.result["coder"] == out.result.to_json()
    assert row.result["grade"] == out.grade and row.result["tool_calls"] == out.tool_calls


def test_sandbox_create_keys_carry_the_store_id(tmp_path: Path) -> None:
    h = harness(tmp_path, [FIX, SUBMIT])
    go(h)
    sid = h.sync.store_id()
    assert h.world.by_key and all(k.startswith(f"{sid}:{RUN}:") for k in h.world.by_key)
