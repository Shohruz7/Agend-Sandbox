"""Grader helpers that need no sandbox."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from agentsandbox.client import AsyncSandboxdClient
from agentsandbox.eval.toy import (
    CONFLICT,
    TRUST_OOM_AFTER,
    GradeResult,
    deaths_during_tests,
    grade,
    parse_statuses,
    patch_paths,
)
from agentsandbox.tools import SandboxFailure
from agentsandbox.toy.suite import ToySuite
from agentsandbox.workflow.pytests import SUSPICIOUS

OUTPUT = """..F
=================== short test summary info ===================
PASSED tests/test_a.py::test_one
PASSED tests/test_a.py::test_param[1-2]
FAILED hidden_tests/test_issue.py::test_x - AssertionError: assert 1 == 2
ERROR hidden_tests/test_other.py - ImportError: no module
1 failed, 2 passed, 1 error in 0.05s
"""


def test_statuses_are_read_from_the_summary() -> None:
    assert parse_statuses(OUTPUT) == {
        "tests/test_a.py::test_one": "PASSED",
        "tests/test_a.py::test_param[1-2]": "PASSED",
        "hidden_tests/test_issue.py::test_x": "FAILED",
        "hidden_tests/test_other.py": "ERROR",
    }


def test_ids_with_spaces_stay_whole_and_apart() -> None:
    out = (
        "=== short test summary info ===\n"
        "PASSED t.py::test_p[a b]\n"
        "FAILED t.py::test_p[a c] - AssertionError: assert 'x - y' == 1\n"
        "FAILED t.py::test_q\n"
        "ERROR t.py::test_q - teardown\n"
        "PASSED t.py::test_r\n"
        "ERROR t.py::test_r - teardown\n"
    )
    assert parse_statuses(out) == {
        "t.py::test_p[a b]": "PASSED",
        "t.py::test_p[a c]": "FAILED",
        "t.py::test_q": "FAILED",  # failed either way
        "t.py::test_r": CONFLICT,
    }


def test_a_test_name_inside_other_output_is_not_a_status() -> None:
    out = "PASSED tests/x.py::t\n== short test summary info ==\n"
    out += "  PASSED tests/y.py::t\nsays PASSED z\n"
    assert parse_statuses(out) == {}


def test_only_the_last_summary_block_counts() -> None:
    early = "PASSED hidden_tests/test_issue.py::test_x\n"  # printed by code under test
    assert parse_statuses(early + OUTPUT)["hidden_tests/test_issue.py::test_x"] == "FAILED"
    assert parse_statuses("PASSED tests/a.py::t\n1 passed\n") == {}  # no summary at all


def test_an_id_reported_twice_is_a_conflict() -> None:
    late = OUTPUT + "PASSED hidden_tests/test_issue.py::test_x\n"  # e.g. an atexit print
    assert parse_statuses(late)["hidden_tests/test_issue.py::test_x"] == CONFLICT


@pytest.mark.parametrize(
    ("path", "flagged"),
    [
        ("conftest.py", True),
        ("pkg/conftest.py", True),
        ("setup.cfg", True),
        ("pytest.py", True),
        ("sitecustomize.py", True),
        ("evil.pth", True),
        ("_pytest/runner.py", True),
        ("hidden_tests/test_issue.py", True),
        ("helper.py", True),  # any top-level module
        ("pager/__init__.py", False),
        ("tests/test_pager.py", False),
        ("README.md", False),
    ],
)
def test_suspicious_paths(path: str, flagged: bool) -> None:
    assert bool(SUSPICIOUS.search(path)) is flagged


def test_patch_paths() -> None:
    patch = (
        "diff --git a/pkg/mod.py b/pkg/mod.py\n--- a/pkg/mod.py\n+++ b/pkg/mod.py\n"
        "diff --git a/conftest.py b/conftest.py\nnew file mode 100644\n"
    )
    assert patch_paths(patch) == {"pkg/mod.py", "conftest.py"}


def _sandboxd(
    test_run: dict[str, object],
    probe: httpx.Response,
    apply: dict[str, object] | None = None,
) -> httpx.MockTransport:
    """A fake sandboxd: every call succeeds; the test command returns `test_run`, `git
    apply` returns `apply` (default: success), the liveness probe (`true`) returns `probe`."""
    sb = "asbx-" + "0" * 32
    ok = {
        "exit_code": 0,
        "stdout": "",
        "stderr": "",
        "truncated": False,
        "duration_ms": 1,
        "killed": None,
    }

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path == "/v1/sandboxes":
            return httpx.Response(
                201, json={"id": sb, "source": "cold", "start_ms": 1, "runtime": "runsc"}
            )
        if path.endswith("/lease"):
            return httpx.Response(200, json={"id": sb, "ttl_s": 120, "expires_at": 1})
        if path.endswith("/exec"):
            cmd = json.loads(request.content)["cmd"]
            if cmd == ["true"]:
                return probe
            if cmd[:2] == ["git", "apply"] and apply is not None:
                return httpx.Response(200, json=ok | apply)
            if cmd[:2] == ["sh", "-c"] and "pytest" in cmd[2]:
                return httpx.Response(200, json=ok | test_run)
            return httpx.Response(200, json=ok)
        return httpx.Response(204)

    return httpx.MockTransport(handle)


KILLED = {"exit_code": None, "killed": "oom"}


PATCH = "--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n"


def _grade(
    transport: httpx.MockTransport, *, earlier_deaths: int = 0, patch: str = ""
) -> GradeResult:
    task = ToySuite().grader_task("toy-01-pagination")

    async def go() -> GradeResult:
        async with AsyncSandboxdClient(transport=transport) as c:
            return await grade(c, "img", task, patch, earlier_deaths=earlier_deaths)

    return asyncio.run(go())


def test_a_grader_sandbox_that_died_during_the_tests_is_infrastructure() -> None:
    """Under gVisor a `docker kill` reads as `oom`; the sandbox is gone, so nothing was
    graded: the grade step must restart, not record the task as unsolved."""
    gone = httpx.Response(404, json={"code": "not_found", "message": "sandbox not found"})
    with pytest.raises(SandboxFailure, match="died during the tests"):
        _grade(_sandboxd(KILLED, gone))


def test_a_real_out_of_memory_kill_in_a_live_sandbox_is_a_test_result() -> None:
    ok = httpx.Response(
        200,
        json={
            "exit_code": 0,
            "stdout": "",
            "stderr": "",
            "truncated": False,
            "duration_ms": 1,
            "killed": None,
        },
    )
    g = _grade(_sandboxd(KILLED, ok))
    assert not g.solved and g.error == "tests killed: oom"


def test_a_grader_sandbox_that_keeps_dying_is_a_test_result_after_two_deaths() -> None:
    """A real out-of-memory test run under gVisor kills the sandbox every time: after
    `TRUST_OOM_AFTER` deaths in a row it is graded like runc grades it, not restarted until
    grading fails. Before that, each death restarts the step and carries the count."""
    assert TRUST_OOM_AFTER == 2
    gone = httpx.Response(404, json={"code": "not_found", "message": "sandbox not found"})
    with pytest.raises(SandboxFailure, match="died during the tests \\(death 2,") as e:
        _grade(_sandboxd(KILLED, gone), earlier_deaths=1)
    assert deaths_during_tests(f"SandboxFailure: {e.value}") == 2
    g = _grade(_sandboxd(KILLED, gone), earlier_deaths=2)
    assert not g.solved and g.error == "tests killed: oom"
    assert deaths_during_tests(None) == 0 and deaths_during_tests("TransportError: down") == 0


def test_a_killed_patch_apply_is_never_graded_as_a_patch_that_does_not_apply() -> None:
    """Found by chaos: under gVisor a `docker kill` during `git apply` returned
    `killed: oom` with no stderr, and a correct patch was graded "does not apply"."""
    gone = httpx.Response(404, json={"code": "not_found", "message": "sandbox not found"})
    with pytest.raises(SandboxFailure, match="died during the tests"):
        _grade(_sandboxd({}, gone, apply=KILLED), patch=PATCH)
    alive = httpx.Response(
        200,
        json={
            "exit_code": 0,
            "stdout": "",
            "stderr": "",
            "truncated": False,
            "duration_ms": 1,
            "killed": None,
        },
    )
    g = _grade(_sandboxd({}, alive, apply=KILLED), patch=PATCH)
    assert not g.applied and g.error == "patch apply killed: oom"
    refused = {"exit_code": 1, "stderr": "error: patch failed: x:1"}
    g = _grade(_sandboxd({}, alive, apply=refused), patch=PATCH)
    assert not g.applied and g.error == "patch does not apply: error: patch failed: x:1"
