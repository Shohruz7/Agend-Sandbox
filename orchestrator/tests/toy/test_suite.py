"""The toy suite's files are complete and consistent (no Docker needed)."""

from __future__ import annotations

import ast
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from agentsandbox.models.fake import parse_script
from agentsandbox.toy.suite import ToySuite, ToyTaskError

SUITE = ToySuite()
IDS = SUITE.ids()


def test_ten_tasks_with_a_mix_of_bug_kinds() -> None:
    assert len(IDS) == 10
    kinds = {SUITE.grader_task(t).kind for t in IDS}
    assert len(kinds) >= 6, kinds


@pytest.mark.parametrize("task_id", IDS)
def test_agent_view_holds_only_the_issue_and_the_repo(task_id: str) -> None:
    task = SUITE.agent_task(task_id)
    assert task.issue.strip() and task.files
    for path in task.files:
        assert not path.startswith(("hidden_tests", "/")) and ".." not in path
        assert Path(path).name not in {
            "gold.diff",
            "meta.toml",
            "fake_script.json",
            "fake_roles.json",
        }
    grader = SUITE.grader_task(task_id)
    assert task.files == grader.repo_files
    for hidden in grader.hidden_files.values():
        assert hidden not in task.files.values()
    assert "hidden" not in task.issue.lower()


@pytest.mark.parametrize("task_id", IDS)
def test_every_graded_test_exists(task_id: str) -> None:
    g = SUITE.grader_task(task_id)
    files = {**g.repo_files, **g.hidden_files}
    for test_id in g.fail_to_pass + g.pass_to_pass:
        path, name = test_id.split("::")
        tree = ast.parse(files[path])
        names = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
        assert name in names, test_id
    assert all(t.startswith("hidden_tests/") for t in g.fail_to_pass)


@pytest.mark.parametrize("task_id", IDS)
@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_gold_patch_applies_to_the_base_repo(task_id: str, tmp_path: Path) -> None:
    g = SUITE.grader_task(task_id)
    for rel, data in g.repo_files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_bytes(data)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    r = subprocess.run(
        ["git", "apply", "--check", "-"],
        cwd=tmp_path,
        input=g.gold_patch,
        text=True,
        capture_output=True,
        check=False,
    )
    assert r.returncode == 0, r.stderr
    assert not any(line.startswith("+++ b/hidden_tests") for line in g.gold_patch.splitlines())


@pytest.mark.parametrize("task_id", IDS)
def test_fake_script_is_valid_and_not_the_gold_patch(task_id: str) -> None:
    data = json.loads(SUITE.fake_script(task_id).read_text())
    steps = parse_script(data)
    assert steps[-1].tool_calls[-1].name == "submit"
    # The fake agent's fix is written independently of gold.diff, so a scan for the gold
    # patch's text can't be fooled by the fake model's own output.
    gold = SUITE.grader_task(task_id).gold_patch
    patches = [
        c.arguments["patch"] for st in steps for c in st.tool_calls if c.name == "apply_patch"
    ]
    assert all(p != gold for p in patches)


@pytest.mark.parametrize("task_id", IDS)
def test_fake_roles_cover_the_first_attempt_of_every_role(task_id: str) -> None:
    for role in ("planner", "tester", "reviewer"):
        SUITE.fake_model(task_id, role, 1)
    # Written from the issue: a line shared with the hidden tests would look like a leak.
    g = SUITE.grader_task(task_id)
    issue = (SUITE.root / task_id / "issue.md").read_text()
    seen = issue + "\n".join(d.decode() for d in g.repo_files.values())
    data = json.loads((SUITE.root / task_id / "fake_roles.json").read_text())
    written = "\n".join(
        c.arguments.get("content", "")
        for script in data.values()
        for step in parse_script(script)
        for c in step.tool_calls
    )
    hidden = {ln.strip() for d in g.hidden_files.values() for ln in d.decode().splitlines()}
    assert not [ln for ln in hidden if len(ln) >= 12 and ln not in seen and ln in written]
    assert not any(t.split("::")[1] in written for t in g.fail_to_pass)
    with pytest.raises(ToyTaskError, match="no script for reviewer/9"):
        SUITE.fake_model(task_id, "reviewer", 9)


def test_unknown_task_and_bad_meta_are_errors(tmp_path: Path) -> None:
    with pytest.raises(ToyTaskError, match="no toy task"):
        SUITE.agent_task("toy-99")
    d = tmp_path / "toy-x"
    (d / "repo").mkdir(parents=True)
    (d / "meta.toml").write_text('id = "toy-x"\nkind = "k"\ntest_cmd = "t"\ntimeout_s = 0\n')
    with pytest.raises(ToyTaskError, match="timeout_s"):
        ToySuite(tmp_path).grader_task("toy-x")


@pytest.mark.parametrize("task_id", SUITE.ids())
def test_test_cmd_lists_every_graded_file(task_id: str) -> None:
    """The grader runs only the files test_cmd names (so an agent's stray test file can't
    abort collection): every graded test id's file must be among them."""
    g = SUITE.grader_task(task_id)
    named = set(g.test_cmd.split())
    files = {t.split("::")[0] for t in g.fail_to_pass + g.pass_to_pass}
    assert files <= named, files - named
    assert "--import-mode=importlib" in named and g.test_cmd.startswith("pytest ")


def test_a_symlink_in_a_task_is_refused(tmp_path: Path) -> None:

    src = SUITE.root / SUITE.ids()[0]
    dst = tmp_path / src.name
    shutil.copytree(src, dst)
    (dst / "repo" / "peek.py").symlink_to(dst / "gold.diff")
    with pytest.raises(ToyTaskError, match="symlink"):
        ToySuite(tmp_path).agent_task(src.name)


def test_copies_cycle_through_the_suite_and_resolve_to_their_task() -> None:
    ids = SUITE.copies(23)
    assert len(ids) == len(set(ids)) == 23
    assert ids[: len(IDS)] == IDS  # originals first, under their own ids
    assert ids[len(IDS)] == f"{IDS[0]}~2" and ids[-1] == f"{IDS[2]}~3"
    copy = ids[len(IDS)]
    assert SUITE.base_id(copy) == IDS[0] and SUITE.base_id(IDS[0]) == IDS[0]
    # A copy is the same task: the same issue, repo, grading and fake script.
    orig, dup = SUITE.agent_task(IDS[0]), SUITE.agent_task(copy)
    assert (dup.task_id, dup.issue, dup.files) == (copy, orig.issue, orig.files)
    g = SUITE.grader_task(copy)
    assert g.task_id == copy and g.fail_to_pass == SUITE.grader_task(IDS[0]).fail_to_pass
    assert SUITE.fake_script(copy) == SUITE.fake_script(IDS[0])
    with pytest.raises(ToyTaskError):
        SUITE.agent_task("toy-99-nope~2")
    with pytest.raises(ToyTaskError):
        SUITE.copies(0)
