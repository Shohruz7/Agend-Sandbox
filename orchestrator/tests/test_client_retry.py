"""The client's opt-in retry policy: outages and capacity (ADR 0007)."""

from __future__ import annotations

import asyncio
import random
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from test_client import CREATED, SB, err

from agentsandbox.client import AsyncSandboxdClient, Capacity, RetryPolicy, TransportError

EXEC_OK = {
    "exit_code": 0,
    "stdout": "",
    "stderr": "",
    "duration_ms": 1,
    "truncated": False,
    "killed": None,
}


class Fake:
    """A transport whose first `n` requests fail with `fail`, then reply with `ok`."""

    def __init__(self, n: int, fail: Callable[[httpx.Request], httpx.Response], ok: Any) -> None:
        self.n, self.fail, self.ok = n, fail, ok
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if len(self.requests) <= self.n:
            return self.fail(request)
        return self.ok


def refused(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused", request=request)


def cut_off(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadError("connection reset mid-response", request=request)


class Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    async def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.now += s


def policy(clock: Clock, waits: list[tuple[bool, str]], **kw: Any) -> RetryPolicy:
    return RetryPolicy(
        sleep=clock.sleep,
        clock=lambda: clock.now,
        rng=random.Random(0),  # noqa: S311 - backoff jitter, not crypto
        on_wait=lambda w, r: waits.append((w, r)),
        **kw,
    )


def run(fake: Fake, call: Callable[[AsyncSandboxdClient], Any], pol: RetryPolicy | None) -> Any:
    async def go() -> Any:
        async with AsyncSandboxdClient(transport=httpx.MockTransport(fake)) as c:
            c.retry = pol
            return await call(c)

    return asyncio.run(go())


def test_without_a_policy_an_outage_fails_at_once() -> None:
    fake = Fake(1, refused, httpx.Response(200, json=EXEC_OK))
    with pytest.raises(TransportError):
        run(fake, lambda c: c.exec(SB, ["true"]), None)
    assert len(fake.requests) == 1


def test_a_request_that_never_reached_sandboxd_is_retried_even_an_exec() -> None:
    clock, waits = Clock(), []  # type: ignore[var-annotated]
    fake = Fake(3, refused, httpx.Response(200, json=EXEC_OK))
    r = run(fake, lambda c: c.exec(SB, ["true"]), policy(clock, waits))
    assert r.ok and len(fake.requests) == 4 and len(clock.sleeps) == 3
    assert waits == [(True, "sandboxd unreachable"), (False, "sandboxd unreachable")]


def test_an_exec_cut_off_mid_request_is_not_resent() -> None:
    clock, waits = Clock(), []  # type: ignore[var-annotated]
    fake = Fake(1, cut_off, httpx.Response(200, json=EXEC_OK))
    with pytest.raises(TransportError):
        run(fake, lambda c: c.exec(SB, ["true"]), policy(clock, waits))
    assert len(fake.requests) == 1 and waits == []


def test_a_read_cut_off_mid_request_is_resent() -> None:
    clock, waits = Clock(), []  # type: ignore[var-annotated]
    fake = Fake(2, cut_off, httpx.Response(200, content=b"data"))
    assert run(fake, lambda c: c.read_file(SB, "a.py"), policy(clock, waits)) == b"data"
    assert len(fake.requests) == 3


def test_a_create_is_resent_since_it_always_carries_an_idempotency_key() -> None:
    clock, waits = Clock(), []  # type: ignore[var-annotated]
    fake = Fake(3, cut_off, httpx.Response(201, json=CREATED))
    info = run(fake, lambda c: c.create("img"), policy(clock, waits))
    assert info.id == CREATED["id"] and len(fake.requests) == 4
    keys = {r.headers["idempotency-key"] for r in fake.requests}
    assert len(keys) == 1  # the same key every time: sandboxd returns the same sandbox


def test_an_outage_longer_than_the_window_fails() -> None:
    clock, waits = Clock(), []  # type: ignore[var-annotated]
    fake = Fake(10**6, refused, httpx.Response(200, json=EXEC_OK))
    with pytest.raises(TransportError):
        run(fake, lambda c: c.exec(SB, ["true"]), policy(clock, waits, window_s=10.0))
    assert 10.0 <= clock.now < 15.0  # gave up within one backoff after the window
    assert waits[0] == (True, "sandboxd unreachable") and waits[-1][0] is False


def test_capacity_on_create_is_waited_out_without_limit() -> None:
    clock, waits = Clock(), []  # type: ignore[var-annotated]
    fake = Fake(30, lambda r: err(503, "capacity"), httpx.Response(201, json=CREATED))
    pol = policy(clock, waits, window_s=1.0)  # the window is for outages only
    info = run(fake, lambda c: c.create("img", idempotency_key="k"), pol)
    assert info.id == CREATED["id"] and len(fake.requests) == 31 and clock.now > 1.0
    assert waits == [(True, "capacity"), (False, "capacity")]


def test_capacity_elsewhere_is_not_waited_out() -> None:
    """A full snapshot store is also `capacity`, but waiting won't free it."""
    clock, waits = Clock(), []  # type: ignore[var-annotated]
    fake = Fake(1, lambda r: err(503, "capacity"), httpx.Response(200, json={}))
    with pytest.raises(Capacity):
        run(fake, lambda c: c.snapshot(SB), policy(clock, waits))
    assert len(fake.requests) == 1 and waits == []


def test_backoff_is_full_jitter_doubling_to_a_cap() -> None:
    pol = RetryPolicy(rng=random.Random(1))  # noqa: S311
    for attempt in range(12):
        bound = min(5.0, 0.5 * 2**attempt)
        assert all(0 <= pol.delay(attempt) <= bound for _ in range(50))
    assert max(pol.delay(10) for _ in range(200)) > 4.0  # reaches near the cap


def test_a_create_gets_one_outage_window_not_two() -> None:
    """`create` resends once on its own when there's no policy; with one, the policy's
    window is the whole budget (ADR 0007: 120 s, not twice that)."""
    clock, waits = Clock(), []  # type: ignore[var-annotated]
    fake = Fake(10**6, refused, httpx.Response(201, json=CREATED))
    with pytest.raises(TransportError):
        run(fake, lambda c: c.create("img"), policy(clock, waits, window_s=10.0))
    assert 10.0 <= clock.now < 15.0
    assert [w for w, _ in waits] == [True, False]  # one wait, not two


def test_capacity_restarts_the_outage_window() -> None:
    """sandboxd answering `capacity` is up: an outage after a long capacity wait gets a
    full window of its own."""
    clock, waits = Clock(), []  # type: ignore[var-annotated]
    answers = [refused] * 2 + [lambda r: err(503, "capacity")] * 20 + [refused] * 3
    fake = Fake(len(answers), lambda r: answers[len(fake.requests) - 1](r), None)
    fake.ok = httpx.Response(201, json=CREATED)
    pol = policy(clock, waits, window_s=10.0)
    info = run(fake, lambda c: c.create("img", idempotency_key="k"), pol)
    assert info.id == CREATED["id"] and clock.now > 10.0
