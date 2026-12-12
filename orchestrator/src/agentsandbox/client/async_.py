"""Asynchronous sandboxd client (same surface as `SandboxdClient`)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from types import TracebackType
from typing import Any

import httpx

from agentsandbox.client import _common as c
from agentsandbox.client.errors import Capacity, NotFound, SandboxdError, TransportError
from agentsandbox.client.retry import (
    RetryPolicy,
    headers_of,
    is_create,
    never_sent,
    resendable,
)
from agentsandbox.client.types import ExecResult, Health, Lease, Limits, SandboxInfo, Snapshot

log = logging.getLogger(__name__)


class AsyncSandboxdClient:
    """Async twin of `SandboxdClient`; see it for semantics."""

    def __init__(
        self,
        socket_path: str | None = None,
        *,
        base_url: str | None = None,
        token: str | None = None,
        timeout: float = 30.0,
        default_exec_timeout_s: float = 60.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._endpoint = c.Endpoint.resolve(socket_path, base_url, token)
        # Opt-in waiting on outages and capacity (ADR 0007); see `client.retry`.
        self.retry: RetryPolicy | None = None
        self._timeout = timeout
        self._default_exec_timeout_s = default_exec_timeout_s
        if transport is None and self._endpoint.socket_path is not None:
            transport = httpx.AsyncHTTPTransport(uds=self._endpoint.socket_path)
        self._http = httpx.AsyncClient(
            base_url=self._endpoint.url,
            headers=self._endpoint.headers,
            timeout=timeout,
            transport=transport,
            trust_env=False,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> AsyncSandboxdClient:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        policy = self.retry
        if policy is None:
            return await self._send(method, url, **kwargs)
        attempt = 0
        down_since: float | None = None
        waiting: str | None = None
        try:
            while True:
                try:
                    return await self._send(method, url, **kwargs)
                except TransportError as e:
                    cause = e.__cause__
                    safe = isinstance(cause, httpx.TransportError) and (
                        never_sent(cause) or resendable(method, url, headers_of(kwargs))
                    )
                    if not safe:
                        raise
                    now = policy.clock()
                    down_since = now if down_since is None else down_since
                    if now - down_since >= policy.window_s:
                        raise
                    reason = "sandboxd unreachable"
                except Capacity:
                    if not is_create(method, url):
                        raise
                    down_since = None  # sandboxd answered: an outage window starts over
                    reason = "capacity"
                if waiting is None and policy.on_wait is not None:
                    policy.on_wait(True, reason)
                waiting = reason
                log.info("%s %s: %s; retrying (attempt %d)", method, url, reason, attempt + 1)
                await policy.sleep(policy.delay(attempt))
                attempt += 1
        finally:
            if waiting is not None and policy.on_wait is not None:
                policy.on_wait(False, waiting)

    async def _send(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        try:
            resp = await self._http.request(method, url, **kwargs)
        except httpx.TimeoutException as e:
            raise TransportError(f"request to sandboxd timed out: {e}") from e
        except httpx.TransportError as e:
            raise TransportError(f"cannot reach sandboxd: {e}") from e
        return c.check(resp)

    async def health(self) -> Health:
        return Health.from_json(c.json_of(await self._request("GET", "/health")))

    async def pool_stats(self) -> dict[str, Any]:
        """`GET /v1/pool`; see `SandboxdClient.pool_stats`."""
        return c.json_object(await self._request("GET", "/v1/pool"))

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
        """Create a sandbox (from a warm pool if one matches). With `from_snapshot`, the
        snapshot is restored into its workspace before this returns; an unknown snapshot
        raises `NotFound` and no sandbox is made."""
        # Every create carries a key, so retrying after a timeout or dropped connection
        # returns the sandbox the first attempt made instead of leaking it.
        key = idempotency_key or c.new_idempotency_key()
        body = c.create_body(image, limits, ttl_s, labels, from_snapshot)
        headers = c.create_headers(key)
        # A restore streams the whole snapshot: allow it as long as a snapshot.
        timeout = c.SNAPSHOT_HTTP_TIMEOUT_S if from_snapshot is not None else self._timeout
        try:
            resp = await self._request(
                "POST", "/v1/sandboxes", json=body, headers=headers, timeout=timeout
            )
        except TransportError:
            if self.retry is not None:
                raise  # the policy already resent it for its whole window
            resp = await self._request(
                "POST", "/v1/sandboxes", json=body, headers=headers, timeout=timeout
            )
        return SandboxInfo.from_json(c.json_of(resp))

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
        t = timeout_s if timeout_s is not None else self._default_exec_timeout_s
        resp = await self._request(
            "POST",
            c.sandbox_path(sandbox_id, "/exec"),
            json=c.exec_body(cmd, cwd, env, t, stdin, max_output_bytes),
            timeout=c.exec_http_timeout(t, self._timeout),
        )
        return ExecResult.from_json(c.json_of(resp))

    async def read_file(self, sandbox_id: str, path: str) -> bytes:
        resp = await self._request(
            "GET", c.sandbox_path(sandbox_id, "/files"), params={"path": path}
        )
        return resp.content

    async def write_file(self, sandbox_id: str, path: str, data: bytes | str) -> None:
        await self._request(
            "PUT",
            c.sandbox_path(sandbox_id, "/files"),
            params={"path": path},
            content=c.to_bytes(data),
            headers={"Content-Type": "application/octet-stream"},
        )

    async def lease(
        self, sandbox_id: str, ttl_s: int | None = None, *, http_timeout_s: float | None = None
    ) -> Lease:
        """Renew a sandbox's lease; see `SandboxdClient.lease`."""
        resp = await self._request(
            "POST",
            c.sandbox_path(sandbox_id, "/lease"),
            json=c.lease_body(ttl_s),
            timeout=http_timeout_s if http_timeout_s is not None else self._timeout,
        )
        return Lease.from_json(c.json_of(resp))

    async def _heartbeat(self, sandbox_id: str, ttl_s: int) -> None:
        interval = c.heartbeat_interval(ttl_s)
        per_call = c.heartbeat_timeout(ttl_s, self._timeout)
        while True:
            await asyncio.sleep(interval)
            try:
                await self.lease(sandbox_id, ttl_s, http_timeout_s=per_call)
            except NotFound:
                log.warning("sandbox %s lost its lease; heartbeat stopped", sandbox_id)
                return
            except SandboxdError as e:  # transient: keep trying until the TTL runs out
                log.warning("heartbeat for sandbox %s failed: %s", sandbox_id, e)

    async def snapshot(self, sandbox_id: str, *, http_timeout_s: float | None = None) -> Snapshot:
        """Store the sandbox's workspace as a content-addressed snapshot (ADR 0005). Raises
        `Capacity` when the daemon's snapshot store is full."""
        resp = await self._request(
            "POST",
            c.sandbox_path(sandbox_id, "/snapshot"),
            timeout=http_timeout_s if http_timeout_s is not None else c.SNAPSHOT_HTTP_TIMEOUT_S,
        )
        return Snapshot.from_json(c.json_of(resp))

    async def delete_snapshot(self, snapshot_id: str) -> None:
        """Delete a snapshot. Idempotent: deleting a missing snapshot succeeds."""
        await self._request("DELETE", c.snapshot_path(snapshot_id))

    async def destroy(self, sandbox_id: str) -> None:
        """Destroy a sandbox. Idempotent: destroying a missing sandbox succeeds."""
        try:
            await self._request("DELETE", c.sandbox_path(sandbox_id))
        except NotFound:
            return

    @asynccontextmanager
    async def sandbox(
        self,
        image: str,
        *,
        limits: Limits | None = None,
        ttl_s: int | None = None,
        labels: Mapping[str, str] | None = None,
        idempotency_key: str | None = None,
        heartbeat: bool = True,
        from_snapshot: str | None = None,
    ) -> AsyncIterator[SandboxInfo]:
        """Create a sandbox for the duration of an `async with` block; always destroyed.
        With `heartbeat` (the default) a background task renews its lease; see
        `SandboxdClient.sandbox`."""
        info = await self.create(
            image,
            limits=limits,
            ttl_s=ttl_s,
            labels=labels,
            idempotency_key=idempotency_key,
            from_snapshot=from_snapshot,
        )
        beat: asyncio.Task[None] | None = None
        try:
            if heartbeat:
                ttl = (await self.lease(info.id, ttl_s)).ttl_s
                beat = asyncio.create_task(self._heartbeat(info.id, ttl))
            yield info
        finally:
            try:
                if beat is not None:
                    beat.cancel()
                    try:
                        await beat
                    except asyncio.CancelledError:
                        # Ours (the cancel above) is expected; one aimed at this task isn't.
                        me = asyncio.current_task()
                        if me is not None and me.cancelling():
                            raise
                    except Exception:
                        log.exception("heartbeat for sandbox %s failed", info.id)
            finally:
                await self.destroy(info.id)
