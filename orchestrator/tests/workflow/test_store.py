from __future__ import annotations

import asyncio
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from agentsandbox.workflow.sqlite import AsyncStore, SQLiteStore
from agentsandbox.workflow.store import (
    Lease,
    LeaseLost,
    SchemaMismatch,
    SnapshotRaced,
    StepAlreadyCompleted,
    StepKey,
    StepNotStarted,
)

RUN = "run-1"
K0 = StepKey("setup", 1, 0)
K1 = StepKey("coder", 1, 1)


@pytest.fixture
def store(tmp_path: Path) -> SQLiteStore:
    s = SQLiteStore(tmp_path / "store.db")
    s.create_run(RUN, {"model": "fake"}, "abc123", now=0.0)
    s.add_tasks(RUN, ["t1", "t2"])
    return s


def claim(s: SQLiteStore, worker: str = "w1", now: float = 0.0, task: str = "t1") -> Lease:
    lease = s.claim(RUN, worker, ttl_s=30, now=now, task_id=task)
    assert lease is not None
    return lease


def test_a_fresh_database_gets_the_schema_and_a_wrong_version_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "s.db"
    SQLiteStore(path)
    SQLiteStore(path)  # reopening the same version is fine
    with sqlite3.connect(path) as c:
        c.execute("UPDATE schema_version SET version = 99")
    with pytest.raises(SchemaMismatch, match="schema version 99"):
        SQLiteStore(path)


def test_wal_mode_and_settings_are_on(store: SQLiteStore) -> None:
    c = store._conn()
    assert c.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert c.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL
    assert c.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_claim_takes_pending_tasks_then_only_expired_leases(store: SQLiteStore) -> None:
    a = store.claim(RUN, "w1", ttl_s=30, now=0.0)
    b = store.claim(RUN, "w2", ttl_s=30, now=0.0)
    assert a is not None and b is not None and {a.task_id, b.task_id} == {"t1", "t2"}
    assert (a.epoch, b.epoch) == (1, 1)
    assert store.claim(RUN, "w3", ttl_s=30, now=29.0) is None  # both leases live
    taken = store.claim(RUN, "w3", ttl_s=30, now=31.0)
    assert taken is not None and taken.epoch == 2 and taken.worker == "w3"
    row = store.task(RUN, taken.task_id)
    assert (row.status, row.lease_owner, row.lease_epoch) == ("running", "w3", 2)


def test_renew_extends_the_lease_and_books_active_time(store: SQLiteStore) -> None:
    lease = claim(store)
    store.renew(lease, ttl_s=30, now=20.0, active_s=10.0)
    store.renew(lease, ttl_s=30, now=40.0, active_s=10.0)
    assert store.claim(RUN, "w2", ttl_s=30, now=65.0, task_id="t1") is None  # expires at 70
    assert store.spend(RUN, "t1").active_s == 20.0


def test_a_done_task_is_never_claimed_again(store: SQLiteStore) -> None:
    lease = claim(store)
    store.release(lease, "done", "submitted", now=1.0)
    assert store.claim(RUN, "w2", ttl_s=30, now=1e9, task_id="t1") is None
    row = store.task(RUN, "t1")
    assert (row.status, row.final_reason, row.lease_owner) == ("done", "submitted", None)


def every_fenced_write(s: SQLiteStore, lease: Lease) -> list[Callable[[], Any]]:
    return [
        lambda: s.renew(lease, 30, 1.0),
        lambda: s.set_sandbox(lease, "sb"),
        lambda: s.step_started(lease, K1, "h", 1.0),
        lambda: s.step_completed(lease, K0, {}, 1.0),
        lambda: s.step_failed(lease, K0, "x", 1.0),
        lambda: s.record_call(lease, "hash", {}, 1, 1, 0.1, 1.0),
        lambda: s.add_spend(lease, 1, 1, 0.1, 1.0),
        lambda: s.write_prediction(lease, "diff", "coder_only"),
        lambda: s.append_event(lease, "note", {}, 1.0),
        lambda: s.release(lease, "done", "x", 1.0),
    ]


def test_every_write_is_fenced_by_worker_and_epoch(store: SQLiteStore) -> None:
    old = claim(store, "w1", now=0.0)
    store.step_started(old, K0, "h", 0.0)
    new = claim(store, "w2", now=100.0)  # takeover after expiry
    assert new.epoch == old.epoch + 1
    before = len(store.events(RUN, "t1"))
    for write in every_fenced_write(store, old):
        with pytest.raises(LeaseLost):
            write()
    # Nothing the stale worker tried left a trace.
    assert len(store.events(RUN, "t1")) == before
    assert store.cached_call(RUN, "t1", "hash") is None
    assert store.predictions(RUN) == []
    assert store.task(RUN, "t1").lease_owner == "w2"


def test_a_released_lease_cannot_write(store: SQLiteStore) -> None:
    lease = claim(store)
    store.release(lease, "pending", None, now=1.0)
    with pytest.raises(LeaseLost):
        store.step_started(lease, K0, "h", 2.0)


def test_step_lifecycle_and_executions(store: SQLiteStore) -> None:
    lease = claim(store)
    assert store.step_started(lease, K0, "in", 1.0) == 1
    store.step_failed(lease, K0, "sandbox lost", 2.0)
    assert store.step_started(lease, K0, "in", 3.0) == 2  # executed again
    store.step_completed(
        lease,
        K0,
        {"base_sha": "x"},
        4.0,
        snapshot_id="snap",
        tokens_in=3,
        tokens_out=4,
        cost_usd=0.5,
    )
    [rec] = store.steps(RUN, "t1")
    assert (rec.status, rec.executions, rec.output, rec.snapshot_id) == (
        "completed",
        2,
        {"base_sha": "x"},
        "snap",
    )
    assert (rec.tokens_in, rec.tokens_out, rec.cost_usd, rec.ended_at) == (3, 4, 0.5, 4.0)
    types = [e.type for e in store.events(RUN, "t1")]
    assert types == [
        "claimed",
        "step_started",
        "step_failed",
        "step_started",
        "step_completed",
    ]


def test_a_step_is_completed_exactly_once(store: SQLiteStore) -> None:
    lease = claim(store)
    store.step_started(lease, K0, "in", 1.0)
    store.step_completed(lease, K0, {"a": 1}, 2.0)
    with pytest.raises(StepAlreadyCompleted):
        store.step_completed(lease, K0, {"a": 2}, 3.0)
    with pytest.raises(StepAlreadyCompleted):
        store.step_started(lease, K0, "in", 3.0)
    with pytest.raises(StepAlreadyCompleted):
        store.step_failed(lease, K0, "late", 3.0)
    assert store.steps(RUN, "t1")[0].output == {"a": 1}
    completions = [e for e in store.events(RUN, "t1") if e.type == "step_completed"]
    assert len(completions) == 1


def test_completing_or_failing_an_unstarted_step_is_refused(store: SQLiteStore) -> None:
    lease = claim(store)
    with pytest.raises(StepNotStarted):
        store.step_completed(lease, K1, {}, 1.0)
    with pytest.raises(StepNotStarted):
        store.step_failed(lease, K1, "x", 1.0)


def test_the_database_itself_refuses_a_duplicate_step_or_prediction(store: SQLiteStore) -> None:
    lease = claim(store)
    store.step_started(lease, K0, "in", 1.0)
    c = store._conn()
    with pytest.raises(sqlite3.IntegrityError):
        c.execute(
            "INSERT INTO steps (run_id, task_id, stage, attempt, seq, status, executions, "
            "started_at) VALUES (?,?,?,?,?,'started',1,0)",
            (RUN, "t1", "setup", 1, 0),
        )
    store.write_prediction(lease, "diff", "coder_only")
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("INSERT INTO predictions VALUES (?,?,?,?)", (RUN, "t1", "other", "coder_only"))


def test_record_call_caches_once_and_adds_spend_once(store: SQLiteStore) -> None:
    lease = claim(store)
    assert store.cached_call(RUN, "t1", "h1") is None
    assert store.record_call(lease, "h1", {"text": "hi"}, 10, 5, 0.25, 1.0) is True
    assert store.record_call(lease, "h1", {"text": "other"}, 10, 5, 0.25, 2.0) is False
    assert store.cached_call(RUN, "t1", "h1") == {"text": "hi"}
    assert store.cached_call(RUN, "t2", "h1") is None  # scoped to the task
    store.record_call(lease, "h2", {}, 1, 2, 0.5, 3.0)
    spend = store.spend(RUN, "t1")
    assert (spend.tokens_in, spend.tokens_out, spend.usd, spend.tokens) == (11, 7, 0.75, 18)
    assert store.run_spent(RUN) == 0.75


def test_a_prediction_is_written_exactly_once(store: SQLiteStore) -> None:
    lease = claim(store)
    assert store.write_prediction(lease, "diff-1", "coder_only") is True
    assert store.write_prediction(lease, "diff-2", "coder_only") is False
    [p] = store.predictions(RUN)
    assert (p.task_id, p.patch) == ("t1", "diff-1")


def test_sandbox_id_is_recorded(store: SQLiteStore) -> None:
    lease = claim(store)
    store.set_sandbox(lease, "sb-1")
    assert store.task(RUN, "t1").sandbox_id == "sb-1"
    store.set_sandbox(lease, None)
    assert store.task(RUN, "t1").sandbox_id is None


def test_concurrent_writers_from_many_threads(tmp_path: Path) -> None:
    s = SQLiteStore(tmp_path / "s.db")
    s.create_run(RUN, {}, "x", 0.0)
    tasks = [f"t{i}" for i in range(16)]
    s.add_tasks(RUN, tasks)
    errors: list[BaseException] = []

    def work(task: str) -> None:
        try:
            lease = s.claim(RUN, f"w-{task}", 30, 0.0, task_id=task)
            assert lease is not None
            for seq in range(20):
                key = StepKey("coder", 1, seq)
                s.step_started(lease, key, "h", float(seq))
                s.record_call(lease, f"h{seq}", {}, 1, 1, 0.01, float(seq))
                s.step_completed(lease, key, {"seq": seq}, float(seq))
            s.write_prediction(lease, "d", "coder_only")
            s.release(lease, "done", "submitted", 99.0)
        except BaseException as e:  # noqa: BLE001 - reported below
            errors.append(e)
        finally:
            s.close()

    threads = [threading.Thread(target=work, args=(t,)) for t in tasks]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert all(len(s.steps(RUN, t)) == 20 for t in tasks)
    assert len(s.predictions(RUN)) == 16
    assert s.run_spent(RUN) == pytest.approx(16 * 20 * 0.01)


def test_async_store_runs_the_same_calls(tmp_path: Path) -> None:
    async def go() -> None:
        s = AsyncStore(SQLiteStore(tmp_path / "s.db"))
        await s.create_run(RUN, {}, "x", 0.0)
        await s.add_tasks(RUN, ["t1"])
        lease = await s.claim(RUN, "w", 30, 0.0)
        assert lease is not None
        await s.step_started(lease, K0, "h", 1.0)
        await s.step_completed(lease, K0, {"ok": True}, 2.0, snapshot_id="s")
        assert (await s.steps(RUN, "t1"))[0].output == {"ok": True}
        assert await s.record_call(lease, "h", {}, 1, 2, 0.1, 3.0)
        assert (await s.spend(RUN, "t1")).tokens == 3
        assert await s.write_prediction(lease, "p", "coder_only")
        await s.release(lease, "done", "submitted", 4.0)
        assert (await s.task(RUN, "t1")).status == "done"

    asyncio.run(go())


CRASHER = """
import os, sys
from agentsandbox.workflow.sqlite import SQLiteStore
from agentsandbox.workflow.store import StepKey
s = SQLiteStore(sys.argv[1])
s.create_run("run-1", {}, "x", 0.0)
s.add_tasks("run-1", ["t1"])
lease = s.claim("run-1", "w", 30, 0.0)
s.step_started(lease, StepKey("setup", 1, 0), "h", 1.0)
s.step_completed(lease, StepKey("setup", 1, 0), {"done": 1}, 2.0)
s.step_started(lease, StepKey("coder", 1, 1), "h", 3.0)
os._exit(9)  # no close, no checkpoint: as if SIGKILLed
"""


def test_committed_writes_survive_a_killed_process(tmp_path: Path) -> None:
    db = tmp_path / "s.db"
    proc = subprocess.run([sys.executable, "-c", CRASHER, str(db)], check=False)
    assert proc.returncode == 9
    s = SQLiteStore(db)
    steps = {str(r.key): r.status for r in s.steps(RUN, "t1")}
    assert steps == {"setup/1/0": "completed", "coder/1/1": "started"}


def test_add_spend_counts_toward_task_and_run(store: SQLiteStore) -> None:
    lease = claim(store)
    store.add_spend(lease, 3, 4, 0.5, 1.0)
    assert store.spend(RUN, "t1").tokens == 7 and store.run_spent(RUN) == 0.5
    assert store.events(RUN, "t1")[-1].type == "uncached_spend"


# --- schema v2 (M5b) ---


def test_store_id_is_stable_and_differs_between_stores(tmp_path: Path) -> None:
    a = SQLiteStore(tmp_path / "a.db")
    b = SQLiteStore(tmp_path / "b.db")
    assert a.store_id() == SQLiteStore(tmp_path / "a.db").store_id()
    assert a.store_id() != b.store_id() and len(a.store_id()) == 16


def test_release_stores_the_result_and_run_status_and_config_read_back(tmp_path: Path) -> None:
    s = SQLiteStore(tmp_path / "s.db")
    s.create_run("r", {"model": "fake"}, "sha", 1.0)
    s.add_tasks("r", ["t"])
    assert s.run_config("r") == {"model": "fake"} and s.run_status("r") == "running"
    lease = s.claim("r", "w", 30, 1.0)
    assert lease is not None
    s.release(lease, "done", "submitted", 2.0, result={"outcome": "submitted", "turns": 3})
    assert s.task("r", "t").result == {"outcome": "submitted", "turns": 3}
    s.set_run_status("r", "done", 3.0)
    assert s.run_status("r") == "done"


def test_gc_keeps_snapshots_an_unfinished_task_still_uses(tmp_path: Path) -> None:
    s = SQLiteStore(tmp_path / "s.db")
    s.create_run("r", {}, "sha", 1.0)
    s.add_tasks("r", ["a", "b"])
    la, lb = s.claim("r", "w", 30, 1.0, "a"), s.claim("r", "w", 30, 1.0, "b")
    assert la is not None and lb is not None
    g = s.gc_generation()
    for sid in ("base", "a1", "a2"):
        s.add_snapshot_ref(la, sid, g)
    s.add_snapshot_ref(la, "a1", g)  # twice: one row
    for sid in ("base", "b1"):
        s.add_snapshot_ref(lb, sid, g)
    # a collects while b still runs: the shared base stays.
    assert s.gc_candidates("r", "a") == ["a1", "a2"]
    _, ids = s.claim_gc("r", "a")
    assert ids == ["a1", "a2"]
    s.release(la, "done", "submitted", 2.0)
    assert s.gc_candidates("r", "a") == []
    s.release(lb, "done", "submitted", 3.0)
    # The sweep takes every finished task's snapshots (claimed ones too: a crash after
    # a claim leaves files behind, and deleting a missing one is harmless).
    _, swept = s.claim_gc("r")
    assert swept == ["a1", "a2", "b1", "base"]
    assert all(deleted for _, _, deleted in s.snapshot_refs("r"))


def test_a_cleanup_claim_refuses_a_concurrent_snapshot_of_the_same_content(
    tmp_path: Path,
) -> None:
    """Content addressing: a live task's new snapshot can have the id a finishing task
    is deleting. The reference is refused (the step re-snapshots); after the claim, a
    fresh snapshot of the same content is recorded and survives."""
    s = SQLiteStore(tmp_path / "s.db")
    s.create_run("r", {}, "sha", 1.0)
    s.add_tasks("r", ["a", "b"])
    la, lb = s.claim("r", "w", 30, 1.0, "a"), s.claim("r", "w", 30, 1.0, "b")
    assert la is not None and lb is not None
    s.add_snapshot_ref(la, "x", s.gc_generation())
    before = s.gc_generation()  # b starts its snapshot...
    gen, ids = s.claim_gc("r", "a")  # ...a claims x for deletion...
    assert ids == ["x"] and gen > before
    with pytest.raises(SnapshotRaced):  # ...and b's snapshot came back as x
        s.add_snapshot_ref(lb, "x", before)
    assert ("b", "x", False) not in s.snapshot_refs("r")
    s.add_snapshot_ref(lb, "x", s.gc_generation())  # b's retry, after the delete
    assert ("b", "x", False) in s.snapshot_refs("r")
    # a's sweep entry stays deleted; b's reference keeps x from every later cleanup.
    s.release(la, "done", "submitted", 2.0)
    assert s.claim_gc("r")[1] == []


def test_snapshots_a_claim_could_not_delete_are_unclaimed(tmp_path: Path) -> None:
    s = SQLiteStore(tmp_path / "s.db")
    s.create_run("r", {}, "sha", 1.0)
    s.add_tasks("r", ["a"])
    la = s.claim("r", "w", 30, 1.0)
    assert la is not None
    for sid in ("x", "y"):
        s.add_snapshot_ref(la, sid, 0)
    gen, ids = s.claim_gc("r", "a")
    s.unclaim_gc(gen, ["y"])
    assert sorted(s.snapshot_refs("r")) == [("a", "x", True), ("a", "y", False)]
    assert s.gc_candidates("r", "a") == ["y"]


def test_claimable_is_true_only_for_pending_or_expired_tasks(tmp_path: Path) -> None:
    s = SQLiteStore(tmp_path / "s.db")
    s.create_run("r", {}, "sha", 1.0)
    s.add_tasks("r", ["a"])
    assert s.claimable("r", 1.0)
    lease = s.claim("r", "w", 10, 1.0)
    assert lease is not None
    assert not s.claimable("r", 5.0)  # held
    assert s.claimable("r", 20.0)  # expired: a takeover
    s.release(lease, "done", "submitted", 6.0)
    assert not s.claimable("r", 20.0)


def test_snapshot_refs_are_fenced(tmp_path: Path) -> None:
    s = SQLiteStore(tmp_path / "s.db")
    s.create_run("r", {}, "sha", 1.0)
    s.add_tasks("r", ["t"])
    old = s.claim("r", "w1", 1, 1.0)
    assert old is not None
    assert s.claim("r", "w2", 30, 5.0) is not None  # took over after expiry
    with pytest.raises(LeaseLost):
        s.add_snapshot_ref(old, "x", 0)


def test_a_v1_store_is_refused(tmp_path: Path) -> None:
    p = tmp_path / "s.db"
    SQLiteStore(p)
    conn = sqlite3.connect(p)
    conn.execute("UPDATE schema_version SET version=1")
    conn.commit()
    conn.close()
    with pytest.raises(SchemaMismatch, match="expects 3"):
        SQLiteStore(p)


def test_a_long_wait_for_the_write_lock_is_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = SQLiteStore(tmp_path / "store.db")
    holder = sqlite3.connect(store.path, isolation_level=None, check_same_thread=False)
    holder.execute("BEGIN IMMEDIATE")
    release = threading.Timer(0.1, holder.execute, ("COMMIT",))
    release.start()
    store.create_run("r", {}, "sha", 1.0)
    release.join()
    holder.close()
    assert "store lock wait" in caplog.text
