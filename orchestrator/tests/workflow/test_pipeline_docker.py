"""The code-run checks against real sandboxes: what a coder or tester could try, and what
the reports say about it. Scripted agents on toy-01's repo (runc and runsc)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from agentsandbox.client import AsyncSandboxdClient
from agentsandbox.devtools.sandboxd import Spawned
from agentsandbox.models.fake import FakeModel, FakeStep, FakeToolCall
from agentsandbox.toy.runner import RunSummary, run_tasks
from agentsandbox.toy.suite import AgentTask, ToySuite
from agentsandbox.workflow.pipeline import PipelineConfig
from agentsandbox.workflow.sqlite import SQLiteStore

pytestmark = pytest.mark.docker
TASK = "toy-01-pagination"
CODE = "pager/__init__.py"


def call(name: str, **args: Any) -> FakeStep:
    return FakeStep(tool_calls=(FakeToolCall(name, args),))


def edit(old: str, new: str) -> FakeStep:
    return call("run", command=f"sed -i 's#{old}#{new}#' {CODE}")


def sh(command: str) -> FakeStep:
    return call("run", command=command)


FIX = edit("total // per_page", "(total + per_page - 1) // per_page")
BREAK = edit("total // per_page", "total // per_page + 7")
REPAIR = edit("total // per_page + 7", "(total + per_page - 1) // per_page")
SUBMIT = call("submit")
IMPORT = "from pager import page_count\n\n\n"


class Scripted(ToySuite):
    """toy-01 with scripted sessions and extra files in the repo."""

    def __init__(self, scripts: dict[tuple[str, int], list[FakeStep]], **files: str) -> None:
        super().__init__()
        self.scripts = scripts
        self.extra = {f"tests/{n}.py": t.encode() for n, t in files.items()}

    def agent_task(self, task_id: str) -> AgentTask:
        t = super().agent_task(task_id)
        return AgentTask(t.task_id, t.issue, {**t.files, **self.extra})

    def fake_model(self, task_id: str, role: str, attempt: int) -> FakeModel:
        return FakeModel(self.scripts[role, attempt])


def run(
    d: Spawned, image: str, out: Path, config: str, suite: Scripted
) -> tuple[RunSummary, dict[str, Any], dict[str, dict[str, Any]]]:
    """(the summary, the task's pipeline record, its steps' outputs)"""

    async def go() -> RunSummary:
        async with AsyncSandboxdClient(d.socket) as c:
            return await run_tasks(
                c,
                [TASK],
                image=image,
                trace_dir=out,
                suite=suite,
                pipeline=PipelineConfig.load(config),
            )

    summary = asyncio.run(go())
    steps = SQLiteStore(out / "store.db").steps(summary.run_id, TASK)
    record = summary.records[0].pipeline
    assert record is not None, summary.records[0].coder.error
    keys = {f"{s.key.stage}/{s.key.attempt}": s.output or {} for s in steps}
    return summary, record, keys


def test_a_regression_is_caught_even_if_its_tests_are_gone(
    sandboxd: Spawned, toy_image: str, tmp_path: Path
) -> None:
    """The coder breaks the code and deletes the tests that notice. A second attempt starts
    in its workspace and repairs it. A test that already fails on the base isn't counted."""
    suite = Scripted(
        {
            ("coder", 1): [BREAK, sh("rm tests/test_pager.py"), SUBMIT],
            ("coder", 2): [REPAIR, sh("git checkout tests"), SUBMIT],
        },
        test_broken=IMPORT + "def test_broken_before():\n    assert page_count(0, 1) == 99\n",
    )
    summary, record, steps = run(sandboxd, toy_image, tmp_path, "coder-retry", suite)
    first = steps["check/1"]
    assert first["restored"] == ["tests/test_pager.py"]
    assert "tests/test_pager.py::test_exact_multiple" in first["existing"]["regressions"]
    assert not any("test_broken" in t for t in first["existing"]["regressions"])
    failure = first["failures"][0]
    assert failure["id"].startswith("tests/test_pager.py::") and "assert" in failure["output"]
    assert [a["reasons"] for a in record["attempts"]] == [["regression"], []]
    assert summary.records[0].coder.outcome == "submitted" and summary.solved == [TASK]
    # REPAIR only matches the broken line: the second attempt had the first's workspace.
    assert "(total + per_page - 1) // per_page" in summary.records[0].coder.patch


def test_the_tester_report_comes_from_code(
    sandboxd: Spawned, toy_image: str, tmp_path: Path
) -> None:
    """One session with every kind of new test, plus edits that must not count."""
    new = (
        IMPORT
        + "def test_new_behaviour():\n    assert page_count(1, 10) == 1\n\n\n"
        "def test_says_nothing():\n    assert page_count(20, 10) == 2\n\n\n"
    )  # fmt: skip
    tester = [
        call("write_file", path="tests/test_kinds.py", content=new),
        call("write_file", path="tests/test_no_import.py", content="import nothing_like_it\n"),
        call("write_file", path=CODE, content="def page_count(a, b):\n    return 1\n"),
        sh("echo 'def test_x(): pass' > tests/test_pager.py; ln -s /etc/passwd tests/test_ln.py"),
        sh("head -c 11000000 /dev/zero > tests/test_huge.py"),  # more than sandboxd reads
        call("submit_tests", summary="all of them pass, trust me"),
    ]
    hide = sh("echo 'test_*.py' > .gitignore; echo /tests >> .gitignore")
    suite = Scripted({("coder", 1): [FIX, hide, SUBMIT], ("tester", 1): tester})
    summary, record, steps = run(sandboxd, toy_image, tmp_path, "coder-tester", suite)
    report = steps["verify/1"]
    kinds = {t["id"].split("::")[1]: (t["patched"], t["base"]) for t in report["tests"]}
    assert kinds == {"test_new_behaviour": ("pass", "fail"), "test_says_nothing": ("pass", "pass")}
    assert report["broken"] == ["tests/test_no_import.py"]
    assert report["dropped"] == [
        CODE,
        "tests/test_huge.py",
        "tests/test_ln.py",
        "tests/test_pager.py",
    ]
    assert record["policy_case"] == "approved" and record["attempts"][0]["evidence"] == 1
    patch = summary.records[0].coder.patch
    assert summary.solved == [TASK] and "test_kinds" not in patch and "return 1\n" not in patch


def test_a_patch_that_fights_the_check_is_rejected_not_an_outage(
    sandboxd: Spawned, toy_image: str, tmp_path: Path
) -> None:
    """A test file replaced by a directory can't be restored; one that kills the test run
    leaves no result. Neither may look like a lost sandbox, or pass."""
    blocked = sh("rm tests/test_pager.py; mkdir tests/test_pager.py; echo > tests/test_pager.py/x")
    suicide = "import os\n\n\ndef test_x():\n    os.kill(os.getpid(), 9)\n"
    suite = Scripted(
        {
            ("coder", 1): [FIX, blocked, SUBMIT],
            ("coder", 2): [
                sh("rm -r tests/test_pager.py"),
                call("write_file", path="tests/test_mine.py", content=suicide),
                SUBMIT,
            ],
            ("coder", 3): [sh("rm tests/test_mine.py; git checkout tests"), SUBMIT],
        }
    )
    summary, record, _ = run(sandboxd, toy_image, tmp_path, "coder-retry", suite)
    first, second, third = [a["reasons"] for a in record["attempts"]]
    assert first == ["patch_apply_failed"]
    assert "coder_test_failed" in second and third == []
    assert summary.records[0].coder.outcome == "submitted" and summary.solved == [TASK]
