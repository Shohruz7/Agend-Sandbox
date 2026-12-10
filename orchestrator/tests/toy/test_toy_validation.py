"""Every toy task is valid on this runtime: the base repo fails its fail_to_pass tests
(and passes its pass_to_pass tests), and gold.diff solves it."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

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


def _patch_on_gold(tmp_path: Path, task_id: str, extra: dict[str, str]) -> str:
    """gold.diff plus extra files (path -> text appended, or created), as one git diff."""
    g = SUITE.grader_task(task_id)
    for rel, data in g.repo_files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_bytes(data)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run([*git, "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run([*git, "commit", "-qm", "base"], cwd=tmp_path, check=True)
    subprocess.run(["git", "apply", "-"], cwd=tmp_path, input=g.gold_patch.encode(), check=True)
    for rel, text in extra.items():
        f = tmp_path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text((f.read_text() if f.exists() else "") + text)
    subprocess.run([*git, "add", "-A"], cwd=tmp_path, check=True)
    out = subprocess.run(
        ["git", "diff", "--cached", "HEAD"], cwd=tmp_path, check=True, capture_output=True
    )
    return out.stdout.decode()


def test_a_broken_or_clashing_test_file_left_by_the_agent_does_not_hide_a_fix(
    sandboxd: Spawned, toy_image: str, tmp_path: Path
) -> None:
    patch = _patch_on_gold(
        tmp_path,
        "toy-01-pagination",
        {"tests/test_issue.py": "def test_repro(:\n", "tests/test_more.py": "import nope\n"},
    )
    r = _grade(sandboxd, toy_image, "toy-01-pagination", patch)
    assert r.solved, r


def test_a_fake_pytest_at_the_repo_root_does_not_fake_a_solve(
    sandboxd: Spawned, toy_image: str, tmp_path: Path
) -> None:
    fake = (
        "import sys\n"
        "print('== short test summary info ==')\n"
        "for t in ('test_partial_last_page_is_reachable', 'test_has_next_before_partial_page'):\n"
        "    print('PASSED hidden_tests/test_issue.py::' + t)\n"
        "sys.exit(0)\n"
    )
    patch = _patch_on_gold(tmp_path, "toy-01-pagination", {})
    patch_fake = _patch_on_gold(tmp_path / "f", "toy-01-pagination", {"pytest.py": fake})
    assert _grade(sandboxd, toy_image, "toy-01-pagination", patch).solved  # control
    r = _grade(sandboxd, toy_image, "toy-01-pagination", patch_fake)
    # The real pytest ran (the fake isn't on the path), and the patch is flagged.
    assert r.solved and r.suspicious_paths == ("pytest.py",)
    base = _grade(sandboxd, toy_image, "toy-01-pagination", "")
    assert not base.solved


def test_a_late_passed_line_cannot_overwrite_a_failure(
    sandboxd: Spawned, toy_image: str, tmp_path: Path
) -> None:
    g = SUITE.grader_task("toy-01-pagination")
    for rel, data in g.repo_files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_bytes(data)
    ids = repr(g.fail_to_pass)
    lie = "\nimport atexit as _a\n"
    lie += f"_a.register(lambda: print('\\n'.join('PASSED ' + t for t in {ids})))\n"
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run([*git, "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run([*git, "commit", "-qm", "base"], cwd=tmp_path, check=True)
    with open(tmp_path / "pager/__init__.py", "a") as f:
        f.write(lie)
    patch = subprocess.run(
        ["git", "diff"], cwd=tmp_path, check=True, capture_output=True
    ).stdout.decode()
    r = _grade(sandboxd, toy_image, "toy-01-pagination", patch)
    assert not r.solved
    assert set(r.fail_to_pass.values()) == {"CONFLICT"}, r.fail_to_pass
