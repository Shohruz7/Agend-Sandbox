"""SQLite implementation of the event store (ADR 0004).

WAL mode with `synchronous=NORMAL`: every committed transaction survives a process
crash. Transactions are short (`BEGIN IMMEDIATE`, a few statements, commit) and
nothing slow runs inside one. One connection per thread; `AsyncStore` runs calls in
worker threads so the event loop never blocks on the database.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import threading
import time
import uuid
from collections import Counter
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agentsandbox.workflow.serde import canonical
from agentsandbox.workflow.store import (
    Event,
    Lease,
    LeaseLost,
    Prediction,
    SchemaMismatch,
    SnapshotRaced,
    Spend,
    StepAlreadyCompleted,
    StepKey,
    StepNotStarted,
    StepRecord,
    StoreError,
    TaskRow,
    TaskStatus,
)

SCHEMA_VERSION = 3  # 3: several roles and attempts (ADR 0003, M6); older runs can't resume
BUSY_TIMEOUT_MS = 5000
# Waits for the write lock this long are logged; the benchmarks read them from worker logs
# (ADR 0004 checkpoint). A log line survives a killed worker; a counter wouldn't.
LOCK_WAIT_LOG_MS = 10.0

log = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE schema_version (version INTEGER NOT NULL);
CREATE TABLE meta (store_id TEXT NOT NULL, gc_gen INTEGER NOT NULL DEFAULT 0);
CREATE TABLE runs (
    run_id TEXT PRIMARY KEY,
    config_json TEXT NOT NULL,
    git_sha TEXT NOT NULL,
    started_at REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'running',
    spent_usd REAL NOT NULL DEFAULT 0
);
CREATE TABLE tasks (
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    task_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'running', 'done')),
    lease_owner TEXT,
    lease_epoch INTEGER NOT NULL DEFAULT 0,
    lease_expires_at REAL,
    attempt INTEGER NOT NULL DEFAULT 1,
    sandbox_id TEXT,
    spent_tokens_in INTEGER NOT NULL DEFAULT 0,
    spent_tokens_out INTEGER NOT NULL DEFAULT 0,
    spent_usd REAL NOT NULL DEFAULT 0,
    active_s REAL NOT NULL DEFAULT 0,
    final_reason TEXT,
    result_json TEXT,
    PRIMARY KEY (run_id, task_id)
);
CREATE TABLE steps (
    step_id INTEGER PRIMARY KEY,
    run_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('started', 'completed', 'failed')),
    executions INTEGER NOT NULL,
    input_hash TEXT,
    output_json TEXT,
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0,
    cached INTEGER NOT NULL DEFAULT 0,
    snapshot_id TEXT,
    started_at REAL NOT NULL,
    ended_at REAL,
    UNIQUE (run_id, task_id, stage, attempt, seq),
    FOREIGN KEY (run_id, task_id) REFERENCES tasks(run_id, task_id)
);
CREATE TABLE events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    task_id TEXT,
    type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    ts REAL NOT NULL
);
CREATE INDEX events_by_task ON events (run_id, task_id, seq);
CREATE TABLE model_calls (
    run_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    response_json TEXT NOT NULL,
    tokens_in INTEGER NOT NULL,
    tokens_out INTEGER NOT NULL,
    cost_usd REAL NOT NULL,
    ts REAL NOT NULL,
    PRIMARY KEY (run_id, task_id, request_hash)
);
CREATE TABLE snapshot_refs (
    run_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    snapshot_id TEXT NOT NULL,
    deleted INTEGER NOT NULL DEFAULT 0,
    gc_gen INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (run_id, task_id, snapshot_id)
);
CREATE INDEX snapshot_refs_by_id ON snapshot_refs (snapshot_id);
CREATE TABLE predictions (
    run_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    patch TEXT NOT NULL,
    policy_case TEXT NOT NULL,
    UNIQUE (run_id, task_id)
);
"""


@dataclass
class StoreTotals:
    """One store's sums for the metrics exporter (ADR 0013). `stage` is "unattributed"
    for spend no step asked for: uncached failures and calls of a worker that lost
    its lease."""

    tasks: Counter[str] = field(default_factory=Counter)  # by status
    tokens: Counter[tuple[str, str, str]] = field(default_factory=Counter)  # model, stage, dir
    cost_usd: dict[tuple[str, str], float] = field(default_factory=dict)  # model, stage
    step_retries: Counter[str] = field(default_factory=Counter)  # by stage
    recoveries: int = 0  # tasks taken over from a worker that never gave them up


def read_totals(path: Path, timeout_s: float = 1.0) -> StoreTotals:
    """Read a store without creating or changing its tables, in one read transaction."""
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=timeout_s)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN")
        row = conn.execute("SELECT version FROM schema_version").fetchone()
        if row is None or row[0] != SCHEMA_VERSION:
            found = None if row is None else row[0]
            raise SchemaMismatch(f"schema version {found}, this code expects {SCHEMA_VERSION}")
        t = StoreTotals()
        for run in conn.execute("SELECT run_id, config_json, spent_usd FROM runs").fetchall():
            _add_run(conn, t, run)
        return t
    finally:
        conn.close()


def _add_run(c: sqlite3.Connection, t: StoreTotals, run: sqlite3.Row) -> None:
    run_id = (run["run_id"],)
    model = str(json.loads(run["config_json"]).get("model", "unknown"))
    tin = tout = 0
    for r in c.execute(
        "SELECT status, spent_tokens_in, spent_tokens_out FROM tasks WHERE run_id=?", run_id
    ):
        t.tasks[r["status"]] += 1
        tin += r["spent_tokens_in"]
        tout += r["spent_tokens_out"]
    cost = float(run["spent_usd"])

    # One row per paid call, with the stage of the step that asked for it. Summing the
    # steps instead would count a cached call once for every step that replayed it.
    for r in c.execute(
        "SELECT m.tokens_in, m.tokens_out, m.cost_usd, (SELECT s.stage FROM steps s "
        "WHERE s.run_id=m.run_id AND s.task_id=m.task_id AND s.input_hash=m.request_hash "
        "ORDER BY s.step_id LIMIT 1) AS stage FROM model_calls m WHERE m.run_id=?",
        run_id,
    ):
        stage = r["stage"] or "unattributed"
        t.tokens[model, stage, "input"] += r["tokens_in"]
        t.tokens[model, stage, "output"] += r["tokens_out"]
        t.cost_usd[model, stage] = t.cost_usd.get((model, stage), 0.0) + r["cost_usd"]
        tin -= r["tokens_in"]
        tout -= r["tokens_out"]
        cost -= r["cost_usd"]

    open_claims: set[str] = set()
    for r in c.execute(
        "SELECT task_id, type, payload_json FROM events WHERE run_id=? "
        "AND type IN ('claimed', 'released', 'unowned_spend') ORDER BY seq",
        run_id,
    ):
        if r["type"] == "claimed":
            t.recoveries += r["task_id"] in open_claims
            open_claims.add(r["task_id"])
        elif r["type"] == "released":
            open_claims.discard(r["task_id"])
        else:  # in the run's cost already, but in no task's tokens
            payload = json.loads(r["payload_json"])
            tin += payload["tokens_in"]
            tout += payload["tokens_out"]

    for direction, rest in (("input", tin), ("output", tout)):
        if rest > 0:
            t.tokens[model, "unattributed", direction] += rest
    if cost > 1e-9:  # less is float rounding
        key = (model, "unattributed")
        t.cost_usd[key] = t.cost_usd.get(key, 0.0) + cost

    for r in c.execute(
        "SELECT stage, SUM(executions - 1) AS n FROM steps WHERE run_id=? GROUP BY stage", run_id
    ):
        t.step_retries[r["stage"]] += r["n"]


class SQLiteStore:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._init_schema()

    # --- connections and transactions ---

    def _conn(self) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, isolation_level=None, timeout=BUSY_TIMEOUT_MS / 1000)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
            conn.execute("PRAGMA foreign_keys=ON")
            self._local.conn = conn
        return conn

    def close(self) -> None:
        """Close this thread's connection (others close when their threads end)."""
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        conn = self._conn()
        start = time.monotonic()
        try:
            conn.execute("BEGIN IMMEDIATE")
        finally:  # a wait that ends in "database is locked" counts too
            waited_ms = (time.monotonic() - start) * 1000
            if waited_ms >= LOCK_WAIT_LOG_MS:
                log.warning("store lock wait %.1f ms", waited_ms)
        try:
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            # A failed COMMIT (busy, I/O) leaves the transaction open: roll it back, or
            # every later BEGIN on this thread's connection fails.
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    def _init_schema(self) -> None:
        with self._tx() as c:
            has = c.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_version'"
            ).fetchone()
            if has is None:
                for stmt in _SCHEMA.split(";"):
                    if stmt.strip():
                        c.execute(stmt)
                c.execute("INSERT INTO schema_version VALUES (?)", (SCHEMA_VERSION,))
                c.execute("INSERT INTO meta (store_id) VALUES (?)", (uuid.uuid4().hex[:16],))
                return
            row = c.execute("SELECT version FROM schema_version").fetchone()
            if row is None or row[0] != SCHEMA_VERSION:
                found = None if row is None else row[0]
                raise SchemaMismatch(
                    f"{self.path}: schema version {found}, this code expects {SCHEMA_VERSION}"
                )

    @staticmethod
    def _fence(c: sqlite3.Connection, lease: Lease) -> None:
        """Inside a write transaction: the lease must still be this worker's."""
        row = c.execute(
            "SELECT lease_owner, lease_epoch FROM tasks WHERE run_id=? AND task_id=?",
            (lease.run_id, lease.task_id),
        ).fetchone()
        if row is None:
            raise StoreError(f"no task {lease.run_id}/{lease.task_id}")
        if (row["lease_owner"], row["lease_epoch"]) != (lease.worker, lease.epoch):
            raise LeaseLost(
                f"{lease.task_id}: lease is now {row['lease_owner']}@{row['lease_epoch']}, "
                f"not {lease.worker}@{lease.epoch}"
            )

    @staticmethod
    def _event(
        c: sqlite3.Connection,
        run_id: str,
        task_id: str | None,
        type: str,
        payload: dict[str, Any],
        now: float,
    ) -> None:
        c.execute(
            "INSERT INTO events (run_id, task_id, type, payload_json, ts) VALUES (?,?,?,?,?)",
            (run_id, task_id, type, canonical(payload), now),
        )

    def store_id(self) -> str:
        """A random id made with the store: part of every sandbox idempotency key, so two
        stores that reuse a run id never collide on one sandboxd."""
        row = self._conn().execute("SELECT store_id FROM meta").fetchone()
        return str(row[0])

    # --- runs and tasks ---

    def create_run(self, run_id: str, config: dict[str, Any], git_sha: str, now: float) -> None:
        with self._tx() as c:
            c.execute(
                "INSERT INTO runs (run_id, config_json, git_sha, started_at) VALUES (?,?,?,?)",
                (run_id, canonical(config), git_sha, now),
            )
            self._event(c, run_id, None, "run_created", {"git_sha": git_sha}, now)

    def run_config(self, run_id: str) -> dict[str, Any]:
        row = (
            self._conn()
            .execute("SELECT config_json FROM runs WHERE run_id=?", (run_id,))
            .fetchone()
        )
        if row is None:
            raise StoreError(f"no run {run_id}")
        return dict(json.loads(row[0]))

    def run_status(self, run_id: str) -> str:
        row = self._conn().execute("SELECT status FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if row is None:
            raise StoreError(f"no run {run_id}")
        return str(row[0])

    def set_run_status(self, run_id: str, status: str, now: float) -> None:
        with self._tx() as c:
            c.execute("UPDATE runs SET status=? WHERE run_id=?", (status, run_id))
            self._event(c, run_id, None, "run_status", {"status": status}, now)

    def add_tasks(self, run_id: str, task_ids: Sequence[str]) -> None:
        with self._tx() as c:
            c.executemany(
                "INSERT INTO tasks (run_id, task_id) VALUES (?,?)",
                [(run_id, t) for t in task_ids],
            )

    @staticmethod
    def _task_row(r: sqlite3.Row) -> TaskRow:
        return TaskRow(
            run_id=r["run_id"],
            task_id=r["task_id"],
            status=r["status"],
            lease_owner=r["lease_owner"],
            lease_epoch=r["lease_epoch"],
            lease_expires_at=r["lease_expires_at"],
            sandbox_id=r["sandbox_id"],
            spend=Spend(r["spent_tokens_in"], r["spent_tokens_out"], r["spent_usd"], r["active_s"]),
            final_reason=r["final_reason"],
            result=json.loads(r["result_json"]) if r["result_json"] is not None else None,
        )

    def task(self, run_id: str, task_id: str) -> TaskRow:
        r = (
            self._conn()
            .execute("SELECT * FROM tasks WHERE run_id=? AND task_id=?", (run_id, task_id))
            .fetchone()
        )
        if r is None:
            raise StoreError(f"no task {run_id}/{task_id}")
        return self._task_row(r)

    def tasks(self, run_id: str) -> list[TaskRow]:
        rows = (
            self._conn()
            .execute("SELECT * FROM tasks WHERE run_id=? ORDER BY rowid", (run_id,))
            .fetchall()
        )
        return [self._task_row(r) for r in rows]

    # --- leases ---

    def claimable(self, run_id: str, now: float) -> bool:
        """Read only: is there a task `claim` would take? Polling workers ask this first,
        so an idle poll doesn't take the write lock."""
        row = (
            self._conn()
            .execute(
                "SELECT 1 FROM tasks WHERE run_id=? AND (status='pending' OR (status='running' "
                "AND (lease_expires_at IS NULL OR lease_expires_at < ?))) LIMIT 1",
                (run_id, now),
            )
            .fetchone()
        )
        return row is not None

    def claim(
        self, run_id: str, worker: str, ttl_s: float, now: float, task_id: str | None = None
    ) -> Lease | None:
        """Take a pending task, or a running one whose lease has expired."""
        with self._tx() as c:
            query = (
                "SELECT task_id, lease_epoch FROM tasks WHERE run_id=? AND (status='pending' "
                "OR (status='running' AND (lease_expires_at IS NULL OR lease_expires_at < ?)))"
            )
            args: list[Any] = [run_id, now]
            if task_id is not None:
                query += " AND task_id=?"
                args.append(task_id)
            # In the order the run was given its tasks.
            row = c.execute(query + " ORDER BY rowid LIMIT 1", args).fetchone()
            if row is None:
                return None
            epoch = row["lease_epoch"] + 1
            c.execute(
                "UPDATE tasks SET status='running', lease_owner=?, lease_epoch=?, "
                "lease_expires_at=? WHERE run_id=? AND task_id=?",
                (worker, epoch, now + ttl_s, run_id, row["task_id"]),
            )
            self._event(
                c, run_id, row["task_id"], "claimed", {"worker": worker, "epoch": epoch}, now
            )
            return Lease(run_id, row["task_id"], worker, epoch)

    def renew(self, lease: Lease, ttl_s: float, now: float, active_s: float = 0.0) -> None:
        with self._tx() as c:
            self._fence(c, lease)
            c.execute(
                "UPDATE tasks SET lease_expires_at=?, active_s=active_s+? "
                "WHERE run_id=? AND task_id=?",
                (now + ttl_s, active_s, lease.run_id, lease.task_id),
            )

    def release(
        self,
        lease: Lease,
        status: TaskStatus,
        final_reason: str | None,
        now: float,
        result: dict[str, Any] | None = None,
    ) -> None:
        """Give the task up; `done` with its result, in one transaction, so a summary built
        from the store is the same whichever worker finished the task."""
        with self._tx() as c:
            self._fence(c, lease)
            c.execute(
                "UPDATE tasks SET status=?, final_reason=?, result_json=?, lease_owner=NULL, "
                "lease_expires_at=NULL WHERE run_id=? AND task_id=?",
                (
                    status,
                    final_reason,
                    canonical(result) if result is not None else None,
                    lease.run_id,
                    lease.task_id,
                ),
            )
            payload = {
                "worker": lease.worker,
                "epoch": lease.epoch,
                "status": status,
                "final_reason": final_reason,
            }
            self._event(c, lease.run_id, lease.task_id, "released", payload, now)

    def set_sandbox(self, lease: Lease, sandbox_id: str | None) -> None:
        with self._tx() as c:
            self._fence(c, lease)
            c.execute(
                "UPDATE tasks SET sandbox_id=? WHERE run_id=? AND task_id=?",
                (sandbox_id, lease.run_id, lease.task_id),
            )

    # --- steps ---

    @staticmethod
    def _step_record(r: sqlite3.Row) -> StepRecord:
        return StepRecord(
            key=StepKey(r["stage"], r["attempt"], r["seq"]),
            status=r["status"],
            executions=r["executions"],
            input_hash=r["input_hash"],
            output=json.loads(r["output_json"]) if r["output_json"] is not None else None,
            snapshot_id=r["snapshot_id"],
            tokens_in=r["tokens_in"],
            tokens_out=r["tokens_out"],
            cost_usd=r["cost_usd"],
            cached=bool(r["cached"]),
            started_at=r["started_at"],
            ended_at=r["ended_at"],
        )

    def steps(self, run_id: str, task_id: str) -> list[StepRecord]:
        rows = (
            self._conn()
            .execute(
                "SELECT * FROM steps WHERE run_id=? AND task_id=? ORDER BY step_id",
                (run_id, task_id),
            )
            .fetchall()
        )
        return [self._step_record(r) for r in rows]

    def step_started(self, lease: Lease, key: StepKey, input_hash: str, now: float) -> int:
        """Record an execution of `key` as started; returns how many executions it has had."""
        with self._tx() as c:
            self._fence(c, lease)
            ident = (lease.run_id, lease.task_id, key.stage, key.attempt, key.seq)
            row = c.execute(
                "SELECT status, executions FROM steps "
                "WHERE run_id=? AND task_id=? AND stage=? AND attempt=? AND seq=?",
                ident,
            ).fetchone()
            if row is not None and row["status"] == "completed":
                raise StepAlreadyCompleted(f"{lease.task_id}: step {key} is already completed")
            if row is None:
                executions = 1
                c.execute(
                    "INSERT INTO steps (run_id, task_id, stage, attempt, seq, status, executions, "
                    "input_hash, started_at) VALUES (?,?,?,?,?,'started',1,?,?)",
                    (*ident, input_hash, now),
                )
            else:
                executions = row["executions"] + 1
                c.execute(
                    "UPDATE steps SET status='started', executions=?, input_hash=?, "
                    "output_json=NULL, started_at=?, ended_at=NULL "
                    "WHERE run_id=? AND task_id=? AND stage=? AND attempt=? AND seq=?",
                    (executions, input_hash, now, *ident),
                )
            self._event(
                c,
                lease.run_id,
                lease.task_id,
                "step_started",
                {"step": str(key), "execution": executions, "epoch": lease.epoch},
                now,
            )
            return executions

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
    ) -> None:
        """`cached`: the step's model call was served from the cache (a re-execution), so
        its tokens and cost are what the call cost once, not new spend."""
        ident = (lease.run_id, lease.task_id, key.stage, key.attempt, key.seq)
        with self._tx() as c:
            # One guarded statement: the step must be `started` and the lease ours.
            cur = c.execute(
                "UPDATE steps SET status='completed', output_json=?, snapshot_id=?, "
                "tokens_in=?, tokens_out=?, cost_usd=?, cached=?, ended_at=? "
                "WHERE run_id=? AND task_id=? AND stage=? AND attempt=? AND seq=? "
                "AND status='started' AND EXISTS (SELECT 1 FROM tasks t WHERE "
                "t.run_id=steps.run_id AND t.task_id=steps.task_id "
                "AND t.lease_owner=? AND t.lease_epoch=?)",
                (
                    canonical(output),
                    snapshot_id,
                    tokens_in,
                    tokens_out,
                    cost_usd,
                    int(cached),
                    now,
                    *ident,
                    lease.worker,
                    lease.epoch,
                ),
            )
            if cur.rowcount == 0:
                self._why_not(c, lease, key, ident)
            self._event(
                c,
                lease.run_id,
                lease.task_id,
                "step_completed",
                {"step": str(key), "epoch": lease.epoch, "snapshot_id": snapshot_id},
                now,
            )

    def step_failed(self, lease: Lease, key: StepKey, error: str, now: float) -> None:
        ident = (lease.run_id, lease.task_id, key.stage, key.attempt, key.seq)
        with self._tx() as c:
            self._fence(c, lease)
            cur = c.execute(
                "UPDATE steps SET status='failed', output_json=?, ended_at=? "
                "WHERE run_id=? AND task_id=? AND stage=? AND attempt=? AND seq=? "
                "AND status='started'",
                (canonical({"error": error}), now, *ident),
            )
            if cur.rowcount == 0:
                self._why_not(c, lease, key, ident)
            self._event(
                c,
                lease.run_id,
                lease.task_id,
                "step_failed",
                {"step": str(key), "epoch": lease.epoch, "error": error},
                now,
            )

    def _why_not(
        self, c: sqlite3.Connection, lease: Lease, key: StepKey, ident: tuple[Any, ...]
    ) -> None:
        self._fence(c, lease)
        row = c.execute(
            "SELECT status FROM steps "
            "WHERE run_id=? AND task_id=? AND stage=? AND attempt=? AND seq=?",
            ident,
        ).fetchone()
        if row is not None and row["status"] == "completed":
            raise StepAlreadyCompleted(f"{lease.task_id}: step {key} is already completed")
        raise StepNotStarted(f"{lease.task_id}: step {key} is not started")

    # --- snapshot references (garbage collection, ADR 0003) ---
    #
    # Snapshot ids are content addresses, so a live task can take a snapshot with the id
    # a finishing task is about to delete. Cleanup therefore *claims* its candidates in
    # one transaction (marked deleted, stamped with a new generation) before deleting
    # them. A task notes the generation before it snapshots; recording the reference is
    # refused if a cleanup claimed that id since, because the file the snapshot call
    # found may be deleted under it. The step restarts and snapshots again, which
    # writes the file anew.

    def gc_generation(self) -> int:
        return int(self._conn().execute("SELECT gc_gen FROM meta").fetchone()[0])

    def add_snapshot_ref(self, lease: Lease, snapshot_id: str, since_gen: int) -> None:
        """Recorded as soon as a snapshot is taken, so one from a cut-off step is counted.
        Raises `SnapshotRaced` if a cleanup claimed this id after `since_gen`."""
        with self._tx() as c:
            self._fence(c, lease)
            raced = c.execute(
                "SELECT 1 FROM snapshot_refs WHERE snapshot_id=? AND gc_gen>? LIMIT 1",
                (snapshot_id, since_gen),
            ).fetchone()
            if raced is not None:
                raise SnapshotRaced(f"snapshot {snapshot_id} was claimed for deletion")
            c.execute(
                "INSERT OR IGNORE INTO snapshot_refs (run_id, task_id, snapshot_id) VALUES (?,?,?)",
                (lease.run_id, lease.task_id, snapshot_id),
            )

    # Kept: anything referenced by a task that isn't done (other than the collector).
    _GC_TASK = (
        "SELECT DISTINCT r.snapshot_id FROM snapshot_refs r "
        "WHERE r.run_id=? AND r.task_id=? AND r.deleted=0 AND r.snapshot_id NOT IN ("
        "SELECT l.snapshot_id FROM snapshot_refs l JOIN tasks t "
        "ON t.run_id=l.run_id AND t.task_id=l.task_id WHERE t.status!='done' "
        "AND NOT (l.run_id=? AND l.task_id=?)) ORDER BY r.snapshot_id"
    )
    # The end-of-run sweep ignores `deleted`: a cleanup that crashed after its claim left
    # files behind, and deleting a missing snapshot is harmless.
    _GC_RUN = (
        "SELECT DISTINCT r.snapshot_id FROM snapshot_refs r JOIN tasks d "
        "ON d.run_id=r.run_id AND d.task_id=r.task_id WHERE r.run_id=? AND d.status='done' "
        "AND r.snapshot_id NOT IN ("
        "SELECT l.snapshot_id FROM snapshot_refs l JOIN tasks t "
        "ON t.run_id=l.run_id AND t.task_id=l.task_id WHERE t.status!='done' "
        "AND NOT (l.run_id=? AND l.task_id=?)) ORDER BY r.snapshot_id"
    )

    def _gc_query(self, run_id: str, task_id: str | None) -> tuple[str, tuple[str, ...]]:
        if task_id is not None:
            # The collecting task is still running: it doesn't count as live.
            return self._GC_TASK, (run_id, task_id, run_id, task_id)
        return self._GC_RUN, (run_id, "", "")

    def gc_candidates(self, run_id: str, task_id: str | None = None) -> list[str]:
        """What `claim_gc` would claim now (read only)."""
        query, args = self._gc_query(run_id, task_id)
        return [str(r[0]) for r in self._conn().execute(query, args).fetchall()]

    def claim_gc(self, run_id: str, task_id: str | None = None) -> tuple[int, list[str]]:
        """Claim `task_id`'s snapshots (or, for the sweep, every finished task's) that no
        unfinished task references: marked deleted under a new generation. Returns the
        generation and the ids to delete."""
        query, args = self._gc_query(run_id, task_id)
        with self._tx() as c:
            ids = [str(r[0]) for r in c.execute(query, args).fetchall()]
            c.execute("UPDATE meta SET gc_gen=gc_gen+1")
            gen = int(c.execute("SELECT gc_gen FROM meta").fetchone()[0])
            c.executemany(
                "UPDATE snapshot_refs SET deleted=1, gc_gen=? WHERE snapshot_id=?",
                [(gen, sid) for sid in ids],
            )
        return gen, ids

    def unclaim_gc(self, gen: int, snapshot_ids: Sequence[str]) -> None:
        """Snapshots a claim couldn't delete: counted as present again for the sweep."""
        with self._tx() as c:
            c.executemany(
                "UPDATE snapshot_refs SET deleted=0 WHERE gc_gen=? AND snapshot_id=?",
                [(gen, sid) for sid in snapshot_ids],
            )

    def snapshot_refs(self, run_id: str) -> list[tuple[str, str, bool]]:
        rows = (
            self._conn()
            .execute(
                "SELECT task_id, snapshot_id, deleted FROM snapshot_refs WHERE run_id=? "
                "ORDER BY task_id, snapshot_id",
                (run_id,),
            )
            .fetchall()
        )
        return [(str(r[0]), str(r[1]), bool(r[2])) for r in rows]

    # --- model-call cache and spend ---

    def cached_call(self, run_id: str, task_id: str, request_hash: str) -> dict[str, Any] | None:
        row = (
            self._conn()
            .execute(
                "SELECT response_json FROM model_calls "
                "WHERE run_id=? AND task_id=? AND request_hash=?",
                (run_id, task_id, request_hash),
            )
            .fetchone()
        )
        return None if row is None else dict(json.loads(row[0]))

    def record_call(
        self,
        lease: Lease,
        request_hash: str,
        response: dict[str, Any],
        tokens_in: int,
        tokens_out: int,
        cost_usd: float,
        now: float,
    ) -> bool:
        """Cache a response and add its spend to the task and run, in one transaction.
        A response already cached for the same request adds nothing (returns False)."""
        with self._tx() as c:
            self._fence(c, lease)
            cur = c.execute(
                "INSERT OR IGNORE INTO model_calls (run_id, task_id, request_hash, response_json, "
                "tokens_in, tokens_out, cost_usd, ts) VALUES (?,?,?,?,?,?,?,?)",
                (
                    lease.run_id,
                    lease.task_id,
                    request_hash,
                    canonical(response),
                    tokens_in,
                    tokens_out,
                    cost_usd,
                    now,
                ),
            )
            if cur.rowcount == 0:
                return False
            c.execute(
                "UPDATE tasks SET spent_tokens_in=spent_tokens_in+?, "
                "spent_tokens_out=spent_tokens_out+?, spent_usd=spent_usd+? "
                "WHERE run_id=? AND task_id=?",
                (tokens_in, tokens_out, cost_usd, lease.run_id, lease.task_id),
            )
            c.execute(
                "UPDATE runs SET spent_usd=spent_usd+? WHERE run_id=?", (cost_usd, lease.run_id)
            )
            return True

    def add_spend(
        self, lease: Lease, tokens_in: int, tokens_out: int, cost_usd: float, now: float
    ) -> None:
        """Spend with no response to cache: a model call that failed after its retries."""
        with self._tx() as c:
            self._fence(c, lease)
            c.execute(
                "UPDATE tasks SET spent_tokens_in=spent_tokens_in+?, "
                "spent_tokens_out=spent_tokens_out+?, spent_usd=spent_usd+? "
                "WHERE run_id=? AND task_id=?",
                (tokens_in, tokens_out, cost_usd, lease.run_id, lease.task_id),
            )
            c.execute(
                "UPDATE runs SET spent_usd=spent_usd+? WHERE run_id=?", (cost_usd, lease.run_id)
            )
            payload = {"tokens_in": tokens_in, "tokens_out": tokens_out, "cost_usd": cost_usd}
            self._event(c, lease.run_id, lease.task_id, "uncached_spend", payload, now)

    def add_unowned_spend(
        self, lease: Lease, tokens_in: int, tokens_out: int, cost_usd: float, now: float
    ) -> None:
        """Spend paid by a worker that has lost the task's lease (not fenced): it counts
        against the run, so the run cap stays honest, and is recorded as wasted. The task's
        own totals belong to its new owner and are left alone."""
        with self._tx() as c:
            c.execute(
                "UPDATE runs SET spent_usd=spent_usd+? WHERE run_id=?", (cost_usd, lease.run_id)
            )
            payload = {
                "worker": lease.worker,
                "epoch": lease.epoch,
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "cost_usd": cost_usd,
            }
            self._event(c, lease.run_id, lease.task_id, "unowned_spend", payload, now)

    def spend(self, run_id: str, task_id: str) -> Spend:
        return self.task(run_id, task_id).spend

    def run_spent(self, run_id: str) -> float:
        row = (
            self._conn().execute("SELECT spent_usd FROM runs WHERE run_id=?", (run_id,)).fetchone()
        )
        if row is None:
            raise StoreError(f"no run {run_id}")
        return float(row[0])

    # --- predictions and events ---

    def write_prediction(self, lease: Lease, patch: str, policy_case: str) -> bool:
        """Exactly once per task: a second write finds the row and does nothing."""
        with self._tx() as c:
            self._fence(c, lease)
            cur = c.execute(
                "INSERT OR IGNORE INTO predictions (run_id, task_id, patch, policy_case) "
                "VALUES (?,?,?,?)",
                (lease.run_id, lease.task_id, patch, policy_case),
            )
            return cur.rowcount == 1

    def predictions(self, run_id: str) -> list[Prediction]:
        rows = (
            self._conn()
            .execute("SELECT * FROM predictions WHERE run_id=? ORDER BY task_id", (run_id,))
            .fetchall()
        )
        return [Prediction(r["run_id"], r["task_id"], r["patch"], r["policy_case"]) for r in rows]

    def append_event(self, lease: Lease, type: str, payload: dict[str, Any], now: float) -> None:
        with self._tx() as c:
            self._fence(c, lease)
            self._event(c, lease.run_id, lease.task_id, type, payload, now)

    def events(self, run_id: str, task_id: str | None = None) -> list[Event]:
        query, args = "SELECT * FROM events WHERE run_id=?", [run_id]
        if task_id is not None:
            query += " AND task_id=?"
            args.append(task_id)
        rows = self._conn().execute(query + " ORDER BY seq", args).fetchall()
        return [
            Event(
                r["seq"],
                r["run_id"],
                r["task_id"],
                r["type"],
                json.loads(r["payload_json"]),
                r["ts"],
            )
            for r in rows
        ]


class AsyncStore:
    """The same store, with every call run in a worker thread (ADR 0004)."""

    def __init__(self, store: SQLiteStore) -> None:
        self.sync = store

    async def create_run(
        self, run_id: str, config: dict[str, Any], git_sha: str, now: float
    ) -> None:
        await asyncio.to_thread(self.sync.create_run, run_id, config, git_sha, now)

    async def add_tasks(self, run_id: str, task_ids: Sequence[str]) -> None:
        await asyncio.to_thread(self.sync.add_tasks, run_id, task_ids)

    async def claimable(self, run_id: str, now: float) -> bool:
        return await asyncio.to_thread(self.sync.claimable, run_id, now)

    async def store_id(self) -> str:
        return await asyncio.to_thread(self.sync.store_id)

    async def run_config(self, run_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(self.sync.run_config, run_id)

    async def run_status(self, run_id: str) -> str:
        return await asyncio.to_thread(self.sync.run_status, run_id)

    async def set_run_status(self, run_id: str, status: str, now: float) -> None:
        await asyncio.to_thread(self.sync.set_run_status, run_id, status, now)

    async def gc_generation(self) -> int:
        return await asyncio.to_thread(self.sync.gc_generation)

    async def add_snapshot_ref(self, lease: Lease, snapshot_id: str, since_gen: int) -> None:
        await asyncio.to_thread(self.sync.add_snapshot_ref, lease, snapshot_id, since_gen)

    async def gc_candidates(self, run_id: str, task_id: str | None = None) -> list[str]:
        return await asyncio.to_thread(self.sync.gc_candidates, run_id, task_id)

    async def claim_gc(self, run_id: str, task_id: str | None = None) -> tuple[int, list[str]]:
        return await asyncio.to_thread(self.sync.claim_gc, run_id, task_id)

    async def unclaim_gc(self, gen: int, snapshot_ids: Sequence[str]) -> None:
        await asyncio.to_thread(self.sync.unclaim_gc, gen, snapshot_ids)

    async def task(self, run_id: str, task_id: str) -> TaskRow:
        return await asyncio.to_thread(self.sync.task, run_id, task_id)

    async def tasks(self, run_id: str) -> list[TaskRow]:
        return await asyncio.to_thread(self.sync.tasks, run_id)

    async def claim(
        self, run_id: str, worker: str, ttl_s: float, now: float, task_id: str | None = None
    ) -> Lease | None:
        return await asyncio.to_thread(self.sync.claim, run_id, worker, ttl_s, now, task_id)

    async def renew(self, lease: Lease, ttl_s: float, now: float, active_s: float = 0.0) -> None:
        await asyncio.to_thread(self.sync.renew, lease, ttl_s, now, active_s)

    async def release(
        self,
        lease: Lease,
        status: TaskStatus,
        final_reason: str | None,
        now: float,
        result: dict[str, Any] | None = None,
    ) -> None:
        await asyncio.to_thread(self.sync.release, lease, status, final_reason, now, result)

    async def set_sandbox(self, lease: Lease, sandbox_id: str | None) -> None:
        await asyncio.to_thread(self.sync.set_sandbox, lease, sandbox_id)

    async def steps(self, run_id: str, task_id: str) -> list[StepRecord]:
        return await asyncio.to_thread(self.sync.steps, run_id, task_id)

    async def step_started(self, lease: Lease, key: StepKey, input_hash: str, now: float) -> int:
        return await asyncio.to_thread(self.sync.step_started, lease, key, input_hash, now)

    async def step_completed(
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
    ) -> None:
        await asyncio.to_thread(
            lambda: self.sync.step_completed(
                lease,
                key,
                output,
                now,
                snapshot_id=snapshot_id,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                cost_usd=cost_usd,
                cached=cached,
            )
        )

    async def step_failed(self, lease: Lease, key: StepKey, error: str, now: float) -> None:
        await asyncio.to_thread(self.sync.step_failed, lease, key, error, now)

    async def cached_call(
        self, run_id: str, task_id: str, request_hash: str
    ) -> dict[str, Any] | None:
        return await asyncio.to_thread(self.sync.cached_call, run_id, task_id, request_hash)

    async def record_call(
        self,
        lease: Lease,
        request_hash: str,
        response: dict[str, Any],
        tokens_in: int,
        tokens_out: int,
        cost_usd: float,
        now: float,
    ) -> bool:
        return await asyncio.to_thread(
            self.sync.record_call,
            lease,
            request_hash,
            response,
            tokens_in,
            tokens_out,
            cost_usd,
            now,
        )

    async def add_spend(
        self, lease: Lease, tokens_in: int, tokens_out: int, cost_usd: float, now: float
    ) -> None:
        await asyncio.to_thread(self.sync.add_spend, lease, tokens_in, tokens_out, cost_usd, now)

    async def add_unowned_spend(
        self, lease: Lease, tokens_in: int, tokens_out: int, cost_usd: float, now: float
    ) -> None:
        await asyncio.to_thread(
            self.sync.add_unowned_spend, lease, tokens_in, tokens_out, cost_usd, now
        )

    async def spend(self, run_id: str, task_id: str) -> Spend:
        return await asyncio.to_thread(self.sync.spend, run_id, task_id)

    async def run_spent(self, run_id: str) -> float:
        return await asyncio.to_thread(self.sync.run_spent, run_id)

    async def write_prediction(self, lease: Lease, patch: str, policy_case: str) -> bool:
        return await asyncio.to_thread(self.sync.write_prediction, lease, patch, policy_case)

    async def predictions(self, run_id: str) -> list[Prediction]:
        return await asyncio.to_thread(self.sync.predictions, run_id)

    async def append_event(
        self, lease: Lease, type: str, payload: dict[str, Any], now: float
    ) -> None:
        await asyncio.to_thread(self.sync.append_event, lease, type, payload, now)

    async def events(self, run_id: str, task_id: str | None = None) -> list[Event]:
        return await asyncio.to_thread(self.sync.events, run_id, task_id)
