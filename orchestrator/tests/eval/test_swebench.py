from __future__ import annotations

import io
import json
import tarfile
from collections import Counter
from pathlib import Path

import pytest

from agentsandbox.eval.prepare import split_row, verdict
from agentsandbox.eval.subset import SEEN, UNUSABLE, quotas, sample
from agentsandbox.eval.swebench import HELDOUT, REPOS, SwebenchSuite, subset_ids
from agentsandbox.workflow.ops import TestRun
from agentsandbox.workflow.runners import RUNNERS

# Sizes of SWE-bench Verified's repos.
SIZES = {"django": 231, "sympy": 75, "sphinx": 44, "mpl": 34, "sklearn": 32, "astropy": 22}
SIZES |= {"xarray": 22, "pytest": 19, "pylint": 10, "requests": 8, "seaborn": 2, "flask": 1}


def test_quotas_are_proportional_and_exact() -> None:
    q = quotas(SIZES, 50)
    assert sum(q.values()) == 50
    assert q["django"] == 23 and q["sympy"] == 8 and q["seaborn"] == q["flask"] == 0


def test_sample_is_stable_and_replaces_within_a_repo() -> None:
    repo_of = {f"{r}-{i}": r for r, size in SIZES.items() for i in range(size)}
    first = sample(repo_of, 50)
    assert first == sample(dict(reversed(repo_of.items())), 50) and len(set(first)) == 50
    bad = next(i for i in first if i.startswith("django"))
    second = sample(repo_of, 50, unusable=[bad])
    assert set(first) - set(second) == {bad}
    (new,) = set(second) - set(first)
    assert new.startswith("django")
    with pytest.raises(ValueError, match="usable tasks"):
        sample({"a-1": "a"}, 1, unusable=["a-1"])


def test_the_committed_subset() -> None:
    ids = subset_ids()
    assert len(set(ids)) == 50 and ids == sorted(ids)
    assert Counter(i.split("__")[0] for i in ids)["django"] == 23
    assert {r.runner for r in REPOS.values()} <= set(RUNNERS)


def test_the_heldout_tasks_were_never_seen() -> None:
    held = subset_ids(HELDOUT)
    assert len(set(held)) == 150 and held == sorted(held)
    assert not set(held) & {*subset_ids(), *SEEN, *UNUSABLE}
    assert {i.split("__")[0] for i in held} <= {r.split("/")[0] for r in REPOS}


def test_the_agents_side_never_holds_hidden_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = {
        "instance_id": "a__b-1",
        "repo": "psf/requests",
        "image": "x",
        "problem_statement": "broken",
        "patch": "GOLD",
        "test_patch": "HIDDEN",
        "hints_text": "HINT",
        "FAIL_TO_PASS": "F2P",
        "eval_script": "SCRIPT",
    }
    agent, grader = split_row(row)
    assert set(agent) == {"task_id", "repo", "image", "issue"}
    assert grader == {"gold_patch": "GOLD", "test_patch": "HIDDEN"}
    (tmp_path / "agent").mkdir()
    (tmp_path / "repos").mkdir()
    (tmp_path / "agent" / "a__b-1.json").write_text(json.dumps(agent))
    with tarfile.open(tmp_path / "repos" / "a__b-1.tar", "w") as tar:
        info = tarfile.TarInfo("src/a.py")
        info.size = 2
        tar.addfile(info, io.BytesIO(b"x\n"))
        link = tarfile.TarInfo("link")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
        tar.addfile(link)
    # No `grader/` directory exists here, so touching it would fail.
    task = SwebenchSuite(tmp_path).agent_task("a__b-1")
    assert task.issue == "broken" and dict(task.files) == {"src/a.py": b"x\n"}


def run(**statuses: str) -> TestRun:
    lines = "\n".join(f"{s} t.py::{t}" for t, s in statuses.items())
    return TestRun(f"= short test summary info =\n{lines}\n", None, "pytest")


def test_verdict() -> None:
    base, broken = run(a="PASSED"), run(a="PASSED", b="FAILED")
    good = verdict("/workspace/x.py", base, broken, run(a="PASSED", b="PASSED"))
    assert good["ok"] and good["gained"] == 1
    old = verdict("/testbed.orig/x.py", base, broken, run(a="PASSED", b="PASSED"))
    assert "not the workspace copy" in old["problems"][0]
    assert not verdict("/workspace/x.py", base, broken, broken)["ok"]
    assert not verdict("/workspace/x.py", base, broken, run(a="FAILED", b="PASSED"))["ok"]
    cut = TestRun(run(a="PASSED", b="PASSED").output, "timeout", "pytest")
    assert "cut short" in verdict("/workspace/x.py", base, broken, cut)["problems"][0]
