"""The scheduler: keeps worker processes alive until the run is done.

Workers here are a few lines of Python over the same store: they claim every task they
can and finish it, unless told to die first.
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

import pytest

from agentsandbox.workflow.scheduler import Scheduler, SchedulerError
from agentsandbox.workflow.sqlite import AsyncStore, SQLiteStore

RUN = "run-s"

# argv: store, run, name, mode. "die" exits 3 at once; "die-first" dies only if no
# marker file exists yet (so the replacement works); "work" finishes every task.
WORKER = """
import sys, time
from pathlib import Path
from agentsandbox.workflow.sqlite import SQLiteStore
store, run, name, mode = sys.argv[1:5]
marker = Path(store).with_name("died-once")
if mode == "die" or (mode == "die-first" and not marker.exists()):
    marker.touch()
    sys.exit(3)
s = SQLiteStore(store)
while (lease := s.claim(run, name, 30, time.time())) is not None:
    s.release(lease, "done", "submitted", time.time())
"""


def store_with(tmp_path: Path, ids: list[str]) -> AsyncStore:
    sync = SQLiteStore(tmp_path / "store.db")
    sync.create_run(RUN, {}, "sha", time.time())
    sync.add_tasks(RUN, ids)
    return AsyncStore(sync)


def scheduler(tmp_path: Path, store: AsyncStore, mode: str, workers: int = 2) -> Scheduler:
    def command(name: str) -> list[str]:
        return [sys.executable, "-c", WORKER, str(store.sync.path), RUN, name, mode]

    return Scheduler(store, RUN, workers, command, log_dir=tmp_path, poll_s=0.05)


def test_workers_finish_the_run_and_exit(tmp_path: Path) -> None:
    store = store_with(tmp_path, ["a", "b", "c"])
    s = scheduler(tmp_path, store, "work")
    asyncio.run(asyncio.wait_for(s.run(), 30))
    assert all(t.status == "done" for t in store.sync.tasks(RUN))
    assert s.restarts == 0 and sorted(n for n, _ in s.exits) == ["w1", "w2"]
    assert (tmp_path / "worker-w1.log").exists()


def test_a_worker_that_dies_is_replaced_under_a_new_name(tmp_path: Path) -> None:
    store = store_with(tmp_path, ["a", "b"])
    s = scheduler(tmp_path, store, "die-first", workers=1)
    asyncio.run(asyncio.wait_for(s.run(), 30))
    assert all(t.status == "done" for t in store.sync.tasks(RUN))
    assert s.restarts == 1 and s.exits[0] == ("w1", 3) and s.exits[1][0] == "w1-r1"


def test_workers_that_keep_dying_stop_the_scheduler(tmp_path: Path) -> None:
    store = store_with(tmp_path, ["a"])
    s = scheduler(tmp_path, store, "die", workers=1)
    s.max_restarts = 2
    with pytest.raises(SchedulerError, match="2 worker restarts"):
        asyncio.run(asyncio.wait_for(s.run(), 30))
    assert store.sync.task(RUN, "a").status == "pending"


def test_a_cancelled_scheduler_stops_its_workers(tmp_path: Path) -> None:
    store = store_with(tmp_path, ["a"])

    def command(name: str) -> list[str]:
        return [sys.executable, "-c", "import time; time.sleep(60)"]

    s = Scheduler(store, RUN, 2, command, log_dir=tmp_path, poll_s=0.05)

    async def go() -> None:
        task = asyncio.create_task(s.run())
        await asyncio.sleep(0.5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    assert len(s.exits) == 2 and all(rc != 0 for _, rc in s.exits)


def test_an_already_finished_run_starts_workers_that_exit_at_once(tmp_path: Path) -> None:
    store = store_with(tmp_path, ["a"])
    lease = store.sync.claim(RUN, "x", 30, time.time())
    assert lease is not None
    store.sync.release(lease, "done", "submitted", time.time())
    s = scheduler(tmp_path, store, "work", workers=1)
    asyncio.run(asyncio.wait_for(s.run(), 30))
    assert s.restarts == 0


def test_live_shows_the_running_workers_and_the_restart_cap_is_configurable(
    tmp_path: Path,
) -> None:
    store = store_with(tmp_path, ["a"])
    s = scheduler(tmp_path, store, "die", workers=2)
    s.max_restarts = 3
    seen: list[set[str]] = []

    async def go() -> None:
        run = asyncio.create_task(s.run())
        while not run.done():
            seen.append(set(s.live))
            await asyncio.sleep(0.01)
        await run

    with pytest.raises(SchedulerError, match="3 worker restarts"):
        asyncio.run(asyncio.wait_for(go(), 30))
    assert {"w1", "w2"} in seen or any({"w1", "w2"} <= x for x in seen)
    assert s.restarts == 3 and s.live == {}  # stopped on the way out
