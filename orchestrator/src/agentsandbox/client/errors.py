"""Typed errors mirroring sandboxd's stable error codes (ADR 0002)."""

from __future__ import annotations

import json


class SandboxdError(Exception):
    """Base class. `code` is stable and safe to branch on; `message` is for humans."""

    code: str = "unknown"

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.status = status

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"


class InvalidRequest(SandboxdError):
    code = "invalid_request"


class InvalidPath(SandboxdError):
    code = "invalid_path"


class Unauthorized(SandboxdError):
    code = "unauthorized"


class NotFound(SandboxdError):
    """Unknown or destroyed sandbox, or a missing file."""

    code = "not_found"


class ImageNotFound(SandboxdError):
    code = "image_not_found"


class LimitExceeded(SandboxdError):
    code = "limit_exceeded"


class Capacity(SandboxdError):
    """Host is full; the orchestrator should queue and retry later."""

    code = "capacity"


class BackendError(SandboxdError):
    code = "backend_error"


class TransportError(SandboxdError):
    """sandboxd itself couldn't be reached, or the request timed out."""

    code = "transport_error"


class ProtocolError(SandboxdError):
    """sandboxd answered with something this client doesn't understand."""

    code = "protocol_error"


_BY_CODE: dict[str, type[SandboxdError]] = {
    cls.code: cls
    for cls in (
        InvalidRequest,
        InvalidPath,
        Unauthorized,
        NotFound,
        ImageNotFound,
        LimitExceeded,
        Capacity,
        BackendError,
    )
}


def error_from_response(status: int, body: bytes) -> SandboxdError:
    """Build the typed error for a non-2xx response."""
    try:
        data = json.loads(body)
        code = str(data["code"])
        message = str(data["message"])
    except (ValueError, KeyError, TypeError):
        text = body.decode("utf-8", "replace")[:500]
        return ProtocolError(f"HTTP {status} without a JSON error body: {text}", status=status)
    cls = _BY_CODE.get(code)
    if cls is None:
        err = SandboxdError(message, status=status)
        err.code = code
        return err
    return cls(message, status=status)
