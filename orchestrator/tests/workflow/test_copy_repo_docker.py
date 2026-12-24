"""Setting up a workspace from a repo inside the image (SWE-bench), without its history."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from agentsandbox.client import AsyncSandboxdClient
from agentsandbox.devtools.sandboxd import Spawned
from agentsandbox.toy.workspace import WorkspaceError
from agentsandbox.workflow.ops import DockerOps, Workspace

pytestmark = pytest.mark.docker

# Stands in for the derived image: two tracked files, a compiled file git ignores, history.
_UPSTREAM = """set -e; mkdir -p /tmp/up/pkg /tmp/up/sub/.git; cd /tmp/up; echo secret > sub/.git/x
printf 'x = 0\\n' > pkg/a.py; printf '*.so\\n' > .gitignore; echo built > pkg/fast.so
printf '.gitignore\\0pkg/a.py\\0' > /tmp/files; mkdir .git; echo history > .git/HEAD"""


def run(
    sandboxd: Spawned,
    image: str,
    body: Callable[[AsyncSandboxdClient, DockerOps, Workspace], Awaitable[None]],
) -> None:
    async def go() -> None:
        async with AsyncSandboxdClient(Path(sandboxd.socket)) as client:
            ops = DockerOps(client, image, repo_dir="/tmp/up", tracked="/tmp/files")  # noqa: S108
            ws = await ops.create(from_snapshot=None, key=uuid.uuid4().hex)
            try:
                assert (await client.exec(ws.id, ["sh", "-c", _UPSTREAM])).ok
                await body(client, ops, ws)
            finally:
                await ops.destroy(ws.id)
                await ops.close()

    asyncio.run(go())


def test_rebuilt_files_stay_out_of_the_patch(sandboxd: Spawned, toy_image: str) -> None:
    async def body(client: AsyncSandboxdClient, ops: DockerOps, ws: Workspace) -> None:
        base = await ops.setup(ws, {})
        assert await ws.changes(base) == [] and (await ws.capture_patch(base)).empty
        found = await client.exec(ws.id, ["find", ".", "-name", ".git", "-o", "-name", "*.so"])
        assert sorted(found.stdout.split()) == ["./.git", "./pkg/fast.so"]
        await ws.write_files({"pkg/fast.so": b"rebuilt\n", "pkg/a.py": b"x = 1\n", "b.py": b"y\n"})
        patch = (await ws.capture_patch(base)).text
        assert "+x = 1" in patch and "b.py" in patch and "fast.so" not in patch
        assert [c.path for c in await ws.changes(base)] == ["b.py", "pkg/a.py"]

    run(sandboxd, toy_image, body)


def test_a_file_that_cannot_be_read_fails_the_setup(sandboxd: Spawned, toy_image: str) -> None:
    async def body(client: AsyncSandboxdClient, ops: DockerOps, ws: Workspace) -> None:
        await client.exec(ws.id, ["chmod", "000", "/tmp/up/pkg/a.py"])  # noqa: S108
        with pytest.raises(WorkspaceError):
            await ops.setup(ws, {})

    run(sandboxd, toy_image, body)
