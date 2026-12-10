"""The API key never leaves the request header (ADR 0008, SPEC §10).

Runs the adapter against a local HTTP server, so the real httpx/httpcore stack and
its DEBUG logging are exercised, plus mock transports for the error paths. Then it
searches everything we produce for the key.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import KEY, OFF_PEAK, Recorder, completion, ok

from agentsandbox.models import ModelError, Params, PriceTable, UserMessage
from agentsandbox.models.cassette import recording_model
from agentsandbox.models.openai_compat import DEEPSEEK_FLASH, OpenAICompatibleModel


class _Handler(BaseHTTPRequestHandler):
    replies: list[tuple[int, dict[str, Any]]] = []
    seen_auth: list[str] = []

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        self.rfile.read(int(self.headers["Content-Length"]))
        type(self).seen_auth.append(self.headers.get("Authorization", ""))
        status, body = type(self).replies.pop(0)
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args: Any) -> None:
        pass


@pytest.fixture
def server() -> Iterator[str]:
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.fixture
def debug_logs(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level(logging.DEBUG)
    for name in ("httpx", "httpcore", "agentsandbox"):
        logging.getLogger(name).setLevel(logging.DEBUG)
    return caplog


def everything(*objs: Any) -> str:
    parts = []
    for o in objs:
        parts += [str(o), repr(o)]
        if hasattr(o, "__dict__"):
            parts.append(repr(vars(o)))
        if isinstance(o, BaseException):
            parts += [repr(a) for a in getattr(o, "attempts", ())]
    return "\n".join(parts)


def test_real_http_stack_success_after_retry_leaks_nothing(
    server: str, tmp_path: Path, debug_logs: pytest.LogCaptureFixture
) -> None:
    from dataclasses import replace

    _Handler.seen_auth = []
    _Handler.replies = [
        (429, {"error": {"message": f"slow down, key {KEY}"}}),
        (200, completion(content="ok")),
    ]
    cfg = replace(DEEPSEEK_FLASH, base_url=server)

    async def no_sleep(_s: float) -> None:
        return None

    model, _ = recording_model(
        cfg, PriceTable.load(), tmp_path / "c.json", sleep=no_sleep, now=lambda: OFF_PEAK
    )
    r = asyncio.run(model.complete([UserMessage("hi")], [], Params()))
    # The key really was sent, so its absence below means something.
    assert _Handler.seen_auth == [f"Bearer {KEY}"] * 2
    assert "httpx" in debug_logs.text or "httpcore" in debug_logs.text  # DEBUG logs were captured
    haystack = "\n".join(
        [debug_logs.text, everything(r, model), (tmp_path / "c.json").read_text()]
        + [repr(a) for a in r.attempts]
    )
    assert KEY not in haystack


@pytest.mark.parametrize(
    "replies",
    [
        [httpx.Response(401, json={"error": {"message": f"Authentication Fails, key {KEY}"}})],
        [httpx.Response(402, content=f"no balance for {KEY}".encode())],
        [httpx.Response(500, json={"error": {"message": f"oops {KEY}"}})] * 5,
        [httpx.ConnectError(f"cannot connect, header Bearer {KEY}")] * 5,
    ],
)
def test_error_paths_leak_nothing(replies: list[Any], debug_logs: pytest.LogCaptureFixture) -> None:
    async def no_sleep(_s: float) -> None:
        return None

    model = OpenAICompatibleModel(
        DEEPSEEK_FLASH,
        PriceTable.load(),
        transport=httpx.MockTransport(Recorder(replies)),
        sleep=no_sleep,
        now=lambda: OFF_PEAK,
    )
    with pytest.raises(ModelError) as ei:
        asyncio.run(model.complete([UserMessage("hi")], [], Params()))
    haystack = "\n".join([debug_logs.text, everything(ei.value, model)])
    assert KEY not in haystack
    assert "[redacted]" in haystack  # the provider's echo was scrubbed, not just absent


def test_key_looking_strings_are_scrubbed_too(debug_logs: pytest.LogCaptureFixture) -> None:
    other = "sk-someOtherKey987654321"
    model = OpenAICompatibleModel(
        DEEPSEEK_FLASH,
        PriceTable.load(),
        transport=httpx.MockTransport(
            Recorder([httpx.Response(400, json={"error": {"message": other}})])
        ),
        now=lambda: OFF_PEAK,
    )
    with pytest.raises(ModelError) as ei:
        asyncio.run(model.complete([UserMessage("hi")], [], Params()))
    assert other not in str(ei.value) and "sk-[redacted]" in str(ei.value)


def test_the_model_object_never_holds_the_key() -> None:
    model = OpenAICompatibleModel(
        DEEPSEEK_FLASH,
        PriceTable.load(),
        transport=httpx.MockTransport(Recorder([ok(completion())])),
    )
    asyncio.run(model.complete([UserMessage("hi")], [], Params()))
    assert KEY not in everything(model, model.config)
