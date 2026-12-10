"""Run the coder on toy tasks, one after another, and grade each one.

Each task gets two traces: `<task>.jsonl` (the coder: every model call, tool call and
sandbox operation) and `<task>.grade.jsonl` (the grader's sandbox and the grade). They're
kept apart so the coder's trace never contains anything from the hidden tests.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

from agentsandbox.agents.coder import Coder, CoderLimits, CoderResult
from agentsandbox.agents.prompt import load_prompt
from agentsandbox.client import AsyncSandboxdClient, SandboxdError
from agentsandbox.eval.toy import GradeResult, grade
from agentsandbox.models.base import Model
from agentsandbox.models.cassette import Cassette, CassetteError, recording_model, replay_model
from agentsandbox.models.fake import FakeModel
from agentsandbox.models.openai_compat import (
    DEEPSEEK_FLASH,
    DEEPSEEK_V4_PRO,
    OpenAICompatibleModel,
    ProviderConfig,
)
from agentsandbox.models.prices import PriceTable
from agentsandbox.toy.suite import ToySuite
from agentsandbox.toy.workspace import WorkspaceError
from agentsandbox.trace import TracedClient, TraceWriter

CassetteMode = Literal["off", "record", "replay"]
REAL_MODELS: dict[str, ProviderConfig] = {c.model: c for c in (DEEPSEEK_FLASH, DEEPSEEK_V4_PRO)}
MODELS = ("fake", *REAL_MODELS)
CASSETTE_ROOT = Path(__file__).resolve().parents[3] / "tests" / "cassettes" / "toy"


class RunError(RuntimeError):
    """The run can't start as configured (unknown model, missing key, bad mode)."""


@dataclass
class TaskRecord:
    coder: CoderResult
    grade: GradeResult | None
    grade_error: str | None = None
    cassette_error: str | None = None

    @property
    def solved(self) -> bool:
        return self.grade is not None and self.grade.solved and self.cassette_error is None

    def to_json(self) -> dict[str, Any]:
        return {
            "solved": self.solved,
            "coder": self.coder.to_json(),
            "grade": self.grade.to_json() if self.grade else None,
            "grade_error": self.grade_error,
            "cassette_error": self.cassette_error,
        }


@dataclass
class RunSummary:
    run_id: str
    model: str
    cassette: CassetteMode
    prompt_version: str
    image: str
    trace_dir: str
    records: list[TaskRecord] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)  # not started: the run's USD cap
    max_usd: float | None = None

    @property
    def solved(self) -> list[str]:
        return [r.coder.task_id for r in self.records if r.solved]

    @property
    def cost_usd(self) -> float:
        return sum(r.coder.cost_usd for r in self.records)

    def to_json(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "model": self.model,
            "cassette": self.cassette,
            "prompt_version": self.prompt_version,
            "image": self.image,
            "trace_dir": self.trace_dir,
            "max_usd": self.max_usd,
            "solved": self.solved,
            "solved_count": len(self.solved),
            "tasks": len(self.records) + len(self.skipped),
            "skipped": self.skipped,
            "cost_usd": self.cost_usd,
            "records": [r.to_json() for r in self.records],
        }

    def table(self) -> str:
        rows = [f"{'task':22} {'outcome':16} {'solved':6} {'turns':>5} {'tokens':>9} {'cost $':>9}"]
        for r in self.records:
            c = r.coder
            rows.append(
                f"{c.task_id:22} {c.outcome:16} {'yes' if r.solved else 'no':6} {c.turns:>5} "
                f"{c.input_tokens + c.output_tokens:>9} {c.cost_usd:>9.4f}"
            )
        rows += [f"{t:22} skipped (USD cap)" for t in self.skipped]
        rows.append(
            f"solved {len(self.solved)}/{len(self.records) + len(self.skipped)}; "
            f"cost ${self.cost_usd:.4f}; traces in {self.trace_dir}"
        )
        return "\n".join(rows)


def check_model_setup(model: str, cassette: CassetteMode) -> None:
    if model not in MODELS:
        raise RunError(f"unknown model {model!r}; choose from {', '.join(MODELS)}")
    if model == "fake":
        if cassette != "off":
            raise RunError("the fake model needs no cassette; use --cassette off")
        return
    if cassette != "replay":
        var = REAL_MODELS[model].api_key_env
        if not os.environ.get(var):  # presence only; the value is never read here
            raise RunError(f"{var} is not set; a real run needs it (replay doesn't)")


def make_model(
    suite: ToySuite,
    task_id: str,
    model: str,
    cassette: CassetteMode,
    cassette_dir: Path,
    prices: PriceTable,
) -> tuple[Model, Cassette | None]:
    if model == "fake":
        return FakeModel.from_file(suite.fake_script(task_id)), None
    config = REAL_MODELS[model]
    path = cassette_dir / f"{task_id}.json"
    if cassette == "record":
        return recording_model(config, prices, path)
    if cassette == "replay":
        return replay_model(config, prices, path)
    return OpenAICompatibleModel(config, prices), None


async def run_tasks(
    client: AsyncSandboxdClient,
    task_ids: Sequence[str],
    *,
    image: str,
    trace_dir: Path,
    model: str = "fake",
    cassette: CassetteMode = "off",
    cassette_dir: Path | None = None,
    limits: CoderLimits | None = None,
    max_usd: float | None = None,
    suite: ToySuite | None = None,
    run_id: str | None = None,
) -> RunSummary:
    check_model_setup(model, cassette)
    suite = suite or ToySuite()
    limits = limits or CoderLimits()
    prices = PriceTable.load()
    cassette_dir = cassette_dir or CASSETTE_ROOT / model
    # Small local file writes; the run is sequential, so blocking briefly is harmless.
    os.makedirs(trace_dir, exist_ok=True)
    summary = RunSummary(
        run_id=run_id or f"toy-{uuid.uuid4().hex[:12]}",
        model=model,
        cassette=cassette,
        prompt_version=load_prompt("coder").version,
        image=image,
        trace_dir=str(trace_dir),
        max_usd=max_usd,
    )
    for task_id in task_ids:
        task_limits = limits
        if max_usd is not None:
            left = max_usd - summary.cost_usd
            if left <= 0:
                summary.skipped.append(task_id)
                continue
            cap = left if limits.max_cost_usd is None else min(left, limits.max_cost_usd)
            task_limits = replace(limits, max_cost_usd=cap)
        llm, tape = make_model(suite, task_id, model, cassette, cassette_dir, prices)
        with TraceWriter(trace_dir / f"{task_id}.jsonl", summary.run_id, task_id) as trace:
            result = await Coder(llm, limits=task_limits).solve(
                client, image, suite.agent_task(task_id), trace
            )
        record = TaskRecord(result, None)
        if tape is not None and cassette == "replay":
            try:
                tape.assert_complete()
            except CassetteError as e:
                record.cassette_error = str(e)
        gpath = trace_dir / f"{task_id}.grade.jsonl"
        with TraceWriter(gpath, summary.run_id, task_id) as gtrace:
            try:
                record.grade = await grade(
                    TracedClient(client, gtrace), image, suite.grader_task(task_id), result.patch
                )
            except (SandboxdError, WorkspaceError) as e:
                record.grade_error = str(e)
            g = record.grade
            gtrace.emit(
                "grade",
                solved=bool(g and g.solved),
                applied=bool(g and g.applied),
                error=(g.error if g else record.grade_error),
                fail_to_pass=dict(g.fail_to_pass) if g else {},
                pass_to_pass=dict(g.pass_to_pass) if g else {},
                suspicious_paths=list(g.suspicious_paths) if g else [],
            )
        summary.records.append(record)
    (trace_dir / "summary.json").write_text(json.dumps(summary.to_json(), indent=1) + "\n")
    return summary
