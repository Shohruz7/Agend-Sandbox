"""Synchronous sandboxd client."""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from types import TracebackType
from typing import Any

import httpx

from agentsandbox.client import _common as c
from agentsandbox.client.errors import NotFound, SandboxdError, TransportError
from agentsandbox.client.types import ExecResult, Health, Lease, Limits, SandboxInfo, Snapshot

log = logging.getLogger(__name__)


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

    def pool_stats(self) -> dict[str, Any]:
        """`GET /v1/pool`: warm-pool and capacity counters, as the daemon reports them."""
        return c.json_object(self._request("GET", "/v1/pool"))

    def create(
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
            resp = self._request(
                "POST", "/v1/sandboxes", json=body, headers=headers, timeout=timeout
            )
        except TransportError:
            resp = self._request(
                "POST", "/v1/sandboxes", json=body, headers=headers, timeout=timeout
            )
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

    def lease(
        self, sandbox_id: str, ttl_s: int | None = None, *, http_timeout_s: float | None = None
    ) -> Lease:
        """Renew a sandbox's lease (the heartbeat, ADR 0011). Without `ttl_s` the daemon's
        default TTL is used. Raises `NotFound` once the lease has run out: the sandbox is
        gone, restart the step from its last snapshot. `http_timeout_s` overrides the client's."""
        resp = self._request(
            "POST",
            c.sandbox_path(sandbox_id, "/lease"),
            json=c.lease_body(ttl_s),
            timeout=http_timeout_s if http_timeout_s is not None else self._timeout,
        )
        return Lease.from_json(c.json_of(resp))

    def snapshot(self, sandbox_id: str, *, http_timeout_s: float | None = None) -> Snapshot:
        """Store the sandbox's workspace as a content-addressed snapshot (ADR 0005). Raises
        `Capacity` when the daemon's snapshot store is full."""
        resp = self._request(
            "POST",
            c.sandbox_path(sandbox_id, "/snapshot"),
            timeout=http_timeout_s if http_timeout_s is not None else c.SNAPSHOT_HTTP_TIMEOUT_S,
        )
        return Snapshot.from_json(c.json_of(resp))

    def delete_snapshot(self, snapshot_id: str) -> None:
        """Delete a snapshot. Idempotent: deleting a missing snapshot succeeds."""
        self._request("DELETE", c.snapshot_path(snapshot_id))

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
        heartbeat: bool = True,
        from_snapshot: str | None = None,
    ) -> Iterator[SandboxInfo]:
        """Create a sandbox for the duration of a `with` block; always destroyed afterwards.

        With `heartbeat` (the default), a background thread renews the lease three times per
        TTL while the block runs, so a long step doesn't lose its sandbox. If the process
        dies, the heartbeat stops and the daemon reaps the sandbox after one TTL.
        """
        info = self.create(
            image,
            limits=limits,
            ttl_s=ttl_s,
            labels=labels,
            idempotency_key=idempotency_key,
            from_snapshot=from_snapshot,
        )
        beat: _Heartbeat | None = None
        try:
            if heartbeat:
                # The first renewal also tells us the TTL the daemon applied.
                ttl = self.lease(info.id, ttl_s).ttl_s
                beat = _Heartbeat(self, info.id, ttl)
                beat.start()
            yield info
        finally:
            if beat is not None:
                beat.stop()
            self.destroy(info.id)


class _Heartbeat:
    """Renews one sandbox's lease on a daemon thread until stopped."""

    def __init__(self, client: SandboxdClient, sandbox_id: str, ttl_s: int) -> None:
        self._client = client
        self._id = sandbox_id
        self._ttl_s = ttl_s
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name=f"asbx-heartbeat-{sandbox_id}", daemon=True
        )

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join()

    def _run(self) -> None:
        interval = c.heartbeat_interval(self._ttl_s)
        per_call = c.heartbeat_timeout(self._ttl_s, self._client._timeout)
        while not self._stop.wait(interval):
            try:
                self._client.lease(self._id, self._ttl_s, http_timeout_s=per_call)
            except NotFound:
                log.warning("sandbox %s lost its lease; heartbeat stopped", self._id)
                return
            except SandboxdError as e:  # transient: keep trying until the TTL runs out
                log.warning("heartbeat for sandbox %s failed: %s", self._id, e)
            except Exception:  # a bug or a closed client: say so instead of dying silently
                log.exception("heartbeat for sandbox %s stopped on an unexpected error", self._id)
                return
