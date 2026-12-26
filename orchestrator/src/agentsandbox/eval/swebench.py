"""SWE-bench Verified tasks, from the local cache that `eval.prepare` fills (ADR 0009).

Isolation is structural, as in the toy suite: `agent/` holds what an agent may see (issue,
repo, image) and `grader/` the hidden tests and the gold patch. `SwebenchSuite` never opens
`grader/`; only `eval.prepare` does, and it runs no agent.
"""

from __future__ import annotations

import json
import tarfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agentsandbox.client import AsyncSandboxdClient, Limits
from agentsandbox.models.fake import FakeModel, parse_script
from agentsandbox.toy.suite import AgentTask
from agentsandbox.toy.workspace import WORKSPACE_ENV
from agentsandbox.workflow.ops import DockerOps

CACHE = Path(__file__).resolve().parents[4] / ".cache" / "swebench"
DATASET_FILE = CACHE / "grader" / "dataset.json"  # the pinned revision, for the harness
SUBSET = Path(__file__).parent / "subsets" / "verified-50.txt"
HELDOUT = SUBSET.with_name("heldout-150.txt")  # ADR 0009: never tuned on
TRACKED = "/testbed.files"
REPO_DIR = "/testbed.orig"  # where the derived image keeps the repo (Dockerfile.swebench)
LIMITS = Limits(cpus=2, mem_mb=4096, disk_mb=2048)
_PATH = (
    "/opt/miniconda3/envs/testbed/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
)


_FAKE = {
    "version": 1,
    "steps": [
        {"tool_calls": [{"name": "search", "arguments": {"pattern": "^import"}}]},
        {
            "tool_calls": [
                {
                    "name": "apply_patch",
                    "arguments": {
                        "patch": "--- /dev/null\n+++ b/asbx_fake.txt\n@@ -0,0 +1 @@\n+hello\n"
                    },
                }
            ]
        },
        {"tool_calls": [{"name": "submit", "arguments": {"summary": "Added a file."}}]},
    ],
}

_PLAN = {"suspected_files": ["asbx_fake.txt"], "root_cause": "fake", "steps": ["add a file"]}


def _one_call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {"version": 1, "steps": [{"tool_calls": [{"name": name, "arguments": arguments}]}]}


# The fake round goes through every role for free: a plan, no new tests, an approval.
FAKE_ROLES = {
    "coder": _FAKE,
    "planner": _one_call("submit_plan", {**_PLAN, "test_strategy": "none"}),
    "tester": _one_call("submit_tests", {}),
    "reviewer": _one_call("submit_review", {"verdict": "approve"}),
}


@dataclass(frozen=True)
class Repo:
    package: str  # what `import` calls it
    runner: str = "pytest"  # `workflow.runners.RUNNERS`
    env: Mapping[str, str] = field(default_factory=dict)


REPOS: Mapping[str, Repo] = {
    "astropy/astropy": Repo("astropy"),
    # Old images install a copy, and `tests/runtests.py` doesn't put the repo on the path.
    "django/django": Repo("django", "django", env={"PYTHONPATH": "/workspace"}),
    "matplotlib/matplotlib": Repo("matplotlib"),
    "mwaskom/seaborn": Repo("seaborn"),
    "pallets/flask": Repo("flask"),
    # Installed as a copy, not in place: the workspace has to come first.
    "psf/requests": Repo("requests", env={"PYTHONPATH": "/workspace"}),
    "pydata/xarray": Repo("xarray"),
    "pylint-dev/pylint": Repo("pylint"),
    "pytest-dev/pytest": Repo("pytest"),
    "scikit-learn/scikit-learn": Repo("sklearn"),
    "sphinx-doc/sphinx": Repo("sphinx"),
    "sympy/sympy": Repo("sympy", "sympy"),
}


def derived_image(task_id: str) -> str:
    return f"agentsandbox/swebench:{task_id}"


def subset_ids(path: Path = SUBSET) -> list[str]:
    return path.read_text().split()


class SwebenchSuite:
    def __init__(self, cache: Path = CACHE) -> None:
        self.cache = cache

    def _row(self, task_id: str) -> dict[str, str]:
        row: dict[str, str] = json.loads((self.cache / "agent" / f"{task_id}.json").read_text())
        return row

    def repo(self, task_id: str) -> Repo:
        return REPOS[self._row(task_id)["repo"]]

    def agent_task(self, task_id: str) -> AgentTask:
        files: dict[str, bytes] = {}
        with tarfile.open(self.cache / "repos" / f"{task_id}.tar") as tar:
            for m in tar:
                if m.isfile() and (f := tar.extractfile(m)) is not None:
                    files[m.name.removeprefix("./")] = f.read()
        return AgentTask(task_id, self._row(task_id)["issue"], files)

    def fake_model(self, task_id: str, role: str, attempt: int) -> FakeModel:
        """Scripts for any attempt. The coder adds one useless file: free, and never a fix."""
        return FakeModel(parse_script(FAKE_ROLES[role]), label=f"{task_id} {role}/{attempt}")

    def ops(
        self,
        client: AsyncSandboxdClient,
        task_id: str,
        *,
        labels: Mapping[str, str] | None = None,
        ttl_s: int | None = None,
    ) -> DockerOps:
        repo = self.repo(task_id)
        return DockerOps(
            client,
            derived_image(task_id),
            labels=labels,
            ttl_s=ttl_s,
            limits=LIMITS,
            env={**WORKSPACE_ENV, "PATH": _PATH, **repo.env},
            runner=repo.runner,
            repo_dir=REPO_DIR,
            tracked=TRACKED,
        )
