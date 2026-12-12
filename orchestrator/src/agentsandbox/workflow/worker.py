"""A worker: claims tasks from the store and runs several at once (ADR 0003).

Each claimed task gets an engine and a heartbeat. The heartbeat books the task's active
time and renews its lease every `heartbeat_s`; a worker that stops heartbeating (it
died, or paused too long) loses the task to whoever claims it after the lease expires,
and fencing stops it from writing anything more. Workers run in-process (tests and
`--workers 0`) or as separate OS processes over the same store (`toy.worker`, started by
`workflow.scheduler`).

With `until_done`, a worker with nothing to claim keeps polling until every task of the
run is done: that's how it takes over a task whose worker died (once the lease expires)
and one it gave back itself after a store error.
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
        poll_s: float = 1.0,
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
        self.poll_s = poll_s
        self._wall = wallclock

    async def run(
        self, factory: JobFactory, on_result: OnResult, *, until_done: bool = False
    ) -> None:
        """Claim and run tasks until none is left to claim; with `until_done`, until every
        task of the run is done (polling for expired leases meanwhile)."""
        running: set[asyncio.Task[None]] = set()
        while True:
            while len(running) < self.concurrency:
                lease = await self._claim()
                if lease is None:
                    break
                running.add(asyncio.create_task(self._one(lease, factory, on_result)))
            if not running:
                if not until_done or await self._all_done():
                    return
                await asyncio.sleep(self.poll_s)
                continue
            done, running = await asyncio.wait(
                running,
                timeout=self.poll_s if until_done else None,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for t in done:
                if not t.cancelled() and (e := t.exception()) is not None:
                    # _one handles everything it can; this is a worker bug. The other
                    # tasks keep running; this one's lease expires and it is resumed.
                    log.error("worker bug on a task", exc_info=e)

    async def _claim(self) -> Lease | None:
        try:
            if not await self.store.claimable(self.run_id, self._wall()):
                return None
            return await self.store.claim(self.run_id, self.name, self.lease_ttl_s, self._wall())
        except sqlite3.OperationalError as e:  # busy: try again at the next poll
            log.warning("claim failed: %s", e)
            return None

    async def _all_done(self) -> bool:
        try:
            return all(t.status == "done" for t in await self.store.tasks(self.run_id))
        except sqlite3.OperationalError as e:
            log.warning("could not read the run's tasks: %s", e)
            return False

    async def _one(self, lease: Lease, factory: JobFactory, on_result: OnResult) -> None:
        try:
            job = await factory(lease)
        except Exception as e:  # noqa: BLE001 - one task's bug must not stop the worker
            log.exception("task %s could not start", lease.task_id)
            await self._give_up(lease, e)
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
            await self._give_up(lease, e)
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

    async def _give_up(self, lease: Lease, e: BaseException) -> None:
        """A task the orchestrator failed on ends `error:internal`, so nobody claims it
        again into the same bug. The error goes with it, for the run summary."""
        error = {"internal_error": f"{type(e).__name__}: {str(e)[:500]}"}
        try:
            await self.store.release(lease, "done", INTERNAL_ERROR, self._wall(), result=error)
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
