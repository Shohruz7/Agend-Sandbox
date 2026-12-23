"""Load the toy tasks in `tasks/toy/`.

Information isolation is structural: an agent only ever gets an `AgentTask` (the issue
text and the files under `repo/`). Hidden tests, the gold patch and the grading metadata
are only reachable through `GraderTask`, which the grader uses.
"""

from __future__ import annotations

import json
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agentsandbox.models.fake import FakeModel, parse_script

TOY_ROOT = Path(__file__).resolve().parents[4] / "tasks" / "toy"
COPY_SEP = "~"  # `toy-01-pagination~2`: the second copy of a task in one run (chaos runs)
_SKIP_PARTS = {"__pycache__", ".pytest_cache", ".git"}


class ToyTaskError(ValueError):
    """A task directory is missing something or its meta.toml is malformed."""


@dataclass(frozen=True)
class AgentTask:
    """Everything an agent may see: the issue and the repository at the base commit."""

    task_id: str
    issue: str
    files: Mapping[str, bytes]


@dataclass(frozen=True)
class GraderTask:
    task_id: str
    kind: str
    test_cmd: str
    timeout_s: int
    fail_to_pass: tuple[str, ...]
    pass_to_pass: tuple[str, ...]
    repo_files: Mapping[str, bytes]
    hidden_files: Mapping[str, bytes]  # paths relative to the workspace, e.g. hidden_tests/x.py
    gold_patch: str


def _files(root: Path, prefix: str = "") -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root)
        if p.is_symlink():
            # A link could point at hidden_tests/ or gold.diff and carry it into the
            # agent's view: task files must be plain files.
            raise ToyTaskError(f"{p}: symlinks are not allowed in a task")
        if p.is_file() and not _SKIP_PARTS & set(rel.parts) and p.suffix != ".pyc":
            out[prefix + rel.as_posix()] = p.read_bytes()
    return out


def _str_list(meta: Mapping[str, Any], key: str, where: Path) -> tuple[str, ...]:
    v = meta.get(key)
    if not isinstance(v, list) or not all(isinstance(x, str) and x for x in v):
        raise ToyTaskError(f"{where}: {key} must be a list of test ids")
    return tuple(v)


class ToySuite:
    def __init__(self, root: Path = TOY_ROOT) -> None:
        self.root = root

    def ids(self) -> list[str]:
        return sorted(p.name for p in self.root.iterdir() if (p / "meta.toml").is_file())

    def copies(self, n: int) -> list[str]:
        """`n` task ids cycling through the suite; repeats are named `<id>~<k>` (k >= 2),
        so one run can hold more tasks than the suite has. A copy is the same task."""
        ids = self.ids()
        if n < 1 or not ids:
            raise ToyTaskError("copies needs n >= 1 and a non-empty suite")
        return [
            ids[i % len(ids)] + ("" if i < len(ids) else f"{COPY_SEP}{i // len(ids) + 1}")
            for i in range(n)
        ]

    @staticmethod
    def base_id(task_id: str) -> str:
        """The task a copy is of (itself for an original)."""
        return task_id.split(COPY_SEP, 1)[0]

    def _dir(self, task_id: str) -> Path:
        base = self.base_id(task_id)
        if base not in self.ids():
            raise ToyTaskError(f"no toy task {task_id!r} in {self.root}")
        return self.root / base

    def agent_task(self, task_id: str) -> AgentTask:
        d = self._dir(task_id)
        return AgentTask(task_id, (d / "issue.md").read_text(), _files(d / "repo"))

    def grader_task(self, task_id: str) -> GraderTask:
        d = self._dir(task_id)
        where = d / "meta.toml"
        try:
            meta = tomllib.loads(where.read_text())
        except tomllib.TOMLDecodeError as e:
            raise ToyTaskError(f"{where}: {e}") from e
        if meta.get("id") != self.base_id(task_id):
            raise ToyTaskError(f"{where}: id must be {self.base_id(task_id)!r}")
        for key in ("kind", "test_cmd"):
            if not isinstance(meta.get(key), str) or not meta[key]:
                raise ToyTaskError(f"{where}: {key} must be a non-empty string")
        timeout = meta.get("timeout_s")
        if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
            raise ToyTaskError(f"{where}: timeout_s must be a positive integer")
        f2p = _str_list(meta, "fail_to_pass", where)
        p2p = _str_list(meta, "pass_to_pass", where)
        if not f2p:
            raise ToyTaskError(f"{where}: fail_to_pass is empty")
        if set(f2p) & set(p2p):
            raise ToyTaskError(f"{where}: a test is both fail_to_pass and pass_to_pass")
        return GraderTask(
            task_id=task_id,
            kind=meta["kind"],
            test_cmd=meta["test_cmd"],
            timeout_s=timeout,
            fail_to_pass=f2p,
            pass_to_pass=p2p,
            repo_files=_files(d / "repo"),
            hidden_files=_files(d / "hidden_tests", "hidden_tests/"),
            gold_patch=(d / "gold.diff").read_text(),
        )

    def fake_script(self, task_id: str) -> Path:
        """The fake model's scripted solution (plumbing tests only; never in a sandbox)."""
        return self._dir(task_id) / "fake_script.json"

    def fake_model(self, task_id: str, role: str, attempt: int) -> FakeModel:
        """The scripted model for one session: `fake_script.json` is the coder's first
        attempt, `fake_roles.json` holds the rest by `<role>/<attempt>`."""
        if (role, attempt) == ("coder", 1):
            return FakeModel.from_file(self.fake_script(task_id))
        path, key = self._dir(task_id) / "fake_roles.json", f"{role}/{attempt}"
        scripts = json.loads(path.read_text()) if path.is_file() else {}
        if key not in scripts:
            raise ToyTaskError(f"{path}: no script for {key}")
        return FakeModel(parse_script(scripts[key]), label=f"{path} {key}")
