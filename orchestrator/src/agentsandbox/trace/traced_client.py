"""A sandboxd client that traces every operation it performs.

It shares the wrapped client's state (its HTTP connection is created once and never
replaced) and overrides every public operation, so `sandbox()` and its lease heartbeat
(inherited) are traced too. A test checks that each public async method of the client is
overridden here, so a new one can't be added untraced.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, TypeVar

from agentsandbox.client import (
    AsyncSandboxdClient,
    ExecResult,
    Health,
    Lease,
    Limits,
    SandboxdError,
    SandboxInfo,
    Snapshot,
)
from agentsandbox.trace.writer import TraceWriter, clip

T = TypeVar("T")


class TracedClient(AsyncSandboxdClient):
    def __init__(self, inner: AsyncSandboxdClient, trace: TraceWriter) -> None:
        # Deliberately no super().__init__: reuse the inner client's state and connection.
        self.__dict__.update(inner.__dict__)
        self._trace = trace

    async def aclose(self) -> None:
        """The wrapped client owns the connection; closing this wrapper leaves it open."""

    async def _op(
        self,
        op: str,
        sandbox_id: str | None,
        fn: Callable[[], Awaitable[T]],
        detail: Mapping[str, Any],
        after: Callable[[T], Mapping[str, Any]] | None = None,
    ) -> T:
        t0 = time.monotonic()
        try:
            result = await fn()
        except (SandboxdError, asyncio.CancelledError) as e:
            # Cancelled: the task's wall-time limit cut the call off mid-flight.
            error = str(e)[:500] if isinstance(e, SandboxdError) else "cancelled"
            self._trace.emit(
                "sandbox_op",
                op=op,
                sandbox_id=sandbox_id,
                ok=False,
                latency_s=round(time.monotonic() - t0, 4),
                error=error,
                **detail,
            )
            raise
        extra = after(result) if after else {}
        self._trace.emit(
            "sandbox_op",
            op=op,
            sandbox_id=sandbox_id if sandbox_id is not None else extra.get("sandbox_id"),
            ok=True,
            latency_s=round(time.monotonic() - t0, 4),
            error=None,
            **{**detail, **{k: v for k, v in extra.items() if k != "sandbox_id"}},
        )
        return result

    async def create(
        self,
        image: str,
        *,
        limits: Limits | None = None,
        ttl_s: int | None = None,
        labels: Mapping[str, str] | None = None,
        idempotency_key: str | None = None,
        from_snapshot: str | None = None,
    ) -> SandboxInfo:
        return await self._op(
            "create",
            None,
            lambda: super(TracedClient, self).create(
                image,
                limits=limits,
                ttl_s=ttl_s,
                labels=labels,
                idempotency_key=idempotency_key,
                from_snapshot=from_snapshot,
            ),
            {"image": image},
            lambda info: {
                "sandbox_id": info.id,
                "source": info.source,
                "runtime": info.runtime,
                "start_ms": info.start_ms,
            },
        )

    async def exec(
        self,
        sandbox_id: str,
        cmd: list[str],
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        timeout_s: float | None = None,
        stdin: str | None = None,
        max_output_bytes: int | None = None,
    ) -> ExecResult:
        return await self._op(
            "exec",
            sandbox_id,
            lambda: super(TracedClient, self).exec(
                sandbox_id,
                cmd,
                cwd=cwd,
                env=env,
                timeout_s=timeout_s,
                stdin=stdin,
                max_output_bytes=max_output_bytes,
            ),
            {"cmd": clip(list(cmd), 500), "stdin_chars": len(stdin or "")},
            lambda r: {
                "exit_code": r.exit_code,
                "killed": r.killed,
                "duration_ms": r.duration_ms,
                "output_truncated": r.truncated,
            },
        )

    async def read_file(self, sandbox_id: str, path: str) -> bytes:
        return await self._op(
            "read_file",
            sandbox_id,
            lambda: super(TracedClient, self).read_file(sandbox_id, path),
            {"path": path},
            lambda data: {"bytes": len(data)},
        )

    async def write_file(self, sandbox_id: str, path: str, data: bytes | str) -> None:
        size = len(data.encode() if isinstance(data, str) else data)
        await self._op(
            "write_file",
            sandbox_id,
            lambda: super(TracedClient, self).write_file(sandbox_id, path, data),
            {"path": path, "bytes": size},
        )

    async def lease(
        self, sandbox_id: str, ttl_s: int | None = None, *, http_timeout_s: float | None = None
    ) -> Lease:
        return await self._op(
            "lease",
            sandbox_id,
            lambda: super(TracedClient, self).lease(
                sandbox_id, ttl_s, http_timeout_s=http_timeout_s
            ),
            {},
            lambda lease: {"ttl_s": lease.ttl_s},
        )

    async def destroy(self, sandbox_id: str) -> None:
        await self._op(
            "destroy", sandbox_id, lambda: super(TracedClient, self).destroy(sandbox_id), {}
        )

    async def snapshot(self, sandbox_id: str, *, http_timeout_s: float | None = None) -> Snapshot:
        return await self._op(
            "snapshot",
            sandbox_id,
            lambda: super(TracedClient, self).snapshot(sandbox_id, http_timeout_s=http_timeout_s),
            {},
            lambda snap: {"snapshot_id": snap.snapshot_id},
        )

    async def delete_snapshot(self, snapshot_id: str) -> None:
        await self._op(
            "delete_snapshot",
            None,
            lambda: super(TracedClient, self).delete_snapshot(snapshot_id),
            {"snapshot_id": snapshot_id},
        )

    async def health(self) -> Health:
        return await self._op(
            "health",
            None,
            lambda: super(TracedClient, self).health(),
            {},
            lambda h: {"runtime": h.runtime},
        )

    async def pool_stats(self) -> dict[str, Any]:
        return await self._op(
            "pool_stats", None, lambda: super(TracedClient, self).pool_stats(), {}
        )
