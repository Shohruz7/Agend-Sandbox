"""What the engine needs from sandboxes, and the Docker (sandboxd) implementation.

The engine sees a `Workspace` (one live sandbox: its tools, a snapshot, the diff hash,
the patch) and `SandboxOps` (create one, set it up, destroy one). Tests use an
in-memory implementation; production uses sandboxd through the traced client.

A sandbox lives across several steps, so its sandboxd lease is renewed by a heartbeat
owned by the ops object. `close()` stops every heartbeat without destroying anything:
that is what a crashed process leaves behind, and sandboxd's reaper (ADR 0011) is the
backstop for it.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from agentsandbox.client import (
    AsyncSandboxdClient,
    InvalidPath,
    InvalidRequest,
    LimitExceeded,
    Limits,
    NotFound,
    SandboxdError,
)
from agentsandbox.client import _common as c
from agentsandbox.tools import SandboxFailure, ToolBox, Tools
from agentsandbox.toy.workspace import (
    STAGE_ASIDE,
    WORKSPACE_ENV,
    Patch,
    WorkspaceError,
    apply_patch,
    capture_patch,
    copy_repo,
    setup_repo,
)
from agentsandbox.workflow.pytests import (
    OUTPUT_BYTES,
    TEST_TIMEOUT_S,
    TRUST_OOM_AFTER,
    alive_or_raise,
)
from agentsandbox.workflow.runners import RUNNERS
from agentsandbox.workflow.store import SnapshotRaced

log = logging.getLogger(__name__)

# Failures of the sandbox or sandboxd, not of the agent: the step restarts (ADR 0007).
INFRA_ERRORS: tuple[type[BaseException], ...] = (
    SandboxFailure,
    SandboxdError,
    WorkspaceError,
    SnapshotRaced,
)

# (patch, the error the grade step's previous execution failed with, if any) -> grade JSON, or
# None if the run is graded later
Grader = Callable[[str, str | None], Awaitable[dict[str, Any] | None]]


class AgentWorkspaceError(Exception):
    """Reading the workspace failed in a sandbox that is still alive: the agent broke its
    repo (deleted `.git`, corrupted the index). Not infrastructure, so no restart: the
    replayed turn would only break it again."""


@dataclass(frozen=True)
class Change:
    """One path that differs from the base commit."""

    path: str
    status: str  # git's letter: A, M, D, T
    regular: bool  # a plain file now (not a symlink, a submodule or deleted)
    blob: str  # git's id of its content now
    mode: str = "100644"  # git's mode now


@dataclass(frozen=True)
class TestRun:
    output: str
    killed: str | None  # timeout, oom, or how pytest crashed; its results are incomplete
    runner: str = "toy"  # whose output it is (`runners.RUNNERS`)

    __test__ = False  # not a pytest class

    @property
    def statuses(self) -> dict[str, str]:
        return RUNNERS[self.runner].parse(self.output)

    def excerpt(self, test_id: str) -> str:
        return RUNNERS[self.runner].excerpt(self.output, test_id)


def cut_short(killed: str | None, exit_code: int | None, truncated: bool) -> str | None:
    """Why a test run's results are incomplete; None if they aren't. pytest exits with 1 for
    failures, 2 if interrupted, 5 for no tests; 3 and 4 are its own errors, and anything
    else means the tests took it down."""
    if killed:
        return killed
    if exit_code not in (0, 1, 2, 5):
        return f"exit code {exit_code}"
    return "output too long" if truncated else None


class Workspace(Protocol):
    @property
    def id(self) -> str: ...

    def toolbox(self, tools: Sequence[str]) -> Tools: ...

    async def snapshot(self) -> str: ...

    async def diff_hash(self, base: str) -> str: ...

    async def capture_patch(self, base: str) -> Patch: ...

    async def apply_patch(self, patch: str) -> str | None: ...  # why it didn't apply

    async def changes(self, base: str) -> list[Change]: ...

    async def read_file(self, path: str) -> bytes: ...

    async def write_files(self, files: Mapping[str, bytes]) -> None: ...

    async def remove_files(self, paths: Sequence[str]) -> None: ...

    async def run_tests(self, targets: Sequence[str], earlier_deaths: int) -> TestRun: ...


class SandboxOps(Protocol):
    async def create(self, *, from_snapshot: str | None, key: str) -> Workspace: ...

    async def setup(self, ws: Workspace, files: Mapping[str, bytes]) -> str: ...

    async def destroy(self, sandbox_id: str) -> None: ...

    async def delete_snapshot(self, snapshot_id: str) -> None: ...  # idempotent

    async def close(self) -> None: ...


async def delete_snapshots(ops: SandboxOps, ids: Sequence[str]) -> tuple[list[str], list[str]]:
    """Delete the snapshots in order; returns (deleted, not deleted). Never raises on
    infra. Stops at the first failure: with sandboxd down each delete would wait out a
    whole outage window, so the rest are left for the end-of-run sweep."""
    deleted: list[str] = []
    for i, sid in enumerate(ids):
        try:
            await ops.delete_snapshot(sid)
        except INFRA_ERRORS as e:
            log.warning("snapshot %s not deleted (%s); %d left for the sweep", sid, e, len(ids) - i)
            return deleted, list(ids[i:])
        deleted.append(sid)
    return deleted, []


# The diff hash must leave nothing the agent can see: `git add -A` on the real index
# would stage its work and change what `git diff` and `git status` show it next turn.
# So it stages aside (a throwaway index and object directory). No pipe: a failing
# `git diff` must fail the hash, not hash as an empty diff.
_DIFF_HASH = (
    STAGE_ASIDE
    + 'git diff --cached --binary --no-color --no-ext-diff "$1" > "$t/diff"; '
    + 'sha256sum < "$t/diff"'
)


# From a live sandbox these mean the agent's changes are in the way (a directory where a
# file was, a link out of the workspace), not that infrastructure failed.
_PATH_ERRORS = (InvalidPath, InvalidRequest, LimitExceeded, NotFound)
# Ignored files too: a patch's .gitignore must not hide the tester's files.
_CHANGES = STAGE_ASIDE + 'git add -A -f; git diff --cached --raw --no-abbrev --no-renames -z "$1"'
_CACHES = re.compile(r"(^|/)(__pycache__|\.pytest_cache)/|\.pyc$")
_REGULAR = ("100644", "100755")


def parse_raw_diff(out: str) -> list[Change]:
    """`git diff --raw -z`: `:<old mode> <new mode> <old> <new> <status>`, then the path."""
    fields = out.split("\0")
    return [
        Change(path, meta.split()[4][0], meta.split()[1] in _REGULAR, *meta.split()[3:0:-2])
        for meta, path in zip(fields[::2], fields[1::2], strict=False)
        if not _CACHES.search(path)
    ]


@dataclass
class DockerWorkspace:
    client: AsyncSandboxdClient
    sandbox_id: str
    env: Mapping[str, str] = field(default_factory=lambda: WORKSPACE_ENV)
    runner: str = "toy"

    @property
    def id(self) -> str:
        return self.sandbox_id

    def toolbox(self, tools: Sequence[str]) -> Tools:
        return ToolBox(self.client, self.sandbox_id, tools=tools, env=self.env)

    async def snapshot(self) -> str:
        return (await self.client.snapshot(self.sandbox_id)).snapshot_id

    async def diff_hash(self, base: str) -> str:
        r = await self.client.exec(
            self.sandbox_id, ["sh", "-c", _DIFF_HASH, "sh", base], env=WORKSPACE_ENV, timeout_s=60
        )
        if not r.ok:
            await self._attribute(f"diff hash failed (exit {r.exit_code}): {r.stderr[:300]}")
        return r.stdout.split()[0]

    async def capture_patch(self, base: str) -> Patch:
        try:
            return await capture_patch(self.client, self.sandbox_id, base)
        except WorkspaceError as e:
            await self._attribute(str(e))
            raise  # unreachable: _attribute always raises

    async def apply_patch(self, patch: str) -> str | None:
        r = await apply_patch(self.client, self.sandbox_id, patch)
        if r.ok:
            return None
        try:
            await self._attribute(r.stderr.strip()[:500] or f"git apply killed: {r.killed}")
        except AgentWorkspaceError as e:
            return str(e)
        raise AssertionError("unreachable: _attribute always raises")

    async def changes(self, base: str) -> list[Change]:
        r = await self.client.exec(
            self.sandbox_id, ["sh", "-c", _CHANGES, "sh", base], env=WORKSPACE_ENV, timeout_s=60
        )
        if not r.ok:
            await self._attribute(f"git diff failed (exit {r.exit_code}): {r.stderr[:300]}")
        if r.truncated:
            raise AgentWorkspaceError("too many changed files to list")
        return parse_raw_diff(r.stdout)

    async def read_file(self, path: str) -> bytes:
        try:
            return await self.client.read_file(self.sandbox_id, path)
        except _PATH_ERRORS as e:
            await self._attribute(str(e))
            raise  # unreachable: _attribute always raises

    async def write_files(self, files: Mapping[str, bytes]) -> None:
        try:
            for path, data in files.items():
                await self.client.write_file(self.sandbox_id, path, data)
        except _PATH_ERRORS as e:
            await self._attribute(str(e))

    async def remove_files(self, paths: Sequence[str]) -> None:
        if not paths:
            return
        r = await self.client.exec(
            self.sandbox_id, ["rm", "-f", "--", *paths], env=WORKSPACE_ENV, timeout_s=60
        )
        if not r.ok:
            await self._attribute(f"rm failed (exit {r.exit_code}): {r.stderr[:300]}")

    async def run_tests(self, targets: Sequence[str], earlier_deaths: int) -> TestRun:
        r = await self.client.exec(
            self.sandbox_id,
            RUNNERS[self.runner].command(targets),
            env=self.env,
            timeout_s=TEST_TIMEOUT_S,
            max_output_bytes=OUTPUT_BYTES,
        )
        if r.killed == "oom" and earlier_deaths < TRUST_OOM_AFTER:
            await alive_or_raise(self.client, self.sandbox_id, earlier_deaths)
        return TestRun(r.stdout, cut_short(r.killed, r.exit_code, r.truncated), self.runner)

    async def _attribute(self, error: str) -> None:
        """Raise the right error for a failed git command: infrastructure if the sandbox
        is gone, the agent's doing if it is still alive."""
        try:
            await self.client.exec(self.sandbox_id, ["true"], timeout_s=10)
        except SandboxdError as e:
            raise SandboxFailure(f"sandbox {self.sandbox_id} is gone: {e}") from e
        raise AgentWorkspaceError(error)


class DockerOps:
    def __init__(
        self,
        client: AsyncSandboxdClient,
        image: str,
        *,
        labels: Mapping[str, str] | None = None,
        ttl_s: int | None = None,
        limits: Limits | None = None,
        env: Mapping[str, str] = WORKSPACE_ENV,
        runner: str = "toy",
        repo_dir: str | None = None,
        tracked: str = "",
    ) -> None:
        """`repo_dir`: where the image keeps the repo, copied into the workspace at setup.
        `tracked`: the image's list of the files upstream tracks. Without them, setup
        writes the task's files."""
        self.client = client
        self.image = image
        self.limits = limits
        self.env = env
        self.runner = runner
        self.repo_dir = repo_dir
        self.tracked = tracked
        self.labels = dict(labels or {})
        self.ttl_s = ttl_s
        self._beats: dict[str, asyncio.Task[None]] = {}

    async def create(self, *, from_snapshot: str | None, key: str) -> Workspace:
        info = await self.client.create(
            self.image,
            limits=self.limits,
            ttl_s=self.ttl_s,
            labels=self.labels,
            idempotency_key=key,
            from_snapshot=from_snapshot,
        )
        try:
            ttl = (await self.client.lease(info.id, self.ttl_s)).ttl_s
        except BaseException:
            # Nobody else knows this sandbox yet: destroy it rather than leave it to the
            # reaper (the step restarts with a new key and a new sandbox).
            try:
                await self.client.destroy(info.id)
            except SandboxdError:
                pass
            raise
        self._beats[info.id] = asyncio.create_task(self._heartbeat(info.id, ttl))
        return DockerWorkspace(self.client, info.id, self.env, self.runner)

    async def setup(self, ws: Workspace, files: Mapping[str, bytes]) -> str:
        if self.repo_dir is not None:
            return await copy_repo(self.client, ws.id, self.repo_dir, self.tracked)
        return await setup_repo(self.client, ws.id, files)

    async def destroy(self, sandbox_id: str) -> None:
        await self._stop(sandbox_id)
        await self.client.destroy(sandbox_id)

    async def delete_snapshot(self, snapshot_id: str) -> None:
        await self.client.delete_snapshot(snapshot_id)

    async def close(self) -> None:
        for sid in list(self._beats):
            await self._stop(sid)

    async def _stop(self, sandbox_id: str) -> None:
        beat = self._beats.pop(sandbox_id, None)
        if beat is None:
            return
        beat.cancel()
        try:
            await beat
        except asyncio.CancelledError:
            me = asyncio.current_task()
            if me is not None and me.cancelling():
                raise
        except Exception:
            log.exception("heartbeat for sandbox %s failed", sandbox_id)

    async def _heartbeat(self, sandbox_id: str, ttl_s: int) -> None:
        # Without the task's retry policy: a renewal that fails is tried again next
        # interval anyway, and its waits must not pause the task's clock while the step
        # it belongs to is still working.
        client = copy.copy(self.client)
        client.retry = None
        interval = c.heartbeat_interval(ttl_s)
        while True:
            await asyncio.sleep(interval)
            try:
                await client.lease(sandbox_id, ttl_s)
            except NotFound:
                log.warning("sandbox %s is gone; heartbeat stopped", sandbox_id)
                return
            except SandboxdError as e:
                log.warning("heartbeat for sandbox %s failed: %s", sandbox_id, e)
