"""The statistics against hand-computed values (ADR 0009)."""

from __future__ import annotations

from typing import Any

import pytest

from agentsandbox.eval.compare import markdown, mcnemar, paired, precision_recall


@pytest.mark.parametrize(
    ("b", "c", "p"),
    [
        (0, 0, 1.0),  # no discordant pairs
        (5, 0, 0.0625),  # 2 * 1/32
        (6, 0, 0.03125),
        (0, 6, 0.03125),
        (3, 1, 0.625),  # 2 * (1 + 4)/16
        (4, 4, 1.0),  # capped
    ],
)
def test_mcnemar_exact(b: int, c: int, p: float) -> None:
    assert mcnemar(b, c) == pytest.approx(p)


def doc(*resolved: str) -> dict[str, Any]:
    return {"records": [{"task_id": t, "class": c} for t, c in zip("abc", resolved, strict=False)]}


def test_paired_counts_only_the_tasks_where_the_two_differ() -> None:
    a = doc("resolved", "tests_fail", "resolved")
    b = doc("resolved", "resolved", "no_patch")
    assert paired(a, b) == (1, 1, 1.0)
    with pytest.raises(ValueError, match="different tasks"):
        paired(a, doc("resolved"))


def test_precision_and_recall_as_counts() -> None:
    said = [True, True, True, False, False]
    resolved = [True, False, False, True, False]
    assert precision_recall(said, resolved) == ("1/3", "1/2")
    assert precision_recall([False], [False]) == ("0/0", "0/0")


def test_runs_of_different_setups_are_not_compared() -> None:
    keys = ("model", "run_git_commit", "prompts", "budgets", "task_count", "runtime", "dataset")
    base = dict.fromkeys((*keys, "lost_spend_usd", "run_id"), "a")
    with pytest.raises(ValueError, match="run_git_commit"):
        markdown([("x", base), ("y", {**base, "run_git_commit": "b"})])
    with pytest.raises(ValueError, match="no results"):
        markdown([])
