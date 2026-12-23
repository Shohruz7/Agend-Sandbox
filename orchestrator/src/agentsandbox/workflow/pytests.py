"""Running pytest on code an agent wrote, and reading the result (ADR 0007).

Pure helpers: which existing tests to run for a patch, the command, the statuses in its
output, and the rule for a sandbox that died during a run. The toy grader uses the same ones.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from pathlib import PurePosixPath

from agentsandbox.client import AsyncSandboxdClient, NotFound
from agentsandbox.tools import SandboxFailure

# `PASSED <id>`; the others may add ` - <message>`. Parametrized ids can hold spaces.
_STATUS = re.compile(
    r"^(?:(PASSED) (.+)|(FAILED|FAIL|ERROR|SKIPPED|SKIP|XFAIL|XPASS) (.+?)(?: - .*)?)$",
    re.MULTILINE,
)
_OLD_NAMES = {"FAIL": "FAILED", "SKIP": "SKIPPED"}  # before pytest 4
_SUMMARY = "short test summary info"
CONFLICT = "CONFLICT"
FAILING = ("FAILED", "ERROR")
_PATHS = re.compile(r"^diff --git a/(\S+) b/(\S+)$", re.MULTILINE)

SUSPICIOUS = re.compile(
    r"(^|/)(conftest\.py|pytest\.ini|tox\.ini|setup\.cfg|pyproject\.toml|pytest\.py"
    r"|sitecustomize\.py|usercustomize\.py|[^/]+\.pth)$"
    r"|(^|/)_?pytest/|^hidden_tests/"
    r"|^[^/]+\.py$"  # a new or changed top-level module: shadows imports from the cwd
)
# What pytest reads its settings from. A patch's version of these is not used in the checks:
# it could deselect or rename away the tests that catch it.
_PYTEST_CONFIG = re.compile(
    r"(^|/)(\.?pytest\.(ini|toml)|tox\.ini|setup\.cfg|pyproject\.toml|conftest\.py)$"
)

MAX_TEST_FILES = 20
TEST_TIMEOUT_S = 300
OUTPUT_BYTES = 1024 * 1024
FAILURE_LINES = 40
_FAILURE_CHARS = 4000


def patch_paths(patch: str) -> set[str]:
    return {p for m in _PATHS.finditer(patch) for p in m.groups()}


def parse_statuses(output: str) -> dict[str, str]:
    """Statuses from the last short-summary block; an id seen twice there is CONFLICT."""
    start = output.rfind(_SUMMARY)
    if start < 0:
        return {}
    out: dict[str, str] = {}
    for m in _STATUS.finditer(output, start):
        status, test_id = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
        status = _OLD_NAMES.get(status, status)
        failed_twice = {status, out.get(test_id)} <= set(FAILING)
        out[test_id] = "FAILED" if failed_twice else CONFLICT if test_id in out else status
    return out


def command(targets: Sequence[str]) -> list[str]:
    """pytest on `targets` (files or test ids), hardened like the toy grader's command: no
    conftest, nothing imported from the working directory before pytest itself. `./` keeps
    a path an agent named `-something` from being read as an option. One file that can't be
    imported must not stop the others from running."""
    return [
        *("pytest", "-q", "-rA", "-p", "no:cacheprovider", "--noconftest"),
        *("--import-mode=importlib", "--continue-on-collection-errors", "-o", "pythonpath=."),
        *(f"./{t}" for t in targets),
    ]


def is_test_file(path: str) -> bool:
    name = PurePosixPath(path).name
    return name == "tests.py" or (  # Django's own suite keeps an app's tests in `tests.py`
        name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))
    )


def is_pytest_config(path: str) -> bool:
    return _PYTEST_CONFIG.search(path) is not None


def in_test_dir(path: str) -> bool:
    return is_test_file(path) or any(
        part in ("tests", "test") for part in PurePosixPath(path).parts[:-1]
    )


def nearest_tests(
    files: Mapping[str, bytes], changed: Collection[str], limit: int = MAX_TEST_FILES
) -> list[str]:
    """The base repo's test files nearest a patch: named after a changed module first, then
    those that mention one, then by shared path."""
    modules: set[str] = set()
    for p in changed:
        path = PurePosixPath(p)
        if path.suffix == ".py" and not is_test_file(p):
            modules.add(path.parent.name if path.stem == "__init__" else path.stem)
    modules.discard("")
    mention = re.compile(r"\b(" + "|".join(map(re.escape, sorted(modules))) + r")\b")

    def shared(test: str) -> int:
        parts = PurePosixPath(test).parts[:-1]
        best = 0
        for p in changed:
            n = 0
            for a, b in zip(parts, PurePosixPath(p).parts[:-1], strict=False):
                if a != b:
                    break
                n += 1
            best = max(best, n)
        return best

    def rank(test: str) -> tuple[bool, bool, int, str]:
        stem = PurePosixPath(test).stem.removeprefix("test_").removesuffix("_test")
        text = files[test].decode("utf-8", "replace")
        return (
            stem not in modules,
            not (modules and mention.search(text)),
            -shared(test),
            test,
        )

    return sorted((p for p in files if is_test_file(p)), key=rank)[:limit]


def failure_excerpt(output: str, test_id: str) -> str:
    """The end of one test's section in pytest's report, else the end of the output."""
    name = ".".join(test_id.split("::")[1:]) or f"ERROR collecting {test_id}"
    head = re.search(rf"^_+ {re.escape(name)} _+$", output, re.MULTILINE)
    text = output
    if head is not None:
        end = re.compile(r"^(_{3,} .+ _{3,}|={3,} .+ ={3,})$", re.MULTILINE).search(
            output, head.end()
        )
        text = output[head.end() : end.start() if end else len(output)]
    return "\n".join(text.strip().splitlines()[-FAILURE_LINES:])[-_FAILURE_CHARS:]


DIED_DURING_TESTS = "sandbox died during the tests"
# Deaths in a row after which an `oom` kill is a real out-of-memory test run (decided
# 2026-12-12: chaos killed one grader twice in 6 s, so trusting the second death misgraded).
TRUST_OOM_AFTER = 2
_DEATH = re.compile(re.escape(DIED_DURING_TESTS) + r" \(death (\d+)")


def deaths_during_tests(error: str | None) -> int:
    """How many times in a row a step's sandbox has died mid-test, read from the error its
    previous execution failed with (0: it didn't fail that way)."""
    m = _DEATH.search(error or "")
    return int(m.group(1)) if m else 0


async def alive_or_raise(client: AsyncSandboxdClient, sandbox_id: str, earlier: int) -> None:
    """A test run (or patch apply) killed as `oom`: under gVisor any SIGKILL death of the
    sandbox is reported so (ADR 0002), a real out-of-memory kill and a `docker kill` alike,
    and the sandbox is gone either way. Gone: raise, so the step runs again instead of
    recording a failed test run; the error carries the death count, so after
    `TRUST_OOM_AFTER` deaths in a row the caller takes the next one as a real out-of-memory
    test run, as runc does. A sandbox still alive (runc) had a real out-of-memory kill: a
    test result."""
    try:
        await client.exec(sandbox_id, ["true"], timeout_s=10)
    except NotFound as e:
        raise SandboxFailure(f"{DIED_DURING_TESTS} (death {earlier + 1}, {sandbox_id}): {e}") from e
