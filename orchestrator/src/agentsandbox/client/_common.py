"""Request building and response handling shared by the sync and async clients."""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import httpx

from agentsandbox.client.errors import ProtocolError, error_from_response
from agentsandbox.client.types import Limits

DEFAULT_SOCKET = "/tmp/asbx/sandboxd.sock"  # noqa: S108 - sandboxd's documented default
# Host part of the URL when talking over a unix socket; sandboxd ignores it.
UDS_BASE_URL = "http://sandboxd"
# Extra seconds on top of an exec's own timeout before the HTTP request gives up.
EXEC_HTTP_MARGIN_S = 15.0


@dataclass(frozen=True)
class Endpoint:
    """Where sandboxd listens: a unix socket (default) or loopback TCP with a token."""

    socket_path: str | None = DEFAULT_SOCKET
    base_url: str | None = None
    token: str | None = None
    headers: dict[str, str] = field(default_factory=dict)

    @classmethod
    def resolve(cls, socket_path: str | None, base_url: str | None, token: str | None) -> Endpoint:
        if base_url is not None:
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            return cls(
                socket_path=None, base_url=base_url.rstrip("/"), token=token, headers=headers
            )
        return cls(socket_path=socket_path or DEFAULT_SOCKET)

    @property
    def url(self) -> str:
        return self.base_url or UDS_BASE_URL


def create_body(
    image: str,
    limits: Limits | None,
    ttl_s: int | None,
    labels: Mapping[str, str] | None,
    from_snapshot: str | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"image": image, "network": "none"}
    if from_snapshot is not None:
        body["from_snapshot"] = from_snapshot
    if limits is not None:
        body["limits"] = limits.to_json()
    if ttl_s is not None:
        body["ttl_s"] = ttl_s
    if labels:
        body["labels"] = dict(labels)
    return body


def create_headers(idempotency_key: str | None) -> dict[str, str]:
    return {"Idempotency-Key": idempotency_key} if idempotency_key else {}


def exec_body(
    cmd: list[str],
    cwd: str | None,
    env: Mapping[str, str] | None,
    timeout_s: float,
    stdin: str | None,
    max_output_bytes: int | None,
) -> dict[str, Any]:
    if not cmd:
        raise ValueError("cmd must be a non-empty argv list")
    body: dict[str, Any] = {"cmd": list(cmd), "timeout_s": timeout_s}
    if cwd is not None:
        body["cwd"] = cwd
    if env:
        body["env"] = dict(env)
    if stdin is not None:
        body["stdin"] = stdin
    if max_output_bytes is not None:
        body["max_output_bytes"] = max_output_bytes
    return body


def exec_http_timeout(timeout_s: float, default: float) -> float:
    """HTTP timeout for an exec: the command's timeout plus a margin for the kill and I/O."""
    return timeout_s + max(default, EXEC_HTTP_MARGIN_S)


def new_idempotency_key() -> str:
    """Key for one logical create, reused by its retry so a timeout can't double-create."""
    return f"auto-{uuid.uuid4().hex}"


def sandbox_path(sandbox_id: str, suffix: str = "") -> str:
    """URL path for a sandbox; the id is percent-encoded so it can't alter the route."""
    return f"/v1/sandboxes/{quote(sandbox_id, safe='')}{suffix}"


def snapshot_path(snapshot_id: str) -> str:
    return f"/v1/snapshots/{quote(snapshot_id, safe='')}"


# A snapshot streams the whole workspace through tar; allow it more than a normal call.
SNAPSHOT_HTTP_TIMEOUT_S = 600.0


def lease_body(ttl_s: int | None) -> dict[str, int]:
    return {} if ttl_s is None else {"ttl_s": ttl_s}


# Renew a lease three times per TTL, so one or two lost heartbeats don't lose the sandbox.
HEARTBEATS_PER_TTL = 3
MIN_HEARTBEAT_S = 0.2


def heartbeat_interval(ttl_s: int) -> float:
    return max(ttl_s / HEARTBEATS_PER_TTL, MIN_HEARTBEAT_S)


def heartbeat_timeout(ttl_s: int, client_timeout: float) -> float:
    """One renewal may not take longer than the gap between renewals: a hung call must not
    block the next ones past the TTL, nor delay the block's exit by the client timeout."""
    return min(client_timeout, heartbeat_interval(ttl_s))


def check(resp: httpx.Response) -> httpx.Response:
    if resp.is_success:
        return resp
    raise error_from_response(resp.status_code, resp.content)


def json_of(resp: httpx.Response) -> object:
    try:
        return json.loads(resp.content)
    except ValueError as e:
        raise ProtocolError(f"invalid JSON from sandboxd: {e}", status=resp.status_code) from e


def json_object(resp: httpx.Response) -> dict[str, Any]:
    v = json_of(resp)
    if not isinstance(v, dict):
        raise ProtocolError("expected a JSON object from sandboxd", status=resp.status_code)
    return v


def to_bytes(data: bytes | str) -> bytes:
    return data.encode() if isinstance(data, str) else data
