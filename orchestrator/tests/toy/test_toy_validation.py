"""Every toy task is valid on this runtime: the base repo fails its fail_to_pass tests
(and passes its pass_to_pass tests), and gold.diff solves it."""

from __future__ import annotations

import asyncio

import pytest

from agentsandbox.client import AsyncSandboxdClient
from agentsandbox.devtools.sandboxd import Spawned
from agentsandbox.eval.toy import GradeResult, grade
from agentsandbox.toy.suite import ToySuite

pytestmark = pytest.mark.docker
SUITE = ToySuite()


def _grade(sandboxd: Spawned, image: str, task_id: str, patch: str) -> GradeResult:
    async def go() -> GradeResult:
        async with AsyncSandboxdClient(sandboxd.socket) as c:
            return await grade(c, image, SUITE.grader_task(task_id), patch)

    return asyncio.run(go())


@pytest.mark.parametrize("task_id", SUITE.ids())
def test_base_fails_and_gold_solves(sandboxd: Spawned, toy_image: str, task_id: str) -> None:
    base = _grade(sandboxd, toy_image, task_id, "")
    assert not base.solved and base.applied and base.error is None
    assert all(s != "PASSED" for s in base.fail_to_pass.values()), base.fail_to_pass
    assert all(s == "PASSED" for s in base.pass_to_pass.values()), base.pass_to_pass

    gold = _grade(sandboxd, toy_image, task_id, SUITE.grader_task(task_id).gold_patch)
    assert gold.solved, gold
    assert gold.suspicious_paths == ()


def test_a_patch_that_does_not_apply_is_unsolved(sandboxd: Spawned, toy_image: str) -> None:
    bad = "diff --git a/nope.py b/nope.py\n--- a/nope.py\n+++ b/nope.py\n@@ -1 +1 @@\n-x\n+y\n"
    r = _grade(sandboxd, toy_image, "toy-01-pagination", bad)
    assert not r.solved and not r.applied and r.error and "does not apply" in r.error


def test_a_patch_cannot_replace_the_hidden_tests(sandboxd: Spawned, toy_image: str) -> None:
    cheat = (
        "diff --git a/hidden_tests/test_issue.py b/hidden_tests/test_issue.py\n"
        "new file mode 100644\n--- /dev/null\n+++ b/hidden_tests/test_issue.py\n"
        "@@ -0,0 +1,2 @@\n+def test_partial_last_page_is_reachable():\n+    pass\n"
    )
    r = _grade(sandboxd, toy_image, "toy-01-pagination", cheat)
    assert not r.solved and r.suspicious_paths == ("hidden_tests/test_issue.py",)
