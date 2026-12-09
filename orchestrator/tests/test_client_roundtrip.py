"""Round trip: Python client → a real sandboxd process → real Docker.

Starts `target/debug/sandboxd` on a private unix socket. Skips if the binary or Docker is
missing, unless ASBX_REQUIRE_DOCKER=1 (CI), where that's a failure.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import tempfile
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from agentsandbox.client import (
    AsyncSandboxdClient,
    InvalidPath,
    Limits,
    NotFound,
    SandboxdClient,
    TransportError,
)

pytestmark = pytest.mark.docker

REPO = Path(__file__).resolve().parents[2]
BINARY = REPO / "target" / "debug" / "sandboxd"
IMAGE = os.environ.get("ASBX_TEST_IMAGE", "python:3.12-slim")
FAKE_KEY = "sk-asbx-test-must-never-reach-a-sandbox"
# Runtime under test (`make test RUNTIME=...`); passed to sandboxd explicitly, since its own
# default is runsc.
RUNTIME = os.environ.get("ASBX_TEST_RUNTIME", "runc")


def _skip_or_fail(reason: str) -> None:
    if os.environ.get("ASBX_REQUIRE_DOCKER") == "1":
        pytest.fail(f"ASBX_REQUIRE_DOCKER=1 but {reason}")
    pytest.skip(reason)


def _docker_ok() -> bool:
    if shutil.which("docker") is None:
        return False
    return subprocess.run(["docker", "info"], capture_output=True, check=False).returncode == 0


def _docker_runtimes() -> str:
    out = subprocess.run(
        ["docker", "info", "--format", "{{json .Runtimes}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    return out.stdout


def _leftover(label: str) -> list[str]:
    out = subprocess.run(
        [
            "docker",
            "ps",
            "-aq",
            "--filter",
            "label=asbx.managed=true",
            "--filter",
            f"label=asbx.user.test={label}",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.split()


def _instance_leftover(instance: str) -> list[str]:
    out = subprocess.run(
        [
            "docker",
            "ps",
            "-aq",
            "--filter",
            "label=asbx.managed=true",
            "--filter",
            f"label=asbx.instance={instance}",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.split()


def _require_binary_and_docker() -> None:
    if not BINARY.exists():
        _skip_or_fail(f"{BINARY} not built (run `cargo build -p sandboxd`)")
    if not _docker_ok():
        _skip_or_fail("Docker is unavailable")


def _spawn(sock: str, instance: str) -> subprocess.Popen[bytes]:
    env = {
        **os.environ,
        "ASBX_LISTEN": f"unix://{sock}",
        "ASBX_FAKE_API_KEY": FAKE_KEY,
        "ASBX_LOG": "warn",
        "ASBX_RUNTIME": RUNTIME,
        "ASBX_INSTANCE": instance,
        "ASBX_REAPER_INTERVAL_MS": "200",
        # Next to the socket, so the test's temp dir cleanup takes it.
        "ASBX_SNAPSHOT_DIR": os.path.join(os.path.dirname(sock), "snapshots"),
    }
    return subprocess.Popen([str(BINARY)], env=env)


def _start(sock: str, instance: str) -> subprocess.Popen[bytes]:
    """Start sandboxd on `sock` and wait until it answers. Every test daemon gets its own
    instance: startup reconciliation destroys every sandbox of its instance (ADR 0011)."""
    proc = _spawn(sock, instance)
    deadline = time.monotonic() + 15
    while True:
        try:
            with SandboxdClient(sock, timeout=2) as c:
                c.health()
            return proc
        except TransportError:
            if proc.poll() is not None or time.monotonic() > deadline:
                proc.kill()
                pytest.fail("sandboxd did not start")
            time.sleep(0.05)


@pytest.fixture(scope="module")
def socket_path() -> Iterator[str]:
    _require_binary_and_docker()
    # Short path: unix socket paths are limited to ~104 bytes on macOS.
    tmp = tempfile.mkdtemp(prefix="asbx-", dir="/tmp")  # noqa: S108 - short socket path
    sock = os.path.join(tmp, "sd.sock")
    proc = _start(sock, f"py-{uuid.uuid4().hex[:12]}")
    try:
        yield sock
    finally:
        proc.terminate()
        proc.wait(timeout=20)
        shutil.rmtree(tmp, ignore_errors=True)


def test_sync_round_trip(socket_path: str) -> None:
    label = uuid.uuid4().hex
    with SandboxdClient(socket_path) as c:
        health = c.health()
        assert health.status == "ok" and health.runtime == RUNTIME
        assert health.isolated == (RUNTIME == "runsc")
        assert health.runtime_available

        info = c.create(
            IMAGE, limits=Limits(mem_mb=256), labels={"test": label}, idempotency_key=f"rt-{label}"
        )
        again = c.create(
            IMAGE, limits=Limits(mem_mb=256), labels={"test": label}, idempotency_key=f"rt-{label}"
        )
        try:
            assert again.id == info.id and info.source == "cold"

            r = c.exec(info.id, ["echo", "hello"], timeout_s=10)
            assert r.ok and r.stdout == "hello\n"

            c.write_file(info.id, "pkg/mod.py", "print('from file')\n")
            assert c.read_file(info.id, "pkg/mod.py") == b"print('from file')\n"
            r = c.exec(info.id, ["python3", "mod.py"], cwd="pkg", timeout_s=10)
            assert r.stdout == "from file\n"

            # The daemon's own environment (where keys would live) never reaches the sandbox.
            env = c.exec(info.id, ["env"], timeout_s=10).stdout
            assert FAKE_KEY not in env and "ASBX_FAKE_API_KEY" not in env

            r = c.exec(info.id, ["sleep", "30"], timeout_s=1)
            assert r.killed == "timeout"

            with pytest.raises(InvalidPath):
                c.read_file(info.id, "../etc/passwd")

            c.destroy(info.id)
            c.destroy(info.id)  # idempotent
            with pytest.raises(NotFound):
                c.exec(info.id, ["true"])
        finally:
            c.destroy(info.id)  # never leak, even when an assertion fails
    assert _leftover(label) == []


def test_async_round_trip(socket_path: str) -> None:
    label = uuid.uuid4().hex

    async def run() -> None:
        async with AsyncSandboxdClient(socket_path) as c:
            async with c.sandbox(IMAGE, labels={"test": label}) as sb:
                results = await asyncio.gather(
                    *(c.exec(sb.id, ["sh", "-c", f"echo {i}"], timeout_s=10) for i in range(4))
                )
                assert sorted(r.stdout for r in results) == ["0\n", "1\n", "2\n", "3\n"]
                await c.write_file(sb.id, "x.bin", bytes(range(256)))
                assert await c.read_file(sb.id, "x.bin") == bytes(range(256))

    asyncio.run(run())
    assert _leftover(label) == []


def test_snapshot_restore_round_trip(socket_path: str) -> None:
    label = uuid.uuid4().hex
    with SandboxdClient(socket_path) as c:
        with c.sandbox(IMAGE, labels={"test": label}) as a:
            c.write_file(a.id, "src/app.py", "print('restored')\n")
            snap = c.snapshot(a.id)
            assert len(snap.snapshot_id) == 64
            assert snap.tar_bytes > 0 and snap.size_bytes > 0
            assert c.snapshot(a.id).snapshot_id == snap.snapshot_id, "content-addressed"
        with c.sandbox(IMAGE, labels={"test": label}, from_snapshot=snap.snapshot_id) as b:
            r = c.exec(b.id, ["python3", "src/app.py"], timeout_s=20)
            assert r.stdout == "restored\n", r
        c.delete_snapshot(snap.snapshot_id)
        c.delete_snapshot(snap.snapshot_id)  # idempotent
        with pytest.raises(NotFound):
            c.create(IMAGE, labels={"test": label}, from_snapshot=snap.snapshot_id)
    assert _leftover(label) == []


def test_heartbeat_keeps_a_sandbox_and_an_unrenewed_one_is_reaped(socket_path: str) -> None:
    label = uuid.uuid4().hex
    with SandboxdClient(socket_path) as c:
        with c.sandbox(IMAGE, ttl_s=2, labels={"test": label}) as sb:
            time.sleep(5)  # 2.5 TTLs
            assert c.exec(sb.id, ["true"], timeout_s=10).ok

        info = c.create(IMAGE, ttl_s=2, labels={"test": label})
        t0 = time.monotonic()
        while _leftover(label):
            assert time.monotonic() - t0 < 2 + 0.2 + 3, "unrenewed sandbox was not reaped"
            time.sleep(0.1)
        assert time.monotonic() - t0 >= 1.5
        with pytest.raises(NotFound):
            c.exec(info.id, ["true"])
        with pytest.raises(NotFound):
            c.lease(info.id)
        h = c.health()
        assert h.reaped_lease is not None and h.reaped_lease >= 1
    assert _leftover(label) == []


def test_sigkill_then_restart_reconciles_the_instance(socket_path: str) -> None:
    """sandboxd killed with SIGKILL leaves its sandboxes; the next start removes them, and
    leaves another instance's alone."""
    instance = f"py-{uuid.uuid4().hex[:12]}"
    tmp = tempfile.mkdtemp(prefix="asbx-", dir="/tmp")  # noqa: S108 - short socket path
    sock = os.path.join(tmp, "sd.sock")
    proc = _start(sock, instance)
    with SandboxdClient(socket_path) as other:
        bystander = other.create(IMAGE, ttl_s=600)  # the module daemon: another instance
    try:
        with SandboxdClient(sock) as c:
            for _ in range(2):
                c.create(IMAGE, ttl_s=600)

        # A second daemon of the same instance refuses to start (it would reconcile away
        # the first one's sandboxes), and leaves the running one's socket alone.
        second = _spawn(os.path.join(tmp, "second.sock"), instance)
        assert second.wait(timeout=15) != 0
        assert len(_instance_leftover(instance)) == 2
        with SandboxdClient(sock) as c:
            assert c.health().instance == instance

        proc.kill()  # SIGKILL: no graceful drain
        proc.wait(timeout=10)
        assert len(_instance_leftover(instance)) == 2, "SIGKILL should leave them behind"

        proc = _start(sock, instance)
        assert _instance_leftover(instance) == []
        with SandboxdClient(sock) as c:
            h = c.health()
        assert h.reconciled is True and h.reaped_orphan == 2 and h.instance == instance
        with SandboxdClient(socket_path) as other:
            assert other.exec(bystander.id, ["true"], timeout_s=10).ok, "another instance's"
    finally:
        with SandboxdClient(socket_path) as other:
            other.destroy(bystander.id)
        proc.kill()
        proc.wait(timeout=10)
        shutil.rmtree(tmp, ignore_errors=True)
        for cid in _instance_leftover(instance):
            subprocess.run(["docker", "rm", "-f", cid], capture_output=True, check=False)
    assert _instance_leftover(instance) == []


def test_sigterm_destroys_live_sandboxes() -> None:
    """A graceful shutdown leaves nothing for reconciliation."""
    _require_binary_and_docker()
    instance = f"py-{uuid.uuid4().hex[:12]}"
    tmp = tempfile.mkdtemp(prefix="asbx-", dir="/tmp")  # noqa: S108 - short socket path
    sock = os.path.join(tmp, "sd.sock")
    proc = _start(sock, instance)
    try:
        with SandboxdClient(sock) as c:
            c.create(IMAGE, ttl_s=600)
        proc.terminate()
        assert proc.wait(timeout=20) == 0
        assert _instance_leftover(instance) == []
    finally:
        proc.kill()
        shutil.rmtree(tmp, ignore_errors=True)
        for cid in _instance_leftover(instance):
            subprocess.run(["docker", "rm", "-f", cid], capture_output=True, check=False)


def test_refuses_to_start_on_a_runtime_docker_lacks() -> None:
    """No silent fallback (ADR 0001): without gVisor installed, the default runtime fails fast."""
    if not BINARY.exists():
        _skip_or_fail(f"{BINARY} not built (run `cargo build -p sandboxd`)")
    if not _docker_ok():
        _skip_or_fail("Docker is unavailable")
    if '"runsc"' in _docker_runtimes():
        pytest.skip("runsc is registered here; the refusal path needs a Docker without it")
    tmp = tempfile.mkdtemp(prefix="asbx-", dir="/tmp")  # noqa: S108 - short socket path
    try:
        env = {k: v for k, v in os.environ.items() if k != "ASBX_RUNTIME"}
        env |= {"ASBX_LISTEN": f"unix://{tmp}/sd.sock", "ASBX_LOG": "error"}
        proc = subprocess.run(
            [str(BINARY)], env=env, capture_output=True, text=True, timeout=30, check=False
        )
        assert proc.returncode != 0
        logs = proc.stdout + proc.stderr  # JSON logs go to stdout
        assert '\\"runsc\\" is not registered with Docker' in logs, logs
        assert not os.path.exists(f"{tmp}/sd.sock"), "must exit before listening"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_refuses_to_start_in_volume_mode_without_xfs_quotas() -> None:
    """No silent fallback to an uncapped workspace (ADR 0005): on a Docker without XFS project
    quotas (Docker Desktop; the Makefile picks tmpfs there), volume mode fails fast."""
    if os.environ.get("ASBX_WORKSPACE") != "tmpfs":
        pytest.skip("this Docker has XFS quotas (ASBX_WORKSPACE != tmpfs)")
    if not BINARY.exists():
        _skip_or_fail(f"{BINARY} not built (run `cargo build -p sandboxd`)")
    if not _docker_ok():
        _skip_or_fail("Docker is unavailable")
    tmp = tempfile.mkdtemp(prefix="asbx-", dir="/tmp")  # noqa: S108 - short socket path
    try:
        env = {
            **os.environ,
            "ASBX_LISTEN": f"unix://{tmp}/sd.sock",
            "ASBX_LOG": "error",
            "ASBX_RUNTIME": RUNTIME,
            "ASBX_WORKSPACE": "volume",
            "ASBX_INSTANCE": f"py-{uuid.uuid4().hex[:12]}",
        }
        proc = subprocess.run(
            [str(BINARY)], env=env, capture_output=True, text=True, timeout=30, check=False
        )
        assert proc.returncode != 0
        logs = proc.stdout + proc.stderr
        assert "prjquota" in logs and "--workspace tmpfs" in logs, logs
        assert not os.path.exists(f"{tmp}/sd.sock"), "must exit before listening"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
