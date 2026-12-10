"""The toy image's tools (git, ripgrep, pytest) work inside a real sandbox, as uid 1000
with HOME=/tmp. The read-only root and the missing network are sandboxd's, tested in its
own suites (sandboxd/tests, the escape suite)."""

from __future__ import annotations

import pytest

from agentsandbox.client import SandboxdClient
from agentsandbox.devtools.sandboxd import Spawned

pytestmark = pytest.mark.docker

SCRIPT = """set -e
mkdir -p pkg tests
printf 'def f():\\n    return 1\\n' > pkg/__init__.py
printf 'from pkg import f\\n\\ndef test_f():\\n    assert f() == 1\\n' > tests/test_f.py
git init -q && git add -A && git -c user.name=t -c user.email=t@t commit -qm base
echo '# changed' >> pkg/__init__.py
git add -A && git diff --cached --name-only HEAD
rg -n --no-heading --color=never 'def f' pkg
python -m pytest -q -rA -p no:cacheprovider --noconftest tests | grep PASSED
id -u
"""


def test_git_rg_and_pytest_work_as_the_sandbox_user(sandboxd: Spawned, toy_image: str) -> None:
    with SandboxdClient(sandboxd.socket) as c:
        info = c.create(toy_image)
        try:
            r = c.exec(info.id, ["sh", "-c", SCRIPT], timeout_s=60)
            assert r.ok, r.stderr
            lines = r.stdout.splitlines()
            assert lines[0] == "pkg/__init__.py"
            assert lines[1] == "pkg/__init__.py:1:def f():"
            assert lines[2] == "PASSED tests/test_f.py::test_f"
            assert lines[3] == "1000"
        finally:
            c.destroy(info.id)
