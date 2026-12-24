"""How each kind of repo runs its tests (ADR 0009): the command, the statuses in its output,
and one test's failure. Every runner names tests like pytest does, `path::name`, so the
checks don't care which one ran. A runner that finds no test must report none: a missing
result is never a pass.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from agentsandbox.workflow import pytests
from agentsandbox.workflow.pytests import CONFLICT, FAILURE_LINES


@dataclass(frozen=True)
class Runner:
    command: Callable[[Sequence[str]], list[str]]
    parse: Callable[[str], dict[str, str]]
    excerpt: Callable[[str, str], str]  # (output, test id)


def _pytest(targets: Sequence[str]) -> list[str]:
    """The repo's own way: its conftest and settings count (the checks restore their base
    version). `python -m` puts the workspace first on the import path. `-rA` is spelled out
    for old versions, and `--color=no` overrides repos that turn colour on."""
    return [
        *("python", "-m", "pytest", "-rfEsxXp", "--color=no", "-p", "no:cacheprovider"),
        *("--continue-on-collection-errors", *(f"./{t}" for t in targets)),
    ]


def _merged(script: str, targets: Sequence[str]) -> list[str]:
    """These runners report on stderr."""
    return ["sh", "-c", f'exec {script} "$@" 2>&1', "sh", *targets]


def _tail(text: str) -> str:
    return "\n".join(text.strip().splitlines()[-FAILURE_LINES:])[-4000:]


def _add(out: dict[str, str], test_id: str, status: str) -> None:
    out[test_id] = status if out.get(test_id, status) == status else CONFLICT


# --- Django: `test_x (app.tests.Class) ... ok`; from Python 3.11 the name is repeated inside
# the brackets. A docstring's first line comes between the name and the result.

_DJ_ROOT = "tests/"
_DJ_NAME = re.compile(r"^\s*([\w.]+) \(([\w.]+)\)")
_DJ_RESULT = re.compile(
    r"(?:^|\.\.\. ?|\s)(ok|FAIL|ERROR|skipped\b.*|expected failure|unexpected success)$"
)
_DJ_SECTION = re.compile(r"^(FAIL|ERROR): ([\w.]+) \(([\w.]+)\)", re.MULTILINE)
_DJ_STATUS = {
    "ok": "PASSED",
    "FAIL": "FAILED",
    "ERROR": "ERROR",
    "expected failure": "XFAIL",
    "unexpected success": "FAILED",
}


def _django(targets: Sequence[str]) -> list[str]:
    labels = [
        t.removeprefix(_DJ_ROOT).removesuffix(".py").replace("/", ".")
        for t in targets
        if t.startswith(_DJ_ROOT)  # anything else can't be named as a label
    ]
    script = "python tests/runtests.py --verbosity 2 --settings=test_sqlite --parallel 1"
    # Without labels it would run the whole suite.
    return _merged(script, labels) if labels else ["true"]


def _dj_id(name: str, where: str) -> str:
    parts = where.split(".")
    if parts[-1] == name and len(parts) > 1:
        parts.pop()
    return f"{_DJ_ROOT}{'/'.join(parts[:-1])}.py::{parts[-1]}::{name}"


def parse_django(output: str) -> dict[str, str]:
    out: dict[str, str] = {}
    current: str | None = None
    for line in output.splitlines():
        if line.startswith("====="):  # the failure sections: names repeat there
            break
        if (m := _DJ_NAME.match(line)) is not None:
            failed_import = "_FailedTest" in m.group(2)  # reported from its section below
            current = None if failed_import else _dj_id(m.group(1), m.group(2))
        if current is None or (r := _DJ_RESULT.search(line)) is None:
            continue
        _add(out, current, _DJ_STATUS.get(r.group(1), "SKIPPED"))
        # Printed text can end in "ok" too. After a result, only a new name counts.
        current = None
    # Subtests report only here, and so does a test whose result line was garbled.
    for m in _DJ_SECTION.finditer(output):
        out[_dj_section_id(output, m)] = "FAILED" if m.group(1) == "FAIL" else "ERROR"
    return out


def _dj_section_id(output: str, m: re.Match[str]) -> str:
    """A test's id, or the path of a file that couldn't be imported (from its traceback)."""
    if "_FailedTest" not in m.group(3):
        return _dj_id(m.group(2), m.group(3))
    name = m.group(2).rpartition(".")[2]
    end = output.find("\n=====", m.end())
    section = output[m.start() : end if end >= 0 else len(output)]
    path = re.search(rf'File "/workspace/(\S+/{re.escape(name)}\.py)"', section)
    return path.group(1) if path else f"{_DJ_ROOT}{name}.py"


def _django_excerpt(output: str, test_id: str) -> str:
    for m in _DJ_SECTION.finditer(output):
        if _dj_section_id(output, m) == test_id:
            end = output.find("\n=====", m.end())
            return _tail(output[m.start() : end if end >= 0 else len(output)])
    return _tail(output)


# --- SymPy: `path.py[8]`, then `test_x ok` per test; F failed, E error, f expected failure,
# X unexpected pass, s skipped.

_SY_FILE = re.compile(r"^(\S+\.py)\[(\d+|\?)\]")
_SY_TEST = re.compile(r"^(test\w*) (ok|F|E|f|X|s|T|K|w)\b")
_SY_STATUS = {"ok": "PASSED", "F": "FAILED", "E": "ERROR", "f": "XFAIL", "X": "FAILED"}


def _sympy(targets: Sequence[str]) -> list[str]:
    # `bin/test` matches substrings of paths, so `-something` can't be an option only with `./`,
    # which would match nothing. Such a name is dropped instead: it then counts as not run.
    paths = [t for t in targets if not t.startswith("-")]
    return _merged("python bin/test -C --verbose", paths) if paths else ["true"]


def parse_sympy(output: str) -> dict[str, str]:
    out: dict[str, str] = {}
    path: str | None = None
    for line in output.splitlines():
        if line.startswith("_____"):
            break
        if (m := _SY_FILE.match(line)) is not None:
            path = m.group(1)
            if m.group(2) == "?":
                out[path] = "ERROR"
        elif path is not None and (t := _SY_TEST.match(line)) is not None:
            _add(out, f"{path}::{t.group(1)}", _SY_STATUS.get(t.group(2), "SKIPPED"))
    return out


def _sympy_excerpt(output: str, test_id: str) -> str:
    path, _, name = test_id.partition("::")
    head = re.search(rf"^_+ {re.escape(path)}:{re.escape(name)} _+$", output, re.MULTILINE)
    if head is None:
        return _tail(output)
    end = output.find("\n_____", head.end())
    return _tail(output[head.end() : end if end >= 0 else len(output)])


RUNNERS: Mapping[str, Runner] = {
    # The toy suite's stricter command, unchanged since M6.
    "toy": Runner(pytests.command, pytests.parse_statuses, pytests.failure_excerpt),
    "pytest": Runner(_pytest, pytests.parse_statuses, pytests.failure_excerpt),
    "django": Runner(_django, parse_django, _django_excerpt),
    "sympy": Runner(_sympy, parse_sympy, _sympy_excerpt),
}
