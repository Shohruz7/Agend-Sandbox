"""Loop detection (ADR 0007): either rule ends the attempt as `stalled`.

- Repeated call: the same tool with the same arguments 3 times in a row, across turns.
- No progress: 15 turns in a row whose end-of-turn workspace diff hash didn't change,
  counting from the first turn (compared with the base), so reading without editing
  counts too.

State is rebuilt on resume by observing the completed turns again, in order.
"""

from __future__ import annotations

from agentsandbox.models.types import ToolCall
from agentsandbox.workflow.serde import canonical

REPEATED_CALLS = 3
NO_PROGRESS_TURNS = 15


def call_key(call: ToolCall) -> str:
    args = canonical(call.arguments) if call.arguments is not None else call.raw_arguments
    return f"{call.name}\x00{args}"


class LoopDetector:
    def __init__(
        self,
        base_diff_hash: str,
        *,
        repeated_calls: int = REPEATED_CALLS,
        no_progress_turns: int = NO_PROGRESS_TURNS,
    ) -> None:
        self._repeat_limit = repeated_calls
        self._progress_limit = no_progress_turns
        self._last_call: str | None = None
        self._repeats = 0
        self._last_hash = base_diff_hash
        self._unchanged = 0
        self.stalled_by: str | None = None

    def observe_call(self, call: ToolCall) -> bool:
        """After a tool call runs; True once the same call has run `repeated_calls` times."""
        key = call_key(call)
        self._repeats = self._repeats + 1 if key == self._last_call else 1
        self._last_call = key
        if self._repeats >= self._repeat_limit and self.stalled_by is None:
            self.stalled_by = "repeated_call"
        return self.stalled_by is not None

    def observe_turn(self, diff_hash: str) -> bool:
        """At the end of each turn; True once `no_progress_turns` turns changed nothing."""
        self._unchanged = self._unchanged + 1 if diff_hash == self._last_hash else 0
        self._last_hash = diff_hash
        if self._unchanged >= self._progress_limit and self.stalled_by is None:
            self.stalled_by = "no_progress"
        return self.stalled_by is not None

    @property
    def unchanged_turns(self) -> int:
        return self._unchanged
