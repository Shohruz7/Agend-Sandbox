"""Keep N worker processes alive until every task of a run is done (ADR 0003).

The scheduler owns no task: workers claim them from the store. It starts the workers,
replaces any that exits while tasks remain (crashed, killed, or a bug), and stops once
the store says the run is done. A replaced worker gets a new name, so its leases are
taken over like any dead worker's, by lease expiry and an epoch bump.

Workers are started in the scheduler's own process group, so killing the group (as the
`--resume` test does) takes them all down with it.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from agentsandbox.workflow.sqlite import AsyncStore

log = logging.getLogger(__name__)


class SchedulerError(RuntimeError):
    """Workers kept dying: more restarts than allowed while tasks remained."""


@dataclass
class Scheduler:
    store: AsyncStore
    run_id: str
    workers: int
    command: Callable[[str], Sequence[str]]  # a worker's name -> its argv
    log_dir: Path
    env: Mapping[str, str] | None = None
    poll_s: float = 0.5
    max_restarts: int = 10
    stop_timeout_s: float = 30.0
    restarts: int = 0
    exits: list[tuple[str, int]] = field(default_factory=list)  # (worker, return code)
    # The worker processes running now, by name (read by the chaos harness).
    live: dict[str, asyncio.subprocess.Process] = field(default_factory=dict)

    async def run(self) -> None:
        if self.workers < 1:
            raise ValueError("workers must be at least 1")
        procs = self.live
        try:
            for i in range(self.workers):
                name = f"w{i + 1}"
                procs[name] = await self._start(name)
            while True:
                await asyncio.sleep(self.poll_s)
                if await self._done():
                    break
                for name, proc in list(procs.items()):
                    if proc.returncode is None:
                        continue
                    del procs[name]
                    self.exits.append((name, proc.returncode))
                    if await self._done():
                        break
                    if self.restarts >= self.max_restarts:
                        raise SchedulerError(
                            f"run {self.run_id}: {self.restarts} worker restarts, "
                            f"last exit {name}={proc.returncode}; see {self.log_dir}"
                        )
                    self.restarts += 1
                    new = f"{name.split('-r')[0]}-r{self.restarts}"
                    log.warning("worker %s exited %s; starting %s", name, proc.returncode, new)
                    procs[new] = await self._start(new)
            # Done: workers notice it themselves and exit; wait for them.
            await self._wait_all(procs)
        finally:
            await self._stop_all(procs)

    async def _done(self) -> bool:
        try:
            tasks = await self.store.tasks(self.run_id)
        except sqlite3.OperationalError as e:
            log.warning("could not read the run's tasks: %s", e)
            return False
        return all(t.status == "done" for t in tasks)

    async def _start(self, name: str) -> asyncio.subprocess.Process:
        self.log_dir.mkdir(parents=True, exist_ok=True)
        out = (self.log_dir / f"worker-{name}.log").open("ab")
        try:
            argv = list(self.command(name))
            return await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=out,
                stderr=out,
                env=dict(self.env) if self.env is not None else None,
            )
        finally:
            out.close()  # the child has its own copy

    async def _wait_all(self, procs: dict[str, asyncio.subprocess.Process]) -> None:
        for name, proc in list(procs.items()):
            try:
                rc = await asyncio.wait_for(proc.wait(), self.stop_timeout_s)
            except TimeoutError:
                log.warning("worker %s did not exit after the run was done", name)
                continue
            self.exits.append((name, rc))
            del procs[name]

    async def _stop_all(self, procs: dict[str, asyncio.subprocess.Process]) -> None:
        """Whatever is still running when the scheduler ends (done, error, cancelled)."""
        for proc in procs.values():
            if proc.returncode is None:
                proc.terminate()
        for name, proc in procs.items():
            try:
                await asyncio.wait_for(proc.wait(), 5)
            except TimeoutError:
                proc.kill()
                await proc.wait()
            self.exits.append((name, proc.returncode if proc.returncode is not None else -9))
        procs.clear()


__all__ = ["Scheduler", "SchedulerError"]
