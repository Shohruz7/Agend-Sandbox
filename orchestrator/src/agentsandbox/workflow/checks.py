"""The two steps where code, not an agent, runs tests (ADR 0006, 0007).

- `check_patch`: does the patch apply, does it break existing tests near it, do the tests
  the coder added pass? Its snapshot (base plus patch) is where the tester and reviewer start.
- `verify_tests`: collect the tester's new test files and run them on the patched and the
  base code. Nothing the tester claimed is used.

Each side runs in its own fresh sandbox, one after the other. Both return plain JSON, which
becomes the step's output.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from agentsandbox.workflow.ops import AgentWorkspaceError, Change, Workspace
from agentsandbox.workflow.pytests import (
    CONFLICT,
    deaths_during_tests,
    failure_excerpt,
    in_test_dir,
    is_test_file,
    nearest_tests,
    parse_statuses,
)
from agentsandbox.workflow.steps import StepRunner

RERUNS = 3
MAX_RERUN_TESTS = 20
MAX_FAILURES = 10  # with output; feedback shows no more
MAX_NEW_FILES = 10
MAX_NEW_FILE_BYTES = 64 * 1024
_BAD = ("FAILED", "ERROR")


async def _run(
    ws: Workspace, targets: Sequence[str], deaths: int
) -> tuple[dict[str, str], set[str], str, str | None]:
    """(statuses, flaky ids, output, killed). A test that failed and then passed in one of
    up to `RERUNS` reruns is flaky."""
    if not targets:
        return {}, set(), "", None
    first = await ws.run_tests(targets, deaths)
    statuses = parse_statuses(first.output)
    failing = sorted(t for t, s in statuses.items() if s in _BAD)[:MAX_RERUN_TESTS]
    flaky: set[str] = set()
    for _ in range(RERUNS if first.killed is None else 0):
        if not failing:
            break
        again = await ws.run_tests(failing, deaths)
        if again.killed is not None:
            break
        now = parse_statuses(again.output)
        # A file that failed to import shows up under its own path, and as tests once it does.
        passed = {
            t
            for t in failing
            if now.get(t) == "PASSED"
            or ("::" not in t and t not in now and any(k.startswith(t + "::") for k in now))
        }
        flaky |= passed
        failing = [t for t in failing if t not in passed]
    return statuses, flaky, first.output, first.killed


def _counts(statuses: Mapping[str, str]) -> dict[str, int]:
    return {
        "passed": sum(s == "PASSED" for s in statuses.values()),
        "failed": sum(s in _BAD for s in statuses.values()),
    }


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
    deaths = deaths_during_tests(steps.previous_error)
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

    # The base version of every test file the patch touched, so editing or deleting a test
    # can't make it pass.
    existing = nearest_tests(files, changed)
    restored = sorted(
        p for p in files if p in changed and (in_test_dir(p) or p.endswith("conftest.py"))
    )
    await ws.write_files({p: files[p] for p in restored})
    added = sorted(
        c.path for c in changes if c.status == "A" and c.regular and is_test_file(c.path)
    )
    after, flaky, output, killed = await _run(ws, [*existing, *added], deaths)

    await steps.restart_from(base_snapshot)
    before: dict[str, str] = {}
    if existing:
        ws = await steps.sandbox()
        before = parse_statuses((await ws.run_tests(existing, deaths)).output)

    # A test that passed on the base and is missing now counts too: the run was cut short,
    # or the patch stopped it from being collected.
    regressions = sorted(t for t, s in before.items() if s == "PASSED" and after.get(t) != "PASSED")
    regressions = [t for t in regressions if t not in flaky]
    own = {t: s for t, s in after.items() if _file_of(t) in added}
    coder_failed = sorted(t for t, s in own.items() if s in _BAD and t not in flaky)
    if killed is not None:  # a file whose tests never got to report
        reported = {_file_of(t) for t in own}
        coder_failed += [p for p in added if p not in reported]
    return {
        "applied": True,
        "error": f"tests killed: {killed}" if killed else None,
        "snapshot_id": snapshot,
        "diff_hash": diff_hash,
        "changed": changed,
        "existing": {
            **_counts({t: s for t, s in after.items() if _file_of(t) in existing}),
            "regressions": regressions,
        },
        "coder_tests": {**_counts(own), "failing": coder_failed},
        "flaky": sorted(flaky),
        "restored": restored,
        "failures": _failures(output, regressions, "existing test", {})
        + _failures(output, coder_failed, "test you added", {}),
    }


def _failures(
    output: str, ids: Sequence[str], source: str, code: Mapping[str, str]
) -> list[dict[str, Any]]:
    return [
        {
            "id": t,
            "source": source,
            "output": failure_excerpt(output, t),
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
    data = await ws.read_file(c.path)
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
    tester_snapshot: str,
    patched_snapshot: str,
    base_snapshot: str,
    base_sha: str,
    coder_files: Mapping[str, str],
) -> dict[str, Any]:
    deaths = deaths_during_tests(steps.previous_error)
    code: dict[str, str] = {}
    dropped: list[str] = []
    if tester_snapshot != patched_snapshot:
        await steps.restart_from(tester_snapshot)
        code, dropped = await _collect(await steps.sandbox(), base_sha, coder_files)
    paths = sorted(code)
    data = {p: t.encode() for p, t in code.items()}
    runs = []
    for snapshot in (patched_snapshot, base_snapshot) if paths else ():
        await steps.restart_from(snapshot)
        ws = await steps.sandbox()
        try:
            await ws.write_files(data)
        except AgentWorkspaceError as e:  # e.g. a directory that is a file on this side
            return no_new_tests(broken=paths, dropped=dropped, error=str(e))
        runs.append(await _run(ws, paths, deaths))
    if not runs:
        return no_new_tests(dropped=dropped)
    (after, flaky_after, output, killed), (before, flaky_before, _, _) = runs
    flaky = flaky_after | flaky_before
    # A file that can't be imported says nothing about the patch, and an id printed twice
    # can't be trusted: neither is evidence, and neither rejects the patch.
    broken = sorted(t for t, s in after.items() if "::" not in t or s == CONFLICT)
    if killed is not None:
        broken += [p for p in paths if p not in {_file_of(t) for t in after}]
    tests = [
        {
            "id": t,
            "patched": "pass" if s == "PASSED" else "fail",
            "base": "pass" if before.get(t) == "PASSED" else "fail",
            "discriminating": s == "PASSED" and before.get(t) != "PASSED",
        }
        for t, s in sorted(after.items())
        if s in ("PASSED", "FAILED", "ERROR") and t not in flaky and t not in broken
    ]
    failing = [str(t["id"]) for t in tests if t["patched"] == "fail"]
    return {
        "tests": tests,
        "flaky": sorted(flaky),
        "broken": broken,
        "dropped": dropped,
        "error": f"tests killed: {killed}" if killed else None,
        "failures": _failures(output, failing, "test by the tester agent", code),
    }
