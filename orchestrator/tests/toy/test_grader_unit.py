"""Grader helpers that need no sandbox."""

from __future__ import annotations

from agentsandbox.eval.toy import parse_statuses, patch_paths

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
    assert parse_statuses("print says PASSED tests/x.py::t\n  PASSED tests/y.py::t\n") == {}


def test_patch_paths() -> None:
    patch = (
        "diff --git a/pkg/mod.py b/pkg/mod.py\n--- a/pkg/mod.py\n+++ b/pkg/mod.py\n"
        "diff --git a/conftest.py b/conftest.py\nnew file mode 100644\n"
    )
    assert patch_paths(patch) == {"pkg/mod.py", "conftest.py"}
