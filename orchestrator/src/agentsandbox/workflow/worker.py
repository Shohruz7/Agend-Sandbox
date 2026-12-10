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
import sqlite3
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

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
                if not t.cancelled() and (e := t.exception()) is not None:
                    # _one handles everything it can; this is a worker bug. The other
                    # tasks keep running; this one's lease expires and it is resumed.
                    log.error("worker bug on a task", exc_info=e)

    async def _one(self, lease: Lease, factory: JobFactory, on_result: OnResult) -> None:
        try:
            job = await factory(lease)
        except Exception as e:  # noqa: BLE001 - one task's bug must not stop the worker
            log.exception("task %s could not start", lease.task_id)
            await self._give_up(lease)
            await self._report(on_result, lease, None, e)
            return
        run = asyncio.create_task(job.engine.run(job.task))
        lost: list[BaseException] = []
        beat = asyncio.create_task(self._heartbeat(job.engine, lease, run, lost))
        try:
            out = await run
        except asyncio.CancelledError:
            if not lost:
                raise  # the worker itself is being cancelled
            await job.engine.abandon()
            log.warning("task %s: lease lost, abandoned (%s)", lease.task_id, lost[0])
            await self._report(on_result, lease, None, lost[0])
        except LeaseLost as e:
            await job.engine.abandon()
            log.warning("task %s: lease lost, abandoned (%s)", lease.task_id, e)
            await self._report(on_result, lease, None, e)
        except sqlite3.OperationalError as e:
            # The store was busy or failing: not the task's fault. Leave it running, not
            # released, so it is resumed once its lease expires.
            await job.engine.abandon()
            log.warning("task %s: store error, left for resume (%s)", lease.task_id, e)
            await self._report(on_result, lease, None, e)
        except Exception as e:  # noqa: BLE001
            log.exception("task %s failed inside the orchestrator", lease.task_id)
            await job.engine.abandon()
            await self._give_up(lease)
            await self._report(on_result, lease, None, e)
        else:
            await self._report(on_result, lease, out, None)
        finally:
            beat.cancel()
            await asyncio.gather(beat, return_exceptions=True)
            if job.close is not None:
                try:
                    await job.close()
                except Exception:  # noqa: BLE001
                    log.exception("closing task %s failed", lease.task_id)

    async def _report(
        self, on_result: OnResult, lease: Lease, out: TaskOutcome | None, e: BaseException | None
    ) -> None:
        try:
            await on_result(lease, out, e)
        except Exception:  # noqa: BLE001 - reporting one task must not stop the others
            log.exception("reporting task %s failed", lease.task_id)

    async def _give_up(self, lease: Lease) -> None:
        """A task the orchestrator failed on ends `error:internal`, so nobody claims it
        again into the same bug."""
        try:
            await self.store.release(lease, "done", INTERNAL_ERROR, self._wall())
        except LeaseLost:
            pass
        except Exception:  # noqa: BLE001 - its lease expires and it is resumed instead
            log.exception("could not release task %s", lease.task_id)

    async def _heartbeat(
        self, engine: TaskEngine, lease: Lease, run: asyncio.Task[Any], lost: list[BaseException]
    ) -> None:
        """Renew the lease; once it is lost, or hasn't been renewed for a whole TTL (it may
        have expired and been taken), stop the engine so it pays for and writes nothing."""
        last_ok = self._wall()
        while True:
            await asyncio.sleep(self.heartbeat_s)
            try:
                await engine.book_active()
                last_ok = self._wall()
            except LeaseLost as e:
                lost.append(e)
            except Exception as e:  # noqa: BLE001 - a missed beat is retried at the next one
                log.warning("heartbeat for task %s failed: %s", lease.task_id, e)
                if self._wall() - last_ok >= self.lease_ttl_s:
                    lost.append(LeaseLost(f"not renewed for {self.lease_ttl_s}s: {e}"))
            if lost:
                run.cancel()
                return
