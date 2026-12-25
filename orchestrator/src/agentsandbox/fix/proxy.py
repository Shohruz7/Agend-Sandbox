"""The build network's only way out (ADR 0015): an HTTPS proxy to PyPI and nothing else.

Runs alone in its own container, from this file's source, so it imports only the stdlib.
"""

import asyncio

ALLOWED = frozenset({"pypi.org:443", "files.pythonhosted.org:443"})
PORT = 3128
_MAX_HEADERS = 50


async def _pump(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
    try:
        while data := await r.read(65536):
            w.write(data)
            await w.drain()
    except OSError:
        pass
    finally:
        w.close()


async def handle(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
    try:
        line = (await r.readline()).decode("latin-1").split()
        for _ in range(_MAX_HEADERS):
            if await r.readline() in (b"\r\n", b""):
                break
        else:
            line = []
        if len(line) < 2 or line[0] != "CONNECT" or line[1] not in ALLOWED:
            print("refused", line[:2], flush=True)
            w.write(b"HTTP/1.1 403 Forbidden\r\n\r\n")
            await w.drain()
            return
        host, port = line[1].split(":")
        up_r, up_w = await asyncio.open_connection(host, int(port))
        w.write(b"HTTP/1.1 200 OK\r\n\r\n")
        await w.drain()
        await asyncio.gather(_pump(r, up_w), _pump(up_r, w))
    except (OSError, ValueError):  # ValueError: a line over the reader's limit
        pass
    finally:
        w.close()


async def main() -> None:
    server = await asyncio.start_server(handle, "0.0.0.0", PORT)  # noqa: S104 (its container)
    print("ready", flush=True)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
