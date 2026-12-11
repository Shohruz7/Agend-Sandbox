"""The in-process worker: claims, concurrency, heartbeats, and tasks that fail."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from pathlib import Path
from typing import Any

from agentsandbox.toy.suite import AgentTask
from agentsandbox.workflow.engine import TaskOutcome
from agentsandbox.workflow.sqlite import AsyncStore, SQLiteStore
from agentsandbox.workflow.store import Lease, LeaseLost
from agentsandbox.workflow.worker import INTERNAL_ERROR, Job, Worker

RUN = "run-w"


class FakeEngine:
    """Stands in for TaskEngine: sleeps, then returns or raises."""

    def __init__(self, store: AsyncStore, lease: Lease, state: dict[str, Any]) -> None:
        self.store, self.lease, self.state = store, lease, state
        self.beats = 0

    async def run(self, task: AgentTask) -> TaskOutcome:
        s = self.state
        s["running"] += 1
        s["peak"] = max(s["peak"], s["running"])
        try:
            await asyncio.sleep(s.get("sleep", 0.05))
            behaviour = s.get("behaviour", {}).get(task.task_id)
            if behaviour == "raise":
                raise RuntimeError("bug in the orchestrator")
            if behaviour == "lease_lost":
                raise LeaseLost("taken over")
            if behaviour == "store_busy":
                raise sqlite3.OperationalError("database is locked")
            await self.store.release(self.lease, "done", "submitted", time.time())
            return "ok-" + task.task_id  # type: ignore[return-value]
        finally:
            s["running"] -= 1

    async def book_active(self) -> None:
        self.beats += 1
        self.state.setdefault("beats", {})[self.lease.task_id] = self.beats
        if self.state.get("behaviour", {}).get(self.lease.task_id) == "taken_over":
            raise LeaseLost("epoch moved on")

    async def abandon(self) -> None:
        self.state.setdefault("abandoned", []).append(self.lease.task_id)


def setup(tmp_path: Path, ids: list[str]) -> AsyncStore:
    store = AsyncStore(SQLiteStore(tmp_path / "store.db"))

    async def go() -> None:
        await store.create_run(RUN, {}, "sha", time.time())
        await store.add_tasks(RUN, ids)

    asyncio.run(go())
    return store


def run_worker(
    store: AsyncStore, state: dict[str, Any], *, concurrency: int, heartbeat_s: float = 10.0
) -> tuple[dict[str, Any], list[str]]:
    results: dict[str, Any] = {}
    closed: list[str] = []

    async def factory(lease: Lease) -> Job:
        if state.get("behaviour", {}).get(lease.task_id) == "factory":
            raise ValueError("could not build the task")

        async def close() -> None:
            closed.append(lease.task_id)

        engine = FakeEngine(store, lease, state)
        return Job(engine, AgentTask(lease.task_id, "issue", {}), close)  # type: ignore[arg-type]

    async def on_result(lease: Lease, out: TaskOutcome | None, err: BaseException | None) -> None:
        if state.get("behaviour", {}).get(lease.task_id) == "report_fails":
            raise RuntimeError("reporting broke")
        results[lease.task_id] = out if err is None else err

    w = Worker(store, RUN, "w1", concurrency=concurrency, heartbeat_s=heartbeat_s)
    asyncio.run(w.run(factory, on_result))
    return results, closed


def test_runs_every_task_and_never_more_than_the_concurrency(tmp_path: Path) -> None:
    ids = [f"t{i}" for i in range(7)]
    store = setup(tmp_path, ids)
    state: dict[str, Any] = {"running": 0, "peak": 0}
    results, closed = run_worker(store, state, concurrency=3)
    assert results == {t: f"ok-{t}" for t in ids}
    assert state["peak"] == 3 and sorted(closed) == ids
    rows = asyncio.run(store.tasks(RUN))
    assert {r.status for r in rows} == {"done"}


def test_a_task_the_orchestrator_fails_on_ends_internal_and_the_rest_run(
    tmp_path: Path,
) -> None:
    ids = ["a", "b", "c", "d"]
    store = setup(tmp_path, ids)
    state: dict[str, Any] = {
        "running": 0,
        "peak": 0,
        "behaviour": {"a": "raise", "b": "factory"},
    }
    results, closed = run_worker(store, state, concurrency=2)
    assert isinstance(results["a"], RuntimeError) and isinstance(results["b"], ValueError)
    assert results["c"] == "ok-c" and results["d"] == "ok-d"
    assert "a" in closed and "b" not in closed  # no job was built for b
    rows = {r.task_id: r for r in asyncio.run(store.tasks(RUN))}
    # Released as done, so no later worker claims them into the same bug.
    assert rows["a"].status == rows["b"].status == "done"
    assert rows["a"].final_reason == rows["b"].final_reason == INTERNAL_ERROR


def test_a_lost_lease_is_reported_and_the_task_left_to_its_new_owner(tmp_path: Path) -> None:
    store = setup(tmp_path, ["a"])
    state: dict[str, Any] = {"running": 0, "peak": 0, "behaviour": {"a": "lease_lost"}}
    results, _ = run_worker(store, state, concurrency=1)
    assert isinstance(results["a"], LeaseLost)
    row = asyncio.run(store.task(RUN, "a"))
    assert row.status == "running" and row.final_reason is None  # not released by us


def test_heartbeats_book_active_time_while_a_task_runs(tmp_path: Path) -> None:
    store = setup(tmp_path, ["a"])
    state: dict[str, Any] = {"running": 0, "peak": 0, "sleep": 0.25}
    run_worker(store, state, concurrency=1, heartbeat_s=0.05)
    assert state["beats"]["a"] >= 3


def test_a_heartbeat_that_finds_the_lease_lost_stops_the_engine(tmp_path: Path) -> None:
    store = setup(tmp_path, ["a", "b"])
    state: dict[str, Any] = {
        "running": 0,
        "peak": 0,
        "sleep": 5.0,  # would run for 5 s; the heartbeat stops it at the first beat
        "behaviour": {"a": "taken_over", "b": "taken_over"},
    }
    t0 = time.monotonic()
    results, closed = run_worker(store, state, concurrency=2, heartbeat_s=0.05)
    assert time.monotonic() - t0 < 2.0
    assert all(isinstance(results[t], LeaseLost) for t in ("a", "b"))
    assert sorted(state["abandoned"]) == ["a", "b"] and sorted(closed) == ["a", "b"]
    # Not released by us: the new owner has it.
    assert {r.status for r in asyncio.run(store.tasks(RUN))} == {"running"}


def test_a_busy_store_leaves_the_task_for_resume_not_failed(tmp_path: Path) -> None:
    store = setup(tmp_path, ["a"])
    state: dict[str, Any] = {"running": 0, "peak": 0, "behaviour": {"a": "store_busy"}}
    results, _ = run_worker(store, state, concurrency=1)
    assert isinstance(results["a"], sqlite3.OperationalError)
    row = asyncio.run(store.task(RUN, "a"))
    assert row.status == "running" and row.final_reason is None
    assert state["abandoned"] == ["a"]


def test_a_report_that_fails_does_not_stop_the_other_tasks(tmp_path: Path) -> None:
    ids = ["a", "b", "c"]
    store = setup(tmp_path, ids)
    state: dict[str, Any] = {"running": 0, "peak": 0, "behaviour": {"a": "report_fails"}}
    results, closed = run_worker(store, state, concurrency=1)
    assert results == {"b": "ok-b", "c": "ok-c"} and sorted(closed) == ids


# --- M5b: polling until the run is done ---


def _factory(store: AsyncStore, state: dict[str, Any]) -> Any:
    async def factory(lease: Lease) -> Job:
        engine = FakeEngine(store, lease, state)
        return Job(engine, AgentTask(lease.task_id, "issue", {}), None)  # type: ignore[arg-type]

    return factory


async def _noop(lease: Lease, out: Any, err: BaseException | None) -> None:
    return None


def test_until_done_takes_over_a_task_whose_worker_died(tmp_path: Path) -> None:
    """A dead worker's task is running with a lease nobody renews: once it expires, a
    polling worker claims it (epoch 2) and finishes it."""
    store = setup(tmp_path, ["a", "b"])
    dead = store.sync.claim(RUN, "dead", 0.5, time.time(), "a")  # never renewed
    assert dead is not None
    state: dict[str, Any] = {"running": 0, "peak": 0}
    w = Worker(store, RUN, "alive", concurrency=2, lease_ttl_s=5, poll_s=0.05)
    asyncio.run(asyncio.wait_for(w.run(_factory(store, state), _noop, until_done=True), 10))
    rows = {t.task_id: t for t in store.sync.tasks(RUN)}
    assert all(t.status == "done" for t in rows.values())
    assert rows["a"].lease_epoch == 2 and rows["b"].lease_epoch == 1


def test_without_until_done_the_worker_leaves_a_held_task(tmp_path: Path) -> None:
    store = setup(tmp_path, ["a", "b"])
    assert store.sync.claim(RUN, "other", 60, time.time(), "a") is not None
    state: dict[str, Any] = {"running": 0, "peak": 0}
    w = Worker(store, RUN, "w", poll_s=0.05)
    asyncio.run(asyncio.wait_for(w.run(_factory(store, state), _noop), 10))
    rows = {t.task_id: t.status for t in store.sync.tasks(RUN)}
    assert rows == {"a": "running", "b": "done"}


def test_a_task_left_after_a_store_error_is_picked_up_again(tmp_path: Path) -> None:
    """A busy store makes the worker give the task back unreleased; with until_done the
    same worker resumes it once its lease expires."""
    store = setup(tmp_path, ["a"])
    state: dict[str, Any] = {"running": 0, "peak": 0, "behaviour": {"a": "store_busy"}}
    calls = {"n": 0}
    real_run = FakeEngine.run

    async def flaky(self: FakeEngine, task: AgentTask) -> TaskOutcome:
        calls["n"] += 1
        if calls["n"] > 1:
            state["behaviour"] = {}
        return await real_run(self, task)

    FakeEngine.run = flaky  # type: ignore[method-assign]
    try:
        w = Worker(store, RUN, "w", lease_ttl_s=0.3, poll_s=0.05)
        asyncio.run(asyncio.wait_for(w.run(_factory(store, state), _noop, until_done=True), 10))
    finally:
        FakeEngine.run = real_run  # type: ignore[method-assign]
    row = store.sync.task(RUN, "a")
    assert row.status == "done" and row.lease_epoch == 2 and calls["n"] == 2


def test_giving_up_stores_the_error(tmp_path: Path) -> None:
    store = setup(tmp_path, ["a"])
    state: dict[str, Any] = {"running": 0, "peak": 0, "behaviour": {"a": "raise"}}
    w = Worker(store, RUN, "w")
    asyncio.run(w.run(_factory(store, state), _noop))
    row = store.sync.task(RUN, "a")
    assert row.final_reason == INTERNAL_ERROR
    assert row.result == {"internal_error": "RuntimeError: bug in the orchestrator"}
