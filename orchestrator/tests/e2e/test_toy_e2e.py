"""End to end through a real sandboxd with the fake model (make e2e).

Proves the plumbing, not the model: all 10 toy tasks solved, complete and valid traces,
hidden tests and gold patches never reaching the agent, and a sandbox lost mid-task
ending cleanly.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from agentsandbox.client import AsyncSandboxdClient
from agentsandbox.devtools.sandboxd import Spawned
from agentsandbox.models.base import Model
from agentsandbox.models.types import AssistantMessage, Message, Params, Response, ToolSpec
from agentsandbox.toy.__main__ import main
from agentsandbox.toy.runner import RunHooks, RunSummary, run_tasks
from agentsandbox.toy.suite import ToySuite
from agentsandbox.trace import validate_line
from agentsandbox.trace.otlp import to_otlp
from agentsandbox.workflow.engine import TaskEngine
from agentsandbox.workflow.pipeline import PipelineConfig

pytestmark = [pytest.mark.e2e, pytest.mark.docker]
SUITE = ToySuite()


def read_trace(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def forbidden(task_id: str) -> list[str]:
    """Single lines that must never reach the agent. Whole files can't be searched for:
    prompts and traces escape newlines, so a multi-line string would never match even if
    it leaked. Lines the agent could legitimately see (in the issue or the repo) are left
    out."""
    g = SUITE.grader_task(task_id)
    # What the agent may see, read from disk, not through agent_task(): a leak there
    # would otherwise mark the leaked lines as visible and hide itself.
    issue = (SUITE.root / task_id / "issue.md").read_text()
    visible = issue + "\n" + "\n".join(d.decode() for d in g.repo_files.values())
    hidden_lines = {
        line.strip()
        for data in g.hidden_files.values()
        for line in data.decode().splitlines()
        if len(line.strip()) >= 12 and line.strip() not in visible
    }
    gold_index = [ln for ln in g.gold_patch.splitlines() if ln.startswith("index ")]
    names = [t.split("::")[1] for t in g.fail_to_pass + g.pass_to_pass if "hidden" in t]
    assert hidden_lines and gold_index and names  # the check must have something to find
    return [*sorted(hidden_lines), *gold_index, *names, "hidden_tests", "gold.diff", "meta.toml"]


def strings(value: Any) -> list[str]:
    """Every string inside a decoded JSON value, keys included."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [x for k, v in value.items() for x in (k, *strings(v))]
    if isinstance(value, list):
        return [x for v in value for x in strings(v)]
    return []


def trace_text(path: Path) -> str:
    return "\n".join(x for line in read_trace(path) for x in strings(line))


def message_text(m: Message) -> str:
    return str(getattr(m, "text", "") or getattr(m, "content", ""))


def check_span_tree(lines: list[dict[str, Any]], task_id: str) -> None:
    """The exported trace is one tree: task, coder, its calls, and each call's sandbox ops."""
    spans = to_otlp(lines)["resourceSpans"][0]["scopeSpans"][0]["spans"]
    by_id = {s["spanId"]: s for s in spans}
    assert len(by_id) == len(spans)
    parent = {s["spanId"]: by_id.get(s.get("parentSpanId", "")) for s in spans}
    [root] = [s for s in spans if parent[s["spanId"]] is None]
    assert root["name"] == f"task {task_id}"
    for s in spans:
        above = parent[s["spanId"]]
        if s["name"].startswith(("model ", "tool ")):
            assert above is not None and above["name"] == "coder attempt 1"
    inside = {p["name"] for s in spans if s["name"] == "sandbox exec" if (p := parent[s["spanId"]])}
    assert any(name.startswith("tool ") for name in inside), inside


def test_fake_model_solves_all_ten(sandboxd: Spawned, toy_image: str, tmp_path: Path) -> None:
    async def go() -> RunSummary:
        async with AsyncSandboxdClient(sandboxd.socket) as c:
            return await run_tasks(c, SUITE.ids(), image=toy_image, trace_dir=tmp_path)

    summary = asyncio.run(go())
    assert summary.solved == SUITE.ids(), summary.table()
    for rec in summary.records:
        task_id = rec.coder.task_id
        assert rec.coder.outcome == "submitted" and rec.coder.ended_by == "submit"
        script = json.loads(SUITE.fake_script(task_id).read_text())["steps"]
        coder = read_trace(tmp_path / f"{task_id}.jsonl")
        graded = read_trace(tmp_path / f"{task_id}.grade.jsonl")
        for line in coder + graded:
            assert validate_line(line) == [], line
            assert line["run_id"] == summary.run_id and line["task_id"] == task_id
        kinds = [x["event"] for x in coder]
        assert kinds[0] == "task_start" and kinds[-1] == "task_end"
        # Every model call and every tool call the script made is in the trace.
        assert kinds.count("model_call") == len(script)
        assert kinds.count("tool_call") == sum(len(s["tool_calls"]) for s in script)
        ops = [x["op"] for x in coder if x["event"] == "sandbox_op"]
        # The task ends by destroying its sandbox, then deleting its snapshots.
        tail = ops[ops.index("destroy", len(ops) - ops[::-1].index("exec")) :]
        assert ops[0] == "create" and "exec" in ops
        assert tail[0] == "destroy" and set(tail[1:]) == {"delete_snapshot"}
        assert all(x["ok"] for x in coder if x["event"] == "sandbox_op")
        assert graded[-1]["event"] == "grade" and graded[-1]["solved"]
        check_span_tree(coder + graded, task_id)
        text = trace_text(tmp_path / f"{task_id}.jsonl")
        for s in forbidden(task_id):
            assert s not in text, f"{task_id}: {s[:60]!r} in the coder trace"
    assert json.loads((tmp_path / "summary.json").read_text())["solved_count"] == 10


def test_all_four_agents_solve_all_ten(sandboxd: Spawned, toy_image: str, tmp_path: Path) -> None:
    async def go() -> RunSummary:
        async with AsyncSandboxdClient(sandboxd.socket) as c:
            return await run_tasks(
                c,
                SUITE.ids(),
                image=toy_image,
                trace_dir=tmp_path,
                pipeline=PipelineConfig.load("full"),
                concurrency=2,
            )

    summary = asyncio.run(go())
    assert summary.solved == SUITE.ids(), summary.table()
    tries = {}
    for rec in summary.records:
        task_id, p = rec.coder.task_id, rec.pipeline
        assert p is not None and p["policy_case"] == "approved"
        assert p["attempts"][-1]["evidence"] >= 1  # its new tests fail on the original code
        tries[task_id] = len(p["attempts"])
        lines = read_trace(tmp_path / f"{task_id}.jsonl")
        assert all(validate_line(x) == [] for x in lines)
        assert {x["role"] for x in lines if x["event"] == "model_call"} == {
            "planner",
            "coder",
            "tester",
            "reviewer",
        }
        # No hidden test and no gold patch in any agent's session or any code-run check.
        text = "\n".join(x for line in lines for x in strings(line))
        for s in forbidden(task_id):
            assert s not in text, f"{task_id}: {s[:60]!r} in the agents' trace"
    assert [t for t, n in tries.items() if n > 1] == ["toy-01-pagination", "toy-02-kvparse"]


class Recording:
    def __init__(self, inner: Model) -> None:
        self.inner, self.name = inner, inner.name
        self.requests: list[list[Message]] = []

    async def complete(
        self, messages: Sequence[Message], tools: Sequence[ToolSpec], params: Params
    ) -> Response:
        self.requests.append(list(messages))
        return await self.inner.complete(messages, tools, params)


@pytest.mark.parametrize("task_id", ["toy-04-units", "toy-07-memo"])
def test_hidden_tests_and_gold_never_reach_the_agent(
    sandboxd: Spawned, toy_image: str, tmp_path: Path, task_id: str
) -> None:
    listing: list[str] = []
    contents: list[str] = []
    models: list[Recording] = []

    async def snoop(point: str, engine: TaskEngine) -> None:
        # The agent's sandbox as it is when the patch has been captured.
        if point != "before_completed:capture" or engine.sandbox_id is None:
            return
        async with AsyncSandboxdClient(sandboxd.socket) as c:
            sid = engine.sandbox_id
            r = await c.exec(
                sid, ["find", ".", "-path", "./.git", "-prune", "-o", "-type", "f", "-print"]
            )
            listing.extend(r.stdout.split())
            r = await c.exec(
                sid, ["sh", "-c", "find . -path ./.git -prune -o -type f -exec cat {} +"]
            )
            contents.append(r.stdout)

    def wrap(m: Model) -> Model:
        models.append(Recording(m))
        return models[-1]

    async def go() -> RunSummary:
        async with AsyncSandboxdClient(sandboxd.socket) as c:
            return await run_tasks(
                c,
                [task_id],
                image=toy_image,
                trace_dir=tmp_path,
                hooks=RunHooks(wrap_model=wrap, at_point=snoop),
            )

    summary = asyncio.run(go())
    assert summary.records[0].coder.outcome == "submitted"
    assert listing and not any(
        "hidden" in p
        or p.endswith(("gold.diff", "meta.toml", "fake_script.json", "fake_roles.json", "issue.md"))
        for p in listing
    ), listing
    # Everything the model was sent, except its own replies.
    sent = "\n".join(
        message_text(m)
        for model in models
        for req in model.requests
        for m in req
        if not isinstance(m, AssistantMessage)
    )
    assert "<issue>" in sent and "<tool_result" in sent  # the real text was searched
    traced = trace_text(tmp_path / f"{task_id}.jsonl")
    for s in forbidden(task_id):
        assert s not in sent, f"{s[:60]!r} was sent to the model"
        assert s not in contents[0], f"{s[:60]!r} is in the agent's sandbox"
        assert s not in traced, f"{s[:60]!r} is in the trace"


def test_a_sandbox_destroyed_mid_task_restarts_the_turn(
    sandboxd: Spawned, toy_image: str, tmp_path: Path
) -> None:
    """ADR 0007: a lost sandbox restarts the step from the last snapshot (M4 ended the
    task as error:sandbox instead)."""
    task_id = "toy-01-pagination"
    holder: dict[str, Any] = {}

    async def remember(point: str, engine: TaskEngine) -> None:
        holder["engine"] = engine

    class Reaping(Recording):
        async def complete(
            self, messages: Sequence[Message], tools: Sequence[ToolSpec], params: Params
        ) -> Response:
            sid = holder["engine"].sandbox_id
            if len(self.requests) == 2 and sid and not holder.get("done"):
                # Before the third reply: the sandbox goes away under the engine.
                async with AsyncSandboxdClient(sandboxd.socket) as c:
                    await c.destroy(sid)
                holder["done"] = sid
            return await super().complete(messages, tools, params)

    async def go() -> RunSummary:
        async with AsyncSandboxdClient(sandboxd.socket) as c:
            return await run_tasks(
                c,
                [task_id],
                image=toy_image,
                trace_dir=tmp_path,
                hooks=RunHooks(wrap_model=lambda m: Reaping(m), at_point=remember),
            )

    summary = asyncio.run(go())
    [rec] = summary.records
    assert holder.get("done") and rec.coder.outcome == "submitted" and rec.solved
    lines = read_trace(tmp_path / f"{task_id}.jsonl")
    assert all(validate_line(x) == [] for x in lines)
    assert [x["step"] for x in lines if x["event"] == "step_restart"] == ["coder/1/3"]
    assert lines[-1]["event"] == "task_end" and lines[-1]["outcome"] == "submitted"


def test_a_task_the_orchestrator_fails_on_does_not_end_the_run(
    sandboxd: Spawned, toy_image: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = ToySuite.agent_task

    def broken(self: ToySuite, task_id: str) -> Any:
        if task_id == "toy-02-kvparse":
            raise RuntimeError("bug in the orchestrator")
        return real(self, task_id)

    monkeypatch.setattr(ToySuite, "agent_task", broken)

    async def go() -> RunSummary:
        async with AsyncSandboxdClient(sandboxd.socket) as c:
            return await run_tasks(
                c,
                ["toy-02-kvparse", "toy-01-pagination"],
                image=toy_image,
                trace_dir=tmp_path,
            )

    summary = asyncio.run(go())
    first, second = summary.records
    assert first.coder.outcome == "error:internal" and "bug in the orchestrator" in (
        first.coder.error or ""
    )
    assert second.solved
    written = json.loads((tmp_path / "summary.json").read_text())
    assert written["solved"] == ["toy-01-pagination"]
    assert written["runtime"] == sandboxd.runtime and written["runtime"] in ("runc", "runsc")


def test_the_cli_runs_one_task(sandboxd: Spawned, toy_image: str, tmp_path: Path) -> None:
    code = main(
        [
            "--sandboxd",
            f"unix://{sandboxd.socket}",
            "--tasks",
            "toy-01-pagination",
            "--image",
            toy_image,
            "--trace-dir",
            str(tmp_path),
            "--expect-solved",
            "1",
        ]
    )
    assert code == 0
    assert (tmp_path / "toy-01-pagination.jsonl").exists()
    # It ran in a worker process (the default, --workers 1), not in this one.
    assert (tmp_path / "worker-w1.log").exists()
    sessions = {
        json.loads(x)["session"]
        for x in (tmp_path / "toy-01-pagination.jsonl").read_text().splitlines()
    }
    assert sessions == {"w1@1"}
    summary = json.loads((tmp_path / "summary.json").read_text())
    assert summary["workers"] == 1 and summary["solved"] == ["toy-01-pagination"]
    assert summary["snapshots_left"] == 0 and summary["unfinished"] == []
