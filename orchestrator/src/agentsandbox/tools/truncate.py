"""Cut long tool output to a budget, keeping the head and the tail (SPEC §6.8).

The budget is in characters, about 4 per token: tool output is mostly code and logs.
"""

from __future__ import annotations

DEFAULT_BUDGET_CHARS = 16_000


def truncate(text: str, budget: int = DEFAULT_BUDGET_CHARS) -> tuple[str, bool]:
    """(text, truncated). The head gets 60% of the budget: errors and summaries at the end
    of a log matter, but so does the start of a file."""
    if len(text) <= budget:
        return text, False
    head = budget * 6 // 10
    tail = budget - head
    omitted = len(text) - head - tail
    return f"{text[:head]}\n…[{omitted} characters omitted]…\n{text[-tail:]}", True
