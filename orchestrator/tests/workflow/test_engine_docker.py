"""The engine against a real sandboxd: a toy task crashed at fixed points and resumed,
and a sandbox destroyed mid-turn, each ending with the clean run's patch and grade and
no sandbox left (runc and runsc, `make test` / `RUNTIME=runsc`)."""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from typing import Any

import pytest
from memworld import Crash, Injector

from agentsandbox.client import AsyncSandboxdClient
from agentsandbox.devtools.sandboxd import Spawned, leftovers
from agentsandbox.eval.toy import grade
from agentsandbox.models.fake import FakeModel
from agentsandbox.toy.suite import ToySuite
from agentsandbox.trace import TracedClient, TraceWriter, validate_line
from agentsandbox.workflow.engine import TaskEngine, TaskOutcome
from agentsandbox.workflow.ops import AgentWorkspaceError, DockerOps
from agentsandbox.workflow.sqlite import AsyncStore, SQLiteStore

pytestmark = pytest.mark.docker
SUITE = ToySuite()
TASK_ID = "toy-01-pagination"


async def solve(
    socket: Path,
    image: str,
    tmp: Path,
    crash: Any = None,
    max_sessions: int = 6,
    holder: dict[str, Any] | None = None,
) -> tuple[TaskOutcome, list[dict[str, Any]], int]:
    # A fresh run id per run, as real runs have: sandbox idempotency keys include it, so
    # reusing one against the same sandboxd would hand back an earlier run's sandbox.
    run = f"run-{uuid.uuid4().hex[:8]}"
    sync = SQLiteStore(tmp / "store.db")
    if holder is not None:
        holder["store"], holder["run"] = sync, run
    store = AsyncStore(sync)
    sync.create_run(run, {}, "sha", 0.0)
    sync.add_tasks(run, [TASK_ID])
    wall = 1.0
    lines: list[dict[str, Any]] = []
    task = SUITE.agent_task(TASK_ID)
    async with AsyncSandboxdClient(socket) as client:
        for session in range(1, max_sessions + 1):
            lease = await store.claim(run, f"w{session}", 30, wall)
            assert lease is not None
            trace = TraceWriter(
                tmp / "trace.jsonl", run, TASK_ID, append=True, session=f"s{session}"
            )
            traced = TracedClient(client, trace)
            ops = DockerOps(traced, image, labels={"role": "coder", "task": TASK_ID})

            async def grader(
                patch: str, previous_error: str | None, traced: TracedClient = traced
            ) -> dict[str, Any]:
                return (await grade(traced, image, SUITE.grader_task(TASK_ID), patch)).to_json()

            engine = TaskEngine(
                store,
                lease,
                ops,
                lambda role, attempt: FakeModel.from_file(SUITE.fake_script(TASK_ID)),
                grader,
                trace,
                wallclock=lambda w=wall: w,
                crash=crash,
            )
            try:
                out = await engine.run(task)
                lines += trace.lines
                trace.close()
                return out, lines, session
            except Crash:
                await ops.close()  # the process is gone: its heartbeats stop
                lines += trace.lines
                trace.close()
                wall += 1000.0
    raise AssertionError("no result")


@pytest.fixture(scope="module")
def reference(_daemon: Spawned, toy_image: str, tmp_path_factory: pytest.TempPathFactory) -> Any:
    out, _, _ = asyncio.run(solve(_daemon.socket, toy_image, tmp_path_factory.mktemp("ref")))
    assert leftovers(_daemon.instance) == []
    assert out.result.outcome == "submitted" and out.grade and out.grade["solved"]
    return out


@pytest.mark.parametrize(
    ("point", "visit"),
    [
        ("after_tool", 2),  # mid-task, inside turn 2: the turn re-runs from turn 1's snapshot
        ("after_record_call", 3),  # turn 3's response cached, its patch not yet applied
        ("after_completed:capture", 1),  # patch captured, sandbox not yet destroyed
    ],
)
def test_a_crash_at_a_fixed_point_resumes_to_the_same_result(
    sandboxd: Spawned, toy_image: str, tmp_path: Path, reference: Any, point: str, visit: int
) -> None:
    inj = Injector({visit}, only=point)
    out, lines, sessions = asyncio.run(solve(sandboxd.socket, toy_image, tmp_path, inj))
    assert inj.crashed and sessions == 2
    r, ref = out.result, reference.result
    assert (r.outcome, r.patch, r.turns) == (ref.outcome, ref.patch, ref.turns)
    assert out.grade is not None and out.grade["solved"]
    assert all(validate_line(x) == [] for x in lines)
    assert [x["event"] for x in lines].count("resumed") == 1


def test_a_sandbox_destroyed_mid_turn_restarts_the_turn(
    sandboxd: Spawned, toy_image: str, tmp_path: Path, reference: Any
) -> None:
    holder: dict[str, Any] = {}
    destroyed: list[str] = []

    async def destroy_current(point: str) -> None:
        # Right after turn 1's tool ran, destroy the sandbox from outside, as a lost
        # container would be: the turn's snapshot fails and the turn re-runs.
        if point == "after_tool" and not destroyed:
            sid = holder["store"].task(holder["run"], TASK_ID).sandbox_id
            async with AsyncSandboxdClient(sandboxd.socket) as c:
                await c.destroy(sid)
            destroyed.append(sid)

    out, lines, sessions = asyncio.run(
        solve(sandboxd.socket, toy_image, tmp_path, destroy_current, holder=holder)
    )
    assert destroyed and sessions == 1
    assert (out.result.outcome, out.result.patch) == (
        reference.result.outcome,
        reference.result.patch,
    )
    assert out.restarts == 1 and out.grade is not None and out.grade["solved"]
    restarts = [x for x in lines if x["event"] == "step_restart"]
    assert len(restarts) == 1 and restarts[0]["step"] == "coder/1/1"


def test_the_diff_hash_leaves_nothing_the_agent_can_see(sandboxd: Spawned, toy_image: str) -> None:
    """Staging into the real index once changed what `git diff` showed the agent next
    turn (caught by the recorded replay); the hash uses a throwaway index."""

    async def go() -> None:
        async with AsyncSandboxdClient(sandboxd.socket) as c:
            ops = DockerOps(c, toy_image)
            ws = await ops.create(from_snapshot=None, key=f"diffhash-{uuid.uuid4().hex}")
            try:
                base = await ops.setup(ws, {"a.py": b"x = 1\n"})
                await c.write_file(ws.id, "a.py", b"x = 2\n")
                await c.write_file(ws.id, "new.py", b"y = 1\n")
                look = [
                    "sh",
                    "-c",
                    "git status --porcelain; git diff --stat; ls -a .git; git count-objects -v",
                ]
                before = (await c.exec(ws.id, look)).stdout
                h1 = await ws.diff_hash(base)
                patch = await ws.capture_patch(base)
                after = (await c.exec(ws.id, look)).stdout
                # Neither the index nor .git/objects changed, for the hash or the capture.
                assert after == before, (before, after)
                assert "new.py" in patch.text and "x = 2" in patch.text
                assert await ws.diff_hash(base) == h1  # stable
                await c.write_file(ws.id, "new.py", b"y = 2\n")
                assert await ws.diff_hash(base) != h1  # untracked files count
                tmp = (await c.exec(ws.id, ["sh", "-c", "ls /tmp | wc -l"])).stdout.strip()
                assert tmp == "0"  # the throwaway index is removed
            finally:
                await ops.destroy(ws.id)

    asyncio.run(go())


def test_git_trouble_the_agent_caused_is_not_a_lost_sandbox(
    sandboxd: Spawned, toy_image: str
) -> None:
    """A stale index.lock doesn't stop the hash or the capture; a deleted .git is the
    agent's doing (AgentWorkspaceError), not an infrastructure failure to restart."""

    async def go() -> None:
        async with AsyncSandboxdClient(sandboxd.socket) as c:
            ops = DockerOps(c, toy_image)
            ws = await ops.create(from_snapshot=None, key=f"gitbreak-{uuid.uuid4().hex}")
            try:
                base = await ops.setup(ws, {"a.py": b"x = 1\n"})
                before = await ws.diff_hash(base)
                # Same size, within the same second as the base commit: "racily clean".
                await c.write_file(ws.id, "a.py", b"x = 2\n")
                assert await ws.diff_hash(base) != before
                await c.exec(ws.id, ["touch", ".git/index.lock"])
                assert await ws.diff_hash(base)
                assert "x = 2" in (await ws.capture_patch(base)).text
                await c.exec(ws.id, ["rm", "-rf", ".git"])
                with pytest.raises(AgentWorkspaceError):
                    await ws.diff_hash(base)
                with pytest.raises(AgentWorkspaceError):
                    await ws.capture_patch(base)
            finally:
                await ops.destroy(ws.id)

    asyncio.run(go())
