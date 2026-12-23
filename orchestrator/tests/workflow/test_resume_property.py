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

from harness import PRICED, RUN, TASK, Harness, priced
from hypothesis import HealthCheck, event, given, settings
from hypothesis import strategies as st
from memworld import Injector, MemWorld

from agentsandbox.models.fake import FakeModel, FakeStep, FakeToolCall
from agentsandbox.models.types import Usage, turn_of
from agentsandbox.toy.suite import AgentTask
from agentsandbox.workflow.budgets import Budgets
from agentsandbox.workflow.engine import TaskOutcome
from agentsandbox.workflow.pipeline import PipelineConfig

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


# --- several roles and attempts ---

REPO = AgentTask(
    "toy-x",
    "app.py must say fixed",
    {"app.py": b"old keep", "tests/test_app.py": b"test_keep: app.py has keep\n"},
)


def _submit(name: str, **args: Any) -> FakeStep:
    return FakeStep(tool_calls=(_call(name, **args),), usage=Usage(0, 20, 10))


def _writes(path: str, contents: list[str]) -> st.SearchStrategy[FakeStep]:
    return st.builds(
        lambda c, u: FakeStep(tool_calls=(_call("write_file", path=path, content=c),), usage=u),
        st.sampled_from(contents),
        usage,
    )


def _look(d: int, u: Usage) -> FakeStep:
    return FakeStep(tool_calls=(_call("list_dir", depth=d),), usage=u)


def _session(work: st.SearchStrategy[FakeStep], ends: list[FakeStep]) -> Any:
    looks = st.builds(_look, st.integers(1, 3), usage)
    talk = [FakeStep(text="hm"), FakeStep(text="done")]
    return st.builds(
        lambda body, end: [*body, *end],
        st.lists(st.one_of(work, looks), max_size=3),
        # Mostly a proper end; sometimes it talks until it's stopped, or the script runs out.
        st.sampled_from(
            [[ends[0]]] * 12 + [[e] for e in ends[1:]] * 4 + [talk, [_look(1, Usage(0, 0, 0))]]
        ),
    )


coder_session = _session(
    st.one_of(
        _writes("app.py", ["fixed keep", "fixed keep 2", "fixed keep 3", "fixed", "old keep"]),
        _writes("tests/test_own.py", ["test_o: app.py has fixed\n"]),
        _writes("tests/test_app.py", ["test_keep: app.py has fixed\n"]),
    ),
    [_submit("submit")],
)
tester_session = _session(
    st.one_of(
        _writes(
            "tests/test_new.py",
            ["test_n: app.py has fixed\n"] * 3 + ["test_n: app.py has nothing\n"],
        ),
        _writes("app.py", ["sabotaged"]),
    ),
    [_submit("submit_tests"), _submit("submit_tests", oops=1)],
)
looking = st.builds(_look, st.integers(1, 3), usage)
planner_session = _session(
    looking,
    [
        _submit("submit_plan", suspected_files=[], root_cause="x", steps=["y"], test_strategy="z"),
        _submit("submit_plan"),
    ],
)
reviewer_session = _session(
    looking,
    [
        _submit("submit_review", verdict="request_changes", reasons=[{"file": "a", "reason": "b"}]),
        _submit("submit_review", verdict="approve", reasons=[]),
        _submit("submit_review", verdict="request_changes", reasons=[]),
    ],
)
role_scripts = st.fixed_dictionaries(
    {("planner", 1): planner_session}
    | {("coder", n): coder_session for n in (1, 2, 3)}
    | {("tester", n): tester_session for n in (1, 2, 3)}
    | {("reviewer", n): reviewer_session for n in (1, 2, 3)}
)


@settings(
    max_examples=150,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)
@given(
    config=st.sampled_from(["coder-retry", "coder-tester", "full", "full"]),
    scripts=role_scripts,
    b=st.builds(
        Budgets,
        turns=st.sampled_from([40, 40, 2]),
        tool_calls=st.sampled_from([200, 200, 2]),
        tokens=st.sampled_from([1_500_000] * 3 + [2000]),
        cost_usd=st.sampled_from([1000.0] * 4 + [2.0]),
    ),
    data=st.data(),
)
def test_a_crashed_pipeline_ends_like_a_clean_one(
    config: str, scripts: Any, b: Budgets, data: st.DataObject
) -> None:
    priced_models = {k: FakeModel(v, name="priced", prices=PRICED) for k, v in scripts.items()}

    def make(tmp: Path, **kw: Any) -> Harness:
        return Harness(
            tmp, models=priced_models, budgets=b, task=REPO, pipeline=cfg, max_sessions=60, **kw
        )

    cfg = PipelineConfig.load(config)
    with tempfile.TemporaryDirectory() as d:
        counter = Injector()
        ref_h = make(Path(d) / "ref", injector=counter)
        ref = asyncio.run(ref_h.run())
        want = summary(ref, ref_h) | {"pipeline": _pipeline(ref_h)}
        event(f"{want['pipeline']['policy_case']} {ref.result.outcome}")
        event(f"attempts {len(want['pipeline']['attempts'])}")

        crash_at = data.draw(st.sets(st.integers(1, counter.visits), max_size=3), label="crash_at")
        tool = data.draw(st.sets(st.integers(1, max(ref_h.world.tool_calls, 1)), max_size=1))
        test = data.draw(st.sets(st.integers(1, max(ref_h.world.test_runs, 1)), max_size=1))
        world = MemWorld(kill_at_tool_call=set(tool), kill_at_test_run=set(test))
        inj = Injector(set(crash_at))
        h = make(Path(d) / "crash", injector=inj, world=world)
        out = asyncio.run(h.run())

        assert summary(out, h) | {"pipeline": _pipeline(h)} == want, (inj.crashed, tool, test)
        rows = h.sync.steps(RUN, TASK.task_id)
        assert all(r.status == "completed" for r in rows)
        assert {r.key for r in rows} == {r.key for r in ref_h.sync.steps(RUN, TASK.task_id)}
        done = Counter(e.payload["step"] for e in h.sync.events(RUN) if e.type == "step_completed")
        assert set(done.values()) == {1}
        assert len(h.requests) <= len(ref_h.requests) + len(inj.crashed) + len(tool)
        h.world.reap()
        assert h.world.live() == [] and h.world.snapshots == {} == ref_h.world.snapshots


def _pipeline(h: Harness) -> dict[str, Any]:
    result = h.sync.task(RUN, TASK.task_id).result
    assert result is not None
    return dict(result["pipeline"])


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
