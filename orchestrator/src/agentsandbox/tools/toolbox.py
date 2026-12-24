"""The agent tools over a sandboxd sandbox (SPEC §6.8, ADR 0006).

Mistakes go back to the model as tool errors: bad or unknown arguments, a path outside the
workspace, a missing file, a patch that doesn't apply, a command that fails or times out.
Only infrastructure failures (the sandbox is gone, sandboxd unreachable) raise
`SandboxFailure`, which ends the task.

Each role gets a fixed set of tools, enforced here and not by the prompt: a `ToolBox` never
offers a tool outside its set, and refuses one without touching the sandbox.
"""

from __future__ import annotations

import json
import posixpath
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Protocol

from agentsandbox.client import (
    AsyncSandboxdClient,
    BackendError,
    ExecResult,
    InvalidPath,
    InvalidRequest,
    LimitExceeded,
    NotFound,
    SandboxdError,
)
from agentsandbox.models.types import ToolCall, ToolSpec
from agentsandbox.tools.begin_patch import PatchFormatError, to_unified
from agentsandbox.tools.schema import SCHEMAS, validate
from agentsandbox.tools.truncate import DEFAULT_BUDGET_CHARS, truncate
from agentsandbox.toy.workspace import WORKSPACE_ENV, apply_patch

ALL_TOOLS = ("read_file", "write_file", "apply_patch", "run", "search", "list_dir", "submit")
READ_ONLY_TOOLS = ("read_file", "search", "list_dir")
_WORKSPACE = "/workspace"
_EXEC_OUTPUT_BYTES = 256 * 1024
_DEFAULT_RUN_TIMEOUT_S = 120
# The paths a diff writes and removes, from its headers.
_WRITTEN = re.compile(r"^(?:\+\+\+ b/|rename to )([^\t\r\n]+)", re.MULTILINE)
_REMOVED = re.compile(
    r"^(?:rename from ([^\t\r\n]+)|--- a/([^\t\r\n]+)[^\n]*\n\+\+\+ /dev/null)", re.MULTILINE
)
_CLASHES = (
    'for a; do p=${a#?}; case $a in f*) [ ! -d "$p" ] || echo "$p is a directory";; '
    '*) [ ! -e "$p" ] || [ -d "$p" ] || echo "$p is not a directory";; esac; done'
)


class SandboxFailure(RuntimeError):
    """The sandbox can't be used any more (gone, or sandboxd failing): the task ends."""


class ToolError(Exception):
    """A mistake the model can correct; its message goes back as the tool result."""


@dataclass(frozen=True)
class ToolResult:
    content: str
    is_error: bool = False
    truncated: bool = False
    submitted: bool = False


class Tools(Protocol):
    def specs(self) -> list[ToolSpec]: ...

    async def call(self, call: ToolCall) -> ToolResult: ...


def tool_specs(names: Sequence[str] = ALL_TOOLS) -> list[ToolSpec]:
    """The tools offered to the model, in the order given (recorded requests depend on it)."""
    return [ToolSpec(n, SCHEMAS[n][0], SCHEMAS[n][1]) for n in names]


def workspace_path(path: str) -> str:
    """Normalise a model-given path to one relative to /workspace, or raise ToolError."""
    if "\x00" in path:
        raise ToolError("path contains a NUL byte")
    p = path.strip()
    if p == _WORKSPACE or p.startswith(_WORKSPACE + "/"):
        p = p[len(_WORKSPACE) :].lstrip("/") or "."
    if p.startswith("/"):
        raise ToolError(f"{path!r} is outside the workspace; paths are relative to /workspace")
    if ".." in p.split("/"):
        raise ToolError(f"{path!r} is outside the workspace ('..' is not allowed)")
    return posixpath.normpath(p)


class ToolBox:
    def __init__(
        self,
        client: AsyncSandboxdClient,
        sandbox_id: str,
        *,
        tools: Sequence[str] = ALL_TOOLS,
        budget_chars: int = DEFAULT_BUDGET_CHARS,
        env: Mapping[str, str] = WORKSPACE_ENV,
    ) -> None:
        self._client = client
        self._sid = sandbox_id
        self._allowed = tuple(tools)
        self._budget = budget_chars
        self._env = dict(env)

    def specs(self) -> list[ToolSpec]:
        return tool_specs(self._allowed)

    async def call(self, call: ToolCall) -> ToolResult:
        result = await self._dispatch(call)
        # Every result, errors included, fits the budget: errors can embed git or rg
        # output, or the model's own (arbitrarily long) tool name.
        text, cut = truncate(result.content, self._budget)
        return ToolResult(text, result.is_error, cut, result.submitted)

    async def _dispatch(self, call: ToolCall) -> ToolResult:
        if call.name not in self._allowed:
            available = f"available: {', '.join(self._allowed)}"
            if call.name in SCHEMAS:
                return _error(f"tool {call.name!r} is not available to this agent; {available}")
            return _error(f"unknown tool {call.name!r}; {available}")
        if call.arguments is None:
            return _error(call.error or "arguments are not valid JSON")
        if not _encodable(call.arguments):
            # Valid JSON can hold a lone surrogate ("\ud83d"), which can't be sent on.
            return _error(f"{call.name}: arguments contain text that isn't valid UTF-8")
        problem = validate(call.arguments, SCHEMAS[call.name][1])
        if problem:
            return _error(f"{call.name}: {problem}")
        try:
            result: ToolResult = await getattr(self, f"_{call.name}")(call.arguments)
        except ToolError as e:
            return _error(str(e))
        except (InvalidPath, InvalidRequest, LimitExceeded) as e:
            return _error(e.message)
        except (NotFound, BackendError) as e:
            # The files API reports a missing file and a missing sandbox alike, and an
            # unreadable or unwritable file (the agent's own chmod) as a backend error.
            await self._alive()  # raises SandboxFailure if it's the sandbox that's gone
            return _error(e.message)
        except SandboxdError as e:
            raise SandboxFailure(f"{call.name}: {e}") from e
        return result

    async def _alive(self) -> None:
        try:
            await self._client.exec(self._sid, ["true"], timeout_s=10)
        except SandboxdError as e:
            raise SandboxFailure(f"sandbox {self._sid} is gone: {e}") from e

    async def _exec(
        self, cmd: list[str], *, timeout_s: float = 60, stdin: str | None = None
    ) -> ExecResult:
        return await self._client.exec(
            self._sid,
            cmd,
            env=self._env,
            timeout_s=timeout_s,
            stdin=stdin,
            max_output_bytes=_EXEC_OUTPUT_BYTES,
        )

    # --- the tools -------------------------------------------------------------------

    async def _read_file(self, a: Mapping[str, Any]) -> ToolResult:
        path = workspace_path(a["path"])
        text = (await self._client.read_file(self._sid, path)).decode("utf-8", "replace")
        lines = text.splitlines()
        if not lines:
            return ToolResult(f"{path} is empty")
        start = a.get("start_line", 1)
        end = min(a.get("end_line", len(lines)), len(lines))
        if start > len(lines) or end < start:
            raise ToolError(f"{path} has {len(lines)} lines; asked for {start}-{end}")
        body = "\n".join(f"{n:6}\t{lines[n - 1]}" for n in range(start, end + 1))
        return ToolResult(f"{path} (lines {start}-{end} of {len(lines)})\n{body}")

    async def _write_file(self, a: Mapping[str, Any]) -> ToolResult:
        path = workspace_path(a["path"])
        if path == ".":
            raise ToolError("write_file needs a file path")
        data = a["content"].encode()
        await self._client.write_file(self._sid, path, data)
        return ToolResult(f"wrote {len(data)} bytes to {path}")

    async def _apply_patch(self, a: Mapping[str, Any]) -> ToolResult:
        async def read(path: str) -> bytes:
            return await self._client.read_file(self._sid, path)

        try:
            patch = await to_unified(a["patch"], workspace_path, read)
        except PatchFormatError as e:
            raise ToolError(f"patch did not apply (nothing was changed):\n{e}") from e
        if problem := await self._path_clash(patch):
            raise ToolError(f"patch did not apply (nothing was changed):\n{problem}")
        r = await apply_patch(self._client, self._sid, patch)
        if not r.ok:
            # Git checks a patch before it writes, but a write can still fail half way.
            partly = "unable to write" in r.stderr or "unable to create" in r.stderr
            state = "some files may have changed" if partly else "nothing was changed"
            hint = "\nUse a unified diff with a/ and b/ prefixes, relative to /workspace."
            raise ToolError(
                f"patch did not apply ({state}):\n{r.stderr.strip()}"
                f"{hint if patch == a['patch'] else ''}"
            )
        stat = await self._exec(["git", "diff", "--stat", "--no-color"])
        return ToolResult(f"patch applied\n{stat.stdout.rstrip()}")

    async def _path_clash(self, diff: str) -> str:
        """A file where the patch needs a directory, or the reverse. Git notices only while
        writing, when other files have already changed."""
        written = {m[1] for m in _WRITTEN.finditer(diff)}
        removed = {m[1] or m[2] for m in _REMOVED.finditer(diff)}
        parents = {str(d) for p in written for d in PurePosixPath(p).parents} - {"."}
        if both := sorted(written & parents):
            return f"{both[0]} would be both a file and a directory"
        # A path the patch removes makes room for a directory.
        args = [f"f{p}" for p in sorted(written)] + [f"d{p}" for p in sorted(parents - removed)]
        return (await self._exec(["sh", "-c", _CLASHES, "sh", *args])).stdout.strip()

    async def _run(self, a: Mapping[str, Any]) -> ToolResult:
        timeout = a.get("timeout_s", _DEFAULT_RUN_TIMEOUT_S)
        r = await self._exec(["sh", "-c", a["command"]], timeout_s=timeout)
        if r.killed == "timeout":
            status = f"killed: no exit within {timeout}s"
        elif r.killed == "oom":
            status = "killed: out of memory"
        else:
            status = f"exit code: {r.exit_code}"
        parts = [status]
        if r.stdout:
            parts.append(f"--- stdout ---\n{r.stdout.rstrip()}")
        if r.stderr:
            parts.append(f"--- stderr ---\n{r.stderr.rstrip()}")
        return ToolResult("\n".join(parts), is_error=not r.ok)

    async def _search(self, a: Mapping[str, Any]) -> ToolResult:
        path = workspace_path(a.get("path", "."))
        # --sort path: rg searches in parallel and prints matches in a different order each
        # run, which would break cassette replay (and is harder for a model to read).
        cmd = [
            "rg",
            "--sort=path",
            "--line-number",
            "--no-heading",
            "--color=never",
            "--max-columns=300",
        ]
        if a.get("fixed_strings"):
            cmd.append("--fixed-strings")
        if "glob" in a:
            cmd += ["--glob", a["glob"]]
        # Without a path rg searches the workspace and prints paths without a "./" prefix.
        r = await self._exec([*cmd, "--", a["pattern"], *([] if path == "." else [path])])
        if r.exit_code == 1 and not r.stderr:
            return ToolResult("no matches")
        if not r.ok:
            raise ToolError(f"search failed: {r.stderr.strip() or f'exit {r.exit_code}'}")
        return ToolResult(r.stdout.rstrip())

    async def _list_dir(self, a: Mapping[str, Any]) -> ToolResult:
        path = workspace_path(a.get("path", "."))
        depth = a.get("depth", 2)
        r = await self._exec(
            [
                "find",
                f"./{path}" if not path.startswith(".") else path,
                "-mindepth",
                "1",
                "-maxdepth",
                str(depth),
                "-name",
                ".git",
                "-prune",
                "-o",
                "-printf",
                "%y %P\\n",
            ]
        )
        if not r.ok:
            raise ToolError(f"cannot list {path!r}: {r.stderr.strip()}")
        entries = []
        for line in r.stdout.splitlines():
            kind, _, name = line.partition(" ")
            if name == ".git":
                continue
            entries.append(name + "/" if kind == "d" else name)
        return ToolResult("\n".join(sorted(entries)) if entries else f"{path} is empty")

    async def _submit(self, a: Mapping[str, Any]) -> ToolResult:
        return ToolResult("submitted", submitted=True)

    async def _submit_plan(self, a: Mapping[str, Any]) -> ToolResult:
        return ToolResult("submitted", submitted=True)

    async def _submit_tests(self, a: Mapping[str, Any]) -> ToolResult:
        return ToolResult("submitted", submitted=True)

    async def _submit_review(self, a: Mapping[str, Any]) -> ToolResult:
        check_review(a)
        return ToolResult("submitted", submitted=True)


def check_review(a: Mapping[str, Any]) -> None:
    """What the schema can't say about a verdict."""
    if a["verdict"] == "request_changes" and not a.get("reasons"):
        raise ToolError("submit_review: request_changes needs at least one reason")


def _encodable(value: Any) -> bool:
    try:
        json.dumps(value, ensure_ascii=False).encode()
    except UnicodeEncodeError:
        return False
    return True


def _error(message: str) -> ToolResult:
    return ToolResult(message, is_error=True)
