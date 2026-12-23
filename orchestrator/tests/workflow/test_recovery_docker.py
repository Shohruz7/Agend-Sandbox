"""Recovery on real Docker (M5b): a worker killed mid-task, sandboxd killed and started
again, sandboxd down for longer than the retry window, a sandbox killed under its task,
sandboxd at capacity, and the snapshots a run leaves behind.

Each test gets its own sandboxd (so it can be killed) and checks, with the daemon
running, that nothing of its instance is left. Results are compared with a clean run's.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from agentsandbox.client import AsyncSandboxdClient
from agentsandbox.devtools.sandboxd import (
    SandboxdProcess,
    SandboxdUnavailable,
    image_present,
    leftovers,
)
from agentsandbox.toy.runner import RunHooks, RunSummary, run_tasks
from agentsandbox.workflow.engine import TaskEngine
from agentsandbox.workflow.ops import DockerWorkspace, TestRun
from agentsandbox.workflow.pipeline import PipelineConfig
from agentsandbox.workflow.sqlite import SQLiteStore

pytestmark = pytest.mark.docker

RUNTIME = os.environ.get("ASBX_TEST_RUNTIME", "runc")
IMAGE = os.environ.get("ASBX_TOY_IMAGE", "agentsandbox/toy:1")
TASK = "toy-01-pagination"
THREE = [TASK, "toy-02-kvparse", "toy-03-tags"]


def _skip_or_fail(reason: str) -> None:
    if os.environ.get("ASBX_REQUIRE_DOCKER") == "1":
        pytest.fail(f"ASBX_REQUIRE_DOCKER=1 but {reason}")
    pytest.skip(reason)


def _daemon(**env: str) -> SandboxdProcess:
    try:
        d = SandboxdProcess(runtime=RUNTIME, extra_env=env)
    except SandboxdUnavailable as e:
        _skip_or_fail(str(e))
        raise
    if not image_present(IMAGE):
        d.cleanup()
        _skip_or_fail(f"{IMAGE} is not built (run `make toy-image`)")
    d.start()
    return d


def _finish(d: SandboxdProcess) -> None:
    try:
        if d.proc is None or d.proc.poll() is not None:
            d.start()  # its startup reconciliation removes what a dead daemon left
        assert leftovers(d.instance) == [], "sandboxes left behind"
    finally:
        d.cleanup()


@pytest.fixture
def daemon() -> Iterator[SandboxdProcess]:
    d = _daemon()
    try:
        yield d
    finally:
        _finish(d)


@pytest.fixture(scope="module")
def reference(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    """Each task's patch from a clean, crash-free run."""
    d = _daemon()
    try:
        out = tmp_path_factory.mktemp("reference")
        summary = asyncio.run(_run(d, THREE, out, concurrency=3))
        assert sorted(summary.solved) == sorted(THREE)
        return {r.coder.task_id: r.coder.patch for r in summary.records}
    finally:
        _finish(d)


async def _run(d: SandboxdProcess, tasks: list[str], trace_dir: Path, **kw: Any) -> RunSummary:
    async with AsyncSandboxdClient(d.socket, default_exec_timeout_s=120) as c:
        return await run_tasks(c, tasks, image=IMAGE, trace_dir=trace_dir, **kw)


def _hook(at: str, action: Callable[[TaskEngine], None]) -> RunHooks:
    """Run `action` the first time any task reaches `at`."""
    fired: list[bool] = []

    async def at_point(point: str, engine: TaskEngine) -> None:
        if point == at and not fired:
            fired.append(True)
            action(engine)

    return RunHooks(at_point=at_point)


def _events(trace_dir: Path, task: str, name: str) -> list[dict[str, Any]]:
    lines = (trace_dir / f"{task}.jsonl").read_text().splitlines()
    return [x for x in map(json.loads, lines) if x["event"] == name]


def _completed_once(store: SQLiteStore, run_id: str, task: str) -> None:
    rows = store.steps(run_id, task)
    assert rows and all(r.status == "completed" for r in rows), [
        (str(r.key), r.status) for r in rows
    ]
    done = Counter(
        e.payload["step"] for e in store.events(run_id, task) if e.type == "step_completed"
    )
    assert set(done.values()) == {1}, done


def _snapshot_files(d: SandboxdProcess) -> list[str]:
    return sorted(p.name for p in d.snapshot_dir.glob("*")) if d.snapshot_dir.exists() else []


def test_a_worker_killed_mid_task_is_taken_over(
    daemon: SandboxdProcess, tmp_path: Path, reference: dict[str, str]
) -> None:
    held = tmp_path / "held-w1.json"

    async def go() -> RunSummary:
        run = asyncio.create_task(
            _run(
                daemon,
                [TASK],
                tmp_path,
                workers=1,
                sandboxd=f"unix://{daemon.socket}",
                lease_ttl_s=2.0,
                heartbeat_s=0.5,
                hold_at={"w1": "after_tool@3"},  # apply_patch done, before the snapshot
            )
        )
        deadline = time.monotonic() + 120
        while not held.exists():
            assert not run.done(), "the run ended without reaching the hold point"
            assert time.monotonic() < deadline, "the worker never reached the hold point"
            await asyncio.sleep(0.1)
        os.kill(json.loads(held.read_text())["pid"], signal.SIGKILL)
        return await asyncio.wait_for(run, 180)

    summary = asyncio.run(go())
    info = json.loads(held.read_text())
    assert summary.solved == [TASK] and summary.worker_restarts == 1
    assert summary.records[0].coder.patch == reference[TASK]
    store = SQLiteStore(tmp_path / "store.db")
    _completed_once(store, summary.run_id, TASK)
    assert len(store.predictions(summary.run_id)) == 1
    # The new worker took over (epoch 2) and destroyed the sandbox the dead one held.
    resumed = _events(tmp_path, TASK, "resumed")
    assert [r["worker"] for r in resumed] == ["w1-r1"] and resumed[0]["epoch"] == 2
    gone = subprocess.run(
        ["docker", "inspect", info["sandbox"]],
        capture_output=True,
        check=False,  # noqa: S607
    )
    assert info["sandbox"] and gone.returncode != 0
    assert summary.snapshots_left == 0 and _snapshot_files(daemon) == []


def _pipeline(summary: RunSummary) -> dict[str, Any]:
    record = summary.records[0].pipeline
    assert record is not None
    return {k: record[k] for k in ("policy_case", "submitted_attempt", "attempts")}


@pytest.fixture(scope="module")
def full_reference(tmp_path_factory: pytest.TempPathFactory) -> RunSummary:
    """toy-01 through every agent: rejected once by the reviewer, then approved."""
    d = _daemon()
    try:
        out = tmp_path_factory.mktemp("full")
        summary = asyncio.run(_run(d, [TASK], out, pipeline=PipelineConfig.load("full")))
        assert summary.solved == [TASK] and _pipeline(summary)["submitted_attempt"] == 2
        return summary
    finally:
        _finish(d)


def test_a_worker_killed_during_the_review_is_taken_over(
    daemon: SandboxdProcess, tmp_path: Path, full_reference: RunSummary
) -> None:
    held = tmp_path / "held-w1.json"

    async def go() -> RunSummary:
        run = asyncio.create_task(
            _run(
                daemon,
                [TASK],
                tmp_path,
                pipeline=PipelineConfig.load("full"),
                workers=1,
                sandboxd=f"unix://{daemon.socket}",
                lease_ttl_s=2.0,
                heartbeat_s=0.5,
                hold_at={"w1": "after_started:review@2"},
            )
        )
        deadline = time.monotonic() + 120
        while not held.exists():
            assert not run.done(), "the run ended without reaching the hold point"
            assert time.monotonic() < deadline, "the worker never reached the hold point"
            await asyncio.sleep(0.1)
        os.kill(json.loads(held.read_text())["pid"], signal.SIGKILL)
        return await asyncio.wait_for(run, 180)

    summary = asyncio.run(go())
    assert summary.solved == [TASK] and summary.worker_restarts == 1
    assert _pipeline(summary) == _pipeline(full_reference)
    assert summary.records[0].coder.patch == full_reference.records[0].coder.patch
    _completed_once(SQLiteStore(tmp_path / "store.db"), summary.run_id, TASK)
    assert summary.snapshots_left == 0 and _snapshot_files(daemon) == []


@pytest.mark.parametrize("stage", ["check", "verify"])
def test_a_sandbox_killed_while_code_runs_the_tests(
    daemon: SandboxdProcess,
    tmp_path: Path,
    full_reference: RunSummary,
    stage: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dead sandbox must not read as failing tests, whatever the runtime reports."""
    killed: list[str] = []
    current: list[str] = []
    run_tests = DockerWorkspace.run_tests

    async def at_point(point: str, engine: TaskEngine) -> None:
        if point.startswith("after_started:"):
            current[:] = [point.split(":")[1]]

    async def kill_during(ws: DockerWorkspace, *args: Any) -> TestRun:
        if current == [stage] and not killed:
            killed.append(ws.id)
            cmd = ["docker", "kill", ws.id]
            threading.Timer(0.1, subprocess.run, [cmd], {"capture_output": True}).start()
        return await run_tests(ws, *args)

    monkeypatch.setattr(DockerWorkspace, "run_tests", kill_during)
    summary = asyncio.run(
        _run(
            daemon,
            [TASK],
            tmp_path,
            pipeline=PipelineConfig.load("full"),
            hooks=RunHooks(at_point=at_point),
        )
    )
    assert killed and summary.solved == [TASK]
    assert _pipeline(summary) == _pipeline(full_reference)
    restarts = _events(tmp_path, TASK, "step_restart")
    assert [r["step"].split("/")[0] for r in restarts] == [stage]
    _completed_once(SQLiteStore(tmp_path / "store.db"), summary.run_id, TASK)


def test_sandboxd_killed_mid_turn_and_started_again(
    daemon: SandboxdProcess, tmp_path: Path, reference: dict[str, str]
) -> None:
    restarted: list[threading.Thread] = []

    def kill_and_restart_later(engine: TaskEngine) -> None:
        daemon.kill()
        t = threading.Timer(3.0, daemon.start)
        t.start()
        restarted.append(t)

    hooks = _hook("after_tool", kill_and_restart_later)
    summary = asyncio.run(_run(daemon, [TASK], tmp_path, hooks=hooks))
    restarted[0].join()
    assert summary.solved == [TASK]
    assert summary.records[0].coder.patch == reference[TASK]
    waits = _events(tmp_path, TASK, "wait")
    assert any(w["reason"] == "sandboxd unreachable" and w["state"] == "ended" for w in waits)
    assert max(w["waited_s"] for w in waits) >= 2.0
    # The restarted daemon removed the sandbox, so the turn ran again from its snapshot.
    assert _events(tmp_path, TASK, "step_restart")
    _completed_once(SQLiteStore(tmp_path / "store.db"), summary.run_id, TASK)
    assert summary.snapshots_left == 0 and _snapshot_files(daemon) == []


def test_sandboxd_down_longer_than_the_window_ends_the_task_error_sandbox(
    daemon: SandboxdProcess, tmp_path: Path
) -> None:
    hooks = _hook("after_tool", lambda engine: daemon.kill())
    summary = asyncio.run(_run(daemon, [TASK], tmp_path, hooks=hooks, outage_window_s=0.5))
    assert [r.coder.outcome for r in summary.records] == ["error:sandbox"]
    assert summary.solved == []
    # Nothing could be cleaned up with sandboxd down: the snapshots stay on disk, and the
    # summary says so. The fixture starts sandboxd again and checks no sandbox is left.
    assert summary.snapshots_left > 0


def test_a_sandbox_killed_under_its_task_restarts_the_turn(
    daemon: SandboxdProcess, tmp_path: Path, reference: dict[str, str]
) -> None:
    def docker_kill(engine: TaskEngine) -> None:
        assert engine.sandbox_id is not None
        subprocess.run(["docker", "kill", engine.sandbox_id], check=True, capture_output=True)  # noqa: S603, S607

    summary = asyncio.run(_run(daemon, [TASK], tmp_path, hooks=_hook("after_tool", docker_kill)))
    assert summary.solved == [TASK]
    assert summary.records[0].coder.patch == reference[TASK]
    assert len(_events(tmp_path, TASK, "step_restart")) == 1
    assert summary.snapshots_left == 0 and _snapshot_files(daemon) == []


def test_tasks_wait_out_a_full_sandboxd(tmp_path: Path, reference: dict[str, str]) -> None:
    """Room for one sandbox, three tasks at once: they take turns instead of failing."""
    d = _daemon(ASBX_CAPACITY_SANDBOXES="1")
    try:
        t0 = time.monotonic()
        summary = asyncio.run(_run(d, THREE, tmp_path, concurrency=3))
        wall = time.monotonic() - t0
        assert sorted(summary.solved) == sorted(THREE)
        assert {r.coder.task_id: r.coder.patch for r in summary.records} == reference
        waited = [
            t for t in THREE if any(w["reason"] == "capacity" for w in _events(tmp_path, t, "wait"))
        ]
        assert len(waited) >= 2, waited  # only one can hold the sandbox at a time
        store = SQLiteStore(tmp_path / "store.db")
        for t in THREE:
            _completed_once(store, summary.run_id, t)
        # Waits aren't the task's time (ADR 0007): what a task was charged plus what it
        # waited fits in the run's wall time. Counting the waits would overshoot it.
        waited_s = {
            t: sum(w["waited_s"] for w in _events(tmp_path, t, "wait") if w["state"] == "ended")
            for t in THREE
        }
        assert max(waited_s.values()) > 1.0, waited_s
        for t in THREE:
            active = store.task(summary.run_id, t).spend.active_s
            assert active + waited_s[t] <= wall + 1.0, (t, active, waited_s[t], wall)
        assert summary.snapshots_left == 0 and _snapshot_files(d) == []
    finally:
        _finish(d)
