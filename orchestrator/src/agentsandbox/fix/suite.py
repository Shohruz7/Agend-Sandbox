"""The one task of a `fix` run, read from its run directory by the engine's job factory.
There are no hidden tests or gold patch: the pipeline's own evidence is all there is."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path

from agentsandbox.client import AsyncSandboxdClient, Limits
from agentsandbox.eval.swebench import FAKE_ROLES
from agentsandbox.fix import build, repo
from agentsandbox.fix.source import Issue
from agentsandbox.models.fake import FakeModel, parse_script
from agentsandbox.toy.suite import AgentTask
from agentsandbox.toy.workspace import WORKSPACE_ENV
from agentsandbox.workflow.ops import DockerOps

PLAN = "fix.json"
LIMITS = Limits(cpus=2, mem_mb=2048, disk_mb=2048)
ENV = {**WORKSPACE_ENV, "PATH": build.PATH}


def task_id(issue: Issue) -> str:
    return f"issue-{issue.number}"


class FixSuite:
    def __init__(self, run_dir: Path) -> None:
        self.run_dir = run_dir

    def agent_task(self, task_id: str) -> AgentTask:
        plan = json.loads((self.run_dir / PLAN).read_text())
        checkout = repo.load(self.run_dir / "repo", plan["commit"])
        return AgentTask(task_id, Issue(**plan["issue"]).text, checkout.files())

    def fake_model(self, task_id: str, role: str, attempt: int) -> FakeModel:
        """Free runs: `$ASBX_FIX_FAKE/<role>.json`, or scripts that fix nothing."""
        where = os.environ.get("ASBX_FIX_FAKE")
        script = (
            json.loads((Path(where) / f"{role}.json").read_text()) if where else FAKE_ROLES[role]
        )
        return FakeModel(parse_script(script), label=f"{task_id} {role}/{attempt}")

    def ops(
        self,
        client: AsyncSandboxdClient,
        image: str,
        *,
        labels: Mapping[str, str] | None = None,
        ttl_s: int | None = None,
    ) -> DockerOps:
        return DockerOps(
            client,
            image,
            labels=labels,
            ttl_s=ttl_s,
            limits=LIMITS,
            env=ENV,
            runner="pytest",
            repo_dir=build.REPO_DIR,
            tracked=build.TRACKED,
        )
