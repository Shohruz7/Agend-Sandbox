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

import asyncio
import copy
import hashlib
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from agentsandbox.agents.coder import (
    AFTER_SUBMIT,
    CANCELLED,
    NUDGE,
    CoderResult,
    attempts_json,
    spent_tokens,
)
from agentsandbox.agents.prompt import Prompt, load_prompt
from agentsandbox.agents.wrap import issue_message, tool_result
from agentsandbox.models.base import Model
from agentsandbox.models.errors import ModelError
from agentsandbox.models.types import (
    Message,
    Params,
    Response,
    SystemMessage,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from agentsandbox.tools import ToolResult, tool_specs
from agentsandbox.toy.suite import AgentTask
from agentsandbox.trace import TraceWriter, clip
from agentsandbox.workflow import budgets as bud
from agentsandbox.workflow.loops import LoopDetector
from agentsandbox.workflow.ops import (
    INFRA_ERRORS,
    AgentWorkspaceError,
    Grader,
    SandboxOps,
    Workspace,
    delete_snapshots,
)
from agentsandbox.workflow.serde import (
    assistant_from_json,
    message_from_json,
    message_to_json,
    request_hash,
    response_from_json,
    response_to_json,
    sha256,
)
from agentsandbox.workflow.sqlite import AsyncStore
from agentsandbox.workflow.store import Lease, LeaseLost, StepKey, StepRecord

log = logging.getLogger(__name__)

ATTEMPT = 1
UNHASHABLE = "unhashable"
MAX_EXECUTIONS = 5
POLICY_CASE = "coder_only"

SETUP = StepKey("setup", ATTEMPT, 0)
CODER_END = StepKey("coder_end", ATTEMPT, 0)
CAPTURE = StepKey("capture", ATTEMPT, 0)
GRADE = StepKey("grade", ATTEMPT, 0)
PREDICT = StepKey("predict", ATTEMPT, 0)
GC = StepKey("gc", ATTEMPT, 0)

CrashPoint = Callable[[str], Awaitable[None]]


class StepRetriesExhausted(Exception):
    """A step was executed `max_executions` times without completing."""

    def __init__(self, key: StepKey, infra: bool, last_error: str | None) -> None:
        super().__init__(f"step {key} ran {MAX_EXECUTIONS} times: {last_error or 'no detail'}")
        self.key = key
        self.infra = infra  # the last execution failed on the sandbox or sandboxd
        self.last_error = last_error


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


async def _no_crash(_point: str) -> None:
    return None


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
        self.store = store
        self.lease = lease
        self.ops = ops
        self.model = model
        self.grader = grader
        self.trace = trace
        self.config = config or EngineConfig()
        self.budgets = self.config.budgets
        self.prompt = prompt or load_prompt("coder")
        self._clock = clock
        self._wall = wallclock
        self._crash = crash or _no_crash
        self._result_extra = result_extra

        self._records: dict[StepKey, StepRecord] = {}
        self._ws: Workspace | None = None
        self._creates = 0
        self._executions = 0
        self._restarts = 0
        self._previous_error: str | None = None  # the running step's last failed execution
        # Active time (ADR 0007): booked to the store at each step end and by heartbeat.
        self._booked = 0.0
        self._unsent = 0.0  # active time accrued locally, not yet booked to the store
        self._mark = 0.0
        self._in_step = False
        self._paused = False  # waiting on sandboxd (outage or capacity): not active time
        self._wait_started = 0.0
        self._waits = 0
        self._store_id = ""
        self._current: StepKey | None = None
        self._fail: dict[str, Any] | None = None

        # Coder state, rebuilt from completed steps.
        self.messages: list[Message] = []
        self.turns = 0
        self.tool_calls = 0
        self.nudged = False
        self.base_sha = ""
        self.base_diff = ""
        self.last_snapshot: str | None = None
        self.last_diff = ""
        self.detector = LoopDetector("")
        self.models_returned: list[str] = []
        self.earlier_turns = 0

    @property
    def sandbox_id(self) -> str | None:
        """The sandbox the task is using right now, if any (for test hooks)."""
        return self._ws.id if self._ws is not None else None

    async def abandon(self) -> None:
        """Best effort, for a session that ends without finishing (lease lost, a bug):
        destroy the sandbox it holds. No store writes: they may no longer be ours."""
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                await self.ops.destroy(ws.id)
            except Exception as e:  # noqa: BLE001 - the sandbox lease and reaper are the backstop
                log.warning("could not destroy sandbox %s: %s", ws.id, e)

    # --- the task ---

    async def run(self, task: AgentTask) -> TaskOutcome:
        lease = self.lease
        self._store_id = await self.store.store_id()
        records = await self.store.steps(lease.run_id, lease.task_id)
        self._records = {r.key: r for r in records}
        # Turns earlier sessions asked the model for (a started turn may have been
        # answered and cached): for the replay check, which can't see their requests.
        self.earlier_turns = sum(r.key.stage == "coder" for r in records)
        row = await self.store.task(lease.run_id, lease.task_id)
        self._booked = row.spend.active_s
        if records:
            first = next((r for r in records if r.status != "completed"), None)
            self.trace.emit(
                "resumed",
                worker=lease.worker,
                epoch=lease.epoch,
                from_step=str(first.key) if first else "after the last step",
                completed_steps=sum(r.status == "completed" for r in records),
            )
        else:
            self.trace.emit(
                "task_start",
                agent="coder",
                model=self.model.name,
                prompt_version=self.prompt.version,
                image=self.config.image,
                limits=self.budgets.to_json(),
            )
        if row.sandbox_id is not None:
            # A sandbox from an earlier session: its state is unknown, so it goes.
            await self._destroy(row.sandbox_id)

        self.messages = [SystemMessage(self.prompt.text), UserMessage(issue_message(task.issue))]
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

        spend = await self.store.spend(lease.run_id, lease.task_id)
        result = CoderResult(
            task_id=lease.task_id,
            outcome=outcome,
            ended_by=end["ended_by"],
            patch=patch,
            patch_truncated=truncated,
            turns=self.turns,
            input_tokens=spend.tokens_in,
            output_tokens=spend.tokens_out,
            cost_usd=spend.usd,
            wall_s=self._active(),
            prompt_version=self.prompt.version,
            models_returned=tuple(self.models_returned),
            error=error,
        )
        record: dict[str, Any] = {
            "coder": result.to_json(),
            "grade": grade,
            "tool_calls": self.tool_calls,
            "restarts": self._restarts,
        }
        if self._result_extra is not None:
            try:
                record.update(self._result_extra(self))
            except Exception as e:  # noqa: BLE001 - a reporting bug must not lose the task
                log.exception("%s: extra result fields failed", lease.task_id)
                record["extra_error"] = f"{type(e).__name__}: {e}"[:500]
        await self._crash("before_release")
        await self.store.release(lease, "done", outcome, self._wall(), result=record)
        self.trace.emit(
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
            result, grade, self.tool_calls, self._active(), self._executions, self._restarts
        )

    async def _setup_and_code(self, task: AgentTask) -> dict[str, Any]:
        done = self._done(CODER_END)
        try:
            setup = self._done(SETUP) or await self._step(
                SETUP,
                sha256({n: hashlib.sha256(b).hexdigest() for n, b in task.files.items()}),
                lambda: self._do_setup(task.files),
            )
        except StepRetriesExhausted as e:
            if done:
                return done
            return await self._end(_exhausted(e))
        self.base_sha = setup["base_sha"]
        self.base_diff = self.last_diff = setup["diff_hash"]
        self.last_snapshot = setup["snapshot_id"]
        self.detector = LoopDetector(self.base_diff)

        stop: dict[str, Any] | None = None
        seq = 1
        while (turn := self._done(StepKey("coder", ATTEMPT, seq))) is not None:
            stop = self._apply_turn(turn)
            seq += 1
        if done:
            return done
        while stop is None:
            try:
                stop = await self._turn(seq)
            except StepRetriesExhausted as e:
                stop = _exhausted(e)
            seq += 1
        return await self._end(stop)

    async def _end(self, stop: dict[str, Any]) -> dict[str, Any]:
        async def body() -> dict[str, Any]:
            return stop

        try:
            return await self._step(CODER_END, sha256(stop), body)
        except StepRetriesExhausted as e:
            return _exhausted(e)  # not durable, but every later session would end the same

    async def _capture(self) -> dict[str, Any]:
        """{patch, truncated}, plus `error` if it couldn't be read and `kind` if that
        failure decides the outcome (the patch was lost to infrastructure)."""
        out = self._done(CAPTURE)
        if out is None:
            try:
                out = await self._step(CAPTURE, self.last_snapshot or "", self._do_capture)
            except StepRetriesExhausted as e:
                end = _exhausted(e)
                out = {"patch": "", "truncated": False, "error": end["error"], "kind": end["kind"]}
        if self._ws is not None:
            await self._destroy(self._ws.id)
        return out

    async def _grade(self, patch: str) -> dict[str, Any] | None:
        out = self._done(GRADE)
        if out is None:

            async def body() -> dict[str, Any]:
                try:
                    return {"grade": await self.grader(patch, self._previous_error)}
                except INFRA_ERRORS:
                    raise  # restart the step
                except Exception as e:  # noqa: BLE001 - a grader bug must not lose the patch
                    return {"grade": None, "error": f"grader: {type(e).__name__}: {e}"[:500]}

            try:
                out = await self._step(GRADE, sha256(patch), body)
            except StepRetriesExhausted as e:
                out = {"grade": None, "error": str(e)}
        # Grade details name hidden tests: the grader traces them in its own file, never
        # in the coder's trace.
        grade: dict[str, Any] | None = out["grade"]
        return grade

    async def _predict(self, patch: str) -> None:
        if self._done(PREDICT) is not None:
            return

        async def body() -> dict[str, Any]:
            await self._crash("before_prediction")
            written = await self.store.write_prediction(self.lease, patch, self.config.policy_case)
            await self._crash("after_prediction")
            return {"written": written}

        try:
            await self._step(PREDICT, sha256(patch), body)
        except StepRetriesExhausted as e:
            self._fail = _exhausted(e)

    async def _gc(self) -> None:
        """Delete this task's snapshots that no unfinished task in the store still needs
        (ADR 0003). Best effort: a snapshot that can't be deleted now is left for the
        end-of-run sweep, and a failure here never changes the task's outcome."""
        if self._done(GC) is not None:
            return

        async def body() -> dict[str, Any]:
            await self._drop_sandbox()  # nothing after this step needs one
            gen, ids = await self.store.claim_gc(self.lease.run_id, self.lease.task_id)
            deleted, left = await delete_snapshots(self.ops, ids)
            if left:
                await self.store.unclaim_gc(gen, left)  # for the end-of-run sweep
            return {"deleted": len(deleted), "left": len(left)}

        try:
            await self._step(GC, sha256(""), body)
        except StepRetriesExhausted as e:
            log.warning("%s: snapshot cleanup gave up: %s", self.lease.task_id, e.last_error)

    # --- step machinery ---

    def _done(self, key: StepKey) -> dict[str, Any] | None:
        rec = self._records.get(key)
        if rec is None or rec.status != "completed":
            return None
        return rec.output

    async def _step(
        self,
        key: StepKey,
        input_hash: str,
        body: Callable[[], Awaitable[dict[str, Any]]],
        *,
        snapshot_of: Callable[[dict[str, Any]], str | None] = lambda o: o.get("snapshot_id"),
        spend_of: Callable[[dict[str, Any]], tuple[int, int, float]] = lambda o: (0, 0, 0.0),
    ) -> dict[str, Any]:
        """Run `key` durably: started, body, completed. A sandbox failure records the
        execution as failed, drops the sandbox and runs the step again."""
        rec = self._records.get(key)
        prior = rec.executions if rec is not None else 0
        last_error = (rec.output or {}).get("error") if rec is not None else None
        infra = rec is not None and rec.status == "failed"
        while True:
            if prior >= self.config.max_executions:
                raise StepRetriesExhausted(key, infra, last_error)
            await self._crash(f"before_started:{key.stage}")
            prior = await self.store.step_started(self.lease, key, input_hash, self._wall())
            self._executions += 1
            if prior > 1:
                self._restarts += 1
                self.trace.emit(
                    "step_restart",
                    step=str(key),
                    execution=prior,
                    error=last_error or "the earlier execution was cut off",
                )
            self._begin(key)
            await self._crash(f"after_started:{key.stage}")
            self._previous_error = last_error
            try:
                output = await body()
            except INFRA_ERRORS as e:
                await self._finish_active()
                last_error, infra = f"{type(e).__name__}: {e}"[:500], True
                # Failed first: a crash before the drop leaves the sandbox on the task row,
                # and the next session destroys it.
                await self.store.step_failed(self.lease, key, last_error, self._wall())
                await self._drop_sandbox()
                continue
            await self._crash(f"before_completed:{key.stage}")
            tin, tout, cost = spend_of(output)
            await self._finish_active()
            await self.store.step_completed(
                self.lease,
                key,
                output,
                self._wall(),
                snapshot_id=snapshot_of(output),
                tokens_in=tin,
                tokens_out=tout,
                cost_usd=cost,
                cached=bool(output.get("cached")),
            )
            await self._crash(f"after_completed:{key.stage}")
            return output

    def _begin(self, key: StepKey) -> None:
        self._current, self._in_step, self._mark = key, True, self._clock()

    def _counting(self) -> bool:
        return self._in_step and not self._paused

    def _accrue(self) -> None:
        if self._counting():
            now = self._clock()
            delta, self._mark = now - self._mark, now
            self._booked += delta
            self._unsent += delta

    def _active(self) -> float:
        running = self._clock() - self._mark if self._counting() else 0.0
        return self._booked + running

    async def book_active(self) -> None:
        """Book active time since the last booking and renew the task lease; the worker's
        heartbeat calls this, so a crash loses at most one heartbeat of active time.
        While paused it still renews the lease but books nothing."""
        self._accrue()
        delta, self._unsent = self._unsent, 0.0
        try:
            await self.store.renew(self.lease, self.config.lease_ttl_s, self._wall(), delta)
        except BaseException:
            self._unsent += delta  # booked with the next renewal that gets through
            raise

    def on_wait(self, waiting: bool, reason: str) -> None:
        """The sandboxd client's retry policy calls this when it starts and stops waiting
        out an outage or `capacity`: that time is not active time (ADR 0007). Waits can
        overlap (a sandbox lease renewal and the step's own call): counted, so time
        counts again only once the last one ends."""
        if waiting:
            self._waits += 1
            if self._waits == 1:
                self._accrue()
                self._paused, self._wait_started = True, self._clock()
                self.trace.emit("wait", reason=reason, state="started", waited_s=0.0)
        elif self._waits > 0:
            self._waits -= 1
            if self._waits == 0:
                self._paused, self._mark = False, self._clock()
                waited = self._mark - self._wait_started
                self.trace.emit("wait", reason=reason, state="ended", waited_s=round(waited, 3))

    async def _finish_active(self) -> None:
        await self.book_active()
        self._in_step = False

    # --- sandboxes ---

    async def _sandbox(self) -> Workspace:
        if self._ws is None:
            self._creates += 1
            key = (
                f"{self._store_id}:{self.lease.run_id}:{self.lease.task_id}:{self._current}:"
                f"{self.lease.epoch}:{self._creates}"
            )
            ws = await self.ops.create(from_snapshot=self.last_snapshot, key=key)
            await self._crash("after_create")
            await self.store.set_sandbox(self.lease, ws.id)
            self._ws = ws
        return self._ws

    async def _destroy(self, sandbox_id: str) -> None:
        try:
            await self.ops.destroy(sandbox_id)
        except INFRA_ERRORS:
            pass  # best effort: the sandbox lease and reaper are the backstop
        if self._ws is not None and self._ws.id == sandbox_id:
            self._ws = None
        await self.store.set_sandbox(self.lease, None)

    async def _drop_sandbox(self) -> None:
        if self._ws is not None:
            await self._destroy(self._ws.id)

    # --- step bodies ---

    async def _do_setup(self, files: Mapping[str, bytes]) -> dict[str, Any]:
        await self._drop_sandbox()
        self.last_snapshot = None  # a fresh sandbox, not a restore
        ws = await self._sandbox()
        base = await self.ops.setup(ws, files)
        snap = await self._snapshot(ws)
        await self._crash("after_snapshot")
        diff = await ws.diff_hash(base)
        return {"base_sha": base, "snapshot_id": snap, "diff_hash": diff}

    async def _snapshot(self, ws: Workspace) -> str:
        """Snapshot, and count it for cleanup at once, so one taken by a step that is then
        cut off is still deleted when the task ends."""
        gen = await self.store.gc_generation()
        snap = await ws.snapshot()
        await self.store.add_snapshot_ref(self.lease, snap, gen)
        return snap

    async def _do_capture(self) -> dict[str, Any]:
        if not self.base_sha:  # setup never completed: there is no workspace to read
            return {"patch": "", "truncated": False}
        ws = await self._sandbox()
        try:
            patch = await ws.capture_patch(self.base_sha)
        except AgentWorkspaceError as e:
            return {"patch": "", "truncated": False, "error": f"capture: {e}"}
        return {"patch": patch.text, "truncated": patch.truncated}

    def _used(self, spend_tokens: int, spend_usd: float, run_usd: float, **kw: Any) -> bud.Used:
        return bud.Used(
            turns=kw.get("turns", self.turns),
            tool_calls=kw.get("tool_calls", self.tool_calls),
            tokens=spend_tokens,
            cost_usd=spend_usd,
            active_s=self._active(),
            run_cost_usd=run_usd,
        )

    async def _usage(self, **kw: Any) -> bud.Used:
        spend = await self.store.spend(self.lease.run_id, self.lease.task_id)
        run_usd = await self.store.run_spent(self.lease.run_id)
        return self._used(spend.tokens, spend.usd, run_usd, **kw)

    def _remaining_s(self) -> float:
        return self.budgets.time_s - self._active()

    async def _turn(self, seq: int) -> dict[str, Any] | None:
        specs = tool_specs()
        request = list(self.messages)
        h = request_hash(self.model.name, request, specs, self.config.params)
        # A cached response for this exact request means an earlier execution of this
        # turn already passed the pre-call check and made the call: the decision is
        # replayed, not re-made. Re-checking would count the call's own spend against it.
        if await self.store.cached_call(self.lease.run_id, self.lease.task_id, h) is None:
            kind = bud.before_model(self.budgets, await self._usage())
            if kind is not None:
                return {"ended_by": "budget", "kind": bud.outcome(kind)}
        key = StepKey("coder", ATTEMPT, seq)

        output = await self._step(
            key,
            h,
            lambda: self._turn_body(seq, request, h),
            spend_of=lambda o: (o["tokens_in"], o["tokens_out"], o["cost_usd"]),
        )
        return self._apply_turn(output)

    def _apply_turn(self, out: dict[str, Any]) -> dict[str, Any] | None:
        """Fold a completed turn into the conversation and counters; returns its stop."""
        self.turns += 1
        asst = out.get("assistant")
        if asst is not None:
            message = assistant_from_json(asst)
            self.messages.append(message)
            if out["model_returned"] not in self.models_returned:
                self.models_returned.append(out["model_returned"])
            for m in out["results"]:
                self.messages.append(message_from_json(m))
            if out["nudge"]:
                self.messages.append(UserMessage(NUDGE))
                self.nudged = True
            elif message.tool_calls:
                self.nudged = False
            for call in message.tool_calls[: out["executed"]]:
                self.detector.observe_call(call)
        self.tool_calls += out.get("executed", 0)
        if out.get("observed_turn"):
            self.detector.observe_turn(out["diff_hash"])
        self.last_snapshot = out.get("snapshot_id", self.last_snapshot)
        self.last_diff = out.get("diff_hash", self.last_diff)
        stop: dict[str, Any] | None = out.get("stop")
        return stop

    async def _turn_body(self, turn: int, request: list[Message], h: str) -> dict[str, Any]:
        out: dict[str, Any] = {
            "assistant": None,
            "model_returned": None,
            "results": [],
            "nudge": False,
            "executed": 0,
            "observed_turn": False,
            "snapshot_id": self.last_snapshot,
            "diff_hash": self.last_diff,
            "tokens_in": 0,
            "tokens_out": 0,
            "cost_usd": 0.0,
            "stop": None,
        }
        resp = await self._model_call(turn, request, h, out)
        if resp is None:
            return out
        out["assistant"] = message_to_json(resp.message)
        out["model_returned"] = resp.model_returned
        kind = bud.after_model(self.budgets, await self._usage())
        if kind is not None:
            out["stop"] = {"ended_by": "budget", "kind": bud.outcome(kind)}
            return out

        # Whether the model acted is read from its tool calls, never from the stop reason.
        calls = resp.message.tool_calls
        if not calls:
            if self.nudged:
                out["stop"] = {"ended_by": "stopped"}
            else:
                out["nudge"] = True
            return out

        probe = copy.deepcopy(self.detector)  # this execution's view; applied on completion
        results: list[dict[str, Any]] = []
        submitted, stop = False, None
        ws: Workspace | None = None
        for call in calls:
            if submitted:
                result, latency = ToolResult(AFTER_SUBMIT, is_error=True), 0.0
            else:
                kind = bud.before_tool(
                    self.budgets, await self._usage(tool_calls=self.tool_calls + out["executed"])
                )
                if kind is not None:
                    stop = {"ended_by": "budget", "kind": bud.outcome(kind)}
                    break
                ws = await self._sandbox()
                t0 = self._clock()
                try:
                    async with asyncio.timeout(max(self._remaining_s(), 0.0)):
                        result = await ws.tools.call(call)
                except TimeoutError:
                    self._trace_tool(turn, call, ToolResult(CANCELLED, is_error=True), 0.0)
                    stop = {"ended_by": "budget", "kind": bud.outcome("time")}
                    break
                latency = self._clock() - t0
                out["executed"] += 1
                await self._crash("after_tool")
                if probe.observe_call(call):
                    stop = {"ended_by": "stalled", "kind": "stalled"}
            self._trace_tool(turn, call, result, latency)
            results.append(
                message_to_json(
                    ToolResultMessage(
                        call.id, tool_result(call.name, result.content), result.is_error
                    )
                )
            )
            submitted = submitted or result.submitted
            if stop is not None:
                break
        out["results"] = results
        if out["executed"] and ws is not None:
            out["snapshot_id"] = await self._snapshot(ws)
            await self._crash("after_snapshot")
            try:
                out["diff_hash"] = await ws.diff_hash(self.base_sha)
            except AgentWorkspaceError:
                # The agent broke its repo; the next turn shows it the damage. A constant
                # counts as "no change" for loop detection until the repo is readable.
                out["diff_hash"] = UNHASHABLE
        if stop is None and submitted:
            stop = {"ended_by": "submit"}
        if stop is None:
            out["observed_turn"] = True
            if probe.observe_turn(out["diff_hash"]):
                stop = {"ended_by": "stalled", "kind": "stalled"}
        out["stop"] = stop
        return out

    async def _model_call(
        self, turn: int, request: list[Message], h: str, out: dict[str, Any]
    ) -> Response | None:
        """The turn's model response: from the cache when this exact request was answered
        before (a re-executed turn), else from the model, cached at once. A failed call is
        cached too, so a resume replays the failure instead of paying for the call again."""
        cached = await self.store.cached_call(self.lease.run_id, self.lease.task_id, h)
        if cached is not None:
            failed = cached.get("failed")
            if failed is not None:
                self._trace_failed_call(turn, failed["error"], (), 0.0, 0.0, cached=True)
                out["stop"] = failed["stop"]
                return None
            resp = response_from_json(cached)
            self._trace_call(turn, resp, cached=True)
            # What the call cost when it was made: recorded on the step row, flagged, and
            # not added to the task's spend again (that happened with the first call).
            tin, tout = spent_tokens(resp)
            out["tokens_in"], out["tokens_out"], out["cost_usd"] = tin, tout, resp.cost_usd
            out["cached"] = True
            return resp
        # Fenced: a worker that has lost the task must not pay for a call (ADR 0003).
        await self.book_active()
        t0 = self._clock()
        try:
            async with asyncio.timeout(max(self._remaining_s(), 0.0)):
                resp = await self.model.complete(request, tool_specs(), self.config.params)
        except TimeoutError:
            # The call in flight may still be billed; its usage is unknown.
            self._trace_failed_call(turn, CANCELLED, (), 0.0, self._clock() - t0)
            stop = {"ended_by": "budget", "kind": bud.outcome("time")}
            await self._record(h, {"failed": {"error": CANCELLED, "stop": stop}}, 0, 0, 0.0)
            out["stop"] = stop
            return None
        except ModelError as e:
            spent = sum(a.cost_usd for a in e.attempts)
            used = [a.usage for a in e.attempts if a.usage is not None]
            tin, tout = sum(u.input for u in used), sum(u.output for u in used)
            error = f"{type(e).__name__}: {str(e)[:500]}"
            self._trace_failed_call(
                turn, error, e.attempts, spent, sum(a.latency_s for a in e.attempts)
            )
            stop = {"ended_by": "error", "kind": "error:model", "error": f"model: {e}"}
            await self._record(h, {"failed": {"error": error, "stop": stop}}, tin, tout, spent)
            out["tokens_in"], out["tokens_out"], out["cost_usd"] = tin, tout, spent
            out["stop"] = stop
            return None
        await self._crash("after_model")
        tin, tout = spent_tokens(resp)
        await self._record(h, response_to_json(resp), tin, tout, resp.cost_usd)
        out["tokens_in"], out["tokens_out"], out["cost_usd"] = tin, tout, resp.cost_usd
        self._trace_call(turn, resp, cached=False)
        await self._crash("after_record_call")
        return resp

    async def _record(
        self, h: str, response: dict[str, Any], tin: int, tout: int, cost: float
    ) -> None:
        """Cache a call and book its spend. If the lease was lost while the call was in
        flight, the spend still counts against the run (as wasted) before giving up."""
        try:
            await self.store.record_call(self.lease, h, response, tin, tout, cost, self._wall())
        except LeaseLost:
            await self.store.add_unowned_spend(self.lease, tin, tout, cost, self._wall())
            raise

    # --- traces ---

    def _trace_call(self, turn: int, r: Response, *, cached: bool) -> None:
        self.trace.emit(
            "model_call",
            turn=turn,
            model_requested=r.model_requested,
            model_returned=r.model_returned,
            prompt_version=self.prompt.version,
            input_cache_hit=r.usage.input_cache_hit,
            input_cache_miss=r.usage.input_cache_miss,
            output_tokens=r.usage.output,
            reasoning_tokens=r.usage.reasoning,
            cost_usd=0.0 if cached else r.cost_usd,
            price_window=r.price_window,
            latency_s=0.0 if cached else round(r.latency_s, 4),
            stop_reason=r.stop_reason,
            attempts=[] if cached else attempts_json(r.attempts),
            tool_calls=[c.name for c in r.message.tool_calls],
            error=None,
            cached=cached,
        )

    def _trace_failed_call(
        self,
        turn: int,
        error: str,
        attempts: tuple[Any, ...],
        spent: float,
        latency: float,
        *,
        cached: bool = False,
    ) -> None:
        self.trace.emit(
            "model_call",
            turn=turn,
            model_requested=self.model.name,
            model_returned=None,
            prompt_version=self.prompt.version,
            input_cache_hit=0,
            input_cache_miss=0,
            output_tokens=0,
            reasoning_tokens=0,
            cost_usd=spent,
            price_window=None,
            latency_s=round(latency, 4),
            stop_reason=None,
            attempts=attempts_json(attempts),
            tool_calls=[],
            error=error,
            cached=cached,
        )

    def _trace_tool(self, turn: int, call: ToolCall, result: ToolResult, latency: float) -> None:
        self.trace.emit(
            "tool_call",
            turn=turn,
            call_id=call.id,
            tool=call.name,
            arguments=clip(call.arguments) if call.arguments is not None else None,
            raw_arguments=None if call.arguments is not None else clip(call.raw_arguments),
            result_chars=len(result.content),
            truncated=result.truncated,
            is_error=result.is_error,
            error_text=result.content[:300] if result.is_error else None,
            latency_s=round(latency, 4),
        )


def _exhausted(e: StepRetriesExhausted) -> dict[str, Any]:
    kind = "error:sandbox" if e.infra else "error:step_retries"
    return {"ended_by": "error", "kind": kind, "error": f"{kind[6:]}: {e}"}


def _outcome(end: dict[str, Any], patch: str) -> str:
    kind: str | None = end.get("kind")
    if kind is not None:
        return kind
    return "submitted" if patch.strip() else "no_patch"
