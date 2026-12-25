"""Build the image a `fix` run works in (ADR 0015).

The install command is a stranger's code with a network, so it runs only under gVisor, as
uid 1000, on a network whose one way out is `proxy.py`, and writes to two size-limited
volumes. The image is then made by copying files: our base, the virtual environment from
the volume, and the repo's tracked files from the host. No repo code runs in that step.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import tarfile
import tempfile
import threading
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from agentsandbox.fix import FixError
from agentsandbox.fix.config import PYTHONS, Config

LABEL = "asbx.fix"  # every build container, volume and network carries it, with the run id
RUNTIME = "runsc"  # not a setting: without gVisor there is no build (ADR 0015)
REPO_DIR = "/testbed.orig"
TRACKED = "/testbed.files"
VENV = "/opt/deps/venv"
# The sandbox's and the build's PATH: the installed environment first.
PATH = f"{VENV}/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
_HERE = Path(__file__).parent
_HARDEN = ("--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--read-only")


@dataclass(frozen=True)
class BuildLimits:
    timeout_s: float = 900
    memory: str = "4g"
    pids: int = 512
    cpus: int = 2
    disk_mb: int = 2048  # each of the two volumes, and the packages copied out
    tmp: str = "1g"  # pip builds here; counts against `memory`


def _docker(*args: str, stdin: bytes | None = None, timeout_s: float = 300) -> str:
    try:
        r = subprocess.run(  # noqa: S603
            ["docker", *args],  # noqa: S607
            input=stdin,
            capture_output=True,
            check=False,
            timeout=timeout_s,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise FixError(f"docker {args[0]} failed: {type(e).__name__}") from e
    if r.returncode != 0:
        err = r.stderr.decode(errors="replace").strip()[-800:]
        raise FixError(f"docker {args[0]} failed: {err}")
    return r.stdout.decode(errors="replace").strip()


def require_gvisor() -> None:
    if RUNTIME not in json.loads(_docker("info", "--format", "{{json .Runtimes}}")):
        raise FixError("installing a repo's dependencies needs gVisor (runsc); Docker has none")


def base_image(python: str) -> str:
    """Our tools on the pinned Python, built once. Only our own commands run here."""
    pinned = f"python:{python}-slim@{PYTHONS[python]}"
    dockerfile = (_HERE / "Dockerfile.base").read_bytes()
    tag = f"agentsandbox/fix-base:{python}-{_hash(pinned.encode(), dockerfile)}"
    if not _exists(tag):
        _docker(
            *("build", "-q", "--build-arg", f"PYTHON={pinned}", "-t", tag, "-"),
            stdin=dockerfile,
            timeout_s=900,
        )
    return tag


def image_tag(source: str, config: Config) -> str:
    """`source`: the repo and commit the files came from."""
    base = f"{PYTHONS[config.python]}\0{(_HERE / 'Dockerfile.base').read_text()}"
    return "agentsandbox/fix:" + _hash(source.encode(), base.encode(), config.install.encode())


def build_image(
    run_id: str,
    source: str,
    repo: Path,
    tracked: Sequence[str],
    config: Config,
    limits: BuildLimits | None = None,
) -> str:
    """Install the repo's dependencies and return the image's tag. Reused if already built.
    `repo`: a checkout on the host; only the `tracked` paths are read."""
    limits = limits or BuildLimits()
    require_gvisor()
    cleanup(run_id)  # what a killed build left
    tag = image_tag(source, config)
    if _exists(tag):
        return tag
    base = base_image(config.python)
    with tempfile.TemporaryDirectory(prefix="asbx-fix-") as tmp:
        ctx = Path(tmp)
        _tar_repo(repo, tracked, ctx / "repo.tar")
        # Never the same names twice: Docker keys volume quotas by path, and a volume made
        # again under a removed one's name gets no limit at all.
        name = f"asbx-fix-{run_id}-{uuid.uuid4().hex[:8]}"
        try:
            _install(run_id, name, base, ctx / "repo.tar", config, limits)
            _export(run_id, name, base, ctx / "deps.tar", limits.disk_mb << 20)
        finally:
            cleanup(run_id)
        (ctx / "files").write_bytes(b"".join(p.encode() + b"\0" for p in tracked))
        (ctx / "Dockerfile").write_text(
            f"FROM {base}\n"
            f"ADD deps.tar /opt/deps/\n"
            f"ADD repo.tar {REPO_DIR}/\n"
            f"COPY files {TRACKED}\n"
        )
        _docker("build", "-q", "--network", "none", "-t", tag, str(ctx), timeout_s=900)
    return tag


def cleanup(run_id: str) -> None:
    """Remove every build container, volume and network of the run. Safe to repeat."""
    mine = ("--filter", f"label={LABEL}={run_id}")
    for listing, remove in (
        (("ps", "-aq"), ("rm", "-f", "-v")),
        (("volume", "ls", "-q"), ("volume", "rm", "-f")),
        (("network", "ls", "-q"), ("network", "rm")),
    ):
        if found := _docker(*listing, *mine).split():
            _docker(*remove, *found)


def _exists(image: str) -> bool:
    try:
        _docker("image", "inspect", image)
    except FixError:
        return False
    return True


def _hash(*parts: bytes) -> str:
    return hashlib.sha256(b"\0".join(parts)).hexdigest()[:16]


def _tar_repo(repo: Path, tracked: Sequence[str], out: Path) -> None:
    """The tracked files, owned by the sandbox user. Links stay links: nothing outside the
    checkout is read."""

    def own(info: tarfile.TarInfo) -> tarfile.TarInfo:
        info.uid = info.gid = 1000
        info.uname = info.gname = ""
        return info

    with tarfile.open(out, "w") as tar:
        for path in tracked:
            tar.add(repo / path, arcname=path, recursive=False, filter=own)


def _env(values: Mapping[str, str]) -> list[str]:
    return [a for k, v in values.items() for a in ("-e", f"{k}={v}")]


def _install(
    run_id: str, name: str, base: str, repo_tar: Path, config: Config, limits: BuildLimits
) -> None:
    label = ("--label", f"{LABEL}={run_id}")
    net, proxy, installer = f"{name}-net", f"{name}-proxy", f"{name}-install"
    deps, work = f"{name}-deps", f"{name}-work"
    for volume in (deps, work):
        _docker("volume", "create", *label, "--opt", f"size={limits.disk_mb}m", volume)
    mounts = ("-v", f"{deps}:/opt/deps", "-v", f"{work}:/workspace")
    offline = ("run", "--rm", "--runtime", RUNTIME, "--network", "none", *label, *mounts)
    _docker(
        *offline[:1], "-i", *offline[1:], base, "tar", "-xf", "-", "-C", "/workspace",
        stdin=repo_tar.read_bytes(),
    )  # fmt: skip
    _docker(*offline, base, "chown", "-R", "1000:1000", "/opt/deps", "/workspace")

    # No route anywhere, not even to the Docker host ("isolated" gateway).
    _docker(
        "network", "create", "--internal", *label,
        "-o", "com.docker.network.bridge.gateway_mode_ipv4=isolated", net,
    )  # fmt: skip
    # Our code only, so runc: Docker's DNS didn't work for it under gVisor.
    _docker(
        "create", "--name", proxy, "--runtime", "runc", *label, *_HARDEN,
        "--user", "1000:1000", "--memory", "256m", "--pids-limit", "128",
        "--log-opt", "max-size=1m", base, "python", "-c", (_HERE / "proxy.py").read_text(),
    )  # fmt: skip
    _docker("network", "connect", net, proxy)
    _docker("start", proxy)
    for _ in range(100):
        if "ready" in _docker("logs", proxy):
            break
        time.sleep(0.1)
    else:
        raise FixError("the build's proxy didn't start")
    address = _docker(
        "inspect", proxy, "-f", f'{{{{(index .NetworkSettings.Networks "{net}").IPAddress}}}}'
    )

    url = f"http://{address}:3128"
    # Every proxy variable is set, so none comes from the Docker client's own settings.
    env = {
        "PATH": PATH,
        "HOME": "/tmp",  # noqa: S108
        "HTTPS_PROXY": url,
        "https_proxy": url,
        "HTTP_PROXY": "",
        "http_proxy": "",
        "NO_PROXY": "",
        "no_proxy": "",
        "FTP_PROXY": "",
        "ALL_PROXY": "",
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "PIP_NO_CACHE_DIR": "1",
        "SETUPTOOLS_SCM_PRETEND_VERSION": "0.0.0",  # there is no git history to read
    }
    _docker(
        "run", "-d", "--name", installer, "--runtime", RUNTIME, "--network", net, *label,
        *_HARDEN, "--user", "1000:1000", "--memory", limits.memory,
        "--memory-swap", limits.memory, "--pids-limit", str(limits.pids),
        "--cpus", str(limits.cpus), "--tmpfs", f"/tmp:size={limits.tmp},exec",  # noqa: S108
        "--log-opt", "max-size=5m", *mounts, "-w", "/workspace", *_env(env), base,
        # The limit holds even if this process is killed.
        "timeout", "-k", "10", str(int(limits.timeout_s)),
        "sh", "-c", 'python -m venv --system-site-packages "$1" && exec sh -c "$2"',
        "sh", VENV, config.install,
    )  # fmt: skip
    slow = f"the install took longer than {limits.timeout_s:.0f} s"
    code = _docker("wait", installer, timeout_s=limits.timeout_s + 60)
    if code == "124":
        raise FixError(slow)
    if code != "0":
        raise FixError(f"the install command failed (exit {code}):\n{_log_tail(installer)}")


def _log_tail(container: str) -> str:
    r = subprocess.run(  # noqa: S603
        ["docker", "logs", "--tail", "40", container],  # noqa: S607
        capture_output=True,
        check=False,
    )
    return (r.stdout + r.stderr).decode(errors="replace")[-4000:]


def _export(run_id: str, name: str, base: str, out: Path, max_bytes: int) -> None:
    """The packages as a tar file on the host. Counted as it arrives: a sparse file takes no
    room on the volume, but tar writes out every one of its zeros."""
    argv = ["docker", "run", "--rm", "--runtime", RUNTIME, "--network", "none"]
    argv += ["--label", f"{LABEL}={run_id}", "-v", f"{name}-deps:/opt/deps:ro", base]
    argv += ["tar", "-C", "/opt/deps", "-cf", "-", "."]
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)  # noqa: S603
    timer = threading.Timer(600, proc.kill)
    timer.start()
    try:
        assert proc.stdout is not None
        with out.open("wb") as f:
            size = 0
            while chunk := proc.stdout.read(1 << 20):
                size += len(chunk)
                if size > max_bytes:
                    raise FixError(f"the installed packages are over {max_bytes >> 20} MB")
                f.write(chunk)
        if proc.wait() != 0:
            raise FixError("copying the installed packages failed")
    finally:
        timer.cancel()
        proc.kill()
        proc.wait()
