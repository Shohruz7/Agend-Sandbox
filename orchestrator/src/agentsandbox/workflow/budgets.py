"""Per-task and per-run budgets (ADR 0007). The engine checks them; the model never sees them.

A breach ends as `budget_exceeded:<kind>`: turns and tool calls count per agent session and
end only that session when a task has several attempts; the rest count per task and end it.
A call's cost is known only after it returns, so a task can overshoot by one model call;
results record actual spend.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

KINDS = ("turns", "tool_calls", "tokens", "cost", "time", "run_cost")


@dataclass(frozen=True)
class Budgets:
    turns: int = 40  # per coder session; the other roles have their own (agents/roles.py)
    tool_calls: int = 200
    tokens: int = 10_000_000  # a backstop: cached tokens count in full but cost almost nothing
    cost_usd: float = 0.25
    time_s: float = 3600.0  # active time only (ADR 0007); test runs count
    run_cost_usd: float | None = None  # required for paid runs; checked by the runner

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Used:
    """What a task has used so far, rebuilt from the store on resume."""

    turns: int = 0
    tool_calls: int = 0
    tokens: int = 0
    cost_usd: float = 0.0
    active_s: float = 0.0
    run_cost_usd: float = 0.0


def _run_cap(b: Budgets, u: Used, *, reached: bool) -> bool:
    if b.run_cost_usd is None:
        return False
    return u.run_cost_usd >= b.run_cost_usd if reached else u.run_cost_usd > b.run_cost_usd


def before_model(b: Budgets, u: Used) -> str | None:
    """Checked before each model call. Once the run cap is reached, no task calls again."""
    if _run_cap(b, u, reached=True):
        return "run_cost"
    if u.turns >= b.turns:
        return "turns"
    if u.tokens > b.tokens:
        return "tokens"
    if u.cost_usd > b.cost_usd:
        return "cost"
    if u.active_s >= b.time_s:
        return "time"
    return None


def after_model(b: Budgets, u: Used) -> str | None:
    """Checked when a call returns: a reply that crossed a budget is recorded, not acted on."""
    if u.tokens > b.tokens:
        return "tokens"
    if u.cost_usd > b.cost_usd:
        return "cost"
    if _run_cap(b, u, reached=False):
        return "run_cost"
    return None


def before_tool(b: Budgets, u: Used) -> str | None:
    if u.tool_calls >= b.tool_calls:
        return "tool_calls"
    if u.active_s >= b.time_s:
        return "time"
    return None


SESSION_KINDS = ("turns", "tool_calls")


def outcome(kind: str) -> str:
    if kind not in KINDS:
        raise ValueError(f"unknown budget kind {kind!r}")
    return f"budget_exceeded:{kind}"
