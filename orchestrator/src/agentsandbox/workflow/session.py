"""One agent session, a role in an attempt, as durable turns (ADR 0003).

Each turn is a step: the model call (from the cache if this exact request was answered
before), every tool call it asked for, then a snapshot and the diff hash. Completed turns
are folded back in with `apply_turn`, so a resume rebuilds the conversation without a model
or sandbox call. Budgets and loop detection are checked here, in code.

All roles share this loop. A role that can't write takes no snapshots: a turn of it that
runs again starts from the snapshot the session started from.
"""

from __future__ import annotations

import asyncio
import copy
from dataclasses import replace
from typing import Any

from agentsandbox.agents.coder import (
    AFTER_SUBMIT,
    CANCELLED,
    attempts_json,
    nudge,
    spent_tokens,
    wrap_up,
)
from agentsandbox.agents.prompt import Prompt
from agentsandbox.agents.roles import Role
from agentsandbox.agents.wrap import tool_result
from agentsandbox.models.base import Model
from agentsandbox.models.errors import ModelError
from agentsandbox.models.types import (
    Message,
    Params,
    Response,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from agentsandbox.tools import ToolResult, tool_specs
from agentsandbox.trace import clip
from agentsandbox.workflow import budgets as bud
from agentsandbox.workflow.loops import LoopDetector
from agentsandbox.workflow.ops import AgentWorkspaceError, Workspace
from agentsandbox.workflow.serde import (
    assistant_from_json,
    message_from_json,
    message_to_json,
    request_hash,
    response_from_json,
    response_to_json,
)
from agentsandbox.workflow.steps import StepRunner
from agentsandbox.workflow.store import LeaseLost, StepKey

UNHASHABLE = "unhashable"
MAX_INVALID_ANSWERS = 3


class Session:
    def __init__(
        self,
        steps: StepRunner,
        role: Role,
        attempt: int,
        model: Model,
        prompt: Prompt,
        budgets: bud.Budgets,
        params: Params,
    ) -> None:
        self.steps = steps
        self.role = role
        self.attempt = attempt
        self.model = model
        self.prompt = prompt
        # Turns and tool calls count within the session, the rest across the task.
        self.budgets = replace(
            budgets,
            turns=budgets.turns if role.turns is None else role.turns,
            tool_calls=budgets.tool_calls if role.tool_calls is None else role.tool_calls,
        )
        self.specs = tool_specs(role.tools)
        self.params = params
        # Rebuilt from completed steps on a resume.
        self.messages: list[Message] = []
        self.turns = 0
        self.tool_calls = 0
        self.nudged = False
        self.base_sha = ""
        self.last_diff = ""
        self.detector = LoopDetector("")
        self.models_returned: list[str] = []
        self.tokens_in = self.tokens_out = 0
        self.cost_usd = 0.0
        self.invalid_answers = 0  # calls of the role's submit tool that weren't valid

    def usage_json(self) -> dict[str, Any]:
        """Tokens and cost are what this session's completed turns cost; calls a crash
        wasted are only in the task's totals."""
        return {
            "role": self.role.name,
            "attempt": self.attempt,
            "prompt_version": self.prompt.version,
            "turns": self.turns,
            "tool_calls": self.tool_calls,
            "input_tokens": self.tokens_in,
            "output_tokens": self.tokens_out,
            "cost_usd": self.cost_usd,
        }

    def _used(self, spend_tokens: int, spend_usd: float, run_usd: float, **kw: Any) -> bud.Used:
        return bud.Used(
            turns=kw.get("turns", self.turns),
            tool_calls=kw.get("tool_calls", self.tool_calls),
            tokens=spend_tokens,
            cost_usd=spend_usd,
            active_s=self.steps.active(),
            run_cost_usd=run_usd,
        )

    async def _usage(self, **kw: Any) -> bud.Used:
        spend = await self.steps.store.spend(self.steps.lease.run_id, self.steps.lease.task_id)
        run_usd = await self.steps.store.run_spent(self.steps.lease.run_id)
        return self._used(spend.tokens, spend.usd, run_usd, **kw)

    def _remaining_s(self) -> float:
        return self.budgets.time_s - self.steps.active()

    async def turn(self, seq: int) -> dict[str, Any] | None:
        specs = self.specs
        request = list(self.messages)
        h = request_hash(self.model.name, request, specs, self.params)
        # A cached response for this exact request means an earlier execution of this
        # turn already passed the pre-call check and made the call: the decision is
        # replayed, not re-made. Re-checking would count the call's own spend against it.
        if (
            await self.steps.store.cached_call(self.steps.lease.run_id, self.steps.lease.task_id, h)
            is None
        ):
            kind = bud.before_model(self.budgets, await self._usage())
            if kind is not None:
                return {"ended_by": "budget", "kind": bud.outcome(kind)}
        key = StepKey(self.role.stage, self.attempt, seq)

        output = await self.steps.step(
            key,
            h,
            lambda: self._turn_body(seq, request, h),
            spend_of=lambda o: (o["tokens_in"], o["tokens_out"], o["cost_usd"]),
        )
        return self.apply_turn(output)

    def apply_turn(self, out: dict[str, Any]) -> dict[str, Any] | None:
        """Fold a completed turn into the conversation and counters; returns its stop."""
        self.turns += 1
        self.tokens_in += out["tokens_in"]
        self.tokens_out += out["tokens_out"]
        self.cost_usd += out["cost_usd"]
        asst = out.get("assistant")
        if asst is not None:
            message = assistant_from_json(asst)
            self.messages.append(message)
            if out["model_returned"] not in self.models_returned:
                self.models_returned.append(out["model_returned"])
            for m in out["results"]:
                self.messages.append(message_from_json(m))
            if out["nudge"]:
                self.messages.append(UserMessage(nudge(self.role.submit)))
                self.nudged = True
            elif message.tool_calls:
                self.nudged = False
            left = self.budgets.turns - self.turns
            if left == self.role.wrap_up_at:  # from the turn count alone, so a resume agrees
                self.messages.append(UserMessage(wrap_up(self.role.submit, left)))
            for call in message.tool_calls[: out["executed"]]:
                self.detector.observe_call(call)
        self.tool_calls += out.get("executed", 0)
        self.invalid_answers += out.get("invalid_answers", 0)
        if out.get("observed_turn"):
            self.detector.observe_turn(out["diff_hash"])
        self.steps.last_snapshot = out.get("snapshot_id", self.steps.last_snapshot)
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
            "invalid_answers": 0,
            "observed_turn": False,
            "snapshot_id": self.steps.last_snapshot,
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
        submitted, answer = False, None
        stop: dict[str, Any] | None = None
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
                ws = await self.steps.sandbox()
                t0 = self.steps.clock()
                try:
                    async with asyncio.timeout(max(self._remaining_s(), 0.0)):
                        result = await ws.toolbox(self.role.tools).call(call)
                except TimeoutError:
                    self._trace_tool(turn, call, ToolResult(CANCELLED, is_error=True), 0.0)
                    stop = {"ended_by": "budget", "kind": bud.outcome("time")}
                    break
                latency = self.steps.clock() - t0
                out["executed"] += 1
                await self.steps.crash("after_tool")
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
            if result.submitted:
                submitted, answer = True, call.arguments
            elif result.is_error and not submitted and self._bad_answer(call):
                out["invalid_answers"] += 1
                if self.invalid_answers + out["invalid_answers"] >= MAX_INVALID_ANSWERS:
                    stop = stop or {"ended_by": "invalid", "kind": "invalid_answer"}
            if stop is not None:
                break
        out["results"] = results
        if self.role.writes and out["executed"] and ws is not None:
            out["snapshot_id"] = await self.steps.snapshot(ws)
            await self.steps.crash("after_snapshot")
            try:
                out["diff_hash"] = await ws.diff_hash(self.base_sha)
            except AgentWorkspaceError:
                # The agent broke its repo; the next turn shows it the damage. A constant
                # counts as "no change" for loop detection until the repo is readable.
                out["diff_hash"] = UNHASHABLE
        if stop is None and submitted:
            stop = {"ended_by": "submit", "answer": answer}
            if self.role.submit == "submit":  # the coder's summary stays in its own turn
                del stop["answer"]
        if stop is None and self.role.writes:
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
        cached = await self.steps.store.cached_call(
            self.steps.lease.run_id, self.steps.lease.task_id, h
        )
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
        await self.steps.book_active()
        t0 = self.steps.clock()
        try:
            async with asyncio.timeout(max(self._remaining_s(), 0.0)):
                resp = await self.model.complete(request, self.specs, self.params)
        except TimeoutError:
            # The call in flight may still be billed; its usage is unknown.
            self._trace_failed_call(turn, CANCELLED, (), 0.0, self.steps.clock() - t0)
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
        await self.steps.crash("after_model")
        tin, tout = spent_tokens(resp)
        await self._record(h, response_to_json(resp), tin, tout, resp.cost_usd)
        out["tokens_in"], out["tokens_out"], out["cost_usd"] = tin, tout, resp.cost_usd
        self._trace_call(turn, resp, cached=False)
        await self.steps.crash("after_record_call")
        return resp

    async def _record(
        self, h: str, response: dict[str, Any], tin: int, tout: int, cost: float
    ) -> None:
        """Cache a call and book its spend. If the lease was lost while the call was in
        flight, the spend still counts against the run (as wasted) before giving up."""
        try:
            await self.steps.store.record_call(
                self.steps.lease, h, response, tin, tout, cost, self.steps.wall()
            )
        except LeaseLost:
            await self.steps.store.add_unowned_spend(
                self.steps.lease, tin, tout, cost, self.steps.wall()
            )
            raise

    def _bad_answer(self, call: ToolCall) -> bool:
        """A structured answer that wasn't valid (ADR 0007). The coder's `submit` carries none."""
        return call.name == self.role.submit != "submit"

    # --- traces ---

    def _trace_call(self, turn: int, r: Response, *, cached: bool) -> None:
        self.steps.trace.emit(
            "model_call",
            role=self.role.name,
            attempt=self.attempt,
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
        self.steps.trace.emit(
            "model_call",
            role=self.role.name,
            attempt=self.attempt,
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
        self.steps.trace.emit(
            "tool_call",
            role=self.role.name,
            attempt=self.attempt,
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
