"""Asynchronous sandboxd client (same surface as `SandboxdClient`)."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from types import TracebackType
from typing import Any

import httpx

from agentsandbox.client import _common as c
from agentsandbox.client.errors import NotFound, TransportError
from agentsandbox.client.types import ExecResult, Health, Limits, SandboxInfo


class AsyncSandboxdClient:
    """Async twin of `SandboxdClient`; see it for semantics."""

    def __init__(
        self,
        socket_path: str | None = None,
        *,
        base_url: str | None = None,
        token: str | None = None,
        timeout: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._endpoint = c.Endpoint.resolve(socket_path, base_url, token)
        self._timeout = timeout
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
        try:
            resp = await self._http.request(method, url, **kwargs)
        except httpx.TimeoutException as e:
            raise TransportError(f"request to sandboxd timed out: {e}") from e
        except httpx.TransportError as e:
            raise TransportError(f"cannot reach sandboxd: {e}") from e
        return c.check(resp)

    async def health(self) -> Health:
        return Health.from_json(c.json_of(await self._request("GET", "/health")))

    async def create(
        self,
        image: str,
        *,
        limits: Limits | None = None,
        ttl_s: int | None = None,
        labels: Mapping[str, str] | None = None,
        idempotency_key: str | None = None,
    ) -> SandboxInfo:
        resp = await self._request(
            "POST",
            "/v1/sandboxes",
            json=c.create_body(image, limits, ttl_s, labels),
            headers=c.create_headers(idempotency_key),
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
        resp = await self._request(
            "POST",
            f"/v1/sandboxes/{sandbox_id}/exec",
            json=c.exec_body(cmd, cwd, env, timeout_s, stdin, max_output_bytes),
            timeout=c.exec_http_timeout(timeout_s, self._timeout),
        )
        return ExecResult.from_json(c.json_of(resp))

    async def read_file(self, sandbox_id: str, path: str) -> bytes:
        resp = await self._request(
            "GET", f"/v1/sandboxes/{sandbox_id}/files", params={"path": path}
        )
        return resp.content

    async def write_file(self, sandbox_id: str, path: str, data: bytes | str) -> None:
        await self._request(
            "PUT",
            f"/v1/sandboxes/{sandbox_id}/files",
            params={"path": path},
            content=c.to_bytes(data),
            headers={"Content-Type": "application/octet-stream"},
        )

    async def destroy(self, sandbox_id: str) -> None:
        """Destroy a sandbox. Idempotent: destroying a missing sandbox succeeds."""
        try:
            await self._request("DELETE", f"/v1/sandboxes/{sandbox_id}")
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
    ) -> AsyncIterator[SandboxInfo]:
        """Create a sandbox for the duration of an `async with` block; always destroyed."""
        info = await self.create(image, limits=limits, ttl_s=ttl_s, labels=labels)
        try:
            yield info
        finally:
            await self.destroy(info.id)
