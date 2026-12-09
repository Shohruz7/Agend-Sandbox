"""Synchronous sandboxd client."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from types import TracebackType
from typing import Any

import httpx

from agentsandbox.client import _common as c
from agentsandbox.client.errors import NotFound, TransportError
from agentsandbox.client.types import ExecResult, Health, Limits, SandboxInfo


class SandboxdClient:
    """Talks to sandboxd over its unix socket (default) or loopback TCP with a bearer token.

    Every method raises a `SandboxdError` subclass on failure; branch on `.code`.
    """

    def __init__(
        self,
        socket_path: str | None = None,
        *,
        base_url: str | None = None,
        token: str | None = None,
        timeout: float = 30.0,
        default_exec_timeout_s: float = 60.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._endpoint = c.Endpoint.resolve(socket_path, base_url, token)
        self._timeout = timeout
        self._default_exec_timeout_s = default_exec_timeout_s
        if transport is None and self._endpoint.socket_path is not None:
            transport = httpx.HTTPTransport(uds=self._endpoint.socket_path)
        self._http = httpx.Client(
            base_url=self._endpoint.url,
            headers=self._endpoint.headers,
            timeout=timeout,
            transport=transport,
            trust_env=False,
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> SandboxdClient:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        try:
            resp = self._http.request(method, url, **kwargs)
        except httpx.TimeoutException as e:
            raise TransportError(f"request to sandboxd timed out: {e}") from e
        except httpx.TransportError as e:
            raise TransportError(f"cannot reach sandboxd: {e}") from e
        return c.check(resp)

    def health(self) -> Health:
        return Health.from_json(c.json_of(self._request("GET", "/health")))

    def create(
        self,
        image: str,
        *,
        limits: Limits | None = None,
        ttl_s: int | None = None,
        labels: Mapping[str, str] | None = None,
        idempotency_key: str | None = None,
    ) -> SandboxInfo:
        # Every create carries a key, so retrying after a timeout or dropped connection
        # returns the sandbox the first attempt made instead of leaking it.
        key = idempotency_key or c.new_idempotency_key()
        body = c.create_body(image, limits, ttl_s, labels)
        headers = c.create_headers(key)
        try:
            resp = self._request("POST", "/v1/sandboxes", json=body, headers=headers)
        except TransportError:
            resp = self._request("POST", "/v1/sandboxes", json=body, headers=headers)
        return SandboxInfo.from_json(c.json_of(resp))

    def exec(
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
        resp = self._request(
            "POST",
            c.sandbox_path(sandbox_id, "/exec"),
            json=c.exec_body(cmd, cwd, env, t, stdin, max_output_bytes),
            timeout=c.exec_http_timeout(t, self._timeout),
        )
        return ExecResult.from_json(c.json_of(resp))

    def read_file(self, sandbox_id: str, path: str) -> bytes:
        resp = self._request("GET", c.sandbox_path(sandbox_id, "/files"), params={"path": path})
        return resp.content

    def write_file(self, sandbox_id: str, path: str, data: bytes | str) -> None:
        self._request(
            "PUT",
            c.sandbox_path(sandbox_id, "/files"),
            params={"path": path},
            content=c.to_bytes(data),
            headers={"Content-Type": "application/octet-stream"},
        )

    def destroy(self, sandbox_id: str) -> None:
        """Destroy a sandbox. Idempotent: destroying a missing sandbox succeeds."""
        try:
            self._request("DELETE", c.sandbox_path(sandbox_id))
        except NotFound:
            return

    @contextmanager
    def sandbox(
        self,
        image: str,
        *,
        limits: Limits | None = None,
        ttl_s: int | None = None,
        labels: Mapping[str, str] | None = None,
        idempotency_key: str | None = None,
    ) -> Iterator[SandboxInfo]:
        """Create a sandbox for the duration of a `with` block; always destroyed afterwards."""
        info = self.create(
            image, limits=limits, ttl_s=ttl_s, labels=labels, idempotency_key=idempotency_key
        )
        try:
            yield info
        finally:
            self.destroy(info.id)
