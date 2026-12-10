"""The coder agent: one model, the seven tools, one sandbox per task (SPEC §4.1, M4).

The orchestrator decides, not the model: the loop, the limits, when the task ends and
what the outcome is are all code. The model only chooses tool calls.

Outcome (in this order):
- `error:model` / `error:sandbox`: the model call or the sandbox failed for good;
- `limit:turns|tokens|time|cost`: a per-task limit was hit;
- `submitted` if the workspace has a change, else `no_patch`.

`ended_by` says how the loop ended (`submit`, `stopped`, `limit`, `error`). The patch is
captured whatever the outcome, and graded as is.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from typing import Any

from agentsandbox.agents.prompt import Prompt, load_prompt
from agentsandbox.agents.wrap import issue_message, tool_result
from agentsandbox.client import AsyncSandboxdClient, SandboxdError
from agentsandbox.models.base import Model
from agentsandbox.models.errors import ModelError
from agentsandbox.models.types import (
    Attempt,
    Message,
    Params,
    Response,
    SystemMessage,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from agentsandbox.tools import SandboxFailure, ToolBox, ToolResult, Tools
from agentsandbox.toy.suite import AgentTask
from agentsandbox.toy.workspace import WorkspaceError, capture_patch, setup_repo
from agentsandbox.trace import TracedClient, TraceWriter, clip

NUDGE = (
    "You replied without calling a tool. Continue working with the tools, or call submit "
    "if your fix is complete."
)
AFTER_SUBMIT = "not run: submit was already called in this turn"
CANCELLED = "cancelled: the task's time budget ran out"
_AFTER_SUBMIT = AFTER_SUBMIT
_CANCELLED = CANCELLED


@dataclass(frozen=True)
class CoderLimits:
    max_turns: int = 40
    max_tokens: int = 1_500_000  # input + output over the whole task
    max_wall_s: float = 1200.0
    max_cost_usd: float | None = None

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class LoopResult:
    ended_by: str  # submit | stopped | limit | error
    limit: str | None = None
    error: str | None = None  # "model: ..." or "sandbox: ..."
    turns: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    models_returned: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class CoderResult:
    task_id: str
    outcome: str
    ended_by: str
    patch: str
    patch_truncated: bool
    turns: int
    input_tokens: int
    output_tokens: int
    cost_usd: float
    wall_s: float
    prompt_version: str
    models_returned: tuple[str, ...]
    error: str | None
    # Destroying the sandbox failed after the loop had finished and the patch was
    # captured: the outcome stands, the failure is recorded here.
    cleanup_error: str | None = None

    def to_json(self) -> dict[str, Any]:
        d = asdict(self)
        d["patch_bytes"] = len(self.patch.encode())
        del d["patch"]
        d["models_returned"] = list(self.models_returned)
        return d


Hook = Callable[[AsyncSandboxdClient, str], Awaitable[None]]


@dataclass(frozen=True)
class Hooks:
    """Test hooks: run with the traced client and the sandbox id."""

    after_setup: Hook | None = None
    before_destroy: Hook | None = None


def attempts_json(attempts: tuple[Attempt, ...]) -> list[dict[str, Any]]:
    return [
        {
            "status": a.status,
            "error": a.error,
            "wait_s": round(a.wait_s, 3),
            "latency_s": round(a.latency_s, 3),
            "cost_usd": a.cost_usd,
        }
        for a in attempts
    ]


def spent_tokens(resp: Response) -> tuple[int, int]:
    """Input and output tokens of every attempt that reported usage (answerless retried
    attempts may be billed too); the answer's usage if no attempt carries any."""
    used = [a.usage for a in resp.attempts if a.usage is not None]
    if not used:
        used = [resp.usage]
    return sum(u.input for u in used), sum(u.output for u in used)


class Coder:
    def __init__(
        self,
        model: Model,
        *,
        params: Params | None = None,
        limits: CoderLimits | None = None,
        prompt: Prompt | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.model = model
        self.params = params or Params()
        self.limits = limits or CoderLimits()
        self.prompt = prompt or load_prompt("coder")
        self._clock = clock

    async def run_loop(self, task: AgentTask, tools: Tools, trace: TraceWriter) -> LoopResult:
        lim = self.limits
        messages: list[Message] = [
            SystemMessage(self.prompt.text),
            UserMessage(issue_message(task.issue)),
        ]
        specs = tools.specs()
        res = LoopResult(ended_by="stopped")
        deadline = self._clock() + lim.max_wall_s
        nudged = False

        def stop(kind: str) -> LoopResult:
            res.ended_by, res.limit = "limit", kind
            return res

        while True:
            if res.turns >= lim.max_turns:
                return stop("turns")
            remaining = deadline - self._clock()
            if remaining <= 0:
                return stop("time")
            turn = res.turns + 1
            t0 = self._clock()
            try:
                async with asyncio.timeout(remaining):
                    resp = await self.model.complete(messages, specs, self.params)
            except TimeoutError:
                # The call in flight may still be billed; its usage is unknown.
                res.turns = turn
                self._trace_failed_call(trace, turn, _CANCELLED, (), 0.0, self._clock() - t0)
                return stop("time")
            except ModelError as e:
                spent = sum(a.cost_usd for a in e.attempts)
                res.cost_usd += spent
                res.turns = turn
                self._trace_failed_call(
                    trace,
                    turn,
                    f"{type(e).__name__}: {str(e)[:500]}",
                    e.attempts,
                    spent,
                    sum(a.latency_s for a in e.attempts),
                )
                res.ended_by, res.error = "error", f"model: {e}"
                return res
            res.turns = turn
            tin, tout = spent_tokens(resp)
            res.input_tokens += tin
            res.output_tokens += tout
            res.cost_usd += resp.cost_usd
            if resp.model_returned not in res.models_returned:
                res.models_returned.append(resp.model_returned)
            self._trace_call(trace, turn, resp)
            messages.append(resp.message)

            if res.input_tokens + res.output_tokens > lim.max_tokens:
                return stop("tokens")
            if lim.max_cost_usd is not None and res.cost_usd > lim.max_cost_usd:
                return stop("cost")

            # Whether the model acted is read from its tool calls, never from the stop
            # reason: some servers send "stop" together with tool calls.
            calls = resp.message.tool_calls
            if not calls:
                if nudged:
                    res.ended_by = "stopped"
                    return res
                nudged = True
                messages.append(UserMessage(NUDGE))
                continue
            nudged = False

            submitted = False
            for call in calls:
                if submitted:
                    result = ToolResult(_AFTER_SUBMIT, is_error=True)
                    latency = 0.0
                else:
                    remaining = deadline - self._clock()
                    if remaining <= 0:
                        return stop("time")
                    t0 = self._clock()
                    try:
                        async with asyncio.timeout(remaining):
                            result = await tools.call(call)
                    except TimeoutError:
                        self._trace_tool(
                            trace,
                            turn,
                            call,
                            ToolResult(_CANCELLED, is_error=True),
                            self._clock() - t0,
                        )
                        return stop("time")
                    except SandboxFailure as e:
                        res.ended_by, res.error = "error", f"sandbox: {e}"
                        return res
                    latency = self._clock() - t0
                self._trace_tool(trace, turn, call, result, latency)
                messages.append(
                    ToolResultMessage(
                        call.id, tool_result(call.name, result.content), result.is_error
                    )
                )
                submitted = submitted or result.submitted
            if submitted:
                res.ended_by = "submit"
                return res

    async def solve(
        self,
        client: AsyncSandboxdClient,
        image: str,
        task: AgentTask,
        trace: TraceWriter,
        *,
        hooks: Hooks | None = None,
    ) -> CoderResult:
        """Run the coder on `task` in a fresh sandbox, which is always destroyed."""
        hooks = hooks or Hooks()
        t0 = self._clock()
        traced = TracedClient(client, trace)
        trace.emit(
            "task_start",
            agent="coder",
            model=self.model.name,
            prompt_version=self.prompt.version,
            image=image,
            limits=self.limits.to_json(),
        )
        loop = LoopResult(ended_by="error")
        patch_text, patch_cut = "", False
        captured = False
        cleanup_error: str | None = None
        try:
            async with traced.sandbox(image, labels={"role": "coder", "task": task.task_id}) as sb:
                try:
                    base = await setup_repo(traced, sb.id, task.files)
                    if hooks.after_setup:
                        await hooks.after_setup(traced, sb.id)
                    loop = await self.run_loop(task, ToolBox(traced, sb.id), trace)
                    patch = await capture_patch(traced, sb.id, base)
                    patch_text, patch_cut = patch.text, patch.truncated
                    captured = True
                finally:
                    if hooks.before_destroy:
                        await hooks.before_destroy(traced, sb.id)
        except (SandboxdError, WorkspaceError) as e:
            if captured and loop.error is None:
                cleanup_error = f"destroy: {e}"
            elif loop.error is None:
                loop.ended_by, loop.error = "error", f"sandbox: {e}"
        result = CoderResult(
            task_id=task.task_id,
            outcome=_outcome(loop, patch_text),
            ended_by=loop.ended_by,
            patch=patch_text,
            patch_truncated=patch_cut,
            turns=loop.turns,
            input_tokens=loop.input_tokens,
            output_tokens=loop.output_tokens,
            cost_usd=loop.cost_usd,
            wall_s=self._clock() - t0,
            prompt_version=self.prompt.version,
            models_returned=tuple(loop.models_returned),
            error=loop.error,
            cleanup_error=cleanup_error,
        )
        trace.emit(
            "task_end",
            outcome=result.outcome,
            ended_by=result.ended_by,
            turns=result.turns,
            patch_bytes=len(patch_text.encode()),
            patch_truncated=patch_cut,
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            cost_usd=result.cost_usd,
            wall_s=round(result.wall_s, 3),
            error=result.error,
            cleanup_error=cleanup_error,
        )
        return result

    def _trace_tool(
        self, trace: TraceWriter, turn: int, call: ToolCall, result: ToolResult, latency: float
    ) -> None:
        trace.emit(
            "tool_call",
            turn=turn,
            call_id=call.id,
            tool=call.name,
            arguments=clip(call.arguments) if call.arguments is not None else None,
            raw_arguments=None if call.arguments is not None else clip(call.raw_arguments),
            result_chars=len(result.content),
            truncated=result.truncated,
            is_error=result.is_error,
            # Error text (git apply, a missing file, ...) is short and worth keeping.
            error_text=result.content[:300] if result.is_error else None,
            latency_s=round(latency, 4),
        )

    def _trace_call(self, trace: TraceWriter, turn: int, r: Response) -> None:
        trace.emit(
            "model_call",
            turn=turn,
            model_requested=r.model_requested,
            model_returned=r.model_returned,
            prompt_version=self.prompt.version,
            input_cache_hit=r.usage.input_cache_hit,
            input_cache_miss=r.usage.input_cache_miss,
            output_tokens=r.usage.output,
            reasoning_tokens=r.usage.reasoning,
            cost_usd=r.cost_usd,
            price_window=r.price_window,
            latency_s=round(r.latency_s, 4),
            stop_reason=r.stop_reason,
            attempts=attempts_json(r.attempts),
            tool_calls=[c.name for c in r.message.tool_calls],
            error=None,
        )

    def _trace_failed_call(
        self,
        trace: TraceWriter,
        turn: int,
        error: str,
        attempts: tuple[Attempt, ...],
        spent: float,
        latency: float,
    ) -> None:
        trace.emit(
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
        )


def _outcome(loop: LoopResult, patch: str) -> str:
    if loop.error is not None:
        return "error:" + loop.error.split(":", 1)[0]
    if loop.limit is not None:
        return f"limit:{loop.limit}"
    return "submitted" if patch.strip() else "no_patch"
