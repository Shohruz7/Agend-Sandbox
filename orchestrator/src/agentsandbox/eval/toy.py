"""Toy grader: apply a patch in a fresh sandbox, add the hidden tests, run them.

A task is solved when every fail_to_pass and every pass_to_pass test shows `PASSED` in
pytest's `-rA` summary. A test that doesn't show up at all (not collected, a collection
error, the run killed) counts as not passed.

Hardening, and its limit:
- The test command lists the graded files (an extra or broken test file the agent left
  can't abort collection), runs the `pytest` console script with `-o pythonpath=.` (a
  repo-root `pytest.py` or `sitecustomize.py` isn't on the path when Python starts), and
  uses `--noconftest` and `--import-mode=importlib`.
- Only the final short-summary block is read, and an id reported twice counts as not
  passed (a line printed later by the code under test can't overwrite a real FAILED).
- Patches touching test config, `hidden_tests/`, import hooks or new top-level modules
  are flagged in `suspicious_paths`.
Code the tests import still runs inside pytest's process and could tamper with it; that
is flagged, not prevented. SWE-bench runs use the official grader (M7).
"""

from __future__ import annotations

import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from agentsandbox.client import AsyncSandboxdClient, Limits, NotFound
from agentsandbox.tools import SandboxFailure
from agentsandbox.toy.suite import GraderTask
from agentsandbox.toy.workspace import WORKSPACE_ENV, apply_patch, setup_repo

_STATUS = re.compile(r"^(PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS) (\S+)", re.MULTILINE)
_SUSPICIOUS = re.compile(
    r"(^|/)(conftest\.py|pytest\.ini|tox\.ini|setup\.cfg|pyproject\.toml|pytest\.py"
    r"|sitecustomize\.py|usercustomize\.py|[^/]+\.pth)$"
    r"|(^|/)_?pytest/|^hidden_tests/"
    r"|^[^/]+\.py$"  # a new or changed top-level module: shadows imports from the cwd
)
_SUMMARY = "short test summary info"
CONFLICT = "CONFLICT"
_PATHS = re.compile(r"^diff --git a/(\S+) b/(\S+)$", re.MULTILINE)
_OUTPUT_BYTES = 1024 * 1024


@dataclass(frozen=True)
class GradeResult:
    task_id: str
    solved: bool
    applied: bool
    error: str | None  # why it couldn't be graded normally (patch didn't apply, killed)
    statuses: Mapping[str, str] = field(default_factory=dict)  # test id -> PASSED/FAILED/...
    fail_to_pass: Mapping[str, str] = field(default_factory=dict)
    pass_to_pass: Mapping[str, str] = field(default_factory=dict)
    suspicious_paths: tuple[str, ...] = ()
    duration_s: float = 0.0

    def to_json(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "solved": self.solved,
            "applied": self.applied,
            "error": self.error,
            "fail_to_pass": dict(self.fail_to_pass),
            "pass_to_pass": dict(self.pass_to_pass),
            "suspicious_paths": list(self.suspicious_paths),
            "duration_s": round(self.duration_s, 3),
        }

    def to_record(self) -> dict[str, Any]:
        """Lossless form for the event store (`to_json` plus the raw statuses)."""
        return {**self.to_json(), "statuses": dict(self.statuses), "duration_s": self.duration_s}

    @classmethod
    def from_record(cls, d: Mapping[str, Any]) -> GradeResult:
        return cls(
            task_id=d["task_id"],
            solved=d["solved"],
            applied=d["applied"],
            error=d["error"],
            statuses=dict(d.get("statuses", {})),
            fail_to_pass=dict(d["fail_to_pass"]),
            pass_to_pass=dict(d["pass_to_pass"]),
            suspicious_paths=tuple(d["suspicious_paths"]),
            duration_s=d["duration_s"],
        )


def patch_paths(patch: str) -> set[str]:
    return {p for m in _PATHS.finditer(patch) for p in m.groups()}


def parse_statuses(output: str) -> dict[str, str]:
    """Statuses from the last short-summary block; an id seen twice there is CONFLICT."""
    start = output.rfind(_SUMMARY)
    if start < 0:
        return {}
    out: dict[str, str] = {}
    for m in _STATUS.finditer(output, start):
        status, test_id = m.group(1), m.group(2)
        out[test_id] = CONFLICT if test_id in out else status
    return out


DIED_DURING_TESTS = "grader sandbox died during the tests"


def died_during_tests(error: str | None) -> bool:
    """Whether a grade step's earlier execution failed because its sandbox died mid-test."""
    return error is not None and DIED_DURING_TESTS in error


async def _alive_or_raise(client: AsyncSandboxdClient, sandbox_id: str) -> None:
    """A test run killed as `oom`: under gVisor any SIGKILL death of the sandbox is
    reported so (ADR 0002), a real out-of-memory kill and a `docker kill` alike, and the
    sandbox is gone either way. Gone: raise, so the grade step runs once more instead of
    recording a failed test run (a one-off kill is infrastructure). The caller passes
    `trust_oom_death` on that retry: dying again is a real out-of-memory test run (decided
    2026-12-11). A sandbox still alive (runc) had a real out-of-memory kill: a test result."""
    try:
        await client.exec(sandbox_id, ["true"], timeout_s=10)
    except NotFound as e:
        raise SandboxFailure(f"{DIED_DURING_TESTS} ({sandbox_id}): {e}") from e


async def grade(
    client: AsyncSandboxdClient,
    image: str,
    task: GraderTask,
    patch: str,
    *,
    limits: Limits | None = None,
    ttl_s: int | None = None,
    trust_oom_death: bool = False,
) -> GradeResult:
    t0 = time.monotonic()
    suspicious = tuple(sorted(p for p in patch_paths(patch) if _SUSPICIOUS.search(p)))
    async with client.sandbox(
        image, limits=limits, ttl_s=ttl_s, labels={"role": "grader", "task": task.task_id}
    ) as sb:
        await setup_repo(client, sb.id, task.repo_files)
        if patch.strip():
            r = await apply_patch(client, sb.id, patch)
            if r.killed == "oom" and not trust_oom_death:
                await _alive_or_raise(client, sb.id)
            if r.killed:  # killed, not refused: say so rather than "does not apply"
                return GradeResult(
                    task.task_id,
                    solved=False,
                    applied=False,
                    error=f"patch apply killed: {r.killed}",
                    suspicious_paths=suspicious,
                    duration_s=time.monotonic() - t0,
                )
            if not r.ok:
                return GradeResult(
                    task.task_id,
                    solved=False,
                    applied=False,
                    error=f"patch does not apply: {r.stderr.strip()[:500]}",
                    suspicious_paths=suspicious,
                    duration_s=time.monotonic() - t0,
                )
        # Written after the patch, so a patch can't replace them.
        for path, data in task.hidden_files.items():
            await client.write_file(sb.id, path, data)
        r = await client.exec(
            sb.id,
            ["sh", "-c", task.test_cmd],
            env=WORKSPACE_ENV,
            timeout_s=task.timeout_s,
            max_output_bytes=_OUTPUT_BYTES,
        )
        if r.killed == "oom" and not trust_oom_death:
            await _alive_or_raise(client, sb.id)
    statuses = parse_statuses(r.stdout)
    f2p = {t: statuses.get(t, "MISSING") for t in task.fail_to_pass}
    p2p = {t: statuses.get(t, "MISSING") for t in task.pass_to_pass}
    error = f"tests killed: {r.killed}" if r.killed else None
    solved = error is None and all(s == "PASSED" for s in (*f2p.values(), *p2p.values()))
    return GradeResult(
        task.task_id,
        solved=solved,
        applied=True,
        error=error,
        statuses=statuses,
        fail_to_pass=f2p,
        pass_to_pass=p2p,
        suspicious_paths=suspicious,
        duration_s=time.monotonic() - t0,
    )
