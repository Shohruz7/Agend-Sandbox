"""Client for the sandboxd HTTP API (SPEC §6.1, ADR 0002).

from agentsandbox.client import SandboxdClient, Limits

with SandboxdClient() as sbx, sbx.sandbox("python:3.12-slim", limits=Limits(mem_mb=512)) as sb:
    result = sbx.exec(sb.id, ["python3", "-c", "print(1)"], timeout_s=10)
"""

from agentsandbox.client._common import DEFAULT_SOCKET
from agentsandbox.client.async_ import AsyncSandboxdClient
from agentsandbox.client.errors import (
    BackendError,
    Capacity,
    ImageNotFound,
    InvalidPath,
    InvalidRequest,
    LimitExceeded,
    NotFound,
    ProtocolError,
    SandboxdError,
    TransportError,
    Unauthorized,
)
from agentsandbox.client.retry import RetryPolicy
from agentsandbox.client.sync import SandboxdClient
from agentsandbox.client.types import (
    ExecResult,
    Health,
    Lease,
    Limits,
    SandboxInfo,
    SandboxStats,
    Snapshot,
)

__all__ = [
    "RetryPolicy",
    "DEFAULT_SOCKET",
    "AsyncSandboxdClient",
    "BackendError",
    "Capacity",
    "ExecResult",
    "Health",
    "ImageNotFound",
    "InvalidPath",
    "InvalidRequest",
    "Lease",
    "LimitExceeded",
    "Limits",
    "NotFound",
    "ProtocolError",
    "SandboxInfo",
    "SandboxStats",
    "Snapshot",
    "SandboxdClient",
    "SandboxdError",
    "TransportError",
    "Unauthorized",
]
