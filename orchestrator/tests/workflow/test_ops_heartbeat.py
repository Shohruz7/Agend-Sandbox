"""The sandbox lease heartbeat runs without the task's retry policy (M5b review)."""

from __future__ import annotations

import asyncio
import random

import httpx

from agentsandbox.client import AsyncSandboxdClient, RetryPolicy
from agentsandbox.workflow.ops import DockerOps


def test_a_failing_sandbox_heartbeat_never_pauses_the_task_clock() -> None:
    """A renewal cut off mid-request is resendable, so under the task's policy it would
    start a wait and pause active time while the step keeps working."""
    leases: list[str] = []

    def transport(request: httpx.Request) -> httpx.Response:
        leases.append(request.url.path)
        raise httpx.ReadError("cut off", request=request)

    waits: list[tuple[bool, str]] = []

    async def go() -> None:
        async with AsyncSandboxdClient(transport=httpx.MockTransport(transport)) as c:
            c.retry = RetryPolicy(
                rng=random.Random(0),  # noqa: S311 - backoff jitter, not crypto
                on_wait=lambda w, r: waits.append((w, r)),
            )
            ops = DockerOps(c, "img")
            beat = asyncio.create_task(ops._heartbeat("sb-1", 1))
            await asyncio.sleep(1.0)  # about three renewals at a 1 s lease
            beat.cancel()
            await asyncio.gather(beat, return_exceptions=True)
            assert c.retry is not None  # the task's client keeps its policy

    asyncio.run(go())
    assert len(leases) >= 2 and all(p.endswith("/lease") for p in leases)
    assert waits == []
