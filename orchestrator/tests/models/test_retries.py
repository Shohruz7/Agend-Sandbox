from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
from conftest import Recorder, Sleeps, completion, make_model, ok

from agentsandbox.models import (
    ModelAuthError,
    ModelBalanceError,
    ModelRequestError,
    ModelResponseError,
    ModelUnavailableError,
    Params,
    UserMessage,
)

MSG = [UserMessage("hi")]


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def err(
    status: int, message: str = "busy", headers: dict[str, str] | None = None
) -> httpx.Response:
    return httpx.Response(status, json={"error": {"message": message}}, headers=headers or {})


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
def test_retryable_status_then_success(status: int) -> None:
    sleeps = Sleeps()
    rec = Recorder([err(status), err(status), ok(completion(content="finally"))])
    r = run(make_model(rec, sleeps=sleeps).complete(MSG, [], Params()))
    assert r.message.text == "finally"
    assert [a.status for a in r.attempts] == [status, status, 200]
    # Full jitter: attempt n waits uniform(0, min(60, 2**(n-1))).
    assert len(sleeps.waits) == 2
    assert 0 <= sleeps.waits[0] <= 1 and 0 <= sleeps.waits[1] <= 2
    assert [a.wait_s for a in r.attempts] == [*sleeps.waits, 0.0]
    # Every attempt sent the same body.
    assert len({req.content for req in rec.requests}) == 1


def test_backoff_ceiling_doubles_up_to_the_cap() -> None:
    sleeps = Sleeps()
    rec = Recorder([err(503)] * 7 + [ok(completion())])
    run(make_model(rec, sleeps=sleeps, max_attempts=8, max_wait_s=4).complete(MSG, [], Params()))
    ceilings = [1, 2, 4, 4, 4, 4, 4]
    assert all(0 <= w <= c for w, c in zip(sleeps.waits, ceilings, strict=True))


def test_retry_after_is_honoured_and_capped() -> None:
    sleeps = Sleeps()
    rec = Recorder(
        [
            err(429, headers={"retry-after": "7"}),
            err(429, headers={"retry-after": "600"}),
            err(429, headers={"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"}),
            ok(completion()),
        ]
    )
    run(make_model(rec, sleeps=sleeps).complete(MSG, [], Params()))
    assert sleeps.waits[:2] == [7.0, 60.0]
    assert 0 <= sleeps.waits[2] <= 4  # an HTTP date falls back to our own backoff


def test_retries_run_out() -> None:
    sleeps = Sleeps()
    rec = Recorder([err(500, "boom")] * 5)
    with pytest.raises(
        ModelUnavailableError, match="5 attempts failed; last: HTTP 500: boom"
    ) as ei:
        run(make_model(rec, sleeps=sleeps).complete(MSG, [], Params()))
    assert len(ei.value.attempts) == 5 and len(rec.requests) == 5
    assert len(sleeps.waits) == 4
    assert ei.value.attempts[-1].wait_s == 0.0


def test_transport_error_is_retried() -> None:
    rec = Recorder([httpx.ConnectError("refused"), ok(completion(content="up"))])
    r = run(make_model(rec).complete(MSG, [], Params()))
    assert r.message.text == "up"
    assert r.attempts[0].status is None and "ConnectError" in (r.attempts[0].error or "")


def test_the_per_attempt_deadline_is_overall_and_retried() -> None:
    calls = 0

    async def slow(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        await asyncio.sleep(1.0)
        return ok(completion())

    with pytest.raises(ModelUnavailableError, match=r"no response within 0.05s") as ei:
        run(
            make_model(httpx.MockTransport(slow), attempt_deadline_s=0.05, max_attempts=3).complete(
                MSG, [], Params()
            )
        )
    assert calls == 3 and len(ei.value.attempts) == 3


def test_a_200_without_an_answer_is_retried_and_its_tokens_counted() -> None:
    rec = Recorder(
        [
            ok(completion(finish="insufficient_system_resource", hit=0, miss=1000, out=50)),
            ok(completion(content="ok", hit=0, miss=1000, out=10)),
        ]
    )
    r = run(make_model(rec).complete(MSG, [], Params()))
    assert r.message.text == "ok"
    wasted, answered = r.attempts
    assert wasted.error == "finish_reason insufficient_system_resource"
    assert wasted.usage is not None and wasted.cost_usd > 0
    # cost_usd is everything the call spent; usage is the answering attempt's.
    assert r.cost_usd == pytest.approx(wasted.cost_usd + answered.cost_usd)
    assert r.usage == answered.usage


@pytest.mark.parametrize("status", [501, 505])
def test_other_5xx_fail_at_once(status: int) -> None:
    rec = Recorder([err(status, "bad gateway"), ok(completion())])
    with pytest.raises(ModelUnavailableError, match=f"HTTP {status} \\(not retried\\)") as ei:
        run(make_model(rec).complete(MSG, [], Params()))
    assert len(rec.requests) == 1 and len(ei.value.attempts) == 1


def test_aborted_is_retried_and_its_tokens_counted() -> None:
    rec = Recorder([ok(completion(finish="aborted", hit=0, miss=1000, out=50)), ok(completion())])
    r = run(make_model(rec).complete(MSG, [], Params()))
    assert r.message.text == "ok" and len(rec.requests) == 2
    wasted, _ = r.attempts
    assert wasted.error == "finish_reason aborted" and wasted.cost_usd > 0


def test_aborted_every_time_runs_out_of_attempts() -> None:
    rec = Recorder([ok(completion(finish="aborted"))] * 5)
    with pytest.raises(
        ModelUnavailableError, match="5 attempts failed; last: finish_reason aborted"
    ):
        run(make_model(rec).complete(MSG, [], Params()))


def test_every_error_carries_the_attempts_made() -> None:
    rec = Recorder([err(429), err(429), err(400, "bad")])
    with pytest.raises(ModelRequestError) as ei:
        run(make_model(rec).complete(MSG, [], Params()))
    assert [a.status for a in ei.value.attempts] == [429, 429, 400]


def test_a_body_that_cant_be_decoded_is_a_typed_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        # A stream, so decoding happens when the client reads it, as on the wire.
        return httpx.Response(
            200, headers={"content-encoding": "gzip"}, stream=httpx.ByteStream(b"not gzip")
        )

    with pytest.raises(ModelResponseError, match="DecodingError") as ei:
        run(make_model(handler).complete(MSG, [], Params()))
    assert len(ei.value.attempts) == 1


def test_the_deadline_is_overall_not_reset_by_keepalive_lines() -> None:
    async def keepalive() -> Any:
        while True:  # DeepSeek-style blank lines, forever
            yield b"\n"
            await asyncio.sleep(0.01)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_Stream(keepalive()))

    with pytest.raises(ModelUnavailableError, match="no response within 0.1s"):
        run(make_model(handler, attempt_deadline_s=0.1, max_attempts=2).complete(MSG, [], Params()))


class _Stream(httpx.AsyncByteStream):
    def __init__(self, gen: Any) -> None:
        self._gen = gen

    async def __aiter__(self) -> Any:
        async for chunk in self._gen:
            yield chunk


@pytest.mark.parametrize(
    ("status", "exc"),
    [
        (400, ModelRequestError),
        (401, ModelAuthError),
        (402, ModelBalanceError),
        (403, ModelRequestError),
        (422, ModelRequestError),
    ],
)
def test_client_errors_raise_after_one_attempt(status: int, exc: type[Exception]) -> None:
    sleeps = Sleeps()
    rec = Recorder([err(status, "nope"), ok(completion())])
    with pytest.raises(exc, match=f"deepseek: HTTP {status}: nope"):
        run(make_model(rec, sleeps=sleeps).complete(MSG, [], Params()))
    assert len(rec.requests) == 1 and sleeps.waits == []


def test_a_non_json_error_body_is_quoted_briefly() -> None:
    rec = Recorder([httpx.Response(400, content=b"<html>" + b"x" * 1000)])
    with pytest.raises(ModelRequestError) as ei:
        run(make_model(rec).complete(MSG, [], Params()))
    assert len(str(ei.value)) < 400


def test_max_attempts_must_be_positive() -> None:
    with pytest.raises(ValueError):
        make_model(Recorder([]), max_attempts=0)
