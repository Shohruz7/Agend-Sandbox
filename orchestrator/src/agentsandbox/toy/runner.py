"""Run the coder on toy tasks through the durable engine, and grade each one.

The run's event store is `<trace dir>/store.db` unless given. Each task gets two traces:
`<task>.jsonl` (the coder: every model call, tool call and sandbox operation) and
`<task>.grade.jsonl` (the grader's sandbox and the grade). They're kept apart so the
coder's trace never contains anything from the hidden tests.

Tasks run in this process (`workers=0`, which tests with Python hooks use) or in worker
processes kept alive by the scheduler. Either way the summary is built from the store,
so it is the same whichever worker finished a task, and `resume_run` finishes a run
whose orchestrator died.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import platform
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

from agentsandbox.agents.coder import CoderResult
from agentsandbox.agents.prompt import load_prompt
from agentsandbox.client import AsyncSandboxdClient
from agentsandbox.eval.toy import GradeResult
from agentsandbox.models.prices import PriceTable
from agentsandbox.toy.jobs import (
    CASSETTE_ROOT,
    MODELS,
    REAL_MODELS,
    CassetteMode,
    RunHooks,
    RunSpec,
    job_factory,
    make_model,
)
from agentsandbox.toy.suite import ToySuite
from agentsandbox.workflow.budgets import Budgets
from agentsandbox.workflow.engine import TaskOutcome
from agentsandbox.workflow.ops import INFRA_ERRORS
from agentsandbox.workflow.pipeline import PipelineConfig
from agentsandbox.workflow.scheduler import Scheduler
from agentsandbox.workflow.sqlite import AsyncStore, SQLiteStore
from agentsandbox.workflow.store import Lease, StoreError, TaskRow
from agentsandbox.workflow.worker import INTERNAL_ERROR, Worker

log = logging.getLogger(__name__)


class RunError(RuntimeError):
    """The run can't start as configured (unknown model, missing key, bad mode)."""


@dataclass
class TaskRecord:
    coder: CoderResult
    grade: GradeResult | None
    grade_error: str | None = None
    cassette_error: str | None = None
    pipeline: dict[str, Any] | None = None  # attempts, sessions and what was submitted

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
            "pipeline": self.pipeline,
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
    unfinished: list[str] = field(default_factory=list)  # not done when the run stopped
    config: dict[str, Any] = field(default_factory=lambda: PipelineConfig().to_json())
    budgets: dict[str, Any] = field(default_factory=dict)
    max_usd: float | None = None
    runtime: str = "unknown"  # from sandboxd's health: runsc, or runc (not isolated)
    isolated: bool | None = None
    workers: int = 0  # worker processes; 0: in this process
    worker_restarts: int = 0
    spent_usd: float | None = None  # the store's total, with spend no task record has
    snapshots_left: int = 0  # snapshots the end-of-run sweep could not delete

    @property
    def solved(self) -> list[str]:
        return [r.coder.task_id for r in self.records if r.solved]

    @property
    def cost_usd(self) -> float:
        if self.spent_usd is not None:
            return self.spent_usd
        return sum(r.coder.cost_usd for r in self.records)

    def to_json(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "model": self.model,
            "cassette": self.cassette,
            "prompt_version": self.prompt_version,
            "config": self.config,
            "budgets": self.budgets,
            "image": self.image,
            "runtime": self.runtime,
            "isolated": self.isolated,
            "trace_dir": self.trace_dir,
            "max_usd": self.max_usd,
            "workers": self.workers,
            "worker_restarts": self.worker_restarts,
            "snapshots_left": self.snapshots_left,
            "solved": self.solved,
            "solved_count": len(self.solved),
            "tasks": len(self.records) + len(self.unfinished),
            "unfinished": self.unfinished,
            "cost_usd": self.cost_usd,
            "records": [r.to_json() for r in self.records],
        }

    def table(self) -> str:
        rows = [
            f"{'task':22} {'outcome':26} {'submitted as':13} {'tries':>5} {'solved':6} "
            f"{'turns':>5} {'tokens':>9} {'cost $':>9}"
        ]
        for r in self.records:
            c, p = r.coder, r.pipeline or {}
            rows.append(
                f"{c.task_id:22} {c.outcome:26} {p.get('policy_case', '-'):13} "
                f"{len(p.get('attempts', [])):>5} {'yes' if r.solved else 'no':6} {c.turns:>5} "
                f"{c.input_tokens + c.output_tokens:>9} {c.cost_usd:>9.4f}"
            )
        rows += [f"{t:22} unfinished" for t in self.unfinished]
        rows.append(
            f"solved {len(self.solved)}/{len(self.records) + len(self.unfinished)}; "
            f"cost ${self.cost_usd:.4f}; runtime {self.runtime}"
            f"{'' if self.isolated else ' (NOT ISOLATED)'}; traces in {self.trace_dir}"
        )
        return "\n".join(rows)


def check_model_setup(
    model: str, cassette: CassetteMode, max_usd: float | None, config: str = "coder"
) -> None:
    if model not in MODELS:
        raise RunError(f"unknown model {model!r}; choose from {', '.join(MODELS)}")
    if cassette != "off" and config != "coder":
        # shortcut: a recording is one conversation per task, extend it when M7/M8 need more.
        raise RunError("cassettes only hold the coder config; use --cassette off")
    if model == "fake":
        if cassette != "off":
            raise RunError("the fake model needs no cassette; use --cassette off")
        return
    if cassette != "replay":
        if max_usd is None or not 0 < max_usd < math.inf:
            raise RunError("a paid run needs a hard cap: pass --max-usd")
        var = REAL_MODELS[model].api_key_env
        if not os.environ.get(var):  # presence only; the value is never read here
            raise RunError(f"{var} is not set; a real run needs it (replay doesn't)")


@dataclass(frozen=True)
class Execution:
    """How to run the tasks: in this process, or in worker processes."""

    workers: int = 0  # 0: in this process (hooks allowed)
    concurrency: int = 1  # tasks at once per worker
    sandboxd: str | None = None  # unix:///socket, for worker processes
    hold_at: dict[str, str] = field(default_factory=dict)  # worker name -> point (tests)
    max_worker_restarts: int = 10
    on_scheduler: Callable[[Scheduler], None] | None = None  # sees the live workers (chaos)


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
    pipeline: PipelineConfig | None = None,
    max_usd: float | None = None,
    suite: ToySuite | None = None,
    run_id: str | None = None,
    concurrency: int = 1,
    store_path: Path | None = None,
    hooks: RunHooks | None = None,
    workers: int = 0,
    sandboxd: str | None = None,
    lease_ttl_s: float = 30.0,
    heartbeat_s: float = 10.0,
    outage_window_s: float = 120.0,
    hold_at: dict[str, str] | None = None,
    sandbox_ttl_s: int | None = None,
    max_worker_restarts: int = 10,
    on_scheduler: Callable[[Scheduler], None] | None = None,
    suite_name: Literal["toy", "swebench", "fix"] = "toy",
) -> RunSummary:
    """Start a run of `pipeline` (default: the coder alone) on `task_ids` through the
    durable engine (ADR 0003): each task's steps go to the event store, so a crashed task
    is resumed from it."""
    pipeline = pipeline or PipelineConfig()
    check_model_setup(model, cassette, max_usd, pipeline.name)
    budgets = budgets or Budgets()
    if max_usd is not None:
        budgets = replace(budgets, run_cost_usd=max_usd)
    # Absolute: worker processes and a later --resume may run from another directory.
    trace_dir = Path(await asyncio.to_thread(os.path.abspath, trace_dir))
    store_file = Path(
        await asyncio.to_thread(os.path.abspath, store_path or trace_dir / "store.db")
    )
    if await asyncio.to_thread(store_file.exists):
        raise RunError(f"{store_file} already holds a run; resume it with --resume RUN_ID")
    spec = RunSpec(
        model=model,
        cassette=cassette,
        image=image,
        trace_dir=str(trace_dir),
        cassette_dir=str(cassette_dir) if cassette_dir else "",
        budgets=budgets,
        pipeline=pipeline,
        max_usd=max_usd,
        lease_ttl_s=lease_ttl_s,
        heartbeat_s=heartbeat_s,
        outage_window_s=outage_window_s,
        sandbox_ttl_s=sandbox_ttl_s,
        suite=suite_name,
    )
    run_id = run_id or f"toy-{uuid.uuid4().hex[:12]}"
    os.makedirs(trace_dir, exist_ok=True)
    store = AsyncStore(SQLiteStore(store_file))
    await store.create_run(run_id, spec.to_json(), _sh("git", "rev-parse", "HEAD"), time.time())
    await store.add_tasks(run_id, list(task_ids))
    how = Execution(
        workers, concurrency, sandboxd, dict(hold_at or {}), max_worker_restarts, on_scheduler
    )
    return await _execute(client, store, store_file, run_id, spec, how, suite, hooks)


async def resume_run(
    client: AsyncSandboxdClient,
    store_path: Path,
    run_id: str,
    *,
    workers: int = 1,
    concurrency: int = 1,
    sandboxd: str | None = None,
    suite: ToySuite | None = None,
) -> RunSummary:
    """Finish a run whose orchestrator stopped: same spec, same tasks, from the store.
    Tasks a dead worker still holds are taken over once their leases expire."""
    if not await asyncio.to_thread(store_path.exists):
        raise RunError(f"no event store at {store_path}")
    store = AsyncStore(SQLiteStore(store_path))
    try:
        spec = RunSpec.from_json(await store.run_config(run_id))
    except StoreError as e:
        raise RunError(str(e)) from e
    if spec.cassette == "record":
        # A recording can't be continued: a new session would start a new cassette over
        # the old one. Resuming a recording run is out of scope (docs/tasks/M5.md).
        raise RunError("a recording run can't be resumed; record it again from the start")
    check_model_setup(spec.model, spec.cassette, spec.max_usd, spec.pipeline.name)
    how = Execution(workers, concurrency, sandboxd)
    return await _execute(client, store, store_path, run_id, spec, how, suite, None)


async def _execute(
    client: AsyncSandboxdClient,
    store: AsyncStore,
    store_file: Path,
    run_id: str,
    spec: RunSpec,
    how: Execution,
    suite: ToySuite | None,
    hooks: RunHooks | None,
) -> RunSummary:
    trace_dir = Path(spec.trace_dir)
    summary = RunSummary(
        run_id=run_id,
        model=spec.model,
        cassette=spec.cassette,
        prompt_version=load_prompt("coder").version,
        image=spec.image,
        trace_dir=str(trace_dir),
        config=spec.pipeline.to_json(),
        budgets=spec.budgets.to_json(),
        max_usd=spec.max_usd,
        workers=how.workers,
    )
    health = await client.health()
    summary.runtime, summary.isolated = health.runtime, health.isolated
    if not health.isolated:
        log.warning("sandboxd runs %s: sandboxes are NOT isolated (dev only)", health.runtime)
    try:
        if how.workers == 0:
            await _in_process(client, store, run_id, spec, how, suite, hooks)
        else:
            if hooks is not None:
                raise RunError("test hooks need workers=0 (they are Python callables)")
            if how.sandboxd is None:
                raise RunError("worker processes need the sandboxd socket (unix:///...)")
            summary.worker_restarts = await _processes(store, store_file, run_id, spec, how)
        summary.snapshots_left = await _sweep(client, store, run_id)
        if all(t.status == "done" for t in await store.tasks(run_id)):
            await store.set_run_status(run_id, "done", time.time())
    finally:
        await _summarise(store, run_id, summary, graded=spec.suite == "toy")
        _write_summary(trace_dir, summary)
    return summary


async def _in_process(
    client: AsyncSandboxdClient,
    store: AsyncStore,
    run_id: str,
    spec: RunSpec,
    how: Execution,
    suite: ToySuite | None,
    hooks: RunHooks | None,
) -> None:
    factory = job_factory(spec, run_id, client, store, suite=suite, hooks=hooks)

    async def on_result(lease: Lease, out: TaskOutcome | None, err: BaseException | None) -> None:
        if out is None:
            log.warning("%s: ended in this session without a result: %r", lease.task_id, err)

    worker = Worker(
        store,
        run_id,
        f"worker-{os.getpid()}",
        concurrency=how.concurrency,
        lease_ttl_s=spec.lease_ttl_s,
        heartbeat_s=spec.heartbeat_s,
        poll_s=min(1.0, spec.lease_ttl_s / 4),
    )
    await worker.run(factory, on_result, until_done=True)


async def _processes(
    store: AsyncStore, store_file: Path, run_id: str, spec: RunSpec, how: Execution
) -> int:
    assert how.sandboxd is not None

    def command(name: str) -> list[str]:
        argv = [sys.executable, "-m", "agentsandbox.toy.worker"]
        argv += ["--store", str(store_file), "--run", run_id, "--sandboxd", how.sandboxd or ""]
        argv += ["--name", name, "--concurrency", str(how.concurrency)]
        if name in how.hold_at:
            argv += ["--hold-at", how.hold_at[name]]
        return argv

    scheduler = Scheduler(
        store,
        run_id,
        how.workers,
        command,
        log_dir=Path(spec.trace_dir),
        env=dict(os.environ),
        max_restarts=how.max_worker_restarts,
    )
    if how.on_scheduler is not None:
        how.on_scheduler(scheduler)
    await scheduler.run()
    return scheduler.restarts


async def _sweep(client: AsyncSandboxdClient, store: AsyncStore, run_id: str) -> int:
    """Delete finished tasks' snapshots that their own cleanup step missed (it failed, or
    the task shared them with one still running then). Returns how many are left."""
    gen, ids = await store.claim_gc(run_id)
    left: list[str] = []
    for sid in ids:
        try:
            await client.delete_snapshot(sid)
        except INFRA_ERRORS as e:
            log.warning("could not delete snapshot %s: %s", sid, e)
            left.append(sid)
    if left:
        await store.unclaim_gc(gen, left)
    return len(left)


def record_from_row(row: TaskRow, patch: str, prompt_version: str) -> TaskRecord | None:
    """A finished task's record, rebuilt from its stored result; None if not finished."""
    if row.status != "done":
        return None
    result = row.result or {}
    if "coder" not in result:
        error = result.get("internal_error") or row.final_reason or "no result recorded"
        reason = row.final_reason or INTERNAL_ERROR
        return TaskRecord(_internal_error(row, prompt_version, reason, error), None)
    stored = result.get("grade")
    grade_result = GradeResult.from_record(stored) if stored is not None else None
    return TaskRecord(
        CoderResult.from_json(result["coder"], patch),
        grade_result,
        grade_error=None if grade_result is not None else "grading failed",
        cassette_error=result.get("cassette_error") or result.get("extra_error"),
        pipeline=result.get("pipeline"),
    )


async def _summarise(store: AsyncStore, run_id: str, summary: RunSummary, *, graded: bool) -> None:
    patches = {p.task_id: p.patch for p in await store.predictions(run_id)}
    summary.records, summary.unfinished = [], []
    summary.spent_usd = await store.run_spent(run_id)
    for row in await store.tasks(run_id):
        record = record_from_row(row, patches.get(row.task_id, ""), summary.prompt_version)
        if record is None:
            summary.unfinished.append(row.task_id)
        else:
            if not graded and "coder" in (row.result or {}):
                record.grade_error = None  # graded later, not failed
            summary.records.append(record)


def _write_summary(trace_dir: Path, summary: RunSummary) -> None:
    (trace_dir / "summary.json").write_text(json.dumps(summary.to_json(), indent=1) + "\n")


def _internal_error(row: TaskRow, prompt_version: str, outcome: str, error: str) -> CoderResult:
    """A task the orchestrator itself failed on, with what it had spent by then."""
    return CoderResult(
        task_id=row.task_id,
        outcome=outcome,
        ended_by="error",
        patch="",
        patch_truncated=False,
        turns=0,
        input_tokens=row.spend.tokens_in,
        output_tokens=row.spend.tokens_out,
        cost_usd=row.spend.usd,
        wall_s=0.0,
        prompt_version=prompt_version,
        models_returned=(),
        error=f"internal: {error[:500]}",
    )


def _sh(*cmd: str) -> str:
    r = subprocess.run(cmd, capture_output=True, text=True, check=False)  # noqa: S603
    return r.stdout.strip() if r.returncode == 0 else ""


def write_results(summary: RunSummary, out_dir: Path, *, prices: PriceTable | None = None) -> Path:
    return write_results_doc("toy", summary.to_json(), out_dir, prices=prices)


def write_results_doc(
    suite: str, summary: Mapping[str, Any], out_dir: Path, *, prices: PriceTable | None = None
) -> Path:
    """Write `<suite>-<config>-<model>-<YYYYMMDD>-<shortsha>.json` into out_dir (bench/results/ for
    the recording run). Never overwrites: a second run the same day gets a suffix."""
    prices = prices or PriceTable.load()
    sha = _sh("git", "rev-parse", "HEAD")
    day = time.strftime("%Y%m%d", time.gmtime())
    kind = f"{suite}-{summary['config']['name']}"
    stem = f"{kind}-{summary['model']}-{day}-{sha[:7] or 'nogit'}"
    path = out_dir / f"{stem}.json"
    n = 1
    while path.exists():
        n += 1
        path = out_dir / f"{stem}-{n}.json"
    entry = prices.as_dict().get("models", {}).get(summary["model"], {})
    doc = {
        "kind": kind,
        "environment": {
            "git_commit": sha,
            "git_dirty": bool(_sh("git", "status", "--porcelain", "--untracked-files=no")),
            "python": platform.python_version(),
            "os": platform.system(),
            "arch": platform.machine(),
            "runtime": summary["runtime"],
            "isolated": summary["isolated"],
            "image": summary["image"],
            # Workspace storage (ADR 0005): replay needs the same one, since directory
            # listings the model asks for come back in the filesystem's own order.
            "workspace": os.environ.get("ASBX_WORKSPACE", "volume"),
            "image_id": _sh("docker", "image", "inspect", summary["image"], "--format", "{{.Id}}"),
            "price_table_checked": entry.get("checked"),
            "price_note": entry.get("note"),
        },
        **summary,
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, indent=1) + "\n")
    return path


__all__ = [
    "CASSETTE_ROOT",
    "MODELS",
    "REAL_MODELS",
    "Execution",
    "RunError",
    "RunHooks",
    "RunSpec",
    "RunSummary",
    "TaskRecord",
    "check_model_setup",
    "make_model",
    "record_from_row",
    "resume_run",
    "run_tasks",
    "write_results",
    "write_results_doc",
]
