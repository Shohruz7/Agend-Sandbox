"""An in-memory sandbox world for engine tests: fast, deterministic, crashable.

- `MemWorld` holds sandboxes (a dict of files each), snapshots and counters. A sandbox
  can be killed; tool calls on it then fail like a lost sandbox.
- `MemOps` is one process's view: it creates sandboxes it "heartbeats"; `close()` is the
  process dying, and `world.reap()` is sandboxd's lease reaper removing what nobody
  renews any more (ADR 0011).
- `Injector` raises `Crash` (a BaseException, like a SIGKILL nobody can catch) at chosen
  visits of the engine's crash points.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from agentsandbox.models.types import ToolCall, ToolSpec
from agentsandbox.tools import SandboxFailure, ToolResult, tool_specs
from agentsandbox.tools.schema import SCHEMAS, validate
from agentsandbox.tools.toolbox import ToolError, check_review
from agentsandbox.toy.workspace import Patch
from agentsandbox.workflow.ops import AgentWorkspaceError, Change, TestRun


class Crash(BaseException):
    """The process dies here."""


def _digest(files: Mapping[str, str]) -> str:
    return hashlib.sha256(json.dumps(sorted(files.items())).encode()).hexdigest()


@dataclass
class MemSandbox:
    id: str
    files: dict[str, str]
    session: str
    alive: bool = True


@dataclass
class MemWorld:
    sandboxes: dict[str, MemSandbox] = field(default_factory=dict)
    snapshots: dict[str, dict[str, str]] = field(default_factory=dict)
    commits: dict[str, dict[str, str]] = field(default_factory=dict)
    closed_sessions: set[str] = field(default_factory=set)
    by_key: dict[str, str] = field(default_factory=dict)
    creates: int = 0
    destroys: int = 0
    tool_calls: int = 0
    # Global tool-call numbers (1-based) at which the sandbox dies first.
    kill_at_tool_call: set[int] = field(default_factory=set)
    fail_destroy: bool = False
    fail_snapshot_delete: bool = False
    lose_snapshots_on_kill: bool = False  # a kill also wipes sandboxd's snapshot store
    # Each create first waits this long for capacity (the retry policy's hook is told),
    # advancing the test clock through `advance`.
    wait_on_create_s: float = 0.0
    advance: Any = None
    snapshot_deletes: int = 0
    snapshot_delete_attempts: int = 0
    fail_tool: str | None = None  # calls to this tool find the sandbox gone
    run_output: str | None = None  # what `run` prints (default: the command and exit 0)
    slow_tool_s: float = 0.0
    fail_capture: bool = False  # reading the patch finds the sandbox gone, every time
    fail_apply: str | None = None  # patches don't apply, for this reason
    test_runs: int = 0
    # Test-run numbers (1-based) during which the sandbox dies.
    kill_at_test_run: set[int] = field(default_factory=set)
    broken_git: bool = False  # after the first tool call, diff hash and capture fail

    def live(self) -> list[str]:
        return sorted(self.sandboxes)

    def kill(self, sandbox_id: str) -> None:
        self.sandboxes[sandbox_id].alive = False

    def reap(self) -> list[str]:
        """sandboxd's reaper: sandboxes whose owner stopped renewing (or that died) go."""
        gone = [
            s.id
            for s in self.sandboxes.values()
            if s.session in self.closed_sessions or not s.alive
        ]
        for sid in gone:
            del self.sandboxes[sid]
        return gone


class MemTools:
    def __init__(self, world: MemWorld, sb: MemSandbox, names: Sequence[str]) -> None:
        self.world = world
        self.sb = sb
        self.names = tuple(names)

    def specs(self) -> list[ToolSpec]:
        return tool_specs(self.names)

    async def call(self, call: ToolCall) -> ToolResult:
        w = self.world
        w.tool_calls += 1
        if w.tool_calls in w.kill_at_tool_call:
            self.sb.alive = False
            if w.lose_snapshots_on_kill:
                w.snapshots.clear()
        if not self.sb.alive or self.sb.id not in w.sandboxes:
            raise SandboxFailure(f"sandbox {self.sb.id} is gone")
        if call.name == w.fail_tool:
            raise SandboxFailure("sandbox gone")
        if w.slow_tool_s:
            await asyncio.sleep(w.slow_tool_s)
        if call.name in SCHEMAS and call.name not in self.names:
            return ToolResult(f"tool {call.name!r} is not available", is_error=True)
        if call.arguments is None:
            return ToolResult(call.error or "bad arguments", is_error=True)
        a = call.arguments
        files = self.sb.files
        match call.name:
            case "read_file":
                path = str(a.get("path", ""))
                if path not in files:
                    return ToolResult(f"no such file: {path}", is_error=True)
                return ToolResult(files[path])
            case "write_file":
                files[str(a["path"])] = str(a.get("content", ""))
                return ToolResult(f"wrote {a['path']}")
            case "list_dir":
                return ToolResult("\n".join(sorted(files)))
            case "search":
                pat = str(a.get("pattern", ""))
                hits = [p for p in sorted(files) if pat in files[p]]
                return ToolResult("\n".join(hits) or "no matches")
            case "run":
                return ToolResult(w.run_output or f"$ {a.get('command')}\nexit 0")
            case "apply_patch":
                return ToolResult("patch does not apply", is_error=True)
            case "submit":
                return ToolResult("submitted", submitted=True)
            case "submit_plan" | "submit_tests" | "submit_review":
                problem = validate(a, SCHEMAS[call.name][1])
                try:
                    if problem is None and call.name == "submit_review":
                        check_review(a)
                except ToolError as e:
                    problem = str(e)
                if problem is not None:
                    return ToolResult(problem, is_error=True)
                return ToolResult("submitted", submitted=True)
            case _:
                return ToolResult(f"unknown tool {call.name!r}", is_error=True)


@dataclass
class MemWorkspace:
    world: MemWorld
    sb: MemSandbox

    @property
    def id(self) -> str:
        return self.sb.id

    def toolbox(self, tools: Sequence[str]) -> MemTools:
        return MemTools(self.world, self.sb, tools)

    def _check(self) -> None:
        if not self.sb.alive or self.sb.id not in self.world.sandboxes:
            raise SandboxFailure(f"sandbox {self.sb.id} is gone")

    async def snapshot(self) -> str:
        self._check()
        sid = "snap-" + _digest(self.sb.files)[:16]
        self.world.snapshots[sid] = dict(self.sb.files)
        return sid

    async def diff_hash(self, base: str) -> str:
        self._check()
        if self.world.broken_git and self.world.tool_calls:
            raise AgentWorkspaceError("fatal: not a git repository")
        return _digest(self._changed(base))

    async def capture_patch(self, base: str) -> Patch:
        self._check()
        if self.world.fail_capture:
            raise SandboxFailure(f"sandbox {self.sb.id} is gone")
        if self.world.broken_git and self.world.tool_calls:
            raise AgentWorkspaceError("fatal: not a git repository")
        changed = self._changed(base)
        text = "".join(f"--- {p}\n+++ {p}\n{c}\n" for p, c in sorted(changed.items()))
        return Patch(text, truncated=False)

    async def apply_patch(self, patch: str) -> str | None:
        self._check()
        if self.world.fail_apply is not None:
            return self.world.fail_apply
        parts = re.split(r"^--- (.+)\n\+\+\+ .+\n", patch, flags=re.MULTILINE)
        for path, content in zip(parts[1::2], parts[2::2], strict=True):
            self.sb.files[path] = content.removesuffix("\n")
        return None

    async def changes(self, base: str) -> list[Change]:
        self._check()
        known = self.world.commits[base]
        return [
            Change(p, "M" if p in known else "A", True, _digest({p: c}))
            for p, c in sorted(self._changed(base).items())
        ]

    async def read_file(self, path: str) -> bytes:
        self._check()
        return self.sb.files[path].encode()

    async def write_files(self, files: Mapping[str, bytes]) -> None:
        self._check()
        self.sb.files.update({p: d.decode() for p, d in files.items()})

    async def remove_files(self, paths: Sequence[str]) -> None:
        self._check()
        for p in paths:
            self.sb.files.pop(p, None)

    async def run_tests(self, targets: Sequence[str], earlier_deaths: int) -> TestRun:
        """A test file here is lines `test_name: <file> has <text>`, or `test_name: flaky`
        (fails on every odd test run of the world). Printed like pytest's summary."""
        self._check()
        w = self.world
        w.test_runs += 1
        if w.test_runs in w.kill_at_test_run:
            self.sb.alive = False
            raise SandboxFailure(
                f"sandbox died during the tests (death {earlier_deaths + 1}, {self.id}): gone"
            )
        out = ["=== short test summary info ==="]
        for target in targets:
            path, _, only = target.partition("::")
            for line in self.sb.files.get(path, "").splitlines():
                name, _, rule = line.partition(": ")
                if not rule or (only and only != name):
                    continue
                if rule == "flaky":
                    ok = w.test_runs % 2 == 0
                else:
                    where, _, text = rule.partition(" has ")
                    ok = text in self.sb.files.get(where, "")
                out.append(f"{'PASSED' if ok else 'FAILED'} {path}::{name}")
        return TestRun("\n".join(out) + "\n", None)

    def _changed(self, base: str) -> dict[str, str]:
        base_files = self.world.commits.get(base, {})
        return {p: c for p, c in self.sb.files.items() if base_files.get(p) != c}


class MemOps:
    def __init__(self, world: MemWorld, session: str) -> None:
        self.world = world
        self.session = session
        self.on_wait: Any = None  # the engine's `on_wait`, as the client's policy would

    async def create(self, *, from_snapshot: str | None, key: str) -> MemWorkspace:
        w = self.world
        if w.wait_on_create_s and self.on_wait is not None:
            self.on_wait(True, "capacity")
            w.advance(w.wait_on_create_s)
            self.on_wait(False, "capacity")
        if key in w.by_key and w.by_key[key] in w.sandboxes:  # idempotent create
            return MemWorkspace(w, w.sandboxes[w.by_key[key]])
        if from_snapshot is not None and from_snapshot not in w.snapshots:
            raise SandboxFailure(f"unknown snapshot {from_snapshot}")
        w.creates += 1
        sid = f"sb-{w.creates}"
        files = dict(w.snapshots[from_snapshot]) if from_snapshot else {}
        sb = MemSandbox(sid, files, self.session)
        w.sandboxes[sid] = sb
        w.by_key[key] = sid
        return MemWorkspace(w, sb)

    async def setup(self, ws: Any, files: Mapping[str, bytes]) -> str:
        assert isinstance(ws, MemWorkspace)
        ws._check()
        ws.sb.files.update({p: d.decode() for p, d in files.items()})
        base = "base-" + _digest(ws.sb.files)[:16]
        self.world.commits[base] = dict(ws.sb.files)  # the base commit (git, not a snapshot)
        return base

    async def destroy(self, sandbox_id: str) -> None:
        if self.world.fail_destroy:
            raise SandboxFailure("docker down")
        if self.world.sandboxes.pop(sandbox_id, None) is not None:
            self.world.destroys += 1

    async def delete_snapshot(self, snapshot_id: str) -> None:
        self.world.snapshot_delete_attempts += 1
        if self.world.fail_snapshot_delete:
            raise SandboxFailure("sandboxd down")
        if self.world.snapshots.pop(snapshot_id, None) is not None:
            self.world.snapshot_deletes += 1

    async def close(self) -> None:
        self.world.closed_sessions.add(self.session)


def solved_grader(marker: str = "fixed") -> Any:
    async def grade(patch: str, previous_error: str | None) -> dict[str, Any]:
        return {
            "solved": marker in patch,
            "applied": True,
            "error": None,
            "fail_to_pass": {},
            "pass_to_pass": {},
        }

    return grade


class Injector:
    """Crash at chosen visits (1-based, counted over all points, across sessions)."""

    def __init__(self, at: set[int] | None = None, *, only: str | None = None) -> None:
        self.at = set(at or ())
        self.only = only
        self.visits = 0
        self.points: list[str] = []
        self.crashed: list[str] = []

    async def __call__(self, point: str) -> None:
        if self.only is not None and not point.startswith(self.only):
            return
        self.visits += 1
        self.points.append(point)
        if self.visits in self.at:
            self.crashed.append(point)
            raise Crash(point)
