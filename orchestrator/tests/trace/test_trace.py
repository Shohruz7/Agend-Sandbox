"""Trace lines: schema, ids on every line, redaction, and the traced sandboxd client."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from agentsandbox.client import AsyncSandboxdClient, NotFound
from agentsandbox.trace import TracedClient, TraceSchemaError, TraceWriter, clip, validate_line

KEY = "sk-REDACT-TEST-0123456789abcdef"


def tool_call_fields(**over: Any) -> dict[str, Any]:
    return {
        "turn": 1,
        "call_id": "c1",
        "tool": "run",
        "arguments": {"command": "ls"},
        "result_chars": 3,
        "truncated": False,
        "is_error": False,
        "latency_s": 0.1,
        **over,
    }


def test_lines_carry_ids_and_sequence_and_land_in_the_file(tmp_path: Path) -> None:
    path = tmp_path / "t" / "toy-01.jsonl"
    with TraceWriter(path, "run-1", "toy-01") as w:
        w.emit("tool_call", **tool_call_fields())
        w.emit("tool_call", **tool_call_fields(call_id="c2"))
    lines = [json.loads(x) for x in path.read_text().splitlines()]
    assert lines == w.lines
    assert [x["seq"] for x in lines] == [1, 2]
    assert all(x["run_id"] == "run-1" and x["task_id"] == "toy-01" for x in lines)
    assert all(validate_line(x) == [] for x in lines)


@pytest.mark.parametrize(
    ("event", "fields", "problem"),
    [
        ("tool_call", tool_call_fields(turn="1"), "turn has type str"),
        ("tool_call", tool_call_fields(turn=True), "turn has type bool"),
        ("tool_call", {k: v for k, v in tool_call_fields().items() if k != "tool"}, "missing tool"),
        ("nonsense", {}, "unknown event"),
    ],
)
def test_invalid_lines_are_refused(event: str, fields: dict[str, Any], problem: str) -> None:
    w = TraceWriter(None, "r", "t")
    with pytest.raises(TraceSchemaError, match=problem):
        w.emit(event, **fields)
    assert w.lines == []


def test_key_shaped_strings_are_never_written(tmp_path: Path) -> None:
    path = tmp_path / "t.jsonl"
    with TraceWriter(path, "r", "t") as w:
        w.emit("tool_call", **tool_call_fields(arguments={"command": f"echo {KEY}"}))
    assert KEY not in path.read_text() and "sk-<redacted>" in path.read_text()


def test_clip_keeps_a_prefix_length_and_hash() -> None:
    out = clip({"a": ["x" * 5000], "b": "short"}, 10)
    assert out["b"] == "short"
    assert out["a"][0].startswith("x" * 10 + "…[5000 chars, sha256 ")


# --- TracedClient ----------------------------------------------------------------------


def sandboxd_mock(request: httpx.Request) -> httpx.Response:
    path, method = request.url.path, request.method
    if method == "POST" and path == "/v1/sandboxes":
        return httpx.Response(
            201, json={"id": "sb1", "source": "cold", "start_ms": 12, "runtime": "runsc"}
        )
    if path.endswith("/exec"):
        body = json.loads(request.content)
        if body["cmd"] == ["missing"]:
            return httpx.Response(404, json={"code": "not_found", "message": "no sandbox"})
        return httpx.Response(
            200,
            json={
                "exit_code": 0,
                "stdout": "hi",
                "stderr": "",
                "truncated": False,
                "duration_ms": 3,
                "killed": None,
            },
        )
    if path.endswith("/lease"):
        return httpx.Response(200, json={"id": "sb1", "ttl_s": 60, "expires_at": 1})
    if path.endswith("/files"):
        return httpx.Response(200, content=b"abc") if method == "GET" else httpx.Response(204)
    if method == "DELETE":
        return httpx.Response(204)
    return httpx.Response(500, json={"code": "backend_error", "message": path})


def test_every_operation_is_traced_including_sandbox_and_errors() -> None:
    w = TraceWriter(None, "r", "t")

    async def go() -> None:
        inner = AsyncSandboxdClient(
            base_url="http://sandboxd", transport=httpx.MockTransport(sandboxd_mock)
        )
        c = TracedClient(inner, w)
        async with c.sandbox("img", heartbeat=True) as sb:
            await c.exec(sb.id, ["echo", "hi"], stdin="x" * 3)
            await c.write_file(sb.id, "a.py", "print(1)")
            assert await c.read_file(sb.id, "a.py") == b"abc"
            with pytest.raises(NotFound):
                await c.exec(sb.id, ["missing"])
        await c.aclose()  # leaves the inner client usable
        await inner.exec("sb1", ["echo"])  # untraced: it's the inner client
        await inner.aclose()

    asyncio.run(go())
    ops = [(x["op"], x["ok"]) for x in w.lines]
    assert ops == [
        ("create", True),
        ("lease", True),
        ("exec", True),
        ("write_file", True),
        ("read_file", True),
        ("exec", False),
        ("destroy", True),
    ]
    create, _, ex, write, read, failed, _ = w.lines
    assert create["sandbox_id"] == "sb1" and create["runtime"] == "runsc"
    assert ex["cmd"] == ["echo", "hi"] and ex["stdin_chars"] == 3 and ex["exit_code"] == 0
    assert write["bytes"] == 8 and read["bytes"] == 3
    assert failed["error"] == "not_found: no sandbox"
    assert all(validate_line(x) == [] for x in w.lines)
