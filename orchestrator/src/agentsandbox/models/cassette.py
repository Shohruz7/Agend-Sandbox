"""Record a real run once, replay it in tests for free (SPEC §6.7, ADR 0008).

A cassette is one JSON file per task: the ordered list of the task's model calls.
Each step stores a normalised copy of the request and the response body. Replay
serves the steps in order and checks each live request against the recorded one,
after normalisation. Known noise (durations, temp paths, long hex ids, memory
addresses, timestamps) doesn't break replay; a real change (prompt, tools, model,
the agent taking another path) fails with the step and the first difference.

Normalisation applies only to the compared copy, never to what the model sees.
Headers are never stored, so the API key can't end up in a cassette.

Recording happens at the HTTP transport, under the adapter, so replay exercises
the adapter's real parsing and cost code. Only 200 responses are recorded: a
retried 429 doesn't change the request that follows it.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import httpx

from agentsandbox.models.errors import ModelError
from agentsandbox.models.openai_compat import OpenAICompatibleModel, ProviderConfig
from agentsandbox.models.prices import PriceTable

log = logging.getLogger(__name__)

CASSETTE_VERSION = 1
Drift = Literal["fail", "warn"]

# Order matters: timestamps contain digit runs the duration rule would otherwise eat.
_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?"),
        "<ts>",
    ),
    (re.compile(r"\(\d+:\d{2}:\d{2}\)"), "(<dur>)"),  # pytest's "(0:01:15)"
    (re.compile(r"\b\d+(?:\.\d+)?\s?(?:ms|s|secs?|seconds)\b"), "<dur>"),
    # Stops at ':' and ',' so "rg" output keeps its line numbers and matched text.
    (re.compile(r"/tmp/[^\s'\"\]\),:]*"), "/tmp/<tmp>"),  # noqa: S108 - a pattern, not a path
    (re.compile(r"\b0x[0-9a-fA-F]{6,}\b"), "0x<addr>"),
    # Needs a letter, so long decimal numbers (real values) are never hidden.
    (re.compile(r"\b(?=[0-9a-f]*[a-f])[0-9a-f]{12,}\b"), "<hex>"),
)
# Headers that describe the wire encoding; dropped when a read body is handed on.
_ENCODING_HEADERS = ("content-encoding", "content-length", "transfer-encoding")


class CassetteError(ModelError):
    """Base class for cassette problems."""


class CassetteMismatch(CassetteError):
    """A live request differs from the recorded one, or recorded steps went unused."""


class CassetteExhausted(CassetteError):
    """More requests than the cassette recorded."""


def normalise(value: Any) -> Any:
    """Replace known run-to-run noise in every string, recursively."""
    if isinstance(value, str):
        for pattern, repl in _RULES:
            value = pattern.sub(repl, value)
        return value
    if isinstance(value, dict):
        return {k: normalise(v) for k, v in value.items()}
    if isinstance(value, list):
        return [normalise(v) for v in value]
    return value


def digest(value: Any) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def first_difference(a: Any, b: Any, path: str = "$") -> tuple[str, str, str] | None:
    """The JSON path of the first difference, and short excerpts of both sides."""
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b)):
            if k not in a or k not in b:
                return f"{path}.{k}", _short(a.get(k, "<missing>")), _short(b.get(k, "<missing>"))
            d = first_difference(a[k], b[k], f"{path}.{k}")
            if d:
                return d
        return None
    if isinstance(a, list) and isinstance(b, list):
        for i, (x, y) in enumerate(zip(a, b, strict=False)):
            d = first_difference(x, y, f"{path}[{i}]")
            if d:
                return d
        if len(a) != len(b):
            return f"{path}.length", str(len(a)), str(len(b))
        return None
    if a != b:
        if isinstance(a, str) and isinstance(b, str):
            return _string_difference(path, a, b)
        return path, _short(a), _short(b)
    return None


def _string_difference(path: str, a: str, b: str, context: int = 80) -> tuple[str, str, str]:
    """Excerpts around the first differing character, so long tool output stays readable."""
    i = next((k for k, (x, y) in enumerate(zip(a, b, strict=False)) if x != y), min(len(a), len(b)))
    start = max(0, i - context)

    def cut(s: str) -> str:
        piece = s[start : i + context]
        return ("…" if start else "") + piece + ("…" if i + context < len(s) else "")

    return f"{path} (character {i})", json.dumps(cut(a)), json.dumps(cut(b))


def _short(v: Any) -> str:
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
    return s if len(s) <= 200 else s[:200] + "…"


@dataclass
class Step:
    request: dict[str, Any]  # normalised when recorded
    request_sha256: str  # of `request` as stored: a check on the file, not on the rules
    status: int
    body: Any
    started_at: str  # when the recorded attempt started (UTC ISO); replay prices by it


class Cassette:
    def __init__(
        self, path: Path, provider: str, model: str, recorded_at: str, steps: list[Step]
    ) -> None:
        self.path = path
        self.provider = provider
        self.model = model
        self.recorded_at = recorded_at
        self.steps = steps
        self._cursor = 0

    @classmethod
    def new(cls, path: Path, provider: str, model: str, *, overwrite: bool = False) -> Cassette:
        if path.exists() and not overwrite:
            raise FileExistsError(f"cassette {path} exists; pass overwrite=True to re-record")
        return cls(path, provider, model, datetime.now(UTC).isoformat(timespec="seconds"), [])

    @classmethod
    def load(cls, path: Path) -> Cassette:
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError) as e:
            raise CassetteError(f"{path}: can't read cassette ({e})") from e
        if not isinstance(data, dict) or data.get("version") != CASSETTE_VERSION:
            raise CassetteError(f"{path}: not a version {CASSETTE_VERSION} cassette")
        try:
            steps = [
                Step(
                    s["request"],
                    s["request_sha256"],
                    s["response"]["status"],
                    s["response"]["body"],
                    s["started_at"],
                )
                for s in data["steps"]
            ]
            cassette = cls(path, data["provider"], data["model"], data["recorded_at"], steps)
        except (KeyError, TypeError) as e:
            raise CassetteError(f"{path}: malformed cassette ({e})") from e
        for i, step in enumerate(steps):
            if digest(step.request) != step.request_sha256:
                raise CassetteError(f"{path}: step {i + 1} was edited (its hash doesn't match)")
        return cassette

    def to_json(self) -> dict[str, Any]:
        return {
            "version": CASSETTE_VERSION,
            "provider": self.provider,
            "model": self.model,
            "recorded_at": self.recorded_at,
            "steps": [
                {
                    "request": s.request,
                    "request_sha256": s.request_sha256,
                    "response": {"status": s.status, "body": s.body},
                    "started_at": s.started_at,
                }
                for s in self.steps
            ],
        }

    def save(self) -> None:
        """Write atomically: a crash mid-write never leaves a half cassette."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=f".{self.path.name}.")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(self.to_json(), f, indent=1, ensure_ascii=False, sort_keys=True)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def record(
        self, request_body: dict[str, Any], status: int, body: Any, started_at: datetime
    ) -> None:
        # Rewrites the whole file each step: fine for toy tasks (see M4 follow-ups).
        norm = normalise(request_body)
        self.steps.append(Step(norm, digest(norm), status, body, started_at.isoformat()))
        self.save()

    def next_started_at(self) -> datetime:
        """When the next step to replay was recorded; replay prices calls by it."""
        if self._cursor < len(self.steps):
            return datetime.fromisoformat(self.steps[self._cursor].started_at)
        return datetime.now(UTC)  # past the end: the request will fail as exhausted

    def next_step(self) -> tuple[int, Step]:
        if self._cursor >= len(self.steps):
            raise CassetteExhausted(
                f"{self.path}: request {self._cursor + 1} but only {len(self.steps)} recorded"
            )
        n = self._cursor
        self._cursor += 1
        return n, self.steps[n]

    def assert_complete(self) -> None:
        unused = len(self.steps) - self._cursor
        if unused:
            raise CassetteMismatch(
                f"{self.path}: {unused} recorded step(s) never requested "
                f"(replayed {self._cursor} of {len(self.steps)})"
            )


class RecordingTransport(httpx.AsyncBaseTransport):
    """Passes requests to the real transport and records successful responses."""

    def __init__(
        self,
        inner: httpx.AsyncBaseTransport,
        cassette: Cassette,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._inner = inner
        self._cassette = cassette
        self._now = now

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        started = self._now()
        response = await self._inner.handle_async_request(request)
        content = await response.aread()  # decoded: gzip and friends are undone here
        if response.status_code == 200:
            try:
                body = json.loads(content)
            except ValueError:
                body = None
            if body is not None:
                self._cassette.record(json.loads(request.content), 200, body, started)
        # The body is already decoded, so the headers that describe its wire encoding
        # must go, or httpx would try to decode it a second time.
        headers = [
            (k, v) for k, v in response.headers.items() if k.lower() not in _ENCODING_HEADERS
        ]
        return httpx.Response(
            response.status_code, headers=headers, content=content, request=request
        )

    async def aclose(self) -> None:
        await self._inner.aclose()


class ReplayTransport(httpx.AsyncBaseTransport):
    """Serves recorded responses in order. Never touches the network."""

    def __init__(self, cassette: Cassette, drift: Drift = "fail") -> None:
        self._cassette = cassette
        self._drift = drift

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        n, step = self._cassette.next_step()
        live = normalise(json.loads(request.content))
        # Both sides go through today's rules, so changing a rule doesn't break old
        # cassettes (the rules are idempotent on already-normalised text).
        recorded = normalise(step.request)
        diff = first_difference(recorded, live)
        if diff is not None:
            msg = (
                f"{self._cassette.path}: request {n + 1} differs from the recording at {diff[0]}\n"
                f"  recorded: {diff[1]}\n  live:     {diff[2]}"
            )
            if self._drift == "fail":
                raise CassetteMismatch(msg)
            log.warning("cassette drift (serving the recorded step anyway): %s", msg)
        return httpx.Response(step.status, content=json.dumps(step.body).encode(), request=request)


def recording_model(
    config: ProviderConfig,
    prices: PriceTable,
    path: Path,
    *,
    overwrite: bool = False,
    **kw: Any,
) -> tuple[OpenAICompatibleModel, Cassette]:
    """A real adapter whose successful responses are written to `path`."""
    cassette = Cassette.new(path, config.name, config.model, overwrite=overwrite)
    inner = kw.pop("transport", None) or httpx.AsyncHTTPTransport()
    now = kw.setdefault("now", lambda: datetime.now(UTC))
    model = OpenAICompatibleModel(
        config, prices, transport=RecordingTransport(inner, cassette, now), **kw
    )
    return model, cassette


def replay_model(
    config: ProviderConfig,
    prices: PriceTable,
    path: Path,
    *,
    drift: Drift = "fail",
    **kw: Any,
) -> tuple[OpenAICompatibleModel, Cassette]:
    """An adapter that replays `path`; needs no key and opens no connection.

    Retry waits are skipped. Calls are priced at the time each step was recorded, so
    replayed cost matches the recording and a USD cap stops at the same point.
    """
    cassette = Cassette.load(path)
    if (cassette.provider, cassette.model) != (config.name, config.model):
        raise CassetteMismatch(
            f"{path}: recorded with {cassette.provider}/{cassette.model}, "
            f"replaying as {config.name}/{config.model}"
        )
    model = OpenAICompatibleModel(
        config,
        prices,
        transport=ReplayTransport(cassette, drift),
        require_key=False,
        **{"sleep": _no_sleep, "now": cassette.next_started_at, **kw},
    )
    return model, cassette


async def _no_sleep(_s: float) -> None:
    return None
