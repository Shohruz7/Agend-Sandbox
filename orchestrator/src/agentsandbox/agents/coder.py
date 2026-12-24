"""The coder agent's pieces (SPEC §4.1): its prompt texts, result record and accounting.

The loop that drives it is the durable engine (`agentsandbox.workflow.engine`, ADR 0003):
the orchestrator decides the turns, budgets, loop detection and outcome; the model only
chooses tool calls.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from agentsandbox.models.types import (
    Attempt,
    Response,
)

NUDGE = (
    "You replied without calling a tool. Continue working with the tools, or call submit "
    "if your fix is complete."
)


def nudge(submit: str) -> str:
    """The reminder for a reply without a tool call. Cassettes hold the coder's wording."""
    if submit == "submit":
        return NUDGE
    return f"You replied without calling a tool. Continue with the tools, or call {submit}."


def wrap_up(submit: str, turns_left: int) -> str:
    return (
        f"You have {turns_left} turns left. Call {submit} now with what you know, and say what "
        "you are unsure about."
    )


AFTER_SUBMIT = "not run: submit was already called in this turn"
CANCELLED = "cancelled: the task's time budget ran out"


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

    @classmethod
    def from_json(cls, d: dict[str, Any], patch: str) -> CoderResult:
        """The inverse of `to_json`, with the patch (stored apart, as the prediction)."""
        fields = {k: v for k, v in d.items() if k != "patch_bytes"}
        fields["models_returned"] = tuple(fields["models_returned"])
        return cls(patch=patch, **fields)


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
