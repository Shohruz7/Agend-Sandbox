"""The durable task engine (ADR 0003): one task's agents and checks, as recorded steps.

Steps, in order (identity `(run, task, stage, attempt, seq)`):
- `setup/1/0`: create a sandbox, write and commit the repo, take the base snapshot;
- `plan/1/k`: the planner's turns, if the config has one;
- for each attempt `a`: `coder/a/k` (one model call, its tool calls, a snapshot and the
  diff hash), `capture/a/0` (the patch), `check/a/0` (code runs the tests near it),
  `test/a/k` (the tester's turns), `verify/a/0` (code runs the tester's files),
  `review/a/k`, `decide/a/0` (approve, retry or stop, with the feedback);
- `select/1/0`: which attempt is submitted; then `grade`, `predict` and `gc`.
Each agent session closes with an `_end` step, so a resume never decides its end again.
The single-attempt `coder` config has no check, decide or select: it is M5's sequence.

Each step is recorded `started` before any side effect and `completed` with its output
after. `run()` replays every completed step from its output (no model call, no sandbox
call), then carries on at the first step that isn't completed. The step in flight when a
process died runs again in a new sandbox restored from the snapshot it started from.
A step whose sandbox is lost restarts the same way; a step runs at most 5 times
(ADR 0007).

The orchestrator decides: budgets, loop detection, test results, retries and the
submission are code (`pipeline.py`), computed only from completed steps' outputs.
"""

from __future__ import annotations

import hashlib
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from agentsandbox.agents import roles
from agentsandbox.agents.coder import CoderResult
from agentsandbox.agents.prompt import load_prompt
from agentsandbox.agents.roles import CODER, PLANNER, REVIEWER, TESTER, Role
from agentsandbox.models.base import Model
from agentsandbox.models.types import Params, SystemMessage, UserMessage
from agentsandbox.toy.suite import AgentTask
from agentsandbox.trace import TraceWriter, clip
from agentsandbox.workflow import budgets as bud
from agentsandbox.workflow import pipeline as pl
from agentsandbox.workflow.checks import check_patch, no_new_tests, verify_tests
from agentsandbox.workflow.loops import LoopDetector
from agentsandbox.workflow.ops import (
    INFRA_ERRORS,
    AgentWorkspaceError,
    Grader,
    SandboxOps,
    delete_snapshots,
)
from agentsandbox.workflow.serde import sha256
from agentsandbox.workflow.session import Session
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

SETUP = StepKey("setup", 1, 0)
SELECT = StepKey("select", 1, 0)
GRADE = StepKey("grade", 1, 0)
PREDICT = StepKey("predict", 1, 0)
GC = StepKey("gc", 1, 0)

# (role name, attempt) -> the model that plays it
ModelFor = Callable[[str, int], Model]


class _TaskEnded(Exception):
    """Something ended the whole task: a task budget, the model or the sandbox failing."""

    def __init__(self, end: Mapping[str, Any]) -> None:
        super().__init__(str(end))
        self.end = dict(end)


@dataclass(frozen=True)
class EngineConfig:
    budgets: bud.Budgets = field(default_factory=bud.Budgets)
    params: Params = field(default_factory=Params)
    lease_ttl_s: float = 30.0
    max_executions: int = MAX_EXECUTIONS
    pipeline: pl.PipelineConfig = field(default_factory=pl.PipelineConfig)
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
        model_for: ModelFor,
        grader: Grader,
        trace: TraceWriter,
        *,
        config: EngineConfig | None = None,
        clock: Callable[[], float] = time.monotonic,
        wallclock: Callable[[], float] = time.time,
        crash: CrashPoint | None = None,
        result_extra: Callable[[TaskEngine], Mapping[str, Any]] | None = None,
    ) -> None:
        self.config = config or EngineConfig()
        self.budgets = self.config.budgets
        self.model_for = model_for
        self.grader = grader
        self.pipeline = self.config.pipeline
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
        self.sessions: list[Session] = []  # every one so far, replayed ones included
        self.attempts: list[pl.Attempt] = []  # finished, in order
        self._fail: dict[str, Any] | None = None  # the prediction couldn't be written
        self._setup_out: dict[str, Any] = {}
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
                pipeline=self.pipeline.to_json(),
                model=self.model_for("coder", 1).name,
                prompt_version=load_prompt("coder").version,
                image=self.config.image,
                limits=self.budgets.to_json(),
            )
        if row.sandbox_id is not None:
            # A sandbox from an earlier session: its state is unknown, so it goes.
            await self.steps.destroy(row.sandbox_id)

        # `stop` is what ended the task early (a budget, a failure); None if nothing did.
        end, stop = await self._attempts(task)
        await self.steps.drop_sandbox()  # the grader creates its own; one at a time per task
        policy_case, chosen = await self._select()
        patch = chosen.patch if chosen else ""
        truncated = chosen.truncated if chosen else False
        grade = await self._grade(patch)
        await self._predict(patch, policy_case)
        # A prediction that couldn't be written decides the outcome over all else.
        fail = self._fail or stop
        if fail is not None:
            outcome = fail["kind"]
        elif not self.pipeline.check:
            outcome = _outcome(end, patch)
        else:
            outcome = "submitted" if policy_case == "approved" else "attempts_exhausted"
        error = (fail or {}).get("error") or end.get("error") or (chosen and chosen.error) or None
        await self._gc()

        spend = await self.steps.store.spend(lease.run_id, lease.task_id)
        result = CoderResult(
            task_id=lease.task_id,
            outcome=outcome,
            ended_by=end["ended_by"],
            patch=patch,
            patch_truncated=truncated,
            turns=sum(x.turns for x in self.sessions),
            input_tokens=spend.tokens_in,
            output_tokens=spend.tokens_out,
            cost_usd=spend.usd,
            wall_s=self.steps.active(),
            prompt_version=load_prompt("coder").version,
            models_returned=tuple(
                dict.fromkeys(m for x in self.sessions for m in x.models_returned)
            ),
            error=error,
        )
        tool_calls = sum(x.tool_calls for x in self.sessions)
        record: dict[str, Any] = {
            "coder": result.to_json(),
            "grade": grade,
            "tool_calls": tool_calls,
            "restarts": self.steps.restarts,
            "pipeline": self._report(policy_case, chosen),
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
            tool_calls,
            self.steps.active(),
            self.steps.executions,
            self.steps.restarts,
        )

    def _report(self, policy_case: str, chosen: pl.Attempt | None) -> dict[str, Any]:
        """What each attempt and session did, for the run's summary."""
        return {
            "config": self.pipeline.name,
            "policy_case": policy_case,
            "submitted_attempt": chosen.number if chosen else None,
            "attempts": [
                {
                    "attempt": a.number,
                    "ended_by": a.end["ended_by"],
                    "patch_sha256": sha256(a.patch),
                    "reasons": pl.reasons(a) if self.pipeline.check else [],
                    "evidence": a.evidence,
                    # 0: no existing test passed on the base, so none could regress.
                    "baseline_passed": ((a.check or {}).get("existing") or {}).get("passed_before"),
                }
                for a in self.attempts
            ],
            "sessions": [x.usage_json() for x in self.sessions],
        }

    async def _attempts(self, task: AgentTask) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """(how the last coder session ended, what ended the task early if anything)"""
        end: dict[str, Any] = {}
        try:
            failed = await self._setup(task)
            plan = None
            if self.pipeline.planner and failed is None:
                plan = await self._plan(task.issue)
            start, diff = self._setup_out.get("snapshot_id"), self._setup_out.get("diff_hash", "")
            feedback: str | None = None
            for n in range(1, self.pipeline.max_attempts + 1):
                if failed is None:
                    message = roles.coder_message(task.issue, plan, feedback)
                    session, end = await self._session(CODER, n, message, start, diff)
                    start, diff = self.steps.last_snapshot, session.last_diff
                else:
                    end = await self._end(CODER, n, failed)
                captured = await self._capture(n)
                attempt = pl.Attempt(
                    n,
                    captured["patch"],
                    end,
                    truncated=captured["truncated"],
                    error=captured.get("error"),
                )
                if not self.pipeline.check:
                    self.attempts.append(attempt)
                if "kind" in captured:  # the patch was lost to infrastructure
                    return end, captured
                if not self.pipeline.check:
                    return end, None  # its own end is the outcome, as in M5
                if pl.ends_task(end):
                    return end, end
                attempt = await self._judge(task, plan, attempt)
                decision = await self._decide(attempt)
                self.attempts.append(attempt)
                if decision["action"] != "retry":
                    break
                feedback = decision["feedback"]
        except _TaskEnded as e:
            return end or e.end, e.end
        except StepRetriesExhausted as e:
            stop = exhausted(e)
            return end or stop, stop
        return end, None

    async def _setup(self, task: AgentTask) -> dict[str, Any] | None:
        """None, or how the task ends because its workspace couldn't be set up."""
        try:
            self._setup_out = self.steps.done(SETUP) or await self.steps.step(
                SETUP,
                sha256({n: hashlib.sha256(b).hexdigest() for n, b in task.files.items()}),
                lambda: self._do_setup(task.files),
            )
        except StepRetriesExhausted as e:
            return exhausted(e)
        self.steps.last_snapshot = self._setup_out["snapshot_id"]
        return None

    async def _session(
        self, role: Role, attempt: int, message: str, start: str | None, diff: str
    ) -> tuple[Session, dict[str, Any]]:
        """Run one agent session from snapshot `start`: completed turns replay first."""
        prompt = load_prompt(role.name)
        session = Session(
            self.steps,
            role,
            attempt,
            self.model_for(role.name, attempt),
            prompt,
            self.budgets,
            self.config.params,
        )
        self.sessions.append(session)
        session.messages = [SystemMessage(prompt.text), UserMessage(message)]
        session.base_sha = self._setup_out["base_sha"]
        session.last_diff = diff
        session.detector = LoopDetector(diff)
        # Judges always get a fresh sandbox: the tester may have left something running.
        if role.name != "coder" or self.steps.last_snapshot != start:
            await self.steps.restart_from(start)
        done = self.steps.done(StepKey(f"{role.stage}_end", attempt, 0))
        stop: dict[str, Any] | None = None
        seq = 1
        while (turn := self.steps.done(StepKey(role.stage, attempt, seq))) is not None:
            stop = session.apply_turn(turn)
            seq += 1
        if done:
            return session, done
        while stop is None:
            try:
                stop = await session.turn(seq)
            except StepRetriesExhausted as e:
                stop = exhausted(e)
            seq += 1
        return session, await self._end(role, attempt, stop)

    async def _end(self, role: Role, attempt: int, stop: dict[str, Any]) -> dict[str, Any]:
        key = StepKey(f"{role.stage}_end", attempt, 0)

        async def body() -> dict[str, Any]:
            return stop

        try:
            return self.steps.done(key) or await self.steps.step(key, sha256(stop), body)
        except StepRetriesExhausted as e:
            return exhausted(e)  # not durable, but every later session would end the same

    async def _role(
        self, role: Role, attempt: int, message: str, start: str, diff: str
    ) -> dict[str, Any]:
        """A planner, tester or reviewer session; raises if its end ends the task."""
        _, end = await self._session(role, attempt, message, start, diff)
        if pl.ends_task(end):
            raise _TaskEnded(end)
        return end

    async def _plan(self, issue: str) -> dict[str, Any] | None:
        setup = self._setup_out
        end = await self._role(
            PLANNER, 1, roles.planner_message(issue), setup["snapshot_id"], setup["diff_hash"]
        )
        return end.get("answer")  # none if the planner failed: carry on without a plan

    async def _capture(self, attempt: int) -> dict[str, Any]:
        """{patch, truncated}, plus `error` if it couldn't be read and `kind` if that
        failure decides the outcome (the patch was lost to infrastructure)."""
        key = StepKey("capture", attempt, 0)
        out = self.steps.done(key)
        if out is None:
            try:
                out = await self.steps.step(key, self.steps.last_snapshot or "", self._do_capture)
            except StepRetriesExhausted as e:
                end = exhausted(e)
                out = {"patch": "", "truncated": False, "error": end["error"], "kind": end["kind"]}
        if self.steps.ws is not None:
            await self.steps.destroy(self.steps.ws.id)
        return out

    # --- judging an attempt (configs with checks) ---

    async def _judge(
        self, task: AgentTask, plan: dict[str, Any] | None, attempt: pl.Attempt
    ) -> pl.Attempt:
        """Run the enabled checks in order; the first rejection skips the rest."""
        previous = next((a for a in reversed(self.attempts) if a.patch == attempt.patch), None)
        if previous is not None:
            attempt = replace(
                attempt,
                check=previous.check,
                new_tests=previous.new_tests,
                review=previous.review,
                repeats=pl.check_reasons(previous),
            )
            if attempt.repeats:
                return attempt
        if not attempt.tests_clean:  # nothing to check: no patch, or one too large
            return attempt
        n, patch, setup = attempt.number, attempt.patch, self._setup_out
        check = attempt.check or await self._check_step(
            StepKey("check", n, 0),
            "patch",
            sha256(patch),
            lambda: check_patch(
                self.steps, task.files, patch, setup["snapshot_id"], setup["base_sha"]
            ),
        )
        attempt = replace(attempt, check=check)
        if self.pipeline.tester and attempt.new_tests is None and attempt.tests_clean:
            message = roles.tester_message(task.issue, plan, patch)
            end = await self._role(TESTER, n, message, check["snapshot_id"], check["diff_hash"])
            written = self.steps.last_snapshot or ""
            if end["ended_by"] != "submit":  # no evidence, and the report says so
                tests = no_new_tests(failed=end.get("kind") or end["ended_by"])
            else:
                tests = await self._check_step(
                    StepKey("verify", n, 0),
                    "new_tests",
                    written,
                    lambda: verify_tests(
                        self.steps,
                        task.files,
                        written,
                        check["snapshot_id"],
                        setup["snapshot_id"],
                        setup["base_sha"],
                        check["changed"],
                    ),
                )
            attempt = replace(attempt, new_tests=tests)
        if (
            self.pipeline.reviewer
            and attempt.review is None
            and attempt.tests_clean
            and not (attempt.cut_short or attempt.unfinished)
        ):
            message = roles.reviewer_message(task.issue, patch, pl.review_report(attempt))
            end = await self._role(REVIEWER, n, message, check["snapshot_id"], check["diff_hash"])
            attempt = replace(attempt, review=end.get("answer") or {"failed": end["ended_by"]})
        return attempt

    async def _check_step(
        self,
        key: StepKey,
        kind: str,
        input_hash: str,
        body: Callable[[], Awaitable[dict[str, Any]]],
    ) -> dict[str, Any]:
        out = self.steps.done(key)
        if out is None:
            out = await self.steps.step(key, input_hash, body)
            # The check wrote test files into its sandbox: no session may start in it, even
            # one whose snapshot is the one it was restored from.
            await self.steps.drop_sandbox()
            self.steps.trace.emit("check", attempt=key.attempt, kind=kind, report=clip(out))
        return out

    async def _decide(self, attempt: pl.Attempt) -> dict[str, Any]:
        key = StepKey("decide", attempt.number, 0)
        out = self.steps.done(key)
        if out is None:

            async def body() -> dict[str, Any]:
                decision = pl.decide(self.pipeline, attempt)
                if decision["action"] == "retry":
                    decision["feedback"] = pl.feedback(self.pipeline, [*self.attempts, attempt])
                return decision

            out = await self.steps.step(key, sha256(attempt.patch), body)
            self.steps.trace.emit(
                "attempt_end",
                attempt=attempt.number,
                action=out["action"],
                reasons=out["reasons"],
            )
        return out

    async def _select(self) -> tuple[str, pl.Attempt | None]:
        if not self.pipeline.check:
            return "coder_only", self.attempts[-1] if self.attempts else None
        policy_case, chosen = pl.select(self.pipeline, self.attempts)
        number = chosen.number if chosen else None
        if self.steps.done(SELECT) is None:

            async def body() -> dict[str, Any]:
                return {"policy_case": policy_case, "attempt": number}

            try:
                await self.steps.step(SELECT, sha256([policy_case, number]), body)
            except StepRetriesExhausted as e:
                self._fail = exhausted(e)
            self.steps.trace.emit("submission", policy_case=policy_case, attempt=number)
        return policy_case, chosen

    # --- grading and the prediction ---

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

    async def _predict(self, patch: str, policy_case: str) -> None:
        if self.steps.done(PREDICT) is not None:
            return

        async def body() -> dict[str, Any]:
            await self.steps.crash("before_prediction")
            written = await self.steps.store.write_prediction(self.steps.lease, patch, policy_case)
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
        if not self._setup_out:  # setup never completed: there is no workspace to read
            return {"patch": "", "truncated": False}
        ws = await self.steps.sandbox()
        try:
            patch = await ws.capture_patch(self._setup_out["base_sha"])
        except AgentWorkspaceError as e:
            return {"patch": "", "truncated": False, "error": f"capture: {e}"}
        return {"patch": patch.text, "truncated": patch.truncated}


def _outcome(end: dict[str, Any], patch: str) -> str:
    kind: str | None = end.get("kind")
    if kind is not None:
        return kind
    return "submitted" if patch.strip() else "no_patch"
