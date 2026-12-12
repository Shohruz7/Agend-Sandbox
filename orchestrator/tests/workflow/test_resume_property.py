"""The resume property (AGENTS.md: every step is durable).

For random agent scripts and budgets, a run that crashes at random points (before and
after every store write and side effect) and loses sandboxes at random tool calls, and
is resumed each time by a new engine, ends exactly like the same run without crashes:
same outcome, patch, grade, prediction, turns, tokens and cost. Every step is completed
exactly once, there is one prediction, no completed turn ever calls the model or a tool
again, and nothing is left behind once sandboxd's reaper has run.
"""

from __future__ import annotations

import asyncio
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

from harness import RUN, TASK, Harness, priced
from hypothesis import HealthCheck, event, given, settings
from hypothesis import strategies as st
from memworld import Injector, MemWorld

from agentsandbox.models.fake import FakeStep, FakeToolCall
from agentsandbox.models.types import Usage, turn_of
from agentsandbox.workflow.budgets import Budgets
from agentsandbox.workflow.engine import TaskOutcome

PATHS = ["app.py", "README", "lib/util.py"]
CONTENTS = ["x = 1\n", "x = 2  # fixed\n", ""]


def _call(name: str, **args: Any) -> FakeToolCall:
    return FakeToolCall(name, args)


usage = st.builds(Usage, st.just(0), st.integers(0, 400), st.integers(0, 200))
tool_call = st.one_of(
    st.builds(
        lambda p, c: _call("write_file", path=p, content=c),
        st.sampled_from(PATHS),
        st.sampled_from(CONTENTS),
    ),
    st.builds(lambda p: _call("read_file", path=p), st.sampled_from(PATHS)),
    st.builds(lambda d: _call("list_dir", depth=d), st.integers(1, 3)),
    st.builds(lambda c: _call("run", command=c), st.sampled_from(["pytest", "ls"])),
)
turn = st.one_of(
    st.builds(
        lambda cs, u: FakeStep(tool_calls=tuple(cs), usage=u),
        st.lists(tool_call, min_size=1, max_size=3),
        usage,
    ),
    st.builds(lambda u: FakeStep(text="thinking", usage=u), usage),
)
script = st.builds(
    # A fake model needs at least one step; a lone text reply then runs out (error:model).
    lambda body, end: [*body, *end] or [FakeStep(text="hello")],
    st.lists(turn, min_size=0, max_size=10),
    st.sampled_from(
        [
            [FakeStep(tool_calls=(_call("submit", summary="done"),))],
            [FakeStep(text="I'm done"), FakeStep(text="really")],
            [],  # the script runs out: error:model
        ]
    ),
)
budgets = st.builds(
    Budgets,
    turns=st.sampled_from([40, 3, 6]),
    tool_calls=st.sampled_from([200, 2, 5]),
    tokens=st.sampled_from([1_500_000, 600, 2000]),
    # At the PRICED rates a call costs up to $0.80. Mostly out of reach, so the other
    # outcomes stay well covered.
    cost_usd=st.sampled_from([100.0] * 4 + [1.0, 3.0]),
    run_cost_usd=st.sampled_from([None] * 6 + [1.0, 3.0]),
)


def run(tmp: Path, steps: list[FakeStep], b: Budgets, **kw: Any) -> Harness:
    h = Harness(tmp, model_factory=priced(steps), budgets=b, **kw)
    asyncio.run(h.run())
    return h


def summary(out: TaskOutcome, h: Harness) -> dict[str, Any]:
    r = out.result
    [pred] = h.sync.predictions(RUN)
    return {
        "outcome": r.outcome,
        "ended_by": r.ended_by,
        "patch": r.patch,
        "grade": out.grade,
        "prediction": pred.patch,
        "turns": r.turns,
        "tool_calls": out.tool_calls,
        "tokens": (r.input_tokens, r.output_tokens),
        "cost": r.cost_usd,
    }


@settings(
    max_examples=150,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)
@given(steps=script, b=budgets, data=st.data())
def test_a_crashed_and_resumed_run_ends_like_a_clean_one(
    steps: list[FakeStep], b: Budgets, data: st.DataObject
) -> None:
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        counter = Injector()  # counts the crash points a clean run passes
        ref_h = Harness(tmp / "ref", model_factory=priced(steps), budgets=b, injector=counter)
        ref = asyncio.run(ref_h.run())
        visits = counter.visits
        event(ref.result.outcome)  # --hypothesis-show-statistics shows the outcome mix

        crash_at = data.draw(st.sets(st.integers(1, visits), max_size=3), label="crash_at")
        kills = data.draw(
            st.sets(st.integers(1, max(ref_h.world.tool_calls, 1) + 2), max_size=1),
            label="kill_at_tool_call",
        )
        world = MemWorld(kill_at_tool_call=set(kills))
        inj = Injector(set(crash_at))
        h = Harness(
            tmp / "crash", model_factory=priced(steps), budgets=b, injector=inj, world=world
        )
        out = asyncio.run(h.run())

        # Same result as the clean run.
        assert summary(out, h) == summary(ref, ref_h), (inj.crashed, kills)
        assert len(h.crashes) == len(inj.crashed)

        # Every step completed exactly once, in the rows and in the event log.
        rows = h.sync.steps(RUN, TASK.task_id)
        assert all(r.status == "completed" for r in rows), [(str(r.key), r.status) for r in rows]
        done = Counter(e.payload["step"] for e in h.sync.events(RUN) if e.type == "step_completed")
        assert set(done.values()) == {1}
        assert {str(r.key) for r in rows} == set(done)
        assert len(h.sync.predictions(RUN)) == 1

        # No completed turn called the model again: each turn's requests are bounded by
        # the executions its step had (a clean run asks each turn once).
        asked = Counter(turn_of(req) + 1 for req in h.requests)
        execs = {r.key.seq: r.executions for r in rows if r.key.stage == "coder"}
        for seq, n in asked.items():
            assert n <= execs.get(seq, 0), (seq, n, execs)
        assert len(h.requests) <= len(ref_h.requests) + len(inj.crashed) + len(kills)

        # Nothing left once the reaper has removed what dead sessions left behind.
        h.world.reap()
        assert h.world.live() == []
        # Every snapshot the task took, cut-off steps' included, was deleted at its end.
        assert h.world.snapshots == {} and ref_h.world.snapshots == {}
        assert all(deleted for _, _, deleted in h.sync.snapshot_refs(RUN))
        task = h.sync.task(RUN, TASK.task_id)
        assert (task.status, task.sandbox_id, task.final_reason) == (
            "done",
            None,
            ref.result.outcome,
        )


def test_every_crash_point_is_reachable() -> None:
    """The property test only means something if crashes land on every kind of point."""
    with tempfile.TemporaryDirectory() as d:
        steps = [
            FakeStep(tool_calls=(_call("write_file", path="app.py", content="fixed"),)),
            FakeStep(tool_calls=(_call("submit"),)),
        ]
        counter = Injector()
        asyncio.run(Harness(Path(d), script=steps, injector=counter).run())
    kinds = {p.split(":")[0] for p in counter.points}
    assert kinds >= {
        "before_started",
        "after_started",
        "after_create",
        "after_snapshot",
        "after_model",
        "after_record_call",
        "after_tool",
        "before_completed",
        "after_completed",
        "before_prediction",
        "after_prediction",
        "before_release",
    }
