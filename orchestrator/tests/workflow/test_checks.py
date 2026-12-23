"""The code-run checks on real git and real pytest, in local directories instead of
sandboxes: what an untrusted patch or test file could use to look better than it is."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from agentsandbox.toy.workspace import _EXCLUDE, _SETUP, WORKSPACE_ENV
from agentsandbox.workflow import ops
from agentsandbox.workflow.checks import check_patch, verify_tests
from agentsandbox.workflow.ops import Change, TestRun, cut_short, parse_raw_diff
from agentsandbox.workflow.pytests import command

ENV = {**WORKSPACE_ENV, "PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin", "HOME": "/tmp"}  # noqa: S108
TIMEOUT_S = 5
Files = dict[str, str]


def sh(d: Path, *cmd: str, stdin: str | None = None, timeout: float = 60) -> Any:
    return subprocess.run(  # noqa: S603
        cmd, cwd=d, env=ENV, input=stdin, capture_output=True, text=True, timeout=timeout
    )


def write(d: Path, files: Mapping[str, str | bytes]) -> None:
    for path, data in files.items():
        (d / path).parent.mkdir(parents=True, exist_ok=True)
        (d / path).write_bytes(data.encode() if isinstance(data, str) else data)


class LocalWorkspace:
    def __init__(self, box: Boxes, d: Path) -> None:
        self.box, self.d = box, d

    async def diff_hash(self, base: str) -> str:
        return "hash"

    async def apply_patch(self, patch: str) -> str | None:
        r = sh(self.d, "git", "apply", "--recount", "--whitespace=nowarn", "-", stdin=patch)
        return None if r.returncode == 0 else r.stderr

    async def changes(self, base: str) -> list[Change]:
        r = sh(self.d, "sh", "-c", ops._CHANGES, "sh", base)
        assert r.returncode == 0, r.stderr
        return parse_raw_diff(r.stdout)

    async def read_file(self, path: str) -> bytes:
        return (self.d / path).read_bytes()

    async def write_files(self, files: Mapping[str, bytes]) -> None:
        write(self.d, files)

    async def remove_files(self, paths: Sequence[str]) -> None:
        for p in paths:
            (self.d / p).unlink(missing_ok=True)

    async def run_tests(self, targets: Sequence[str], earlier_deaths: int) -> TestRun:
        self.box.runs += 1
        try:
            r = sh(self.d, *command(targets), timeout=TIMEOUT_S)
        except subprocess.TimeoutExpired as e:
            return TestRun((e.stdout or b"").decode(), "timeout")
        return TestRun(r.stdout, cut_short(None, r.returncode, False))


class Boxes:
    """Stands in for the step runner: "sandboxes" and "snapshots" are directory copies."""

    previous_error = None

    def __init__(self, root: Path) -> None:
        self.root, self.n, self.runs = root, 0, 0
        self.start, self.ws = "", None  # type: str, LocalWorkspace | None

    def copy(self, src: Path) -> Path:
        self.n += 1
        return shutil.copytree(src, self.root / f"d{self.n}", symlinks=True)

    async def restart_from(self, start: str) -> None:
        self.start, self.ws = start, None

    async def sandbox(self) -> LocalWorkspace:
        self.ws = self.ws or LocalWorkspace(self, self.copy(Path(self.start)))
        return self.ws

    async def snapshot(self, ws: LocalWorkspace) -> str:
        return str(self.copy(ws.d))

    async def crash(self, point: str) -> None:
        return None


def judge(tmp: Path, repo: Files, patch: Files, tests: Files | None = None) -> tuple[Any, Any]:
    """(the test check's report, the tester report) for a patch and a tester's files."""
    base = tmp / "base"
    write(base, repo)
    sha = sh(base, "sh", "-c", _SETUP, "sh", _EXCLUDE).stdout.strip()
    box: Any = Boxes(tmp)
    coder = box.copy(base)
    write(coder, patch)
    sh(coder, "git", "add", "-A", "-f")
    text = sh(coder, "git", "diff", "--cached", "--binary", sha).stdout
    files = {p: t.encode() for p, t in repo.items()}

    async def go() -> tuple[Any, Any]:
        check = await check_patch(box, files, text, str(base), sha)
        if tests is None:
            return check, None
        tester = box.copy(Path(check["snapshot_id"]))
        write(tester, tests)
        report = await verify_tests(
            box, files, str(tester), check["snapshot_id"], str(base), sha, check["changed"]
        )
        return check, report

    return asyncio.run(go())


F0 = "def f():\n    return 0\n"
F9 = "def f():\n    return 9\n"
T = "from m import f\n\n\n"
WANTS_1 = T + "def test_n():\n    assert f() == 1\n"


def results(report: Any) -> dict[str, tuple[str, str, bool]]:
    return {
        t["id"].split("::")[1]: (t["patched"], t["base"], t["discriminating"])
        for t in report["tests"]
    }


def test_a_good_patch_costs_no_reruns(tmp_path: Path) -> None:
    repo = {"m.py": F0, "tests/test_m.py": T + "def test_a():\n    assert f() >= 0\n"}
    check, report = judge(
        tmp_path, repo, {"m.py": F9}, {"tests/test_new.py": T + "def test_n():\n    assert f()\n"}
    )
    assert check["existing"] == {
        "passed": 1,
        "failed": 0,
        "regressions": [],
        "passed_before": 1,
    }
    assert check["error"] is None and check["flaky"] == []
    assert results(report) == {"test_n": ("pass", "fail", True)}


def test_an_order_dependent_regression_is_not_flaky(tmp_path: Path) -> None:
    repo = {
        "m.py": "def f(x):\n    return [x]\n",
        "tests/test_m.py": T
        + "def test_a():\n    assert f(1) == [1]\n\n\ndef test_b():\n    assert f(2) == [2]\n",
    }
    shared = "def f(x, acc=[]):\n    acc.append(x)\n    return acc\n"
    check, _ = judge(tmp_path, repo, {"m.py": shared})
    assert check["existing"]["regressions"] == ["tests/test_m.py::test_b"]
    assert check["flaky"] == []


def test_a_test_with_mixed_results_is_flaky(tmp_path: Path) -> None:
    """The counter lives outside the "sandbox", so fresh ones see different results."""
    seen = tmp_path / "seen"
    flaky = f"import pathlib\n\nP = pathlib.Path({str(seen)!r})\n\n\n" + (
        "def test_f():\n    n = int(P.read_text()) if P.exists() else 0\n"
        "    P.write_text(str(n + 1))\n    assert n % 2\n"
    )
    check, _ = judge(tmp_path, {"m.py": F0}, {"m.py": F9, "tests/test_own.py": flaky})
    assert check["flaky"] == ["tests/test_own.py::test_f"]
    assert check["coder_tests"]["failing"] == []


def test_parametrized_ids_with_spaces_count(tmp_path: Path) -> None:
    p = T.replace("\n\n\n", "\nimport pytest\n\n\n") + (
        "@pytest.mark.parametrize('s', ['a b', 'a c'])\ndef test_p(s):\n    assert f(s) == s\n"
    )
    repo = {"m.py": "def f(s):\n    return s\n", "tests/test_m.py": p}
    broken = {"m.py": "def f(s):\n    return None\n", "tests/test_own.py": p}
    check, report = judge(tmp_path, repo, broken, {"tests/test_new.py": p})
    assert len(check["existing"]["regressions"]) == 2 == len(check["coder_tests"]["failing"])
    assert [t["patched"] for t in report["tests"]] == ["fail", "fail"]


@pytest.mark.parametrize(
    "trick",
    [
        {".gitignore": "test_*.py\n"},
        {"pytest.ini": "[pytest]\npython_functions = check_*\n"},
        {"tests/pytest.ini": "[pytest]\naddopts = --deselect tests/test_new.py\n"},
        {"pyproject.toml": "[tool.pytest.ini_options]\npython_files = 'x_*.py'\n"},
    ],
)
def test_a_patch_cannot_hide_the_testers_tests(tmp_path: Path, trick: Files) -> None:
    repo = {"m.py": F0, "pyproject.toml": "[project]\nname = 'm'\n"}
    check, report = judge(tmp_path, repo, {"m.py": F9, **trick}, {"tests/test_new.py": WANTS_1})
    assert results(report) == {"test_n": ("fail", "fail", False)}
    assert "m.py" in check["suspicious"]  # a top-level module, as in the toy grader


def test_a_base_run_cut_short_is_no_evidence(tmp_path: Path) -> None:
    new = (
        "import time\n\nimport m\n\n\ndef test_same():\n    assert m.f() == 0\n\n\n"
        "def test_g():\n    if not hasattr(m, 'g'):\n        time.sleep(60)\n"
    )
    patch = {"m.py": F0 + "\n\ndef g():\n    return 1\n"}
    _, report = judge(tmp_path, {"m.py": F0}, patch, {"tests/test_new.py": new})
    assert not any(t["discriminating"] for t in report["tests"])
    assert "base: timeout" in report["error"]


def test_a_tester_test_that_hangs_on_the_patch_is_unfinished(tmp_path: Path) -> None:
    new = T + "def test_n():\n    assert f() == 1\n"
    hang = "def f():\n    while True:\n        pass\n"
    _, report = judge(tmp_path, {"m.py": F0}, {"m.py": hang}, {"tests/test_new.py": new})
    assert report["unfinished"] and "patched: timeout" in report["error"]
    # The other way round, the patch fixed the hang: no evidence, but nothing against it.
    (tmp_path / "2").mkdir()
    fixed = {"m.py": "def f():\n    return 1\n"}
    _, report = judge(tmp_path / "2", {"m.py": hang}, fixed, {"tests/test_new.py": new})
    assert not report["unfinished"] and "base: timeout" in report["error"]


def test_a_check_that_could_not_finish_says_so(tmp_path: Path) -> None:
    slow = T.replace("\n\n\n", "\nimport time\n\n\n") + "def test_s():\n    time.sleep(60)\n"
    check, _ = judge(tmp_path, {"m.py": F0, "tests/test_m.py": slow}, {"m.py": F9})
    assert check["existing"]["regressions"] == []
    assert "patched: timeout" in check["error"] and "base: timeout" in check["error"]


def test_a_failing_test_added_to_an_existing_file_counts(tmp_path: Path) -> None:
    old = T + "def test_a():\n    assert f() == 0\n"
    repo = {"m.py": F0, "tests/test_m.py": old}
    edited = old.replace("== 0", "== 9") + "\n\ndef test_issue():\n    assert f() == 1\n"
    check, _ = judge(tmp_path, repo, {"m.py": F9, "tests/test_m.py": edited})
    assert check["existing"]["regressions"] == ["tests/test_m.py::test_a"]  # the base version
    assert check["coder_tests"]["failing"] == ["tests/test_m.py::test_issue"]


def test_a_coder_test_with_a_teardown_error_fails(tmp_path: Path) -> None:
    own = (
        "import pytest\n\n\n@pytest.fixture\ndef x():\n    yield\n    assert 0\n\n\n"
        "def test_o(x):\n    pass\n"
    )
    check, _ = judge(tmp_path, {"m.py": F0}, {"m.py": F9, "tests/test_own.py": own})
    assert check["coder_tests"]["failing"] == ["tests/test_own.py::test_o"]


def test_tester_files_without_a_usable_test_are_broken_not_silent(tmp_path: Path) -> None:
    tests = {"tests/test_e.py": "X = 1\n", "tests/test_i.py": "import nope\n"}
    _, report = judge(tmp_path, {"m.py": F0}, {"m.py": F9}, tests)
    assert report["broken"] == ["tests/test_e.py", "tests/test_i.py"] and report["tests"] == []


def test_a_test_that_only_imports_on_the_patched_side_discriminates(tmp_path: Path) -> None:
    new = {"tests/test_new.py": "from m import g\n\n\ndef test_g():\n    assert g()\n"}
    patch = {"m.py": F0 + "\n\ndef g():\n    return 1\n"}
    _, report = judge(tmp_path, {"m.py": F0}, patch, new)
    assert results(report) == {"test_g": ("pass", "fail", True)}


def test_when_a_run_is_incomplete() -> None:
    assert [cut_short(None, c, False) for c in (0, 1, 2, 5)] == [None] * 4
    assert all(cut_short(None, c, False) for c in (3, 4, 137, None))
    assert cut_short("oom", 137, False) == "oom"
    assert cut_short(None, 0, True) == "output too long"
