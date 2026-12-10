"""A worker: claims tasks from the store and runs several at once (ADR 0003).

Each claimed task gets an engine and a heartbeat. The heartbeat books the task's active
time and renews its lease every `heartbeat_s`; a worker that stops heartbeating (it
died, or paused too long) loses the task to whoever claims it after the lease expires,
and fencing stops it from writing anything more. M5a runs workers in-process; M5b runs
them as separate OS processes over the same store.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from agentsandbox.toy.suite import AgentTask
from agentsandbox.workflow.engine import TaskEngine, TaskOutcome
from agentsandbox.workflow.sqlite import AsyncStore
from agentsandbox.workflow.store import Lease, LeaseLost

log = logging.getLogger(__name__)

INTERNAL_ERROR = "error:internal"


@dataclass
class Job:
    engine: TaskEngine
    task: AgentTask
    close: Callable[[], Awaitable[None]] | None = None  # after the task, whatever happened


JobFactory = Callable[[Lease], Awaitable[Job]]
# Called once per claimed task: its outcome, or the exception that ended it.
OnResult = Callable[[Lease, TaskOutcome | None, BaseException | None], Awaitable[None]]


class Worker:
    def __init__(
        self,
        store: AsyncStore,
        run_id: str,
        name: str,
        *,
        concurrency: int = 1,
        lease_ttl_s: float = 30.0,
        heartbeat_s: float = 10.0,
        wallclock: Callable[[], float] = time.time,
    ) -> None:
        if concurrency < 1:
            raise ValueError("concurrency must be at least 1")
        self.store = store
        self.run_id = run_id
        self.name = name
        self.concurrency = concurrency
        self.lease_ttl_s = lease_ttl_s
        self.heartbeat_s = heartbeat_s
        self._wall = wallclock

    async def run(self, factory: JobFactory, on_result: OnResult) -> None:
        """Claim and run tasks until none is left to claim."""
        running: set[asyncio.Task[None]] = set()
        while True:
            while len(running) < self.concurrency:
                lease = await self.store.claim(
                    self.run_id, self.name, self.lease_ttl_s, self._wall()
                )
                if lease is None:
                    break
                running.add(asyncio.create_task(self._one(lease, factory, on_result)))
            if not running:
                return
            done, running = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                t.result()  # _one handles everything; anything here is a worker bug

    async def _one(self, lease: Lease, factory: JobFactory, on_result: OnResult) -> None:
        try:
            job = await factory(lease)
        except Exception as e:  # noqa: BLE001 - one task's bug must not stop the worker
            log.exception("task %s could not start", lease.task_id)
            await self._give_up(lease)
            await on_result(lease, None, e)
            return
        beat = asyncio.create_task(self._heartbeat(job.engine, lease))
        try:
            out = await job.engine.run(job.task)
        except LeaseLost as e:
            log.warning("task %s: lease lost, abandoning it (%s)", lease.task_id, e)
            await on_result(lease, None, e)
        except Exception as e:  # noqa: BLE001
            log.exception("task %s failed inside the orchestrator", lease.task_id)
            await self._give_up(lease)
            await on_result(lease, None, e)
        else:
            await on_result(lease, out, None)
        finally:
            beat.cancel()
            try:
                await beat
            except asyncio.CancelledError:
                me = asyncio.current_task()
                if me is not None and me.cancelling():
                    raise
            if job.close is not None:
                await job.close()

    async def _give_up(self, lease: Lease) -> None:
        """A task the orchestrator failed on ends `error:internal`, so nobody claims it
        again into the same bug."""
        try:
            await self.store.release(lease, "done", INTERNAL_ERROR, self._wall())
        except LeaseLost:
            pass

    async def _heartbeat(self, engine: TaskEngine, lease: Lease) -> None:
        while True:
            await asyncio.sleep(self.heartbeat_s)
            try:
                await engine.book_active()
            except LeaseLost:
                return  # released (done) or taken over: the engine's own writes will tell
            except Exception:  # noqa: BLE001 - a missed beat is retried at the next one
                log.exception("heartbeat for task %s failed", lease.task_id)
