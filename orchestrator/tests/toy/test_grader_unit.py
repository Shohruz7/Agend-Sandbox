"""Grader helpers that need no sandbox."""

from __future__ import annotations

import pytest

from agentsandbox.eval.toy import _SUSPICIOUS, CONFLICT, parse_statuses, patch_paths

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
    assert bool(_SUSPICIOUS.search(path)) is flagged


def test_patch_paths() -> None:
    patch = (
        "diff --git a/pkg/mod.py b/pkg/mod.py\n--- a/pkg/mod.py\n+++ b/pkg/mod.py\n"
        "diff --git a/conftest.py b/conftest.py\nnew file mode 100644\n"
    )
    assert patch_paths(patch) == {"pkg/mod.py", "conftest.py"}
