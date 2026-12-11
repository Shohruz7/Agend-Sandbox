"""`--resume` after the whole orchestrator is killed mid-run (M5b).

The CLI runs in its own process group with two worker processes; the test SIGKILLs the
group once some steps are done, then finishes the run with `--resume RUN_ID`. The run
must end as a clean one does: every task solved, every step completed once, one
prediction each, nothing left in sandboxd.
"""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

import pytest

from agentsandbox.devtools.sandboxd import (
    SandboxdProcess,
    SandboxdUnavailable,
    image_present,
    leftovers,
)
from agentsandbox.toy.__main__ import main
from agentsandbox.workflow.sqlite import SQLiteStore

pytestmark = pytest.mark.e2e

RUNTIME = os.environ.get("ASBX_TEST_RUNTIME", "runc")
IMAGE = os.environ.get("ASBX_TOY_IMAGE", "agentsandbox/toy:1")
TASKS = ["toy-01-pagination", "toy-02-kvparse", "toy-03-tags", "toy-05-timestamps"]
# A sandbox the kill orphaned before its task recorded it (a create in flight, the
# grader's own sandbox) goes when its sandboxd lease runs out: 120 s by default.
REAP_WAIT_S = 130


def _skip_or_fail(reason: str) -> None:
    if os.environ.get("ASBX_REQUIRE_DOCKER") == "1":
        pytest.fail(f"ASBX_REQUIRE_DOCKER=1 but {reason}")
    pytest.skip(reason)


@pytest.fixture
def daemon() -> Iterator[SandboxdProcess]:
    try:
        d = SandboxdProcess(runtime=RUNTIME)
    except SandboxdUnavailable as e:
        _skip_or_fail(str(e))
        raise
    if not image_present(IMAGE):
        d.cleanup()
        _skip_or_fail(f"{IMAGE} is not built (run `make toy-image`)")
    d.start()
    try:
        yield d
    finally:
        d.cleanup()


def _completed_steps(store: Path) -> int:
    if not store.exists():
        return 0
    try:
        with sqlite3.connect(store, timeout=5) as c:
            row = c.execute("SELECT count(*) FROM steps WHERE status='completed'").fetchone()
    except sqlite3.OperationalError:
        return 0  # not created yet
    return int(row[0])


def test_resume_finishes_a_run_whose_orchestrator_was_killed(
    daemon: SandboxdProcess, tmp_path: Path
) -> None:
    store = tmp_path / "store.db"
    cmd = [sys.executable, "-m", "agentsandbox.toy", "--sandboxd", f"unix://{daemon.socket}"]
    cmd += ["--tasks", ",".join(TASKS), "--image", IMAGE, "--trace-dir", str(tmp_path)]
    cmd += ["--workers", "2", "--lease-s", "2"]
    log = (tmp_path / "first.log").open("wb")
    proc = subprocess.Popen(cmd, stdout=log, stderr=log, start_new_session=True)  # noqa: S603
    try:
        deadline = time.monotonic() + 120
        while _completed_steps(store) < 6:
            assert proc.poll() is None, "the first run ended before it could be killed"
            assert time.monotonic() < deadline, "the first run made no progress"
            time.sleep(0.1)
    finally:
        os.killpg(proc.pid, signal.SIGKILL)  # the CLI, the scheduler and every worker
        proc.wait()
        log.close()

    s = SQLiteStore(store)
    (run_id,) = sqlite3.connect(store).execute("SELECT run_id FROM runs").fetchone()
    assert not all(t.status == "done" for t in s.tasks(run_id)), "killed too late to matter"

    code = main(
        ["--resume", run_id, "--sandboxd", f"unix://{daemon.socket}", "--store", str(store)]
        + ["--workers", "2"]
    )
    assert code == 0
    summary = json.loads((tmp_path / "summary.json").read_text())
    assert sorted(summary["solved"]) == sorted(TASKS) and summary["unfinished"] == []
    assert summary["snapshots_left"] == 0
    for task in TASKS:
        rows = s.steps(run_id, task)
        assert all(r.status == "completed" for r in rows), [(str(r.key), r.status) for r in rows]
        done = Counter(
            e.payload["step"] for e in s.events(run_id, task) if e.type == "step_completed"
        )
        assert set(done.values()) == {1}, (task, done)
    assert sorted(p.task_id for p in s.predictions(run_id)) == sorted(TASKS)
    assert s.run_status(run_id) == "done"
    # The kill cut tasks off mid-way: they were resumed, not started over.
    resumed = [
        t
        for t in TASKS
        if any(
            json.loads(x)["event"] == "resumed"
            for x in (tmp_path / f"{t}.jsonl").read_text().splitlines()
        )
    ]
    assert resumed, "no task was resumed: the kill landed between tasks"

    deadline = time.monotonic() + REAP_WAIT_S
    while (left := leftovers(daemon.instance)) and time.monotonic() < deadline:
        time.sleep(2)
    assert left == [], "sandboxes left behind after the reaper's lease"
