"""Each tool against a real sandboxd, on the runtime under test, error paths included."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from agentsandbox.client import AsyncSandboxdClient
from agentsandbox.devtools.sandboxd import Spawned
from agentsandbox.models.types import ToolCall
from agentsandbox.tools import SandboxFailure, ToolBox, ToolResult
from agentsandbox.toy.suite import ToySuite
from agentsandbox.toy.workspace import capture_patch, setup_repo

pytestmark = pytest.mark.docker
TASK = ToySuite().agent_task("toy-01-pagination")
_n = 0


def call(name: str, **args: Any) -> ToolCall:
    global _n
    _n += 1
    return ToolCall(f"c{_n}", name, args, json.dumps(args))


Body = Callable[[ToolBox, AsyncSandboxdClient, str], Awaitable[None]]


def in_sandbox(sandboxd: Spawned, image: str, body: Body) -> None:
    async def go() -> None:
        async with (
            AsyncSandboxdClient(sandboxd.socket) as c,
            c.sandbox(image, labels={"test": "tools"}) as sb,
        ):
            await setup_repo(c, sb.id, TASK.files)
            await body(ToolBox(c, sb.id), c, sb.id)

    asyncio.run(go())


def test_read_write_and_list(sandboxd: Spawned, toy_image: str) -> None:
    async def body(tb: ToolBox, c: AsyncSandboxdClient, sid: str) -> None:
        r = await tb.call(call("read_file", path="pager/__init__.py", start_line=1, end_line=3))
        assert not r.is_error and r.content.startswith("pager/__init__.py (lines 1-3 of ")
        r = await tb.call(call("write_file", path="notes/new.txt", content="hello\n"))
        assert not r.is_error and "wrote 6 bytes" in r.content
        r = await tb.call(call("read_file", path="/workspace/notes/new.txt"))
        assert r.content.endswith("1\thello")
        r = await tb.call(call("list_dir"))
        listing = r.content.splitlines()
        assert "pager/" in listing and "pager/__init__.py" in listing and "notes/new.txt" in listing
        assert not any(x.startswith(".git") for x in listing)
        r = await tb.call(call("list_dir", path="pager", depth=1))
        assert r.content == "__init__.py"

    in_sandbox(sandboxd, toy_image, body)


def test_file_errors_are_tool_errors(sandboxd: Spawned, toy_image: str) -> None:
    async def body(tb: ToolBox, c: AsyncSandboxdClient, sid: str) -> None:
        r = await tb.call(call("read_file", path="missing.py"))
        assert r.is_error and "does not exist" in r.content
        for bad in ("../etc/passwd", "/etc/passwd"):
            r = await tb.call(call("read_file", path=bad))
            assert r.is_error and "outside the workspace" in r.content
        # A symlink inside the workspace that points out of it is caught by sandboxd.
        await c.exec(sid, ["ln", "-s", "/etc/passwd", "link"])
        r = await tb.call(call("read_file", path="link"))
        assert r.is_error and "outside the workspace" in r.content
        r = await tb.call(call("read_file", path="pager"))
        assert r.is_error and "not a regular file" in r.content
        r = await tb.call(call("list_dir", path="nope"))
        assert r.is_error and "cannot list" in r.content

    in_sandbox(sandboxd, toy_image, body)


def test_apply_patch_good_and_bad(sandboxd: Spawned, toy_image: str) -> None:
    patch = (
        "--- a/pager/__init__.py\n+++ b/pager/__init__.py\n@@ -32,3 +32,3 @@\n"
        '         raise ValueError("total must not be negative")\n'
        "-    return total // per_page\n+    return (total + per_page - 1) // per_page\n"
        " \n"
    )

    async def body(tb: ToolBox, c: AsyncSandboxdClient, sid: str) -> None:
        r = await tb.call(
            call("apply_patch", patch="--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a\n+b\n")
        )
        assert r.is_error and "did not apply" in r.content
        r = await tb.call(call("apply_patch", patch=patch))
        assert not r.is_error and "pager/__init__.py" in r.content, r.content
        diff = await capture_patch(
            c, sid, (await c.exec(sid, ["git", "rev-parse", "HEAD"])).stdout.strip()
        )
        assert "+    return (total + per_page - 1) // per_page" in diff.text

    in_sandbox(sandboxd, toy_image, body)


def test_apply_patch_takes_the_begin_patch_format(sandboxd: Spawned, toy_image: str) -> None:
    fix = (
        "*** Update File: pager/__init__.py\n@@\n-    return total // per_page\n"
        "+    return (total + per_page - 1) // per_page\n"
    )

    async def body(tb: ToolBox, c: AsyncSandboxdClient, sid: str) -> None:
        async def patch(text: str) -> ToolResult:
            return await tb.call(
                call("apply_patch", patch=f"*** Begin Patch\n{text}*** End Patch\n")
            )

        async def status() -> str:
            return (await c.exec(sid, ["git", "status", "--porcelain"])).stdout

        # The second file is bad each time: the first one stays as it was.
        await c.exec(sid, ["ln", "-s", "/var", "out"])
        before = await status()
        for bad, says in (
            ("*** Update File: missing.py\n@@\n-a\n+b\n", "does not exist"),
            ("*** Add File: ../x\n+a\n", "outside the workspace"),
            ("*** Add File: out/x\n+a\n", "did not apply"),
            ("*** Add File: .git/hooks/x\n+a\n", "did not apply"),
            ("*** Add File: tests\n+a\n", "tests is a directory"),
            ("*** Add File: tests/test_pager.py/x\n+a\n", "is not a directory"),
            ("*** Add File: p\n+a\n*** Add File: p/x\n+a\n", "both a file and a directory"),
        ):
            r = await patch(fix + bad)
            assert r.is_error and says in r.content, r.content
            assert await status() == before
        # A move onto a directory once deleted the file. The same clash in a unified diff:
        await c.write_file(sid, "one.txt", b"1\n")
        r = await patch("*** Update File: one.txt\n*** Move to: pager\n")
        assert r.is_error and (await c.read_file(sid, "one.txt")) == b"1\n"
        both = "--- a/one.txt\n+++ b/one.txt\n@@ -1 +1 @@\n-1\n+2\n"
        both += "--- /dev/null\n+++ b/pager\n@@ -0,0 +1 @@\n+a\n"
        r = await tb.call(call("apply_patch", patch=both))
        assert r.is_error and (await c.read_file(sid, "one.txt")) == b"1\n"
        r = await patch("*** Delete File: one.txt\n*** Add File: one.txt/x\n+a\n")
        assert not r.is_error, r.content
        r = await patch(fix + "*** Add File: notes/a b.txt\n+hi\n")
        assert not r.is_error and "pager/__init__.py" in r.content, r.content
        assert (await c.read_file(sid, "notes/a b.txt")) == b"hi\n"
        diff = (await c.exec(sid, ["git", "diff"])).stdout
        assert "+    return (total + per_page - 1) // per_page" in diff

    in_sandbox(sandboxd, toy_image, body)


def test_run_success_failure_timeout_and_truncation(sandboxd: Spawned, toy_image: str) -> None:
    async def body(tb: ToolBox, c: AsyncSandboxdClient, sid: str) -> None:
        r = await tb.call(call("run", command="python -m pytest -q tests"))
        assert not r.is_error and r.content.startswith("exit code: 0") and "passed" in r.content
        r = await tb.call(call("run", command="echo boom >&2; exit 3"))
        assert r.is_error and r.content == "exit code: 3\n--- stderr ---\nboom"
        r = await tb.call(call("run", command="sleep 30", timeout_s=1))
        assert r.is_error and r.content.startswith("killed: no exit within 1s")
        r = await tb.call(
            call("run", command="python -c \"print('H'*100); print('x'*100000); print('TAIL')\"")
        )
        assert (
            r.truncated
            and "characters omitted" in r.content
            and r.content.rstrip().endswith("TAIL")
        )
        assert len(r.content) < 17_000

    in_sandbox(sandboxd, toy_image, body)


def test_search(sandboxd: Spawned, toy_image: str) -> None:
    async def body(tb: ToolBox, c: AsyncSandboxdClient, sid: str) -> None:
        r = await tb.call(call("search", pattern=r"def page_\w+"))
        assert not r.is_error and re.search(
            r"^pager/__init__\.py:\d+:def page_count", r.content, re.M
        )
        r = await tb.call(call("search", pattern="per_page", path="tests", glob="*.py"))
        assert all(line.startswith("tests/") for line in r.content.splitlines())
        r = await tb.call(call("search", pattern="(unclosed", fixed_strings=True))
        assert r.content == "no matches"
        r = await tb.call(call("search", pattern="(unclosed"))
        assert r.is_error and "search failed" in r.content
        r = await tb.call(call("search", pattern="-rf"))  # a pattern that looks like a flag
        assert not r.is_error

    in_sandbox(sandboxd, toy_image, body)


def test_keys_in_the_orchestrator_environment_never_reach_the_sandbox(
    sandboxd: Spawned, toy_image: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-PLANTED-orchestrator-key-0123456789")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-PLANTED-other-key-0123456789")

    async def body(tb: ToolBox, c: AsyncSandboxdClient, sid: str) -> None:
        r = await tb.call(call("run", command="env"))
        assert not r.is_error
        assert "PLANTED" not in r.content and "sk-" not in r.content
        names = re.findall(r"(?m)^([A-Za-z0-9_]*(?:KEY|TOKEN|SECRET)[A-Za-z0-9_]*)=", r.content)
        # GPG_KEY comes from the python base image's own ENV (its release signing key's
        # fingerprint), not from the orchestrator.
        assert set(names) <= {"GPG_KEY"}, names

    in_sandbox(sandboxd, toy_image, body)


def test_a_destroyed_sandbox_is_a_sandbox_failure(sandboxd: Spawned, toy_image: str) -> None:
    async def body(tb: ToolBox, c: AsyncSandboxdClient, sid: str) -> None:
        await c.destroy(sid)
        for tc in (call("read_file", path="pager/__init__.py"), call("run", command="true")):
            with pytest.raises(SandboxFailure):
                await tb.call(tc)
        r: ToolResult = await tb.call(call("submit"))
        assert r.submitted

    in_sandbox(sandboxd, toy_image, body)
