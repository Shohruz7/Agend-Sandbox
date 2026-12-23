"""Durable steps (ADR 0003): the machinery every stage of a task runs on.

A step is recorded `started` before any side effect and `completed` with its output after.
A step whose sandbox is lost runs again, in a new sandbox restored from `last_snapshot`, at
most `max_executions` times. The runner also owns the task's one live sandbox and its
active time (ADR 0007).
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from agentsandbox.trace import TraceWriter
from agentsandbox.workflow.ops import INFRA_ERRORS, SandboxOps, Workspace
from agentsandbox.workflow.serde import canonical
from agentsandbox.workflow.sqlite import AsyncStore
from agentsandbox.workflow.store import Lease, StepKey, StepRecord

log = logging.getLogger(__name__)

MAX_EXECUTIONS = 5
CrashPoint = Callable[[str], Awaitable[None]]


class StepRetriesExhausted(Exception):
    """A step was executed `max_executions` times without completing."""

    def __init__(self, key: StepKey, infra: bool, last_error: str | None) -> None:
        super().__init__(f"step {key} ran {MAX_EXECUTIONS} times: {last_error or 'no detail'}")
        self.key = key
        self.infra = infra  # the last execution failed on the sandbox or sandboxd
        self.last_error = last_error


async def _no_crash(_point: str) -> None:
    return None


class StepRunner:
    def __init__(
        self,
        store: AsyncStore,
        lease: Lease,
        ops: SandboxOps,
        trace: TraceWriter,
        *,
        lease_ttl_s: float = 30.0,
        max_executions: int = MAX_EXECUTIONS,
        clock: Callable[[], float] = time.monotonic,
        wallclock: Callable[[], float] = time.time,
        crash: CrashPoint | None = None,
    ) -> None:
        self.store = store
        self.lease = lease
        self.ops = ops
        self.trace = trace
        self.clock = clock
        self.wall = wallclock
        self.crash = crash or _no_crash
        self._lease_ttl_s = lease_ttl_s
        self._max_executions = max_executions

        self.store_id = ""
        self.records: dict[StepKey, StepRecord] = {}
        self.ws: Workspace | None = None
        self.last_snapshot: str | None = None  # what a new sandbox is restored from
        self.executions = 0
        self.restarts = 0
        self.previous_error: str | None = None  # the running step's last failed execution
        self._creates = 0
        self._current: StepKey | None = None
        # Active time (ADR 0007): booked to the store at each step end and by heartbeat.
        self.booked = 0.0
        self._unsent = 0.0  # active time accrued locally, not yet booked to the store
        self._mark = 0.0
        self._in_step = False
        self._paused = False  # waiting on sandboxd (outage or capacity): not active time
        self._wait_started = 0.0
        self._waits = 0

    @property
    def sandbox_id(self) -> str | None:
        """The sandbox the task is using right now, if any (for test hooks)."""
        return self.ws.id if self.ws is not None else None

    async def abandon(self) -> None:
        """Best effort, for a session that ends without finishing (lease lost, a bug):
        destroy the sandbox it holds. No store writes: they may no longer be ours."""
        ws, self.ws = self.ws, None
        if ws is not None:
            try:
                await self.ops.destroy(ws.id)
            except Exception as e:  # noqa: BLE001 - the sandbox lease and reaper are the backstop
                log.warning("could not destroy sandbox %s: %s", ws.id, e)

    # --- steps ---

    def done(self, key: StepKey) -> dict[str, Any] | None:
        rec = self.records.get(key)
        if rec is None or rec.status != "completed":
            return None
        return rec.output

    async def step(
        self,
        key: StepKey,
        input_hash: str,
        body: Callable[[], Awaitable[dict[str, Any]]],
        *,
        snapshot_of: Callable[[dict[str, Any]], str | None] = lambda o: o.get("snapshot_id"),
        spend_of: Callable[[dict[str, Any]], tuple[int, int, float]] = lambda o: (0, 0, 0.0),
    ) -> dict[str, Any]:
        """Run `key` durably: started, body, completed. A sandbox failure records the
        execution as failed, drops the sandbox and runs the step again."""
        rec = self.records.get(key)
        prior = rec.executions if rec is not None else 0
        last_error = (rec.output or {}).get("error") if rec is not None else None
        infra = rec is not None and rec.status == "failed"
        while True:
            if prior >= self._max_executions:
                raise StepRetriesExhausted(key, infra, last_error)
            await self.crash(f"before_started:{key.stage}")
            prior = await self.store.step_started(self.lease, key, input_hash, self.wall())
            self.executions += 1
            if prior > 1:
                self.restarts += 1
                self.trace.emit(
                    "step_restart",
                    step=str(key),
                    execution=prior,
                    error=last_error or "the earlier execution was cut off",
                )
            self._begin(key)
            await self.crash(f"after_started:{key.stage}")
            self.previous_error = last_error
            try:
                output = await body()
            except INFRA_ERRORS as e:
                await self._finish_active()
                last_error, infra = f"{type(e).__name__}: {e}"[:500], True
                # Failed first: a crash before the drop leaves the sandbox on the task row,
                # and the next session destroys it.
                await self.store.step_failed(self.lease, key, last_error, self.wall())
                await self.drop_sandbox()
                continue
            await self.crash(f"before_completed:{key.stage}")
            tin, tout, cost = spend_of(output)
            await self._finish_active()
            await self.store.step_completed(
                self.lease,
                key,
                output,
                self.wall(),
                snapshot_id=snapshot_of(output),
                tokens_in=tin,
                tokens_out=tout,
                cost_usd=cost,
                cached=bool(output.get("cached")),
            )
            await self.crash(f"after_completed:{key.stage}")
            # As a resume will read it back (sorted keys, no tuples): a prompt built from it
            # must hash the same either way, or a cached model call is paid for twice.
            replayed: dict[str, Any] = json.loads(canonical(output))
            return replayed

    # --- active time ---

    def _begin(self, key: StepKey) -> None:
        self._current, self._in_step, self._mark = key, True, self.clock()

    def _counting(self) -> bool:
        return self._in_step and not self._paused

    def _accrue(self) -> None:
        if self._counting():
            now = self.clock()
            delta, self._mark = now - self._mark, now
            self.booked += delta
            self._unsent += delta

    def active(self) -> float:
        running = self.clock() - self._mark if self._counting() else 0.0
        return self.booked + running

    async def book_active(self) -> None:
        """Book active time since the last booking and renew the task lease; the worker's
        heartbeat calls this, so a crash loses at most one heartbeat of active time.
        While paused it still renews the lease but books nothing."""
        self._accrue()
        delta, self._unsent = self._unsent, 0.0
        try:
            await self.store.renew(self.lease, self._lease_ttl_s, self.wall(), delta)
        except BaseException:
            self._unsent += delta  # booked with the next renewal that gets through
            raise

    def on_wait(self, waiting: bool, reason: str) -> None:
        """The sandboxd client's retry policy calls this when it starts and stops waiting
        out an outage or `capacity`: that time is not active time (ADR 0007). Waits can
        overlap (a sandbox lease renewal and the step's own call): counted, so time
        counts again only once the last one ends."""
        if waiting:
            self._waits += 1
            if self._waits == 1:
                self._accrue()
                self._paused, self._wait_started = True, self.clock()
                self.trace.emit("wait", reason=reason, state="started", waited_s=0.0)
        elif self._waits > 0:
            self._waits -= 1
            if self._waits == 0:
                self._paused, self._mark = False, self.clock()
                waited = self._mark - self._wait_started
                self.trace.emit("wait", reason=reason, state="ended", waited_s=round(waited, 3))

    async def _finish_active(self) -> None:
        await self.book_active()
        self._in_step = False

    # --- sandboxes ---

    async def sandbox(self) -> Workspace:
        if self.ws is None:
            self._creates += 1
            key = (
                f"{self.store_id}:{self.lease.run_id}:{self.lease.task_id}:{self._current}:"
                f"{self.lease.epoch}:{self._creates}"
            )
            ws = await self.ops.create(from_snapshot=self.last_snapshot, key=key)
            await self.crash("after_create")
            await self.store.set_sandbox(self.lease, ws.id)
            self.ws = ws
        return self.ws

    async def destroy(self, sandbox_id: str) -> None:
        try:
            await self.ops.destroy(sandbox_id)
        except INFRA_ERRORS:
            pass  # best effort: the sandbox lease and reaper are the backstop
        if self.ws is not None and self.ws.id == sandbox_id:
            self.ws = None
        await self.store.set_sandbox(self.lease, None)

    async def restart_from(self, snapshot: str | None) -> None:
        """The next sandbox starts from `snapshot`; the current one, if any, goes."""
        await self.drop_sandbox()
        self.last_snapshot = snapshot

    async def drop_sandbox(self) -> None:
        if self.ws is not None:
            await self.destroy(self.ws.id)

    async def snapshot(self, ws: Workspace) -> str:
        """Snapshot, and count it for cleanup at once, so one taken by a step that is then
        cut off is still deleted when the task ends."""
        gen = await self.store.gc_generation()
        snap = await ws.snapshot()
        await self.store.add_snapshot_ref(self.lease, snap, gen)
        return snap


def exhausted(e: StepRetriesExhausted) -> dict[str, Any]:
    kind = "error:sandbox" if e.infra else "error:step_retries"
    return {"ended_by": "error", "kind": kind, "error": f"{kind[6:]}: {e}"}
