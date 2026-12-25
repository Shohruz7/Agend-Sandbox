"""Build a toy task's job (model, traces, sandboxes, grader, engine) from the run's spec.

The spec is stored as the run's config, so a worker process started with only the store
path and run id builds exactly the jobs the run was started with, and `--resume` cannot
change them. In-process runs and worker processes share this code.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from agentsandbox.client import AsyncSandboxdClient, RetryPolicy
from agentsandbox.eval.swebench import SwebenchSuite
from agentsandbox.eval.toy import deaths_during_tests, grade
from agentsandbox.fix.suite import FixSuite
from agentsandbox.models.base import Model
from agentsandbox.models.cassette import Cassette, CassetteError, recording_model, replay_model
from agentsandbox.models.openai_compat import (
    DEEPSEEK_FLASH,
    DEEPSEEK_V4_PRO,
    OpenAICompatibleModel,
    ProviderConfig,
)
from agentsandbox.models.prices import PriceTable
from agentsandbox.toy.suite import ToySuite
from agentsandbox.trace import TracedClient, TraceWriter
from agentsandbox.workflow.budgets import Budgets
from agentsandbox.workflow.engine import EngineConfig, TaskEngine
from agentsandbox.workflow.ops import DockerOps
from agentsandbox.workflow.pipeline import PipelineConfig
from agentsandbox.workflow.sqlite import AsyncStore
from agentsandbox.workflow.store import Lease
from agentsandbox.workflow.worker import Job, JobFactory

log = logging.getLogger(__name__)

CassetteMode = Literal["off", "record", "replay"]
REAL_MODELS: dict[str, ProviderConfig] = {c.model: c for c in (DEEPSEEK_FLASH, DEEPSEEK_V4_PRO)}
MODELS = ("fake", *REAL_MODELS)
CASSETTE_ROOT = Path(__file__).resolve().parents[3] / "tests" / "cassettes" / "toy"


@dataclass(frozen=True)
class RunSpec:
    """Everything a worker needs to run the run's tasks; stored as the run's config."""

    model: str
    cassette: CassetteMode
    image: str
    trace_dir: str
    cassette_dir: str = ""
    budgets: Budgets = field(default_factory=Budgets)
    pipeline: PipelineConfig = field(default_factory=PipelineConfig)
    max_usd: float | None = None
    lease_ttl_s: float = 30.0
    heartbeat_s: float = 10.0
    outage_window_s: float = 120.0  # how long to wait out an unreachable sandboxd (ADR 0007)
    # Lease TTL the task's sandboxes are created with (None: sandboxd's default, 120 s).
    # Shorter frees a dead worker's sandboxes sooner; their heartbeat renews at a third of it.
    sandbox_ttl_s: int | None = None
    # swebench: images per task, and no grade here; the official harness runs afterwards.
    suite: Literal["toy", "swebench", "fix"] = "toy"  # fix: an issue, in `trace_dir` (M12)

    def engine_config(self) -> EngineConfig:
        return EngineConfig(
            budgets=self.budgets,
            pipeline=self.pipeline,
            image=self.image,
            lease_ttl_s=self.lease_ttl_s,
        )

    def to_json(self) -> dict[str, Any]:
        d = asdict(self)
        d["budgets"] = self.budgets.to_json()
        return d

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> RunSpec:
        fields = dict(d)
        fields["budgets"] = Budgets(**fields["budgets"])
        fields["pipeline"] = PipelineConfig(**fields["pipeline"])
        return cls(**fields)


def make_model(
    task_id: str,
    model: str,
    cassette: CassetteMode,
    cassette_dir: Path,
    prices: PriceTable,
) -> tuple[Model, Cassette | None]:
    """A task's real model (all roles share it), recorded or replayed if asked."""
    config = REAL_MODELS[model]
    path = cassette_dir / f"{task_id}.json"
    if cassette == "record":
        return recording_model(config, prices, path)
    if cassette == "replay":
        return replay_model(config, prices, path)
    return OpenAICompatibleModel(config, prices), None


@dataclass(frozen=True)
class RunHooks:
    """Test hooks: wrap each task's model; run code at the engine's step points."""

    wrap_model: Callable[[Model], Model] | None = None
    at_point: Callable[[str, TaskEngine], Awaitable[None]] | None = None


def job_factory(
    spec: RunSpec,
    run_id: str,
    client: AsyncSandboxdClient,
    store: AsyncStore,
    *,
    suite: ToySuite | None = None,
    prices: PriceTable | None = None,
    hooks: RunHooks | None = None,
) -> JobFactory:
    suite = suite or ToySuite()
    swe = SwebenchSuite() if spec.suite == "swebench" else None
    fix = FixSuite(Path(spec.trace_dir)) if spec.suite == "fix" else None
    tasks = swe or fix or suite
    prices = prices or PriceTable.load()
    hooks = hooks or RunHooks()
    trace_dir = Path(spec.trace_dir)
    cassette_dir = Path(spec.cassette_dir) if spec.cassette_dir else CASSETTE_ROOT / spec.model
    engine_config = spec.engine_config()

    async def factory(lease: Lease) -> Job:
        task_id = lease.task_id
        task = await asyncio.to_thread(tasks.agent_task, task_id)
        real: Model | None = None
        tape: Cassette | None = None
        if spec.model != "fake":
            real, tape = make_model(task_id, spec.model, spec.cassette, cassette_dir, prices)

        def model_for(role: str, attempt: int) -> Model:
            llm = real or tasks.fake_model(task_id, role, attempt)
            return hooks.wrap_model(llm) if hooks.wrap_model is not None else llm

        session = f"{lease.worker}@{lease.epoch}"
        trace = TraceWriter(
            trace_dir / f"{task_id}.jsonl", run_id, task_id, append=True, session=session
        )
        gtrace = TraceWriter(
            trace_dir / f"{task_id}.grade.jsonl", run_id, task_id, append=True, session=session
        )
        # One policy for the task's sandboxd calls, coder and grader alike: waiting out an
        # outage or `capacity` pauses the task's active time (ADR 0007).
        policy = RetryPolicy(window_s=spec.outage_window_s)
        coder_client = TracedClient(client, trace)
        coder_client.retry = policy
        grade_client = TracedClient(client, gtrace)
        grade_client.retry = policy
        labels = {"role": "coder", "task": task_id}
        if swe is not None:
            ops = swe.ops(coder_client, task_id, labels=labels, ttl_s=spec.sandbox_ttl_s)
        elif fix is not None:
            ops = fix.ops(coder_client, spec.image, labels=labels, ttl_s=spec.sandbox_ttl_s)
        else:
            ops = DockerOps(coder_client, spec.image, labels=labels, ttl_s=spec.sandbox_ttl_s)

        async def grader(patch: str, previous_error: str | None) -> dict[str, Any] | None:
            if swe is not None or fix is not None:
                return None  # swebench grades later; a real issue has no hidden tests
            g = await grade(
                grade_client,
                spec.image,
                suite.grader_task(task_id),
                patch,
                ttl_s=spec.sandbox_ttl_s,
                earlier_deaths=deaths_during_tests(previous_error),
            )
            gtrace.emit(
                "grade",
                solved=g.solved,
                applied=g.applied,
                error=g.error,
                fail_to_pass=dict(g.fail_to_pass),
                pass_to_pass=dict(g.pass_to_pass),
                suspicious_paths=list(g.suspicious_paths),
            )
            return g.to_record()

        holder: dict[str, TaskEngine] = {}

        async def at_point(point: str) -> None:
            if hooks.at_point is not None:
                await hooks.at_point(point, holder["engine"])

        def extra(engine: TaskEngine) -> dict[str, Any]:
            if tape is None or spec.cassette != "replay":
                return {}
            try:
                tape.assert_complete(earlier_turns=engine.earlier_turns)
            except CassetteError as e:
                return {"cassette_error": str(e)}
            return {}

        engine = TaskEngine(
            store,
            lease,
            ops,
            model_for,
            grader,
            trace,
            config=engine_config,
            crash=at_point,
            result_extra=extra,
        )
        holder["engine"] = engine
        policy.on_wait = engine.on_wait

        async def close() -> None:
            await ops.close()
            trace.close()
            gtrace.close()

        return Job(engine, task, close)

    return factory


__all__ = [
    "CASSETTE_ROOT",
    "MODELS",
    "REAL_MODELS",
    "CassetteMode",
    "RunHooks",
    "RunSpec",
    "job_factory",
    "make_model",
]
