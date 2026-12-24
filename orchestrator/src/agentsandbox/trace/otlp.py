"""Send one task's JSONL trace to an OpenTelemetry collector (ADR 0013).

Spans: task → stage (role and attempt) → model or tool call → sandbox op. Run after
the run: `python -m agentsandbox.trace.otlp TRACE.jsonl --endpoint http://127.0.0.1:4318`.
Only what the trace file holds is sent, already clipped and redacted.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from agentsandbox.trace.schema import COMMON, SCHEMA_VERSION, validate_line

log = logging.getLogger(__name__)

SPANNED = ("model_call", "tool_call", "sandbox_op")
SLACK_NS = 2_000_000  # timestamps have millisecond resolution


class TraceExportError(ValueError):
    pass


@dataclass
class _Span:
    key: str
    name: str
    start: int
    end: int
    session: str = ""
    parent: _Span | None = None
    attributes: Mapping[str, Any] = field(default_factory=dict)
    events: list[dict[str, Any]] = field(default_factory=list)
    error: bool = False


def read_lines(path: Path) -> list[dict[str, Any]]:
    """The file's valid trace lines, none if it isn't a trace (a run directory also holds
    predictions.jsonl). A line cut off by a crash is skipped with a warning; a trace of
    another schema version is refused."""
    lines = []
    for n, text in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        try:
            line = json.loads(text)
        except ValueError:
            line = None
        if not isinstance(line, dict) or "v" not in line:
            log.warning("%s:%d: not a trace line, skipped", path, n)
            continue
        if line.get("v") != SCHEMA_VERSION:
            raise TraceExportError(
                f"{path}: trace version {line.get('v')}, this code reads {SCHEMA_VERSION}"
            )
        if problems := validate_line(line):
            log.warning("%s:%d: %s, skipped", path, n, "; ".join(problems))
            continue
        lines.append(line)
    return lines


def _nanos(ts: str) -> int:
    return round(datetime.fromisoformat(ts).timestamp() * 1000) * 1_000_000


def _value(v: Any) -> dict[str, Any]:
    if isinstance(v, bool):
        return {"boolValue": v}
    if isinstance(v, int):
        return {"intValue": str(v)}
    if isinstance(v, float):
        return {"doubleValue": v}
    return {"stringValue": v if isinstance(v, str) else json.dumps(v)}


def _attributes(values: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [{"key": k, "value": _value(v)} for k, v in values.items() if v is not None]


def _spans(lines: Sequence[Mapping[str, Any]]) -> list[_Span]:
    first = lines[0]
    times = [_nanos(x["ts"]) for x in lines]
    ids = {"run_id": first["run_id"], "task_id": first["task_id"]}
    root = _Span("task", f"task {first['task_id']}", min(times), max(times), attributes=ids)
    stages: dict[tuple[str, int], _Span] = {}
    calls: list[_Span] = []
    ops: list[_Span] = []
    for i, (line, end) in enumerate(zip(lines, times, strict=True)):
        event = line["event"]
        detail = {k: v for k, v in line.items() if k not in COMMON}
        if event not in SPANNED:
            root.events.append(
                {
                    "timeUnixNano": str(end),
                    "name": event,
                    "attributes": _attributes(detail),
                }
            )
            continue
        start = end - round(line["latency_s"] * 1e9)
        root.start = min(root.start, start)
        span = _Span(
            f"{i}",
            event,
            start,
            end,
            session=line["session"],
            parent=root,
            attributes=detail,
        )
        if event == "sandbox_op":
            span.name = f"sandbox {line['op']}"
            span.error = not line["ok"]
            ops.append(span)
            continue
        key = (line["role"], line["attempt"])
        stage = stages.get(key)
        if stage is None:
            role = {"role": key[0], "attempt": key[1]}
            stage = _Span(
                f"stage {key}",
                f"{key[0]} attempt {key[1]}",
                start,
                end,
                parent=root,
                attributes=role,
            )
            stages[key] = stage
        stage.start, stage.end = min(stage.start, start), max(stage.end, end)
        span.parent = stage
        if event == "tool_call":
            span.name = f"tool {line['tool']}"
            span.error = line["is_error"]
        else:
            span.name = f"model {line['model_requested']}"
            span.error = line["error"] is not None
        calls.append(span)

    def holds(outer: _Span, inner: _Span) -> bool:
        return outer.start - SLACK_NS <= inner.start and inner.end <= outer.end + SLACK_NS

    tools = [c for c in calls if c.name.startswith("tool ")]
    for op in ops:
        # A sandbox op has no role: the tool call it ran inside, else the stage, else
        # the task (setup, the test check and cleanup belong to no stage).
        inside = [t for t in tools if t.session == op.session and holds(t, op)]
        around = inside or [s for s in stages.values() if holds(s, op)]
        op.parent = around[0] if around else root
    return [root, *stages.values(), *calls, *ops]


def to_otlp(lines: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """The OTLP/JSON trace request for one task's trace lines."""
    name = f"{lines[0]['run_id']}/{lines[0]['task_id']}"
    trace_id = hashlib.sha256(name.encode()).hexdigest()[:32]

    def span_id(span: _Span) -> str:
        return hashlib.sha256(f"{name}/{span.key}".encode()).hexdigest()[:16]

    spans = [
        {
            "traceId": trace_id,
            "spanId": span_id(s),
            **({"parentSpanId": span_id(s.parent)} if s.parent else {}),
            "name": s.name,
            "kind": 1,  # internal
            "startTimeUnixNano": str(s.start),
            "endTimeUnixNano": str(s.end),
            "attributes": _attributes(s.attributes),
            "events": s.events,
            **({"status": {"code": 2}} if s.error else {}),
        }
        for s in _spans(lines)
    ]
    resource = {"attributes": _attributes({"service.name": "agentsandbox"})}
    scope = {"scope": {"name": "agentsandbox.trace"}, "spans": spans}
    return {"resourceSpans": [{"resource": resource, "scopeSpans": [scope]}]}


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="agentsandbox.trace.otlp", description=__doc__)
    p.add_argument(
        "trace", type=Path, nargs="+", help="JSONL trace files; pass a task's files together"
    )
    p.add_argument("--endpoint", required=True, help="OTLP/HTTP collector, e.g. http://host:4318")
    args = p.parse_args(argv)
    url = args.endpoint.rstrip("/") + "/v1/traces"
    failed = False
    # A task's agent and grade traces share its ids, so they must be one tree.
    tasks: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for path in args.trace:
        try:
            for line in read_lines(path):
                tasks.setdefault((line["run_id"], line["task_id"]), []).append(line)
        except (OSError, TraceExportError) as e:
            print(f"error: {e}", file=sys.stderr)
            failed = True
    for (run_id, task_id), lines in tasks.items():
        try:
            httpx.post(url, json=to_otlp(lines), timeout=10).raise_for_status()
            print(f"sent {run_id}/{task_id}")
        except httpx.HTTPError as e:
            print(f"error: {run_id}/{task_id}: {e}", file=sys.stderr)
            failed = True
    return 1 if failed or not tasks else 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    sys.exit(main())
