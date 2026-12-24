"""Parsers against real output of Django 4.2's and SymPy 1.11's runners, with planted
failures (tests/fixtures/test_output)."""

from __future__ import annotations

from pathlib import Path

from agentsandbox.workflow.runners import RUNNERS, parse_django, parse_sympy

OUT = Path(__file__).parents[1] / "fixtures" / "test_output"
DJANGO, SYMPY = (OUT / "django.txt").read_text(), (OUT / "sympy.txt").read_text()


def test_django_statuses() -> None:
    got = parse_django(DJANGO)
    zed = "tests/utils_tests/test_text.py::Zed::"
    assert {t.removeprefix(zed): s for t, s in got.items() if t.startswith(zed)} == {
        "test_doc_ok": "PASSED",  # its result follows a docstring line
        "test_err": "ERROR",
        "test_fail": "FAILED",
        "test_skip": "SKIPPED",
        "test_sub": "FAILED",  # only a subtest failed
        "test_xf": "XFAIL",
    }
    assert got["tests/utils_tests/test_broken.py"] == "ERROR"  # couldn't be imported
    assert len(got) == 22  # "Ran 22 tests"


def test_django_before_python_311_and_noise() -> None:
    out = (
        "test_a (app.tests.T) ... ok\n"
        "test_b (app.tests.T)\nIt works ok\nReally. ... FAIL\n"
        "test_c (app.tests.T) ... Internal Server Error: /x/\nok\n"
        "test_d (app.tests.T) ... unexpected success\n"
        "\n======================================================================\n"
        "FAIL: test_b (app.tests.T)\nIt works ok\n-----\nAssertionError: 1 != 2\n"
        "\n======================================================================\n"
        "ERROR: app.test_z (unittest.loader._FailedTest)\n-----\n"
        '  File "/workspace/tests/app/test_z.py", line 1, in <module>\n'
    )
    t = "tests/app/tests.py::T::"
    assert parse_django(out) == {
        t + "test_a": "PASSED",
        t + "test_b": "FAILED",
        t + "test_c": "PASSED",
        t + "test_d": "FAILED",
        "tests/app/test_z.py": "ERROR",
    }
    assert RUNNERS["django"].excerpt(out, t + "test_b").endswith("AssertionError: 1 != 2")


def test_sympy_statuses() -> None:
    got = parse_sympy(SYMPY)
    cache = "sympy/core/tests/test_cache.py::"
    assert got["sympy/core/tests/test_brk.py"] == "ERROR"
    assert got[cache + "test_cacheit_doc"] == "PASSED"
    assert got[cache + "test_zz_fail"] == "FAILED" and got[cache + "test_zz_err"] == "ERROR"
    assert got[cache + "test_zz_xf"] == "XFAIL" and got[cache + "test_zz_xp"] == "FAILED"
    assert got["sympy/core/tests/test_truediv.py::test_ibasic"] == "PASSED"
    assert "assert 1 == 2" in RUNNERS["sympy"].excerpt(SYMPY, cache + "test_zz_fail")


def test_a_cut_off_run_reports_only_what_finished() -> None:
    cut = DJANGO[: DJANGO.index("test_fail (")] + "test_fail (utils_tests.test_text.Zed.test_fail)"
    assert "tests/utils_tests/test_text.py::Zed::test_fail" not in parse_django(cut)
    assert parse_django("") == parse_sympy("") == {}


def test_commands() -> None:
    assert RUNNERS["django"].command(["tests/app/tests.py", "tests/a/b/test_c.py"])[-2:] == [
        "app.tests",
        "a.b.test_c",
    ]
    # Without a usable target these would run the whole suite.
    assert RUNNERS["django"].command(["django/test_x.py"]) == ["true"]
    assert RUNNERS["sympy"].command(["-x/test_a.py"]) == ["true"]
    assert RUNNERS["pytest"].command(["-k.py"])[-1] == "./-k.py"


def test_old_pytest() -> None:
    """pytest 3.3 (astropy-7166) says FAIL and SKIP, and prints the summary first."""
    out = (OUT / "pytest-3.3.txt").read_text()
    assert RUNNERS["pytest"].parse(out) == {
        "test_o.py::test_bad": "FAILED",
        "test_brk.py": "ERROR",
        "test_o.py::test_err": "ERROR",
        "[1] test_o.py:9: why": "SKIPPED",
        "test_o.py::test_x": "XFAIL",
        "test_o.py::test_ok": "PASSED",
        "test_o.py::test_p[a b]": "PASSED",
        "test_o.py::test_p[c]": "PASSED",
    }
    assert "assert 1 == 2" in RUNNERS["pytest"].excerpt(out, "test_o.py::test_bad")


def test_pytest_command_overrides_a_repos_colour_setting() -> None:
    cmd = RUNNERS["pytest"].command(["test_a.py"])
    assert "--color=no" in cmd and "-rA" not in cmd  # `A` is unknown to old versions
