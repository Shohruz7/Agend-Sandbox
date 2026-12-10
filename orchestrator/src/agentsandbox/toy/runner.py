"""Run the coder on toy tasks through the durable engine, and grade each one.

The run's event store is `<trace dir>/store.db` unless given. Each task gets two traces:
`<task>.jsonl` (the coder: every model call, tool call and sandbox operation) and
`<task>.grade.jsonl` (the grader's sandbox and the grade). They're kept apart so the
coder's trace never contains anything from the hidden tests.
"""

from __future__ import annotations

import json
import logging
import os
import platform
import subprocess
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

from agentsandbox.agents.coder import CoderResult
from agentsandbox.agents.prompt import load_prompt
from agentsandbox.client import AsyncSandboxdClient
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
from agentsandbox.trace import TracedClient, TraceWriter
from agentsandbox.workflow.budgets import Budgets
from agentsandbox.workflow.engine import EngineConfig, TaskEngine, TaskOutcome
from agentsandbox.workflow.ops import DockerOps
from agentsandbox.workflow.sqlite import AsyncStore, SQLiteStore
from agentsandbox.workflow.store import Lease, LeaseLost
from agentsandbox.workflow.worker import Job, Worker

CassetteMode = Literal["off", "record", "replay"]
REAL_MODELS: dict[str, ProviderConfig] = {c.model: c for c in (DEEPSEEK_FLASH, DEEPSEEK_V4_PRO)}
MODELS = ("fake", *REAL_MODELS)
log = logging.getLogger(__name__)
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
    runtime: str = "unknown"  # from sandboxd's health: runsc, or runc (not isolated)
    isolated: bool | None = None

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
            "runtime": self.runtime,
            "isolated": self.isolated,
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
            f"cost ${self.cost_usd:.4f}; runtime {self.runtime}"
            f"{'' if self.isolated else ' (NOT ISOLATED)'}; traces in {self.trace_dir}"
        )
        return "\n".join(rows)


def check_model_setup(model: str, cassette: CassetteMode, max_usd: float | None) -> None:
    if model not in MODELS:
        raise RunError(f"unknown model {model!r}; choose from {', '.join(MODELS)}")
    if model == "fake":
        if cassette != "off":
            raise RunError("the fake model needs no cassette; use --cassette off")
        return
    if cassette != "replay":
        if max_usd is None or max_usd <= 0:
            raise RunError("a paid run needs a hard cap: pass --max-usd")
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


@dataclass(frozen=True)
class RunHooks:
    """Test hooks: wrap each task's model; run code at the engine's step points."""

    wrap_model: Callable[[Model], Model] | None = None
    at_point: Callable[[str, TaskEngine], Awaitable[None]] | None = None


async def run_tasks(
    client: AsyncSandboxdClient,
    task_ids: Sequence[str],
    *,
    image: str,
    trace_dir: Path,
    model: str = "fake",
    cassette: CassetteMode = "off",
    cassette_dir: Path | None = None,
    budgets: Budgets | None = None,
    max_usd: float | None = None,
    suite: ToySuite | None = None,
    run_id: str | None = None,
    concurrency: int = 1,
    store_path: Path | None = None,
    hooks: RunHooks | None = None,
) -> RunSummary:
    """Run the coder on `task_ids` through the durable engine (ADR 0003): each task's steps
    go to the event store, so a crashed task can be resumed from it."""
    check_model_setup(model, cassette, max_usd)
    suite = suite or ToySuite()
    hooks = hooks or RunHooks()
    budgets = budgets or Budgets()
    if max_usd is not None:
        budgets = replace(budgets, run_cost_usd=max_usd)
    prices = PriceTable.load()
    cassette_dir = cassette_dir or CASSETTE_ROOT / model
    # Small local file writes; blocking briefly is harmless.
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
    health = await client.health()
    summary.runtime, summary.isolated = health.runtime, health.isolated
    if not health.isolated:
        log.warning("sandboxd runs %s: sandboxes are NOT isolated (dev only)", health.runtime)

    store = AsyncStore(SQLiteStore(store_path or trace_dir / "store.db"))
    config = {"model": model, "cassette": cassette, "image": image, "budgets": budgets.to_json()}
    await store.create_run(summary.run_id, config, _sh("git", "rev-parse", "HEAD"), time.time())
    await store.add_tasks(summary.run_id, list(task_ids))
    engine_config = EngineConfig(budgets=budgets, image=image)
    tapes: dict[str, Cassette | None] = {}
    records: dict[str, TaskRecord] = {}

    async def factory(lease: Lease) -> Job:
        task_id = lease.task_id
        task = suite.agent_task(task_id)
        llm, tape = make_model(suite, task_id, model, cassette, cassette_dir, prices)
        tapes[task_id] = tape
        if hooks.wrap_model is not None:
            llm = hooks.wrap_model(llm)
        session = f"{lease.worker}@{lease.epoch}"
        trace = TraceWriter(
            trace_dir / f"{task_id}.jsonl", summary.run_id, task_id, append=True, session=session
        )
        gtrace = TraceWriter(
            trace_dir / f"{task_id}.grade.jsonl",
            summary.run_id,
            task_id,
            append=True,
            session=session,
        )
        ops = DockerOps(
            TracedClient(client, trace), image, labels={"role": "coder", "task": task_id}
        )

        async def grader(patch: str) -> dict[str, Any]:
            g = await grade(TracedClient(client, gtrace), image, suite.grader_task(task_id), patch)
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

        engine = TaskEngine(
            store, lease, ops, llm, grader, trace, config=engine_config, crash=at_point
        )
        holder["engine"] = engine

        async def close() -> None:
            await ops.close()
            trace.close()
            gtrace.close()

        return Job(engine, task, close)

    async def on_result(lease: Lease, out: TaskOutcome | None, err: BaseException | None) -> None:
        task_id = lease.task_id
        if isinstance(err, LeaseLost):
            return  # the task's new owner reports it; this session's view is stale
        if out is None:
            record = TaskRecord(
                _internal_error(task_id, summary.prompt_version, err or RuntimeError("?")), None
            )
        else:
            grade_result = GradeResult.from_record(out.grade) if out.grade is not None else None
            record = TaskRecord(
                out.result,
                grade_result,
                grade_error=None if grade_result is not None else "grading failed",
            )
            tape = tapes.get(task_id)
            if tape is not None and cassette == "replay":
                try:
                    tape.assert_complete()
                except CassetteError as e:
                    record.cassette_error = str(e)
        records[task_id] = record
        summary.records = [records[t] for t in task_ids if t in records]
        _write_summary(trace_dir, summary)

    worker = Worker(
        store,
        summary.run_id,
        f"worker-{os.getpid()}",
        concurrency=concurrency,
        lease_ttl_s=engine_config.lease_ttl_s,
    )
    try:
        await worker.run(factory, on_result)
    finally:
        _write_summary(trace_dir, summary)
    return summary


def _write_summary(trace_dir: Path, summary: RunSummary) -> None:
    (trace_dir / "summary.json").write_text(json.dumps(summary.to_json(), indent=1) + "\n")


def _internal_error(task_id: str, prompt_version: str, e: BaseException) -> CoderResult:
    """A task the orchestrator itself failed on. Its spend, if any, is unknown here: the
    trace's model_call lines up to the failure hold what was recorded."""
    return CoderResult(
        task_id=task_id,
        outcome="error:internal",
        ended_by="error",
        patch="",
        patch_truncated=False,
        turns=0,
        input_tokens=0,
        output_tokens=0,
        cost_usd=0.0,
        wall_s=0.0,
        prompt_version=prompt_version,
        models_returned=(),
        error=f"internal: {type(e).__name__}: {str(e)[:500]}",
    )


def _sh(*cmd: str) -> str:
    r = subprocess.run(cmd, capture_output=True, text=True, check=False)  # noqa: S603
    return r.stdout.strip() if r.returncode == 0 else ""


def write_results(summary: RunSummary, out_dir: Path, *, prices: PriceTable | None = None) -> Path:
    """Write `toy-coder-<model>-<YYYYMMDD>-<shortsha>.json` into out_dir (bench/results/ for
    the recording run). Never overwrites: a second run the same day gets a suffix."""
    prices = prices or PriceTable.load()
    sha = _sh("git", "rev-parse", "HEAD")
    day = time.strftime("%Y%m%d", time.gmtime())
    stem = f"toy-coder-{summary.model}-{day}-{sha[:7] or 'nogit'}"
    path = out_dir / f"{stem}.json"
    n = 1
    while path.exists():
        n += 1
        path = out_dir / f"{stem}-{n}.json"
    entry = prices.as_dict().get("models", {}).get(summary.model, {})
    doc = {
        "kind": "toy-coder",
        "environment": {
            "git_commit": sha,
            "git_dirty": bool(_sh("git", "status", "--porcelain", "--untracked-files=no")),
            "python": platform.python_version(),
            "os": platform.system(),
            "arch": platform.machine(),
            "runtime": summary.runtime,
            "isolated": summary.isolated,
            "image": summary.image,
            # Workspace storage (ADR 0005): replay needs the same one, since directory
            # listings the model asks for come back in the filesystem's own order.
            "workspace": os.environ.get("ASBX_WORKSPACE", "volume"),
            "image_id": _sh("docker", "image", "inspect", summary.image, "--format", "{{.Id}}"),
            "price_table_checked": entry.get("checked"),
            "price_note": entry.get("note"),
        },
        **summary.to_json(),
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, indent=1) + "\n")
    return path
