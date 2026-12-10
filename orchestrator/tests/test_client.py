"""Unit tests for the sandboxd client against a mock transport (no Docker, no daemon)."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from agentsandbox.client import (
    AsyncSandboxdClient,
    BackendError,
    Capacity,
    ImageNotFound,
    InvalidPath,
    Limits,
    NotFound,
    ProtocolError,
    SandboxdClient,
    SandboxdError,
    TransportError,
    Unauthorized,
)

SB = "asbx-" + "0" * 32
CREATED = {"id": SB, "source": "cold", "start_ms": 123, "runtime": "runc"}
LEASE = {"id": SB, "ttl_s": 120, "expires_at": 1_000_120}
EXEC_OK = {
    "exit_code": 0,
    "stdout": "hi\n",
    "stderr": "",
    "truncated": False,
    "duration_ms": 5,
    "killed": None,
}

Handler = Callable[[httpx.Request], httpx.Response]


class Recorder:
    """Mock transport handler that records requests and replies from a route table."""

    def __init__(self, routes: dict[tuple[str, str], httpx.Response]) -> None:
        self.routes = routes
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        key = (request.method, request.url.path)
        if key not in self.routes:
            return httpx.Response(404, json={"code": "not_found", "message": "no route"})
        return self.routes[key]


def client(handler: Handler, **kw: str) -> SandboxdClient:
    return SandboxdClient(transport=httpx.MockTransport(handler), **kw)


def err(status: int, code: str, message: str = "m") -> httpx.Response:
    return httpx.Response(status, json={"code": code, "message": message})


def test_create_sends_body_labels_and_idempotency_key() -> None:
    rec = Recorder({("POST", "/v1/sandboxes"): httpx.Response(201, json=CREATED)})
    with client(rec) as c:
        info = c.create(
            "python:3.12-slim",
            limits=Limits(mem_mb=256, pids=64),
            ttl_s=30,
            labels={"task": "t1"},
            idempotency_key="k1",
        )
    assert info.id == SB and info.start_ms == 123 and info.runtime == "runc"
    req = rec.requests[0]
    assert req.headers["Idempotency-Key"] == "k1"
    assert json.loads(req.content) == {
        "image": "python:3.12-slim",
        "network": "none",
        "limits": {"mem_mb": 256, "pids": 64},
        "ttl_s": 30,
        "labels": {"task": "t1"},
    }


def test_create_without_optional_fields_omits_them() -> None:
    rec = Recorder({("POST", "/v1/sandboxes"): httpx.Response(201, json=CREATED)})
    with client(rec) as c:
        c.create("img")
    assert json.loads(rec.requests[0].content) == {"image": "img", "network": "none"}
    # A key is generated even when the caller doesn't pass one.
    assert rec.requests[0].headers["Idempotency-Key"].startswith("auto-")


def test_create_retries_once_with_the_same_key_after_transport_error() -> None:
    seen: list[str] = []

    def flaky(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["Idempotency-Key"])
        if len(seen) == 1:
            raise httpx.ReadTimeout("client timed out", request=request)
        return httpx.Response(201, json=CREATED)

    with client(flaky) as c:
        assert c.create("img").id == SB
    assert len(seen) == 2 and seen[0] == seen[1], "retry must reuse the key"


def test_create_gives_up_after_one_retry() -> None:
    calls = 0

    def down(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ConnectError("refused", request=request)

    with client(down) as c, pytest.raises(TransportError):
        c.create("img")
    assert calls == 2


def test_exec_always_sends_explicit_timeout() -> None:
    rec = Recorder({("POST", f"/v1/sandboxes/{SB}/exec"): httpx.Response(200, json=EXEC_OK)})
    with SandboxdClient(transport=httpx.MockTransport(rec), default_exec_timeout_s=7) as c:
        c.exec(SB, ["true"])
    assert json.loads(rec.requests[0].content)["timeout_s"] == 7
    assert rec.requests[0].extensions["timeout"]["read"] > 7


def test_sandbox_ids_are_percent_encoded() -> None:
    rec = Recorder({})
    with client(rec) as c, pytest.raises(NotFound):
        c.read_file("../../health", "x")
    assert rec.requests[0].url.raw_path.startswith(b"/v1/sandboxes/..%2F..%2Fhealth/files")


def test_exec_round_trip_and_http_timeout_exceeds_exec_timeout() -> None:
    rec = Recorder({("POST", f"/v1/sandboxes/{SB}/exec"): httpx.Response(200, json=EXEC_OK)})
    with client(rec) as c:
        r = c.exec(SB, ["echo", "hi"], cwd="src", env={"A": "1"}, timeout_s=100, stdin="x")
    assert r.ok and r.stdout == "hi\n" and r.killed is None
    body = json.loads(rec.requests[0].content)
    assert body == {
        "cmd": ["echo", "hi"],
        "cwd": "src",
        "env": {"A": "1"},
        "timeout_s": 100,
        "stdin": "x",
    }
    timeouts = rec.requests[0].extensions["timeout"]
    assert timeouts["read"] > 100, "HTTP must outlive the command's own timeout"


def test_exec_killed_results_are_typed() -> None:
    killed = {**EXEC_OK, "exit_code": None, "killed": "timeout"}
    rec = Recorder({("POST", f"/v1/sandboxes/{SB}/exec"): httpx.Response(200, json=killed)})
    with client(rec) as c:
        r = c.exec(SB, ["sleep", "60"], timeout_s=1)
    assert r.killed == "timeout" and r.exit_code is None and not r.ok


def test_exec_rejects_empty_cmd_locally() -> None:
    with client(Recorder({})) as c, pytest.raises(ValueError):
        c.exec(SB, [])


def test_files_use_query_param_and_raw_bytes() -> None:
    rec = Recorder(
        {
            ("PUT", f"/v1/sandboxes/{SB}/files"): httpx.Response(204),
            ("GET", f"/v1/sandboxes/{SB}/files"): httpx.Response(200, content=b"\x00\xffdata"),
        }
    )
    with client(rec) as c:
        c.write_file(SB, "dir/a b.txt", b"\x00\xffdata")
        assert c.read_file(SB, "dir/a b.txt") == b"\x00\xffdata"
    put = rec.requests[0]
    assert put.url.params["path"] == "dir/a b.txt"
    assert put.content == b"\x00\xffdata"


@pytest.mark.parametrize(
    ("status", "code", "exc"),
    [
        (404, "not_found", NotFound),
        (404, "image_not_found", ImageNotFound),
        (400, "invalid_path", InvalidPath),
        (401, "unauthorized", Unauthorized),
        (502, "backend_error", BackendError),
    ],
)
def test_errors_map_to_typed_exceptions(status: int, code: str, exc: type[SandboxdError]) -> None:
    rec = Recorder({("GET", f"/v1/sandboxes/{SB}/files"): err(status, code, "boom")})
    with client(rec) as c, pytest.raises(exc) as info:
        c.read_file(SB, "x")
    assert info.value.code == code
    assert info.value.message == "boom"
    assert info.value.status == status


def test_unknown_error_code_keeps_code() -> None:
    rec = Recorder({("GET", "/health"): err(500, "brand_new_code")})
    with client(rec) as c, pytest.raises(SandboxdError) as info:
        c.health()
    assert info.value.code == "brand_new_code"


def test_non_json_error_is_protocol_error() -> None:
    rec = Recorder({("GET", "/health"): httpx.Response(500, content=b"<html>")})
    with client(rec) as c, pytest.raises(ProtocolError):
        c.health()


def test_malformed_success_body_is_protocol_error() -> None:
    rec = Recorder({("POST", "/v1/sandboxes"): httpx.Response(201, json={"id": 5})})
    with client(rec) as c, pytest.raises(ProtocolError):
        c.create("img")


def test_destroy_is_idempotent() -> None:
    rec = Recorder({("DELETE", f"/v1/sandboxes/{SB}"): err(404, "not_found")})
    with client(rec) as c:
        c.destroy(SB)  # no exception


def test_connection_failure_is_transport_error() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with client(refuse) as c, pytest.raises(TransportError) as info:
        c.health()
    assert info.value.code == "transport_error"


def test_sandbox_context_manager_destroys_on_error() -> None:
    rec = Recorder(
        {
            ("POST", "/v1/sandboxes"): httpx.Response(201, json=CREATED),
            ("POST", f"/v1/sandboxes/{SB}/lease"): httpx.Response(200, json=LEASE),
            ("DELETE", f"/v1/sandboxes/{SB}"): httpx.Response(204),
        }
    )
    with client(rec) as c, pytest.raises(RuntimeError), c.sandbox("img"):
        raise RuntimeError("agent step failed")
    assert [r.method for r in rec.requests] == ["POST", "POST", "DELETE"]


def test_tcp_mode_sends_bearer_token() -> None:
    health = {
        "status": "ok",
        "version": "0.1.0",
        "runtime": "runc",
        "isolated": False,
        "docker": "ok",
        "runtime_available": True,
    }
    rec = Recorder({("GET", "/health"): httpx.Response(200, json=health)})
    with client(rec, base_url="http://127.0.0.1:7070", token="secret-token-123") as c:
        h = c.health()
    assert h.isolated is False and h.runtime_available is True
    assert rec.requests[0].headers["Authorization"] == "Bearer secret-token-123"
    assert rec.requests[0].url.host == "127.0.0.1"


def test_async_client_mirrors_sync() -> None:
    rec = Recorder(
        {
            ("POST", "/v1/sandboxes"): httpx.Response(201, json=CREATED),
            ("POST", f"/v1/sandboxes/{SB}/lease"): httpx.Response(200, json=LEASE),
            ("POST", f"/v1/sandboxes/{SB}/exec"): httpx.Response(200, json=EXEC_OK),
            ("PUT", f"/v1/sandboxes/{SB}/files"): httpx.Response(204),
            ("GET", f"/v1/sandboxes/{SB}/files"): httpx.Response(200, content=b"x"),
            ("DELETE", f"/v1/sandboxes/{SB}"): httpx.Response(204),
        }
    )

    async def run() -> None:
        async with AsyncSandboxdClient(transport=httpx.MockTransport(rec)) as c:
            async with c.sandbox("img", labels={"k": "v"}) as sb:
                assert (await c.exec(sb.id, ["echo", "hi"])).ok
                await c.write_file(sb.id, "a", "x")
                assert await c.read_file(sb.id, "a") == b"x"
            with pytest.raises(InvalidPath):
                rec.routes[("GET", f"/v1/sandboxes/{SB}/files")] = err(400, "invalid_path")
                await c.read_file(SB, "../x")

    asyncio.run(run())
    assert [r.method for r in rec.requests] == [
        "POST",
        "POST",
        "POST",
        "PUT",
        "GET",
        "DELETE",
        "GET",
    ]


def test_lease_sends_ttl_and_parses_expiry() -> None:
    rec = Recorder({("POST", f"/v1/sandboxes/{SB}/lease"): httpx.Response(200, json=LEASE)})
    with client(rec) as c:
        lease = c.lease(SB, 120)
        c.lease(SB)
    assert (lease.id, lease.ttl_s, lease.expires_at) == (SB, 120, 1_000_120)
    assert [json.loads(r.content) for r in rec.requests] == [{"ttl_s": 120}, {}]


def test_lease_of_a_reaped_sandbox_is_not_found() -> None:
    rec = Recorder({("POST", f"/v1/sandboxes/{SB}/lease"): err(404, "not_found")})
    with client(rec) as c, pytest.raises(NotFound):
        c.lease(SB)


def _lease_count(rec: Recorder) -> int:
    return sum(1 for r in rec.requests if r.url.path.endswith("/lease"))


def test_sandbox_heartbeat_renews_while_the_block_runs() -> None:
    short = {"id": SB, "ttl_s": 1, "expires_at": 1}
    rec = Recorder(
        {
            ("POST", "/v1/sandboxes"): httpx.Response(201, json=CREATED),
            ("POST", f"/v1/sandboxes/{SB}/lease"): httpx.Response(200, json=short),
            ("DELETE", f"/v1/sandboxes/{SB}"): httpx.Response(204),
        }
    )
    with client(rec) as c:
        with c.sandbox("img", ttl_s=1):
            time.sleep(1.1)  # interval is ttl/3 = 0.33 s
        renewals = _lease_count(rec)
        assert renewals >= 3, renewals  # the initial lease plus at least two heartbeats
        assert rec.requests[-1].method == "DELETE"
        time.sleep(0.5)
        assert _lease_count(rec) == renewals, "heartbeat kept running after the block"
    leases = [r for r in rec.requests if r.url.path.endswith("/lease")]
    assert all(json.loads(r.content) == {"ttl_s": 1} for r in leases)
    # Renewals are bounded by the gap between them (ttl/3), not the client's 30 s timeout.
    assert leases[-1].extensions["timeout"]["read"] == pytest.approx(1 / 3)


def test_sandbox_without_heartbeat_never_renews() -> None:
    rec = Recorder(
        {
            ("POST", "/v1/sandboxes"): httpx.Response(201, json=CREATED),
            ("DELETE", f"/v1/sandboxes/{SB}"): httpx.Response(204),
        }
    )
    with client(rec) as c, c.sandbox("img", heartbeat=False):
        pass
    assert [r.method for r in rec.requests] == ["POST", "DELETE"]


def test_heartbeat_stops_when_the_lease_is_gone() -> None:
    short = httpx.Response(200, json={"id": SB, "ttl_s": 1, "expires_at": 1})
    gone = err(404, "not_found")
    answers = iter([short, gone])
    rec = Recorder(
        {
            ("POST", "/v1/sandboxes"): httpx.Response(201, json=CREATED),
            ("DELETE", f"/v1/sandboxes/{SB}"): httpx.Response(204),
        }
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/lease"):
            rec.requests.append(request)
            return next(answers, gone)
        return rec(request)

    with SandboxdClient(transport=httpx.MockTransport(handler)) as c:
        with c.sandbox("img", ttl_s=1):
            time.sleep(1.1)
        assert _lease_count(rec) == 2, "one renewal after the first, then it stopped"


def test_async_heartbeat_renews_and_stops() -> None:
    short = {"id": SB, "ttl_s": 1, "expires_at": 1}
    rec = Recorder(
        {
            ("POST", "/v1/sandboxes"): httpx.Response(201, json=CREATED),
            ("POST", f"/v1/sandboxes/{SB}/lease"): httpx.Response(200, json=short),
            ("DELETE", f"/v1/sandboxes/{SB}"): httpx.Response(204),
        }
    )

    async def run() -> int:
        async with AsyncSandboxdClient(transport=httpx.MockTransport(rec)) as c:
            async with c.sandbox("img", ttl_s=1):
                await asyncio.sleep(1.1)
            n = _lease_count(rec)
            await asyncio.sleep(0.5)
            assert _lease_count(rec) == n, "heartbeat task kept running"
            return n

    assert asyncio.run(run()) >= 3


def test_async_unexpected_heartbeat_error_still_destroys() -> None:
    short = httpx.Response(200, json={"id": SB, "ttl_s": 1, "expires_at": 1})
    leases = 0
    rec = Recorder(
        {
            ("POST", "/v1/sandboxes"): httpx.Response(201, json=CREATED),
            ("DELETE", f"/v1/sandboxes/{SB}"): httpx.Response(204),
        }
    )

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal leases
        if request.url.path.endswith("/lease"):
            leases += 1
            if leases > 1:
                raise RuntimeError("not a SandboxdError")
            return short
        return rec(request)

    async def run() -> None:
        async with AsyncSandboxdClient(transport=httpx.MockTransport(handler)) as c:
            with pytest.raises(ValueError, match="body"):
                async with c.sandbox("img", ttl_s=1):
                    await asyncio.sleep(0.6)  # the heartbeat has died by now
                    raise ValueError("body")

    asyncio.run(run())
    assert leases >= 2
    assert rec.requests[-1].method == "DELETE", "destroy must run, and the body's error win"


def test_sync_unexpected_heartbeat_error_stops_the_thread() -> None:
    short = httpx.Response(200, json={"id": SB, "ttl_s": 1, "expires_at": 1})
    leases = 0
    rec = Recorder(
        {
            ("POST", "/v1/sandboxes"): httpx.Response(201, json=CREATED),
            ("DELETE", f"/v1/sandboxes/{SB}"): httpx.Response(204),
        }
    )

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal leases
        if request.url.path.endswith("/lease"):
            leases += 1
            if leases > 1:
                raise RuntimeError("not a SandboxdError")
            return short
        return rec(request)

    with SandboxdClient(transport=httpx.MockTransport(handler)) as c:
        with c.sandbox("img", ttl_s=1):
            time.sleep(1.1)
    assert leases == 2, "stopped after the unexpected error instead of looping"
    assert rec.requests[-1].method == "DELETE"


SNAP = {"snapshot_id": "a" * 64, "size_bytes": 10, "tar_bytes": 30}


def _snapshot_routes() -> dict[tuple[str, str], httpx.Response]:
    # Fresh responses per client: one httpx.Response can't serve a sync and an async client.
    return {
        ("POST", f"/v1/sandboxes/{SB}/snapshot"): httpx.Response(201, json=SNAP),
        ("POST", "/v1/sandboxes"): httpx.Response(201, json=CREATED),
        ("DELETE", f"/v1/snapshots/{'a' * 64}"): httpx.Response(204),
    }


def test_snapshot_restore_and_delete() -> None:
    rec = Recorder(_snapshot_routes())
    with client(rec) as c:
        snap = c.snapshot(SB)
        assert (snap.snapshot_id, snap.size_bytes, snap.tar_bytes) == ("a" * 64, 10, 30)
        c.create("img", from_snapshot=snap.snapshot_id)
        c.delete_snapshot(snap.snapshot_id)
    create = next(r for r in rec.requests if r.url.path == "/v1/sandboxes")
    assert json.loads(create.content)["from_snapshot"] == "a" * 64
    assert create.extensions["timeout"]["read"] >= 600, "a restore may take minutes"
    snap_req = rec.requests[0]
    assert snap_req.extensions["timeout"]["read"] >= 600, "a snapshot may take minutes"

    async def run() -> None:
        async with AsyncSandboxdClient(
            transport=httpx.MockTransport(Recorder(_snapshot_routes()))
        ) as ac:
            assert (await ac.snapshot(SB)).snapshot_id == "a" * 64
            await ac.create("img", from_snapshot="a" * 64)
            await ac.delete_snapshot("a" * 64)

    asyncio.run(run())


def test_snapshot_store_full_is_capacity() -> None:
    rec = Recorder({("POST", f"/v1/sandboxes/{SB}/snapshot"): err(503, "capacity")})
    with client(rec) as c, pytest.raises(Capacity):
        c.snapshot(SB)


def test_create_without_from_snapshot_omits_it() -> None:
    rec = Recorder({("POST", "/v1/sandboxes"): httpx.Response(201, json=CREATED)})
    with client(rec) as c:
        c.create("img")
    assert "from_snapshot" not in json.loads(rec.requests[0].content)


def test_pool_stats_returns_the_daemon_report() -> None:
    body = {"pools": [{"key": "img|cpus=1", "ready": 2, "hits": 5}], "sandboxes": {"used": 3}}
    rec = Recorder({("GET", "/v1/pool"): httpx.Response(200, json=body)})
    with client(rec) as c:
        assert c.pool_stats() == body

    fresh = Recorder({("GET", "/v1/pool"): httpx.Response(200, json=body)})

    async def run() -> dict[str, Any]:
        async with AsyncSandboxdClient(transport=httpx.MockTransport(fresh)) as ac:
            return await ac.pool_stats()

    assert asyncio.run(run()) == body


def test_health_parses_m3_fields_and_tolerates_older_daemons() -> None:
    base = {
        "status": "ok",
        "version": "0.1.0",
        "runtime": "runsc",
        "isolated": True,
        "docker": "ok",
        "runtime_available": True,
    }
    m3 = base | {
        "instance": "default",
        "reconciled": True,
        "sandboxes": {
            "live": 2,
            "used": 3,
            "mem_mb_reserved": 2048,
            "capacity_sandboxes": 32,
            "capacity_mem_mb": 32768,
        },
        "reaped": {"lease": 4, "orphan": 1},
    }
    rec = Recorder({("GET", "/health"): httpx.Response(200, json=m3)})
    with client(rec) as c:
        h = c.health()
    assert h.instance == "default" and h.reconciled is True
    assert h.sandboxes is not None and h.sandboxes.used == 3
    assert (h.reaped_lease, h.reaped_orphan) == (4, 1)

    rec = Recorder({("GET", "/health"): httpx.Response(200, json=base)})
    with client(rec) as c:
        old = c.health()
    assert old.instance is None and old.sandboxes is None and old.reaped_lease is None
