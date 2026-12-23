"""The trace line schema, checked on every write (no dependency: the schema is small).

Every line: `v`, `ts`, `seq`, `session`, `run_id`, `task_id`, `event`, plus the event's
own fields. Extra fields are allowed, so events can carry detail without a schema change.

Version 2 (M5): a task resumed after a crash appends to the same file, so `seq` is
ordered within a `session` (one engine run of the task), and `resumed` and
`step_restart` lines record where each session picked up and which steps re-ran.

Version 3 (M6): `role` and `attempt` on model and tool calls; `check`, `attempt_end` and
`submission` lines record what the orchestrator found and decided.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

SCHEMA_VERSION = 3
_NUM = (int, float)
_OPT_STR = (str, type(None))

COMMON: Mapping[str, tuple[type, ...]] = {
    "v": (int,),
    "ts": (str,),
    "seq": (int,),
    "session": (str,),
    "run_id": (str,),
    "task_id": (str,),
    "event": (str,),
}
EVENTS: Mapping[str, Mapping[str, tuple[type, ...]]] = {
    "task_start": {
        "agent": (str,),
        "pipeline": (dict,),
        "model": (str,),
        "prompt_version": (str,),
        "image": (str,),
        "limits": (dict,),
    },
    "check": {
        "attempt": (int,),
        "kind": (str,),  # patch (the test check) | new_tests (the tester's)
        "report": (dict,),
    },
    "attempt_end": {
        "attempt": (int,),
        "action": (str,),
        "reasons": (list,),
    },
    "submission": {
        "policy_case": (str,),
        "attempt": (int, type(None)),
    },
    "model_call": {
        "role": (str,),
        "attempt": (int,),
        "turn": (int,),
        "model_requested": (str,),
        "model_returned": _OPT_STR,
        "prompt_version": (str,),
        "input_cache_hit": (int,),
        "input_cache_miss": (int,),
        "output_tokens": (int,),
        "reasoning_tokens": (int,),
        "cost_usd": _NUM,
        "price_window": _OPT_STR,
        "latency_s": _NUM,
        "stop_reason": _OPT_STR,
        "attempts": (list,),
        "tool_calls": (list,),
        "error": _OPT_STR,
    },
    "tool_call": {
        "role": (str,),
        "attempt": (int,),
        "turn": (int,),
        "call_id": (str,),
        "tool": (str,),
        "arguments": (dict, type(None)),
        "result_chars": (int,),
        "truncated": (bool,),
        "is_error": (bool,),
        "error_text": _OPT_STR,
        "latency_s": _NUM,
    },
    "sandbox_op": {
        "op": (str,),
        "sandbox_id": _OPT_STR,
        "ok": (bool,),
        "latency_s": _NUM,
        "error": _OPT_STR,
    },
    "grade": {
        "solved": (bool,),
        "applied": (bool,),
        "error": _OPT_STR,
        "fail_to_pass": (dict,),
        "pass_to_pass": (dict,),
    },
    "resumed": {
        "worker": (str,),
        "epoch": (int,),
        "from_step": (str,),
        "completed_steps": (int,),
    },
    "wait": {
        "reason": (str,),
        "state": (str,),
        "waited_s": _NUM,
    },
    "step_restart": {
        "step": (str,),
        "execution": (int,),
        "error": (str,),
    },
    "task_end": {
        "outcome": (str,),
        "ended_by": (str,),
        "turns": (int,),
        "patch_bytes": (int,),
        "input_tokens": (int,),
        "output_tokens": (int,),
        "cost_usd": _NUM,
        "wall_s": _NUM,
        "error": _OPT_STR,
        "cleanup_error": _OPT_STR,
    },
}


class TraceSchemaError(ValueError):
    pass


def validate_line(line: Mapping[str, Any]) -> list[str]:
    """Problems with one trace line; empty if it's valid."""
    problems = _check(line, COMMON)
    fields = EVENTS.get(line.get("event", ""))
    if fields is None:
        problems.append(f"unknown event {line.get('event')!r}")
    else:
        problems += _check(line, fields)
    if line.get("v") != SCHEMA_VERSION:
        problems.append(f"v must be {SCHEMA_VERSION}")
    return problems


def _check(line: Mapping[str, Any], fields: Mapping[str, tuple[type, ...]]) -> list[str]:
    out = []
    for key, types in fields.items():
        if key not in line:
            out.append(f"missing {key}")
            continue
        value = line[key]
        # bool is an int in Python; only accept it where bool is asked for.
        if isinstance(value, bool) and bool not in types:
            out.append(f"{key} has type bool")
        elif not isinstance(value, types):
            out.append(f"{key} has type {type(value).__name__}")
    return out
