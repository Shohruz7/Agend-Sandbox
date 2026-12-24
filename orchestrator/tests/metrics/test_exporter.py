from __future__ import annotations

import sqlite3
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from agentsandbox.metrics.exporter import Exporter, server
from agentsandbox.workflow.sqlite import SQLiteStore
from agentsandbox.workflow.store import StepKey

TURN = StepKey("coder", 1, 1)


def make_store(tmp_path: Path, name: str = "run-1") -> SQLiteStore:
    s = SQLiteStore(tmp_path / name / "store.db")
    s.create_run(name, {"model": "m"}, "sha", 0.0)
    s.add_tasks(name, ["t1", "t2"])
    return s


def lines(text: str) -> set[str]:
    return set(text.splitlines())


def test_spend_retries_and_takeovers(tmp_path: Path) -> None:
    s = make_store(tmp_path)
    first = s.claim("run-1", "w1", 30, 0.0, task_id="t1")
    assert first is not None
    s.step_started(first, TURN, "h1", 1.0)
    s.record_call(first, "h1", {}, 100, 10, 0.5, 1.0)
    # w1 dies; w2 takes over and runs the step again from the cached call.
    second = s.claim("run-1", "w2", 30, 100.0, task_id="t1")
    assert second is not None
    s.step_started(second, TURN, "h1", 101.0)
    s.step_completed(second, TURN, {}, 102.0, tokens_in=100, tokens_out=10, cost_usd=0.5)
    # A second step that replays the same call adds no spend.
    again = StepKey("coder", 2, 1)
    s.step_started(second, again, "h1", 103.0)
    s.step_completed(second, again, {}, 104.0, tokens_in=100, tokens_out=10, cost_usd=0.5)
    s.add_spend(second, 7, 3, 0.25, 105.0)  # a failed call: nothing cached
    s.add_unowned_spend(first, 5, 1, 0.125, 106.0)  # w1 paid after losing the lease

    got = lines(Exporter(tmp_path).render())
    assert {
        'asbx_tasks{state="pending"} 1',
        'asbx_tasks{state="running"} 1',
        'asbx_tasks{state="done"} 0',
        'asbx_model_tokens_total{model="m",stage="coder",direction="input"} 100',
        'asbx_model_tokens_total{model="m",stage="coder",direction="output"} 10',
        'asbx_model_tokens_total{model="m",stage="unattributed",direction="input"} 12',
        'asbx_model_tokens_total{model="m",stage="unattributed",direction="output"} 4',
        'asbx_cost_usd_total{model="m",stage="coder"} 0.5',
        'asbx_cost_usd_total{model="m",stage="unattributed"} 0.375',
        'asbx_step_retries_total{stage="coder"} 1',
        "asbx_recoveries_total 1",
        "asbx_exporter_unreadable_stores 0",
    } <= got
    assert s.run_spent("run-1") == 0.5 + 0.375


def test_a_released_task_claimed_again_is_not_a_recovery(tmp_path: Path) -> None:
    s = make_store(tmp_path)
    lease = s.claim("run-1", "w1", 30, 0.0, task_id="t1")
    assert lease is not None
    s.release(lease, "pending", None, 1.0)
    assert s.claim("run-1", "w2", 30, 2.0, task_id="t1") is not None
    assert "asbx_recoveries_total 0" in lines(Exporter(tmp_path).render())


def test_bad_stores_are_skipped_and_never_written(tmp_path: Path) -> None:
    make_store(tmp_path, "good")
    old = make_store(tmp_path, "old")
    old._conn().execute("UPDATE schema_version SET version = 1")
    (tmp_path / "junk").mkdir()
    (tmp_path / "junk" / "store.db").write_bytes(b"not a database")
    (tmp_path / "empty").mkdir()
    (tmp_path / "empty" / "store.db").touch()

    got = lines(Exporter(tmp_path).render())
    assert 'asbx_tasks{state="pending"} 2' in got
    assert "asbx_exporter_unreadable_stores 3" in got
    assert (tmp_path / "empty" / "store.db").stat().st_size == 0


def test_a_locked_store_keeps_its_last_sums(tmp_path: Path) -> None:
    s = make_store(tmp_path)
    exporter = Exporter(tmp_path)
    exporter.render()
    s.close()
    locker = sqlite3.connect(s.path, isolation_level=None)
    locker.execute("PRAGMA locking_mode=EXCLUSIVE")
    locker.execute("BEGIN EXCLUSIVE")
    locker.execute("UPDATE runs SET status = status")
    try:
        got = lines(exporter.render())
    finally:
        locker.close()
    assert "asbx_exporter_unreadable_stores 1" in got
    assert 'asbx_tasks{state="pending"} 2' in got


def test_a_label_value_is_escaped(tmp_path: Path) -> None:
    s = SQLiteStore(tmp_path / "r" / "store.db")
    s.create_run("r", {"model": 'a"b\\c'}, "sha", 0.0)
    s.add_tasks("r", ["t"])
    lease = s.claim("r", "w", 30, 0.0)
    assert lease is not None
    s.record_call(lease, "h", {}, 1, 1, 0.0, 1.0)
    assert 'model="a\\"b\\\\c"' in Exporter(tmp_path).render()


def test_it_serves_only_metrics_on_loopback(tmp_path: Path) -> None:
    with server(Exporter(tmp_path), 0) as srv:
        assert srv.server_address[0] == "127.0.0.1"
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{srv.server_port}"
        try:
            with urllib.request.urlopen(f"{base}/metrics", timeout=5) as r:  # noqa: S310
                assert b"asbx_tasks" in r.read()
            with pytest.raises(urllib.error.HTTPError, match="404"):
                urllib.request.urlopen(f"{base}/", timeout=5)  # noqa: S310
        finally:
            srv.shutdown()
