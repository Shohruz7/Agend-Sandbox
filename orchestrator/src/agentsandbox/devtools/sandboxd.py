"""Start a private sandboxd on a unix socket in a temp dir, and stop it again.

Used by Docker-backed tests, `make e2e` and `make dev`. Each daemon gets its own instance
name, so its startup reconciliation only ever touches its own sandboxes (ADR 0011).

The daemon gets a filtered environment: what it needs to reach Docker, plus `ASBX_*`
settings. Model API keys in the caller's environment never reach it.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from agentsandbox.client import SandboxdClient, TransportError

REPO_ROOT = Path(__file__).resolve().parents[4]
DEFAULT_BINARY = REPO_ROOT / "target" / "debug" / "sandboxd"
_PASS_ENV = ("PATH", "HOME", "USER", "LANG", "TMPDIR", "DOCKER_HOST", "DOCKER_CONFIG")


class SandboxdUnavailable(RuntimeError):
    """The binary isn't built or Docker isn't reachable; tests skip (or fail in CI)."""


@dataclass(frozen=True)
class Spawned:
    socket: str
    instance: str
    runtime: str


def default_runtime() -> str:
    """The runtime `make` selected (RUNTIME=runc|runsc); sandboxd's own default is runsc."""
    return os.environ.get("ASBX_TEST_RUNTIME", "runsc")


def docker_ok() -> bool:
    try:
        r = subprocess.run(["docker", "info"], capture_output=True, check=False, timeout=30)  # noqa: S607
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


def image_present(image: str) -> bool:
    r = subprocess.run(  # noqa: S603
        ["docker", "image", "inspect", image],  # noqa: S607
        capture_output=True,
        check=False,
    )
    return r.returncode == 0


def leftovers(instance: str) -> list[str]:
    """Containers and volumes of `instance` still present (should be none after a run)."""
    found: list[str] = []
    for kind in (["ps", "-aq"], ["volume", "ls", "-q"]):
        r = subprocess.run(  # noqa: S603
            ["docker", *kind, "--filter", f"label=asbx.instance={instance}"],  # noqa: S607
            capture_output=True,
            text=True,
            check=True,
        )
        found += r.stdout.split()
    return found


def _env(extra: Mapping[str, str]) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k in _PASS_ENV or k.startswith("ASBX_")}
    env.update(extra)
    return env


class SandboxdProcess:
    """A private sandboxd that can be killed and started again under the same instance,
    socket and snapshot directory, as after a crash and a restart (M5 crash tests)."""

    def __init__(
        self,
        *,
        binary: Path | None = None,
        runtime: str | None = None,
        extra_env: Mapping[str, str] | None = None,
        start_timeout_s: float = 30.0,
    ) -> None:
        self.binary = binary or DEFAULT_BINARY
        if not self.binary.exists():
            raise SandboxdUnavailable(f"{self.binary} not built (run `cargo build -p sandboxd`)")
        if not docker_ok():
            raise SandboxdUnavailable("Docker is unavailable")
        self.runtime = runtime or default_runtime()
        self.instance = f"py-{uuid.uuid4().hex[:12]}"
        # Short path: unix socket paths are limited to ~104 bytes on macOS.
        self.tmp = tempfile.mkdtemp(prefix="asbx-", dir="/tmp")  # noqa: S108
        self.socket = os.path.join(self.tmp, "sd.sock")
        self.snapshot_dir = Path(self.tmp) / "snapshots"
        self.start_timeout_s = start_timeout_s
        self.env = _env(
            {
                "ASBX_LISTEN": f"unix://{self.socket}",
                "ASBX_LOG": os.environ.get("ASBX_LOG", "warn"),
                "ASBX_RUNTIME": self.runtime,
                "ASBX_INSTANCE": self.instance,
                "ASBX_SNAPSHOT_DIR": str(self.snapshot_dir),
                **(extra_env or {}),
            }
        )
        self.proc: subprocess.Popen[bytes] | None = None

    @property
    def spawned(self) -> Spawned:
        return Spawned(self.socket, self.instance, self.runtime)

    def start(self) -> None:
        """Start the daemon and wait until it answers (its startup reconciliation has run)."""
        if self.proc is not None and self.proc.poll() is None:
            raise RuntimeError("sandboxd is already running")
        self.proc = subprocess.Popen([str(self.binary)], env=self.env)  # noqa: S603
        deadline = time.monotonic() + self.start_timeout_s
        while True:
            try:
                with SandboxdClient(self.socket, timeout=2) as c:
                    c.health()
                return
            except TransportError as e:
                if self.proc.poll() is not None:
                    raise SandboxdUnavailable(f"sandboxd exited with {self.proc.returncode}") from e
                if time.monotonic() > deadline:
                    raise SandboxdUnavailable("sandboxd did not answer in time") from e
                time.sleep(0.05)

    def kill(self) -> None:
        """SIGKILL: no graceful shutdown, so its sandboxes are left for the next start."""
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait()

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()

    def cleanup(self) -> None:
        self.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)


@contextmanager
def spawn_sandboxd(
    *,
    binary: Path | None = None,
    runtime: str | None = None,
    extra_env: Mapping[str, str] | None = None,
    start_timeout_s: float = 30.0,
) -> Iterator[Spawned]:
    """Run sandboxd until the block exits. Raises `SandboxdUnavailable` if it can't run."""
    daemon = SandboxdProcess(
        binary=binary, runtime=runtime, extra_env=extra_env, start_timeout_s=start_timeout_s
    )
    try:
        daemon.start()
        yield daemon.spawned
    finally:
        daemon.cleanup()
