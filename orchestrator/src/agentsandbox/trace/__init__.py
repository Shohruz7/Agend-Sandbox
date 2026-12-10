"""JSONL traces: one file per task, `run_id` and `task_id` on every line (SPEC §9)."""

from agentsandbox.trace.schema import TraceSchemaError, validate_line
from agentsandbox.trace.traced_client import TracedClient
from agentsandbox.trace.writer import TraceWriter, clip

__all__ = ["TraceSchemaError", "TraceWriter", "TracedClient", "clip", "validate_line"]
