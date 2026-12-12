"""The event store interface (ADR 0004). Engine code talks to this, never to SQL.

Every write a worker makes for a task carries its `Lease` and is fenced: it checks
the worker id and lease epoch in the same transaction, and raises `LeaseLost` when
another worker has claimed the task since (ADR 0003). A step row moves
`started -> completed` once; a second completion is refused by the database.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol

StepStatus = Literal["started", "completed", "failed"]
TaskStatus = Literal["pending", "running", "done"]


class StoreError(Exception):
    """Base class for store errors."""


class LeaseLost(StoreError):
    """The task was claimed by another worker (or released); this worker must stop."""


class StepAlreadyCompleted(StoreError):
    """A step that is already completed was started or completed again."""


class StepNotStarted(StoreError):
    """A step was completed or failed without being started first."""


class SnapshotRaced(Exception):
    """A cleanup claimed a snapshot id while a live task was taking a snapshot with the
    same content: the file may be deleted under it, so the step takes it again."""


class SchemaMismatch(StoreError):
    """The database was written by another schema version."""


@dataclass(frozen=True)
class StepKey:
    stage: str
    attempt: int
    seq: int

    def __str__(self) -> str:
        return f"{self.stage}/{self.attempt}/{self.seq}"


@dataclass(frozen=True)
class Lease:
    run_id: str
    task_id: str
    worker: str
    epoch: int


@dataclass(frozen=True)
class StepRecord:
    key: StepKey
    status: StepStatus
    executions: int
    input_hash: str | None
    output: dict[str, Any] | None
    snapshot_id: str | None
    tokens_in: int
    tokens_out: int
    cost_usd: float
    cached: bool
    started_at: float
    ended_at: float | None


@dataclass(frozen=True)
class Spend:
    tokens_in: int = 0
    tokens_out: int = 0
    usd: float = 0.0
    active_s: float = 0.0

    @property
    def tokens(self) -> int:
        return self.tokens_in + self.tokens_out


@dataclass(frozen=True)
class TaskRow:
    run_id: str
    task_id: str
    status: TaskStatus
    lease_owner: str | None
    lease_epoch: int
    lease_expires_at: float | None
    sandbox_id: str | None
    spend: Spend
    final_reason: str | None
    result: dict[str, Any] | None = None  # set when the task is released done


@dataclass(frozen=True)
class Event:
    seq: int
    run_id: str
    task_id: str | None
    type: str
    payload: dict[str, Any]
    ts: float


@dataclass(frozen=True)
class Prediction:
    run_id: str
    task_id: str
    patch: str
    policy_case: str


class Store(Protocol):
    # Runs and tasks.
    def create_run(self, run_id: str, config: dict[str, Any], git_sha: str, now: float) -> None: ...
    def add_tasks(self, run_id: str, task_ids: Sequence[str]) -> None: ...
    def store_id(self) -> str: ...
    def claimable(self, run_id: str, now: float) -> bool: ...
    def run_config(self, run_id: str) -> dict[str, Any]: ...
    def run_status(self, run_id: str) -> str: ...
    def set_run_status(self, run_id: str, status: str, now: float) -> None: ...
    def task(self, run_id: str, task_id: str) -> TaskRow: ...
    def tasks(self, run_id: str) -> list[TaskRow]: ...

    # Leases: claim increments the epoch; renew books active time.
    def claim(
        self, run_id: str, worker: str, ttl_s: float, now: float, task_id: str | None = None
    ) -> Lease | None: ...
    def renew(self, lease: Lease, ttl_s: float, now: float, active_s: float = 0.0) -> None: ...
    def release(
        self,
        lease: Lease,
        status: TaskStatus,
        final_reason: str | None,
        now: float,
        result: dict[str, Any] | None = None,
    ) -> None: ...
    def set_sandbox(self, lease: Lease, sandbox_id: str | None) -> None: ...

    # Snapshot references, for garbage collection.
    def gc_generation(self) -> int: ...
    def add_snapshot_ref(self, lease: Lease, snapshot_id: str, since_gen: int) -> None: ...
    def gc_candidates(self, run_id: str, task_id: str | None = None) -> list[str]: ...
    def claim_gc(self, run_id: str, task_id: str | None = None) -> tuple[int, list[str]]: ...
    def unclaim_gc(self, gen: int, snapshot_ids: Sequence[str]) -> None: ...

    # Steps.
    def steps(self, run_id: str, task_id: str) -> list[StepRecord]: ...
    def step_started(self, lease: Lease, key: StepKey, input_hash: str, now: float) -> int: ...
    def step_completed(
        self,
        lease: Lease,
        key: StepKey,
        output: dict[str, Any],
        now: float,
        *,
        snapshot_id: str | None = None,
        tokens_in: int = 0,
        tokens_out: int = 0,
        cost_usd: float = 0.0,
        cached: bool = False,
    ) -> None: ...
    def step_failed(self, lease: Lease, key: StepKey, error: str, now: float) -> None: ...

    # Model-call cache; recording a call also adds its spend to the task and run.
    def cached_call(
        self, run_id: str, task_id: str, request_hash: str
    ) -> dict[str, Any] | None: ...
    def record_call(
        self,
        lease: Lease,
        request_hash: str,
        response: dict[str, Any],
        tokens_in: int,
        tokens_out: int,
        cost_usd: float,
        now: float,
    ) -> bool: ...
    def add_spend(
        self, lease: Lease, tokens_in: int, tokens_out: int, cost_usd: float, now: float
    ) -> None: ...
    def add_unowned_spend(
        self, lease: Lease, tokens_in: int, tokens_out: int, cost_usd: float, now: float
    ) -> None: ...
    def spend(self, run_id: str, task_id: str) -> Spend: ...
    def run_spent(self, run_id: str) -> float: ...

    # Predictions (exactly once) and events (append-only).
    def write_prediction(self, lease: Lease, patch: str, policy_case: str) -> bool: ...
    def predictions(self, run_id: str) -> list[Prediction]: ...
    def append_event(
        self, lease: Lease, type: str, payload: dict[str, Any], now: float
    ) -> None: ...
    def events(self, run_id: str, task_id: str | None = None) -> list[Event]: ...
