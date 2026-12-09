"""Typed request and response values for the sandboxd API (SPEC §6.1)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, cast

from agentsandbox.client.errors import ProtocolError

KilledReason = Literal["timeout", "oom"]


@dataclass(frozen=True)
class Limits:
    """Resource limits for a new sandbox. `None` fields take the daemon's defaults."""

    cpus: float | None = None
    mem_mb: int | None = None
    pids: int | None = None
    disk_mb: int | None = None

    def to_json(self) -> dict[str, float | int]:
        out: dict[str, float | int] = {}
        if self.cpus is not None:
            out["cpus"] = self.cpus
        if self.mem_mb is not None:
            out["mem_mb"] = self.mem_mb
        if self.pids is not None:
            out["pids"] = self.pids
        if self.disk_mb is not None:
            out["disk_mb"] = self.disk_mb
        return out


@dataclass(frozen=True)
class SandboxInfo:
    id: str
    source: str
    start_ms: int
    runtime: str

    @classmethod
    def from_json(cls, data: object) -> SandboxInfo:
        d = _obj(data)
        return cls(
            id=_str(d, "id"),
            source=_str(d, "source"),
            start_ms=_int(d, "start_ms"),
            runtime=_str(d, "runtime"),
        )


@dataclass(frozen=True)
class ExecResult:
    exit_code: int | None
    stdout: str
    stderr: str
    truncated: bool
    duration_ms: int
    killed: KilledReason | None

    @property
    def ok(self) -> bool:
        """True when the command exited 0 and wasn't killed."""
        return self.exit_code == 0 and self.killed is None

    @classmethod
    def from_json(cls, data: object) -> ExecResult:
        d = _obj(data)
        exit_code = d.get("exit_code")
        if exit_code is not None and not _is_int(exit_code):
            raise ProtocolError(f"exit_code must be an int or null, got {exit_code!r}")
        killed = d.get("killed")
        if killed not in (None, "timeout", "oom"):
            raise ProtocolError(f"unknown killed reason {killed!r}")
        return cls(
            exit_code=cast(int | None, exit_code),
            stdout=_str(d, "stdout"),
            stderr=_str(d, "stderr"),
            truncated=_bool(d, "truncated"),
            duration_ms=_int(d, "duration_ms"),
            killed=cast(KilledReason | None, killed),
        )


@dataclass(frozen=True)
class Snapshot:
    """A stored workspace snapshot. The id is the sha256 of its tar: the same files give
    the same id. `size_bytes` is the stored (compressed) size."""

    snapshot_id: str
    size_bytes: int
    tar_bytes: int

    @classmethod
    def from_json(cls, data: object) -> Snapshot:
        d = _obj(data)
        return cls(
            snapshot_id=_str(d, "snapshot_id"),
            size_bytes=_int(d, "size_bytes"),
            tar_bytes=_int(d, "tar_bytes"),
        )


@dataclass(frozen=True)
class Lease:
    """A renewed lease: the sandbox lives until `expires_at` (unix seconds) unless renewed."""

    id: str
    ttl_s: int
    expires_at: int

    @classmethod
    def from_json(cls, data: object) -> Lease:
        d = _obj(data)
        return cls(id=_str(d, "id"), ttl_s=_int(d, "ttl_s"), expires_at=_int(d, "expires_at"))


@dataclass(frozen=True)
class SandboxStats:
    """Live table and host capacity (`/health` `sandboxes`)."""

    live: int
    used: int
    mem_mb_reserved: int
    capacity_sandboxes: int
    capacity_mem_mb: int

    @classmethod
    def from_json(cls, data: object) -> SandboxStats:
        d = _obj(data)
        return cls(
            live=_int(d, "live"),
            used=_int(d, "used"),
            mem_mb_reserved=_int(d, "mem_mb_reserved"),
            capacity_sandboxes=_int(d, "capacity_sandboxes"),
            capacity_mem_mb=_int(d, "capacity_mem_mb"),
        )


@dataclass(frozen=True)
class Health:
    status: str
    version: str
    runtime: str
    isolated: bool
    docker: str
    # False when Docker doesn't have the configured runtime (e.g. gVisor not installed):
    # every create would then fail with backend_error.
    runtime_available: bool
    # From M3. None when talking to an older daemon.
    instance: str | None = None
    reconciled: bool | None = None
    sandboxes: SandboxStats | None = None
    reaped_lease: int | None = None
    reaped_orphan: int | None = None

    @classmethod
    def from_json(cls, data: object) -> Health:
        d = _obj(data)
        reaped = _obj(d["reaped"]) if "reaped" in d else None
        return cls(
            status=_str(d, "status"),
            version=_str(d, "version"),
            runtime=_str(d, "runtime"),
            isolated=_bool(d, "isolated"),
            docker=_str(d, "docker"),
            runtime_available=_bool(d, "runtime_available"),
            instance=_str(d, "instance") if "instance" in d else None,
            reconciled=_bool(d, "reconciled") if "reconciled" in d else None,
            sandboxes=SandboxStats.from_json(d["sandboxes"]) if "sandboxes" in d else None,
            reaped_lease=_int(reaped, "lease") if reaped is not None else None,
            reaped_orphan=_int(reaped, "orphan") if reaped is not None else None,
        )


def _obj(data: object) -> Mapping[str, Any]:
    if not isinstance(data, dict):
        raise ProtocolError(f"expected a JSON object, got {type(data).__name__}")
    return cast(Mapping[str, Any], data)


def _is_int(v: object) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _str(d: Mapping[str, Any], key: str) -> str:
    v = d.get(key)
    if not isinstance(v, str):
        raise ProtocolError(f"field {key!r} must be a string, got {v!r}")
    return v


def _int(d: Mapping[str, Any], key: str) -> int:
    v = d.get(key)
    if not _is_int(v):
        raise ProtocolError(f"field {key!r} must be an int, got {v!r}")
    return cast(int, v)


def _bool(d: Mapping[str, Any], key: str) -> bool:
    v = d.get(key)
    if not isinstance(v, bool):
        raise ProtocolError(f"field {key!r} must be a bool, got {v!r}")
    return v
