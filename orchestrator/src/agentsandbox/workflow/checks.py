"""The two steps where code, not an agent, runs tests (ADR 0006, 0007).

- `check_patch`: does the patch apply, does it break existing tests near it, do the tests
  the coder added pass? Its snapshot (base plus patch) is where the tester and reviewer start.
- `verify_tests`: collect the tester's new test files and run them on the patched and the
  base code. Nothing the tester claimed is used.

Every pytest run gets its own fresh sandbox, one after the other. The code under test is
untrusted, so a result that is missing or unreadable is never read as a pass. It can still
forge pytest's output from inside the process; the reports list `suspicious` paths, as the
toy grader does. Both steps return plain JSON, which becomes the step's output.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from pathlib import PurePosixPath
from typing import Any

from agentsandbox.workflow.ops import AgentWorkspaceError, Change, TestRun, Workspace
from agentsandbox.workflow.pytests import (
    CONFLICT,
    FAILING,
    MAX_TEST_FILES,
    SUSPICIOUS,
    deaths_during_tests,
    in_test_dir,
    is_pytest_config,
    is_test_file,
    nearest_tests,
)
from agentsandbox.workflow.steps import StepRunner

_BAD = (*FAILING, CONFLICT)
Prepare = Callable[[Workspace], Awaitable[None]]
RERUNS = 3
# A new test that fails on the base is the normal case, so one more run confirms it.
BASE_RERUNS = 1
MAX_FAILURES = 10  # with output; feedback shows no more
MAX_NEW_FILES = 10
MAX_NEW_FILE_BYTES = 64 * 1024
MAX_CODER_FILES = 100


class _Runner:
    """Runs a list of test files from a snapshot, after `prepare` has readied the files."""

    def __init__(self, steps: StepRunner) -> None:
        self.steps = steps
        self.deaths = deaths_during_tests(steps.previous_error)

    async def run(self, start: str, prepare: Prepare, targets: Sequence[str]) -> TestRun:
        if not targets:
            return TestRun("", None)
        await self.steps.restart_from(start)
        ws = await self.steps.sandbox()
        await prepare(ws)
        return await ws.run_tests(targets, self.deaths)

    async def flaky(
        self, start: str, prepare: Prepare, targets: Sequence[str], failing: set[str], reruns: int
    ) -> set[str]:
        """Which of `failing` pass in a rerun. The whole list runs again, from the start: a
        test that fails only after another one, every time, is not flaky."""
        out: set[str] = set()
        for _ in range(reruns):
            if not failing - out:
                break
            now = (await self.run(start, prepare, targets)).statuses
            out |= {t for t in failing if _passed(t, now)}
        return out


def _passed(test_id: str, statuses: Mapping[str, str]) -> bool:
    if "::" in test_id:
        return statuses.get(test_id) == "PASSED"
    # A file that failed to import: fine now if it isn't listed and its tests are.
    return test_id not in statuses and any(_file_of(t) == test_id for t in statuses)


def _counts(statuses: Mapping[str, str]) -> dict[str, int]:
    return {
        "passed": sum(s == "PASSED" for s in statuses.values()),
        "failed": sum(s in _BAD for s in statuses.values()),
    }


def _killed(**runs: TestRun) -> str | None:
    """Which runs were cut short, if any."""
    cut = [f"{name}: {r.killed}" for name, r in runs.items() if r.killed]
    return f"test run cut short ({'; '.join(cut)})" if cut else None


async def _nothing(ws: Workspace) -> None:
    return None


def _file_of(test_id: str) -> str:
    return test_id.split("::", 1)[0]


async def check_patch(
    steps: StepRunner,
    files: Mapping[str, bytes],
    patch: str,
    base_snapshot: str,
    base_sha: str,
) -> dict[str, Any]:
    """The test check. `files` is the base repo."""
    try:
        return await _check_patch(steps, files, patch, base_snapshot, base_sha)
    except AgentWorkspaceError as e:  # the patched repo can't even be read or restored
        return {"applied": False, "error": str(e)}


async def _check_patch(
    steps: StepRunner,
    files: Mapping[str, bytes],
    patch: str,
    base_snapshot: str,
    base_sha: str,
) -> dict[str, Any]:
    await steps.restart_from(base_snapshot)
    ws = await steps.sandbox()
    error = await ws.apply_patch(patch)
    if error is not None:
        return {"applied": False, "error": error}
    snapshot = await steps.snapshot(ws)
    await steps.crash("after_snapshot")
    changes = await ws.changes(base_sha)
    changed = {c.path: c.blob for c in changes}
    diff_hash = await ws.diff_hash(base_sha)

    # Existing tests run in their base version, so editing or deleting one can't make it
    # pass. The edited files run too, for the tests the coder added to them.
    edited = [c.path for c in changes if c.status == "M" and c.regular and is_test_file(c.path)]
    existing = [*edited, *(p for p in nearest_tests(files, changed) if p not in edited)]
    existing = existing[:MAX_TEST_FILES]
    added = [c.path for c in changes if c.status == "A" and c.regular and is_test_file(c.path)]
    own_files = [*(p for p in edited if p in existing), *added[:MAX_CODER_FILES]]
    restored = sorted(p for p in files if p in changed and in_test_dir(p))
    configured = pytest_config(files, changed)

    async def original_tests(ws: Workspace) -> None:
        await configured(ws)
        await ws.write_files({p: files[p] for p in restored})

    tests = _Runner(steps)
    patched = await tests.run(snapshot, original_tests, existing)
    base = await tests.run(base_snapshot, _nothing, existing)
    after, before = patched.statuses, base.statuses
    # A test that passed on the base and is missing now counts too: the run was cut short,
    # or the patch stopped it from being collected.
    regressed = {t for t, s in before.items() if s == "PASSED" and after.get(t) != "PASSED"}
    flaky = await tests.flaky(
        snapshot, original_tests, existing, regressed, 0 if patched.killed else RERUNS
    )

    mine = await tests.run(snapshot, configured, own_files)
    own = {
        t: s
        for t, s in mine.statuses.items()
        if _file_of(t) in added or (t not in before and _file_of(t) not in before)
    }
    own_failing = {t for t, s in own.items() if s in _BAD}
    if mine.killed:  # files whose tests never got to report
        own_failing |= set(own_files) - {_file_of(t) for t in own}
    else:
        flaky |= await tests.flaky(snapshot, configured, own_files, own_failing, RERUNS)
    regressions, own_failed = sorted(regressed - flaky), sorted(own_failing - flaky)
    return {
        "applied": True,
        "error": _killed(patched=patched, base=base, added=mine),
        "snapshot_id": snapshot,
        "diff_hash": diff_hash,
        "changed": changed,
        "existing": {
            **_counts(after),
            "regressions": regressions,
            "passed_before": sum(s == "PASSED" for s in before.values()),
        },
        "coder_tests": {**_counts(own), "failing": own_failed},
        "flaky": sorted(flaky),
        "restored": restored,
        "suspicious": sorted(p for p in changed if SUSPICIOUS.search(p)),
        "failures": _failures(patched, regressions, "existing test", {})
        + _failures(mine, own_failed, "test you added", {}),
    }


def pytest_config(files: Mapping[str, bytes], changed: Collection[str]) -> Prepare:
    """Put pytest's settings back to the base repo's."""
    ours = [p for p in changed if is_pytest_config(p)]

    async def prepare(ws: Workspace) -> None:
        await ws.remove_files(sorted(p for p in ours if p not in files))
        await ws.write_files({p: files[p] for p in ours if p in files})

    return prepare


def _failures(
    run: TestRun, ids: Sequence[str], source: str, code: Mapping[str, str]
) -> list[dict[str, Any]]:
    return [
        {
            "id": t,
            "source": source,
            "output": run.excerpt(t),
            "code": code.get(_file_of(t)),
        }
        for t in ids[:MAX_FAILURES]
    ]


async def _collect(
    ws: Workspace, base_sha: str, coder_files: Mapping[str, str]
) -> tuple[dict[str, str], list[str]]:
    """The tester's new test files as text, and every other path it changed (dropped).
    `coder_files` is the patch: path to git's id of the content."""
    try:
        changes = await ws.changes(base_sha)
    except AgentWorkspaceError:
        return {}, ["(the tester broke the repository; nothing could be read)"]
    kept: dict[str, str] = {}
    dropped = sorted(set(coder_files) - {c.path for c in changes})  # reverted
    for c in changes:
        if coder_files.get(c.path) == c.blob:
            continue  # the patch itself
        new = c.path not in coder_files and len(kept) < MAX_NEW_FILES
        data = await _new_test(ws, c) if new else None
        if data is None:
            dropped.append(c.path)
        else:
            kept[c.path] = data
    return kept, sorted(dropped)


async def _new_test(ws: Workspace, c: Change) -> str | None:
    if c.status != "A" or not c.regular or not is_test_file(c.path) or "\ufffd" in c.path:
        return None
    if PurePosixPath(c.path).name == "tests.py":  # ADR 0006 allows only `test_*.py` and `*_test.py`
        return None
    try:
        data = await ws.read_file(c.path)
    except AgentWorkspaceError:  # e.g. larger than sandboxd reads
        return None
    if len(data) > MAX_NEW_FILE_BYTES:
        return None
    try:
        return data.decode()
    except UnicodeDecodeError:
        return None


def no_new_tests(**fields: Any) -> dict[str, Any]:
    """A report with no evidence; `fields` say why."""
    return {
        "tests": [],
        "flaky": [],
        "broken": [],
        "dropped": [],
        "error": None,
        "failures": [],
        **fields,
    }


async def verify_tests(
    steps: StepRunner,
    files: Mapping[str, bytes],
    tester_snapshot: str,
    patched_snapshot: str,
    base_snapshot: str,
    base_sha: str,
    coder_files: Mapping[str, str],
) -> dict[str, Any]:
    tests = _Runner(steps)
    code: dict[str, str] = {}
    dropped: list[str] = []
    if tester_snapshot != patched_snapshot:
        await steps.restart_from(tester_snapshot)
        code, dropped = await _collect(await steps.sandbox(), base_sha, coder_files)
    if not code:
        return no_new_tests(dropped=dropped)
    paths = sorted(code)
    configured = pytest_config(files, coder_files)

    async def on_base(ws: Workspace) -> None:
        await ws.write_files({p: t.encode() for p, t in code.items()})

    async def on_patched(ws: Workspace) -> None:
        await configured(ws)
        await on_base(ws)

    try:
        patched = await tests.run(patched_snapshot, on_patched, paths)
        base = await tests.run(base_snapshot, on_base, paths)
        after, before = patched.statuses, base.statuses
        # An id that both passed and failed can't be trusted either way.
        ids = {t: s for t, s in after.items() if "::" in t and s in ("PASSED", *FAILING)}
        failing = {t for t, s in ids.items() if s != "PASSED"}
        flaky = await tests.flaky(
            patched_snapshot, on_patched, paths, failing, 0 if patched.killed else RERUNS
        )
        # Failing on the base has to be seen: a test missing from a run that was cut short
        # is no evidence. A file that can't be imported there fails as a whole.
        base_failed = {
            t for t in ids if before.get(t) in FAILING or before.get(_file_of(t)) in FAILING
        }
        on_both = {t if t in before else _file_of(t) for t in base_failed - failing}
        now_pass = await tests.flaky(base_snapshot, on_base, paths, on_both, BASE_RERUNS)
        flaky |= {t for t in base_failed if t in now_pass or _file_of(t) in now_pass}
    except AgentWorkspaceError as e:  # e.g. a directory that is a file on one side
        return no_new_tests(broken=paths, dropped=dropped, error=str(e))
    rows = [
        {
            "id": t,
            "patched": "fail" if t in failing else "pass",
            "base": "fail"
            if t in base_failed
            else ("pass" if before.get(t) == "PASSED" else "missing"),
            "discriminating": t in base_failed and t not in failing,
        }
        for t in sorted(ids)
        if t not in flaky
    ]
    reported = {_file_of(t) for t in ids}
    proof = {_file_of(str(r["id"])) for r in rows if r["discriminating"]}
    return {
        "tests": rows,
        # Kept for a pull request (M12); never part of a prompt.
        **({"files": {p: code[p] for p in paths if p in proof}} if proof else {}),
        "flaky": sorted(flaky),
        # Neither evidence nor a rejection: unimportable, no test in it, or contradictory.
        "broken": sorted(
            {p for p in paths if p not in reported}
            | {t for t in after if "::" in t and after[t] == CONFLICT}
        ),
        "dropped": dropped,
        "error": _killed(patched=patched, base=base),
        # The base side may hang because of the bug itself; the patched side may not.
        "unfinished": patched.killed is not None,
        "failures": _failures(patched, sorted(failing - flaky), "test by the tester agent", code),
    }
