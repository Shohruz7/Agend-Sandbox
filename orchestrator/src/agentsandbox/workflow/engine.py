"""The durable task engine (ADR 0003): one coder attempt on one task, as recorded steps.

Steps, in order (identity `(run, task, stage, attempt, seq)`; attempt 1 in M5):
- `setup/1/0`: create a sandbox, write and commit the repo, take the base snapshot;
- `coder/1/k`: turn k: the model call (from the cache if this exact request was
  answered before), every tool call it asked for, then a snapshot and the diff hash;
- `coder_end/1/0`: how the loop ended, so a resume never decides it again;
- `capture/1/0`: the patch, from the last snapshot; then the sandbox is destroyed;
- `grade/1/0`: the grader, in its own sandbox;
- `predict/1/0`: the prediction row, written exactly once.

Each step is recorded `started` before any side effect and `completed` with its output
after. `run()` first replays every completed step from its output (no model call, no
sandbox call), then carries on at the first step that isn't completed. The step in
flight when a process died runs again in a new sandbox restored from the last snapshot.
A step whose sandbox is lost restarts the same way; a step runs at most 5 times
(ADR 0007).

The orchestrator decides: budgets, loop detection and the outcome are code here.
"""

from __future__ import annotations

import hashlib
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from agentsandbox.agents.coder import CoderResult
from agentsandbox.agents.prompt import Prompt, load_prompt
from agentsandbox.agents.wrap import issue_message
from agentsandbox.models.base import Model
from agentsandbox.models.types import Params, SystemMessage, UserMessage
from agentsandbox.toy.suite import AgentTask
from agentsandbox.trace import TraceWriter
from agentsandbox.workflow import budgets as bud
from agentsandbox.workflow.loops import LoopDetector
from agentsandbox.workflow.ops import (
    INFRA_ERRORS,
    AgentWorkspaceError,
    Grader,
    SandboxOps,
    delete_snapshots,
)
from agentsandbox.workflow.serde import sha256
from agentsandbox.workflow.session import ATTEMPT, Session
from agentsandbox.workflow.sqlite import AsyncStore
from agentsandbox.workflow.steps import (
    MAX_EXECUTIONS,
    CrashPoint,
    StepRetriesExhausted,
    StepRunner,
    exhausted,
)
from agentsandbox.workflow.store import Lease, StepKey

log = logging.getLogger(__name__)

POLICY_CASE = "coder_only"

SETUP = StepKey("setup", ATTEMPT, 0)
CODER_END = StepKey("coder_end", ATTEMPT, 0)
CAPTURE = StepKey("capture", ATTEMPT, 0)
GRADE = StepKey("grade", ATTEMPT, 0)
PREDICT = StepKey("predict", ATTEMPT, 0)
GC = StepKey("gc", ATTEMPT, 0)


@dataclass(frozen=True)
class EngineConfig:
    budgets: bud.Budgets = field(default_factory=bud.Budgets)
    params: Params = field(default_factory=Params)
    lease_ttl_s: float = 30.0
    max_executions: int = MAX_EXECUTIONS
    policy_case: str = POLICY_CASE
    image: str = ""  # recorded in the trace only


@dataclass(frozen=True)
class TaskOutcome:
    result: CoderResult
    grade: dict[str, Any] | None
    tool_calls: int
    active_s: float
    executions: int  # step executions in this session, restarts included
    restarts: int  # executions that ran a step again (crash or lost sandbox)


class TaskEngine:
    def __init__(
        self,
        store: AsyncStore,
        lease: Lease,
        ops: SandboxOps,
        model: Model,
        grader: Grader,
        trace: TraceWriter,
        *,
        config: EngineConfig | None = None,
        prompt: Prompt | None = None,
        clock: Callable[[], float] = time.monotonic,
        wallclock: Callable[[], float] = time.time,
        crash: CrashPoint | None = None,
        result_extra: Callable[[TaskEngine], Mapping[str, Any]] | None = None,
    ) -> None:
        self.config = config or EngineConfig()
        self.budgets = self.config.budgets
        self.model = model
        self.grader = grader
        self.prompt = prompt or load_prompt("coder")
        self._result_extra = result_extra
        self.steps = StepRunner(
            store,
            lease,
            ops,
            trace,
            lease_ttl_s=self.config.lease_ttl_s,
            max_executions=self.config.max_executions,
            clock=clock,
            wallclock=wallclock,
            crash=crash,
        )
        self.coder = Session(self.steps, model, self.prompt, self.budgets, self.config.params)
        self._fail: dict[str, Any] | None = None
        self.base_diff = ""
        self.earlier_turns = 0
        # The worker's heartbeat and the sandboxd client's retry policy call these.
        self.book_active = self.steps.book_active
        self.on_wait = self.steps.on_wait
        self.abandon = self.steps.abandon

    @property
    def lease(self) -> Lease:
        return self.steps.lease

    @property
    def sandbox_id(self) -> str | None:
        """The sandbox the task is using right now, if any (for test hooks)."""
        return self.steps.sandbox_id

    # --- the task ---

    async def run(self, task: AgentTask) -> TaskOutcome:
        lease = self.steps.lease
        self.steps.store_id = await self.steps.store.store_id()
        records = await self.steps.store.steps(lease.run_id, lease.task_id)
        self.steps.records = {r.key: r for r in records}
        # Turns earlier sessions asked the model for (a started turn may have been
        # answered and cached): for the replay check, which can't see their requests.
        self.earlier_turns = sum(r.key.stage == "coder" for r in records)
        row = await self.steps.store.task(lease.run_id, lease.task_id)
        self.steps.booked = row.spend.active_s
        if records:
            first = next((r for r in records if r.status != "completed"), None)
            self.steps.trace.emit(
                "resumed",
                worker=lease.worker,
                epoch=lease.epoch,
                from_step=str(first.key) if first else "after the last step",
                completed_steps=sum(r.status == "completed" for r in records),
            )
        else:
            self.steps.trace.emit(
                "task_start",
                agent="coder",
                model=self.model.name,
                prompt_version=self.prompt.version,
                image=self.config.image,
                limits=self.budgets.to_json(),
            )
        if row.sandbox_id is not None:
            # A sandbox from an earlier session: its state is unknown, so it goes.
            await self.steps.destroy(row.sandbox_id)

        self.coder.messages = [
            SystemMessage(self.prompt.text),
            UserMessage(issue_message(task.issue)),
        ]
        end = await self._setup_and_code(task)
        captured = await self._capture()
        patch, truncated = captured["patch"], captured["truncated"]
        grade = await self._grade(patch)
        await self._predict(patch)
        # A patch lost to infrastructure, or a prediction that couldn't be written,
        # decides the outcome over how the loop ended.
        fail = captured if "kind" in captured else self._fail
        outcome = fail["kind"] if fail is not None else _outcome(end, patch)
        error = (fail or {}).get("error") or end.get("error") or captured.get("error")
        await self._gc()

        spend = await self.steps.store.spend(lease.run_id, lease.task_id)
        result = CoderResult(
            task_id=lease.task_id,
            outcome=outcome,
            ended_by=end["ended_by"],
            patch=patch,
            patch_truncated=truncated,
            turns=self.coder.turns,
            input_tokens=spend.tokens_in,
            output_tokens=spend.tokens_out,
            cost_usd=spend.usd,
            wall_s=self.steps.active(),
            prompt_version=self.prompt.version,
            models_returned=tuple(self.coder.models_returned),
            error=error,
        )
        record: dict[str, Any] = {
            "coder": result.to_json(),
            "grade": grade,
            "tool_calls": self.coder.tool_calls,
            "restarts": self.steps.restarts,
        }
        if self._result_extra is not None:
            try:
                record.update(self._result_extra(self))
            except Exception as e:  # noqa: BLE001 - a reporting bug must not lose the task
                log.exception("%s: extra result fields failed", lease.task_id)
                record["extra_error"] = f"{type(e).__name__}: {e}"[:500]
        await self.steps.crash("before_release")
        await self.steps.store.release(lease, "done", outcome, self.steps.wall(), result=record)
        self.steps.trace.emit(
            "task_end",
            outcome=outcome,
            ended_by=result.ended_by,
            turns=result.turns,
            patch_bytes=len(patch.encode()),
            patch_truncated=truncated,
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            cost_usd=result.cost_usd,
            wall_s=round(result.wall_s, 3),
            error=result.error,
            cleanup_error=None,
        )
        return TaskOutcome(
            result,
            grade,
            self.coder.tool_calls,
            self.steps.active(),
            self.steps.executions,
            self.steps.restarts,
        )

    async def _setup_and_code(self, task: AgentTask) -> dict[str, Any]:
        done = self.steps.done(CODER_END)
        try:
            setup = self.steps.done(SETUP) or await self.steps.step(
                SETUP,
                sha256({n: hashlib.sha256(b).hexdigest() for n, b in task.files.items()}),
                lambda: self._do_setup(task.files),
            )
        except StepRetriesExhausted as e:
            if done:
                return done
            return await self._end(exhausted(e))
        self.coder.base_sha = setup["base_sha"]
        self.base_diff = self.coder.last_diff = setup["diff_hash"]
        self.steps.last_snapshot = setup["snapshot_id"]
        self.coder.detector = LoopDetector(self.base_diff)

        stop: dict[str, Any] | None = None
        seq = 1
        while (turn := self.steps.done(StepKey("coder", ATTEMPT, seq))) is not None:
            stop = self.coder.apply_turn(turn)
            seq += 1
        if done:
            return done
        while stop is None:
            try:
                stop = await self.coder.turn(seq)
            except StepRetriesExhausted as e:
                stop = exhausted(e)
            seq += 1
        return await self._end(stop)

    async def _end(self, stop: dict[str, Any]) -> dict[str, Any]:
        async def body() -> dict[str, Any]:
            return stop

        try:
            return await self.steps.step(CODER_END, sha256(stop), body)
        except StepRetriesExhausted as e:
            return exhausted(e)  # not durable, but every later session would end the same

    async def _capture(self) -> dict[str, Any]:
        """{patch, truncated}, plus `error` if it couldn't be read and `kind` if that
        failure decides the outcome (the patch was lost to infrastructure)."""
        out = self.steps.done(CAPTURE)
        if out is None:
            try:
                out = await self.steps.step(
                    CAPTURE, self.steps.last_snapshot or "", self._do_capture
                )
            except StepRetriesExhausted as e:
                end = exhausted(e)
                out = {"patch": "", "truncated": False, "error": end["error"], "kind": end["kind"]}
        if self.steps.ws is not None:
            await self.steps.destroy(self.steps.ws.id)
        return out

    async def _grade(self, patch: str) -> dict[str, Any] | None:
        out = self.steps.done(GRADE)
        if out is None:

            async def body() -> dict[str, Any]:
                try:
                    return {"grade": await self.grader(patch, self.steps.previous_error)}
                except INFRA_ERRORS:
                    raise  # restart the step
                except Exception as e:  # noqa: BLE001 - a grader bug must not lose the patch
                    return {"grade": None, "error": f"grader: {type(e).__name__}: {e}"[:500]}

            try:
                out = await self.steps.step(GRADE, sha256(patch), body)
            except StepRetriesExhausted as e:
                out = {"grade": None, "error": str(e)}
        # Grade details name hidden tests: the grader traces them in its own file, never
        # in the coder's trace.
        grade: dict[str, Any] | None = out["grade"]
        return grade

    async def _predict(self, patch: str) -> None:
        if self.steps.done(PREDICT) is not None:
            return

        async def body() -> dict[str, Any]:
            await self.steps.crash("before_prediction")
            written = await self.steps.store.write_prediction(
                self.steps.lease, patch, self.config.policy_case
            )
            await self.steps.crash("after_prediction")
            return {"written": written}

        try:
            await self.steps.step(PREDICT, sha256(patch), body)
        except StepRetriesExhausted as e:
            self._fail = exhausted(e)

    async def _gc(self) -> None:
        """Delete this task's snapshots that no unfinished task in the store still needs
        (ADR 0003). Best effort: a snapshot that can't be deleted now is left for the
        end-of-run sweep, and a failure here never changes the task's outcome."""
        if self.steps.done(GC) is not None:
            return

        async def body() -> dict[str, Any]:
            await self.steps.drop_sandbox()  # nothing after this step needs one
            gen, ids = await self.steps.store.claim_gc(
                self.steps.lease.run_id, self.steps.lease.task_id
            )
            deleted, left = await delete_snapshots(self.steps.ops, ids)
            if left:
                await self.steps.store.unclaim_gc(gen, left)  # for the end-of-run sweep
            return {"deleted": len(deleted), "left": len(left)}

        try:
            await self.steps.step(GC, sha256(""), body)
        except StepRetriesExhausted as e:
            log.warning("%s: snapshot cleanup gave up: %s", self.steps.lease.task_id, e.last_error)

    # --- step bodies ---

    async def _do_setup(self, files: Mapping[str, bytes]) -> dict[str, Any]:
        await self.steps.drop_sandbox()
        self.steps.last_snapshot = None  # a fresh sandbox, not a restore
        ws = await self.steps.sandbox()
        base = await self.steps.ops.setup(ws, files)
        snap = await self.steps.snapshot(ws)
        await self.steps.crash("after_snapshot")
        diff = await ws.diff_hash(base)
        return {"base_sha": base, "snapshot_id": snap, "diff_hash": diff}

    async def _do_capture(self) -> dict[str, Any]:
        if not self.coder.base_sha:  # setup never completed: there is no workspace to read
            return {"patch": "", "truncated": False}
        ws = await self.steps.sandbox()
        try:
            patch = await ws.capture_patch(self.coder.base_sha)
        except AgentWorkspaceError as e:
            return {"patch": "", "truncated": False, "error": f"capture: {e}"}
        return {"patch": patch.text, "truncated": patch.truncated}


def _outcome(end: dict[str, Any], patch: str) -> str:
    kind: str | None = end.get("kind")
    if kind is not None:
        return kind
    return "submitted" if patch.strip() else "no_patch"
