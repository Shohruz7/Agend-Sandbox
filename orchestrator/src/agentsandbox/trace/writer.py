"""Write one task's trace as JSONL, validating every line, flushing each one."""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import IO, Any

from agentsandbox.trace.schema import SCHEMA_VERSION, TraceSchemaError, validate_line

CLIP_CHARS = 2000
# Defence in depth: nothing key-shaped is ever written, whatever a tool printed.
_KEY_LIKE = re.compile(r"sk-[A-Za-z0-9_\-]{8,}")


def clip(value: Any, limit: int = CLIP_CHARS) -> Any:
    """Long strings (in nested dicts and lists too) cut to `limit` characters, with their
    full length and sha256, so a trace can prove what was sent without storing it all."""
    if isinstance(value, str) and len(value) > limit:
        h = hashlib.sha256(value.encode()).hexdigest()[:16]
        return f"{value[:limit]}…[{len(value)} chars, sha256 {h}]"
    if isinstance(value, dict):
        return {k: clip(v, limit) for k, v in value.items()}
    if isinstance(value, list):
        return [clip(v, limit) for v in value]
    return value


class TraceWriter:
    """`append` keeps what earlier sessions of the task wrote (a resume after a crash);
    `session` tags this writer's lines, and `seq` counts within it."""

    def __init__(
        self,
        path: Path | None,
        run_id: str,
        task_id: str,
        *,
        append: bool = False,
        session: str | None = None,
    ) -> None:
        self.path = path
        self.run_id = run_id
        self.task_id = task_id
        self.session = session or uuid.uuid4().hex[:12]
        self.lines: list[dict[str, Any]] = []
        self._seq = 0
        self._file: IO[str] | None = None
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._file = path.open("a" if append else "w", encoding="utf-8")

    def emit(self, event: str, **fields: Any) -> dict[str, Any]:
        self._seq += 1
        line: dict[str, Any] = {
            "v": SCHEMA_VERSION,
            "ts": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "seq": self._seq,
            "session": self.session,
            "run_id": self.run_id,
            "task_id": self.task_id,
            "event": event,
            **fields,
        }
        problems = validate_line(line)
        if problems:
            raise TraceSchemaError(f"invalid {event} trace line: {'; '.join(problems)}")
        # ASCII-escaped: a lone surrogate from a model can't be written as UTF-8.
        text = _KEY_LIKE.sub("sk-<redacted>", json.dumps(line, ensure_ascii=True))
        line = json.loads(text)
        self.lines.append(line)
        if self._file is not None:
            self._file.write(text + "\n")
            self._file.flush()
        return line

    def close(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None

    def __enter__(self) -> TraceWriter:
        return self

    def __exit__(
        self, t: type[BaseException] | None, e: BaseException | None, tb: TracebackType | None
    ) -> None:
        self.close()
