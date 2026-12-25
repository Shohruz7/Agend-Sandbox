"""Choosing tests near a patch and reading pytest's output."""

from __future__ import annotations

from agentsandbox.workflow.ops import Change, parse_raw_diff
from agentsandbox.workflow.pytests import (
    FAILURE_LINES,
    command,
    failure_excerpt,
    in_test_dir,
    is_test_file,
    nearest_tests,
)


def test_nearest_tests_name_then_mention_then_path() -> None:
    files = {
        "a/core.py": b"",
        "b/tests/test_far.py": b"import os",
        "a/tests/test_near.py": b"import os",
        "b/tests/test_uses.py": b"from a.core import f",
        "tests/core_test.py": b"",
    }
    got = nearest_tests(files, {"a/core.py"})
    assert got == [
        "tests/core_test.py",
        "b/tests/test_uses.py",
        "a/tests/test_near.py",
        "b/tests/test_far.py",
    ]
    assert nearest_tests(files, {"a/core.py"}, limit=1) == ["tests/core_test.py"]
    # A patch without a Python module still runs something, and the order is stable.
    assert nearest_tests(files, {"README"}) == sorted(f for f in files if is_test_file(f))


def test_a_package_counts_by_its_directory_name() -> None:
    files = {"tests/test_other.py": b"", "tests/test_pager.py": b""}
    assert nearest_tests(files, {"pager/__init__.py"})[0] == "tests/test_pager.py"


def test_which_files_are_tests() -> None:
    assert is_test_file("x/test_a.py") and is_test_file("a_test.py")
    assert not is_test_file("tests/helpers.py") and not is_test_file("test_a.txt")
    assert in_test_dir("tests/helpers.py") and not in_test_dir("src/latest/x.py")


def test_a_target_is_never_an_option() -> None:
    assert command(["-p.py"])[-1] == "./-p.py"


def test_failure_excerpt_is_the_tests_own_section() -> None:
    out = "\n".join(
        [
            "=================== FAILURES ===================",
            "_______________ test_a _______________",
            *(f"line {i}" for i in range(100)),
            "_______________ TestX.test_b[1] _______________",
            "b's own",
            "=========== short test summary info ===========",
            "FAILED t.py::test_a",
        ]
    )
    a = failure_excerpt(out, "t.py::test_a").splitlines()
    assert len(a) == FAILURE_LINES and a[-1] == "line 99"
    assert failure_excerpt(out, "t.py::TestX::test_b[1]") == "b's own"
    assert "short test summary" in failure_excerpt(out, "t.py::unknown")  # the end instead


def test_raw_diff_keeps_status_and_file_kind() -> None:
    raw = (
        ":000000 100644 0000000 abc A\0new file.py\0"
        ":100644 120000 abc def T\0link.py\0"
        ":100644 000000 abc 0000000 D\0gone.py\0"
    )
    assert parse_raw_diff(raw) == [
        Change("new file.py", "A", regular=True, blob="abc"),
        Change("link.py", "T", regular=False, blob="def", mode="120000"),
        Change("gone.py", "D", regular=False, blob="0000000", mode="000000"),
    ]
    assert parse_raw_diff("") == []
