"""Tool argument checks, path rules, truncation and the read-only subset (no sandbox)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from agentsandbox.client import BackendError, ExecResult, NotFound
from agentsandbox.models.types import ToolCall
from agentsandbox.tools import ALL_TOOLS, READ_ONLY_TOOLS, SandboxFailure, ToolBox
from agentsandbox.tools.schema import SCHEMAS, validate
from agentsandbox.tools.toolbox import ToolError, workspace_path
from agentsandbox.tools.truncate import truncate


class FakeClient:
    """Records calls; `exec` answers from a queue, files from a dict."""

    def __init__(self, execs: list[ExecResult | Exception] | None = None) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.files: dict[str, bytes] = {}
        self.execs = list(execs or [])

    async def exec(self, sid: str, cmd: list[str], **kw: Any) -> ExecResult:
        self.calls.append(("exec", cmd))
        nxt = self.execs.pop(0) if self.execs else ok("")
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    async def read_file(self, sid: str, path: str) -> bytes:
        self.calls.append(("read", path))
        if path not in self.files:
            raise NotFound(f"file {path!r} does not exist")
        return self.files[path]

    async def write_file(self, sid: str, path: str, data: bytes) -> None:
        self.calls.append(("write", path))
        self.files[path] = data


def ok(stdout: str, code: int = 0) -> ExecResult:
    return ExecResult(code, stdout, "", False, 1, None)


def call(name: str, args: dict[str, Any] | None, error: str | None = None) -> ToolCall:
    return ToolCall("c1", name, args, "{}", error)


def box(client: FakeClient, **kw: Any) -> ToolBox:
    return ToolBox(client, "sb", **kw)  # type: ignore[arg-type]


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def test_specs_list_all_seven_tools_or_the_read_only_three() -> None:
    assert [s.name for s in box(FakeClient()).specs()] == list(ALL_TOOLS)
    assert {s.name for s in box(FakeClient(), tools=READ_ONLY_TOOLS).specs()} == set(
        READ_ONLY_TOOLS
    )


@pytest.mark.parametrize("name", sorted(set(ALL_TOOLS) - set(READ_ONLY_TOOLS)))
def test_read_only_box_refuses_write_tools_without_touching_the_sandbox(name: str) -> None:
    client = FakeClient()
    r = run(box(client, tools=READ_ONLY_TOOLS).call(call(name, {"path": "x", "content": "y"})))
    assert r.is_error and "not available" in r.content
    assert client.calls == []


def test_unknown_tool_and_malformed_arguments_are_tool_errors() -> None:
    client = FakeClient()
    r = run(box(client).call(call("rm_rf", {})))
    assert r.is_error and "unknown tool" in r.content
    r = run(box(client).call(call("read_file", None, "arguments are not valid JSON: x")))
    assert r.is_error and "not valid JSON" in r.content
    r = run(box(client).call(call("read_file", {"path": "a", "colour": 1})))
    assert r.is_error and "unknown argument(s): colour" in r.content
    r = run(box(client).call(call("run", {"command": "x", "timeout_s": 9999})))
    assert r.is_error and "at most 600" in r.content
    assert client.calls == []


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("pkg/a.py", "pkg/a.py"),
        ("./pkg//a.py", "pkg/a.py"),
        ("/workspace/pkg/a.py", "pkg/a.py"),
        ("/workspace", "."),
        (".", "."),
    ],
)
def test_workspace_paths(given: str, expected: str) -> None:
    assert workspace_path(given) == expected


@pytest.mark.parametrize("bad", ["/etc/passwd", "../x", "pkg/../../x", "/workspacex/a", "a\x00b"])
def test_paths_outside_the_workspace_are_refused(bad: str) -> None:
    with pytest.raises(ToolError):
        workspace_path(bad)
    client = FakeClient()
    r = run(box(client).call(call("search", {"pattern": "x", "path": bad})))
    assert r.is_error and client.calls == []


def test_missing_file_is_a_tool_error_when_the_sandbox_is_alive() -> None:
    client = FakeClient()
    r = run(box(client).call(call("read_file", {"path": "nope.py"})))
    assert r.is_error and "does not exist" in r.content
    assert client.calls == [("read", "nope.py"), ("exec", ["true"])]


def test_missing_sandbox_is_a_sandbox_failure() -> None:
    client = FakeClient(execs=[NotFound("sandbox sb not found")])
    with pytest.raises(SandboxFailure, match="gone"):
        run(box(client).call(call("read_file", {"path": "nope.py"})))


def test_an_unreadable_file_is_a_tool_error_when_the_sandbox_is_alive() -> None:
    class Unreadable(FakeClient):
        async def read_file(self, sid: str, path: str) -> bytes:
            self.calls.append(("read", path))
            raise BackendError("cannot read file: permission denied")

    client = Unreadable()
    r = run(box(client).call(call("read_file", {"path": "locked.py"})))
    assert r.is_error and "permission denied" in r.content
    assert client.calls == [("read", "locked.py"), ("exec", ["true"])]


def test_a_backend_error_with_the_sandbox_gone_is_a_sandbox_failure() -> None:
    client = FakeClient(execs=[BackendError("boom"), NotFound("sandbox sb not found")])
    with pytest.raises(SandboxFailure, match="gone"):
        run(box(client).call(call("run", {"command": "ls"})))


def test_unencodable_arguments_are_a_tool_error() -> None:
    client = FakeClient()
    r = run(box(client).call(call("write_file", {"path": "a.py", "content": "\ud83d"})))
    assert r.is_error and "UTF-8" in r.content and client.calls == []


def test_error_results_are_truncated_too() -> None:
    r = run(box(FakeClient(), budget_chars=100).call(call("x" * 5000, {})))
    assert r.is_error and r.truncated and len(r.content) < 200


def test_read_file_numbers_lines_and_honours_ranges() -> None:
    client = FakeClient()
    client.files["a.py"] = b"one\ntwo\nthree\n"
    r = run(box(client).call(call("read_file", {"path": "a.py", "start_line": 2})))
    assert r.content == "a.py (lines 2-3 of 3)\n     2\ttwo\n     3\tthree"
    r = run(box(client).call(call("read_file", {"path": "a.py", "start_line": 9})))
    assert r.is_error and "has 3 lines" in r.content


def test_run_reports_exit_code_and_marks_failures() -> None:
    client = FakeClient(execs=[ExecResult(1, "out\n", "err\n", False, 5, None)])
    r = run(box(client).call(call("run", {"command": "false"})))
    assert r.is_error and r.content == "exit code: 1\n--- stdout ---\nout\n--- stderr ---\nerr"


def test_search_no_match_is_not_an_error() -> None:
    client = FakeClient(execs=[ExecResult(1, "", "", False, 1, None)])
    r = run(box(client).call(call("search", {"pattern": "zzz"})))
    assert not r.is_error and r.content == "no matches"


def test_search_output_order_is_deterministic() -> None:
    client = FakeClient(execs=[ok("a.py:1:x\n")])
    run(box(client).call(call("search", {"pattern": "x"})))
    assert "--sort=path" in client.calls[0][1]


def test_submit() -> None:
    r = run(box(FakeClient()).call(call("submit", {"summary": "done"})))
    assert r.submitted and not r.is_error


def test_results_are_truncated_head_and_tail() -> None:
    client = FakeClient(execs=[ok("H" * 50 + "M" * 1000 + "T" * 50)])
    r = run(box(client, budget_chars=200).call(call("run", {"command": "x"})))
    assert r.truncated and "characters omitted" in r.content
    assert r.content.startswith("exit code: 0\n--- stdout ---\nHHH") and r.content.endswith("TTT")


def test_truncate() -> None:
    assert truncate("short", 10) == ("short", False)
    text, cut = truncate("a" * 60 + "b" * 40 + "c" * 100, 100)
    assert cut and text.startswith("a" * 60) and text.endswith("c" * 40)
    assert "[100 characters omitted]" in text


def test_validator_on_every_schema() -> None:
    for name, (_, schema) in SCHEMAS.items():
        assert validate({k: _sample(v) for k, v in schema["properties"].items()}, schema) is None, (
            name
        )
    assert validate({"path": True}, SCHEMAS["read_file"][1]) == "argument 'path' must be a string"
    assert validate({"path": "a", "start_line": True}, SCHEMAS["read_file"][1]) == (
        "argument 'start_line' must be an integer"
    )
    assert validate({}, SCHEMAS["write_file"][1]) == "missing required argument(s): path, content"
    assert validate({"command": ""}, SCHEMAS["run"][1]) == "argument 'command' must not be empty"


def _sample(spec: dict[str, Any]) -> Any:
    if spec["type"] == "array":
        return [_sample(spec["items"])]
    if spec["type"] == "object":
        return {k: _sample(v) for k, v in spec["properties"].items()}
    if "enum" in spec:
        return spec["enum"][0]
    return {"string": "x", "integer": spec.get("minimum", 1), "boolean": True}[spec["type"]]
