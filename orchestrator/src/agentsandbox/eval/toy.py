"""Toy grader: apply a patch in a fresh sandbox, add the hidden tests, run them.

A task is solved when every fail_to_pass and every pass_to_pass test shows `PASSED` in
pytest's `-rA` summary. A test that doesn't show up at all (not collected, a collection
error, the run killed) counts as not passed.

Known limit: a patch could change pytest's behaviour through config or plugins. The test
command runs with `--noconftest`, every test must be reported PASSED by id, and patches
touching test config or `hidden_tests/` are flagged in `suspicious_paths`. SWE-bench runs
use the official grader (M7).
"""

from __future__ import annotations

import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, field

from agentsandbox.client import AsyncSandboxdClient, Limits
from agentsandbox.toy.suite import GraderTask
from agentsandbox.toy.workspace import WORKSPACE_ENV, apply_patch, setup_repo

_STATUS = re.compile(r"^(PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS) (\S+)", re.MULTILINE)
_SUSPICIOUS = re.compile(
    r"(^|/)(conftest\.py|pytest\.ini|tox\.ini|setup\.cfg|pyproject\.toml)$|^hidden_tests/"
)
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


def patch_paths(patch: str) -> set[str]:
    return {p for m in _PATHS.finditer(patch) for p in m.groups()}


def parse_statuses(output: str) -> dict[str, str]:
    return {m.group(2): m.group(1) for m in _STATUS.finditer(output)}


async def grade(
    client: AsyncSandboxdClient,
    image: str,
    task: GraderTask,
    patch: str,
    *,
    limits: Limits | None = None,
) -> GradeResult:
    t0 = time.monotonic()
    suspicious = tuple(sorted(p for p in patch_paths(patch) if _SUSPICIOUS.search(p)))
    async with client.sandbox(
        image, limits=limits, labels={"role": "grader", "task": task.task_id}
    ) as sb:
        await setup_repo(client, sb.id, task.repo_files)
        if patch.strip():
            r = await apply_patch(client, sb.id, patch)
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
