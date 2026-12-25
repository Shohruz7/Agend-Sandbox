"""The dependency build against a real Docker with gVisor. Needs the network (PyPI)."""

from __future__ import annotations

import os
import shlex
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

from agentsandbox.client import SandboxdClient
from agentsandbox.devtools.sandboxd import Spawned
from agentsandbox.fix import FixError, build
from agentsandbox.fix.config import Config

pytestmark = [
    pytest.mark.docker,
    pytest.mark.skipif(
        os.environ.get("ASBX_TEST_RUNTIME") != "runsc", reason="the build needs gVisor"
    ),
]

RUN = f"test{os.getpid()}"
FILES = {
    "pyproject.toml": (
        "[build-system]\nrequires = ['setuptools']\nbuild-backend = 'setuptools.build_meta'\n"
        "[project]\nname = 'demo'\nversion = '1'\ndependencies = ['attrs']\n"
    ),
    "demo/__init__.py": "import attr\n\ndef f():\n    return 1\n",
    "tests/test_f.py": (
        "import demo\n\ndef test_f():\n    print(demo.__file__)\n    assert demo.f()\n"
    ),
}
# What the install command sees, printed so the test can read it from the build's log.
PROBE = """
import os, socket
print('ENV', sorted(os.environ))
print('UID', os.getuid())
print([l for l in open('/proc/self/status') if l.startswith(('CapEff', 'NoNewPrivs'))])
for host, port in (('172.17.0.1', 22), ('169.254.169.254', 80), ('1.1.1.1', 443)):
    try:
        socket.create_connection((host, port), 3)
        print('REACHED', host)
    except OSError:
        print('blocked', host)
try:
    socket.gethostbyname('example.com')
    print('REACHED dns')
except OSError:
    print('blocked dns')
try:
    open('/usr/x', 'w')
    print('REACHED rootfs')
except OSError:
    print('blocked rootfs')
"""


def _left() -> list[str]:
    found: list[str] = []
    for kind in (["ps", "-aq"], ["volume", "ls", "-q"], ["network", "ls", "-q"]):
        cmd = ["docker", *kind, "--filter", f"label={build.LABEL}={RUN}"]
        found += subprocess.run(cmd, capture_output=True, text=True, check=True).stdout.split()
    return found


@pytest.fixture
def repo(tmp_path: Path) -> Iterator[Path]:
    for name, text in FILES.items():
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(text)
    yield tmp_path
    left = _left()
    build.cleanup(RUN)
    assert left == [], "the build left something behind"


def _build(repo: Path, install: str, **limits: object) -> str:
    config = Config("3.12", install, "python -m pytest")
    # A new source per install command and process: never a cached image.
    return build.build_image(
        RUN, f"test {os.getpid()}", repo, list(FILES), config, build.BuildLimits(**limits)
    )  # type: ignore[arg-type]


def _rmi(tag: str) -> None:
    subprocess.run(["docker", "rmi", tag], capture_output=True, check=False)


def test_an_editable_install_works_offline_in_a_sandbox(sandboxd: Spawned, repo: Path) -> None:
    tag = _build(repo, "pip install -q -e .")
    try:
        with SandboxdClient(sandboxd.socket) as c:
            info = c.create(tag)
            try:
                env = {"PATH": build.PATH}
                copy = f"cp -r {build.REPO_DIR}/. . && python -m pytest -q -rP -p no:cacheprovider"
                r = c.exec(info.id, ["sh", "-c", copy], env=env, timeout_s=120)
                assert r.ok, r.stdout + r.stderr
                # The workspace's copy is what's imported, so the agent's edits are tested.
                assert "/workspace/demo/__init__.py" in r.stdout
            finally:
                c.destroy(info.id)
    finally:
        _rmi(tag)


def test_the_install_has_only_the_access_the_adr_allows(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "planted")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "planted")
    with pytest.raises(FixError) as e:
        _build(repo, f"python -c {shlex.quote(PROBE)}; exit 7")
    log = str(e.value)
    assert "exit 7" in log and "planted" not in log and "REACHED" not in log, log
    assert log.count("blocked") == 5, log
    assert "UID 1000" in log and "CapEff:\\t0000000000000000" in log and "NoNewPrivs:\\t1" in log
    assert "GITHUB" not in log and "DEEPSEEK" not in log and "API_KEY" not in log


def test_a_hanging_install_is_stopped(repo: Path) -> None:
    with pytest.raises(FixError, match="longer than 15 s"):
        _build(repo, "sleep 600", timeout_s=15)


def test_an_install_cannot_fill_the_disk(repo: Path) -> None:
    # Twice in one run, as a resume would: the limit has to hold the second time too.
    with pytest.raises(FixError, match="exit 7"):
        _build(repo, "exit 7", disk_mb=64)
    with pytest.raises(FixError, match="(?i)quota|no space"):
        _build(repo, "dd if=/dev/zero of=/opt/deps/big bs=1M count=200", disk_mb=64)


def test_a_sparse_file_cannot_fill_the_host(repo: Path) -> None:
    with pytest.raises(FixError, match="over 64 MB"):
        _build(repo, "truncate -s 1T /opt/deps/venv/huge", disk_mb=64)


def test_a_killed_build_is_cleaned_up_by_the_next(repo: Path) -> None:
    label = f"{build.LABEL}={RUN}"
    for cmd in (["volume", "create", "--label", label], ["network", "create", "--label", label]):
        subprocess.run(["docker", *cmd, f"asbx-fix-{RUN}-x"], capture_output=True, check=True)
    build.cleanup(RUN)
    assert _left() == []
