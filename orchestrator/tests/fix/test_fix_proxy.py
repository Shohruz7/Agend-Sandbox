import asyncio

import pytest

from agentsandbox.fix import proxy


@pytest.mark.parametrize(
    "request_line",
    [
        "CONNECT example.com:443 HTTP/1.1",
        "CONNECT pypi.org:22 HTTP/1.1",
        "CONNECT pypi.org.evil.test:443 HTTP/1.1",
        "CONNECT 169.254.169.254:443 HTTP/1.1",
        "GET http://pypi.org/simple/ HTTP/1.1",
        "nonsense",
        "CONNECT " + "a" * 100_000,
    ],
)
def test_only_pypi_over_connect(request_line: str, monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_dial(*a: object) -> None:
        raise AssertionError("the proxy dialled out")

    async def go() -> bytes:
        server = await asyncio.start_server(proxy.handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        r, w = await asyncio.open_connection("127.0.0.1", port)
        monkeypatch.setattr(asyncio, "open_connection", no_dial)
        w.write(request_line.encode() + b"\r\n\r\n")
        try:
            return await r.read()
        except ConnectionResetError:
            return b""
        finally:
            w.close()
            server.close()

    assert b"200" not in asyncio.run(go())
