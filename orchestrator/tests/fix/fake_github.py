"""A fake GitHub for tests: the issue and git data endpoints, over loopback HTTP or in process."""

from __future__ import annotations

import base64
import hashlib
import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import httpx

NOT_FOUND = (404, {"message": "Not Found"})


def _sha(value: Any) -> str:
    return hashlib.sha1(
        json.dumps(value, sort_keys=True).encode(), usedforsecurity=False
    ).hexdigest()


class FakeGitHub:
    def __init__(self, base_commit: str = "c" * 40) -> None:
        self.issues: dict[str, dict[str, Any]] = {}  # "/repos/o/r/issues/1" -> JSON
        self.requests: list[tuple[str, str, str]] = []  # (method, path, Authorization)
        self.bodies: list[str] = []
        self.url = ""
        self.workflows: dict[str, str] = {}  # name -> text, on the default branch
        self.blobs: dict[str, bytes] = {}
        self.trees: dict[str, Any] = {"t0": {}}
        self.commits: dict[str, Any] = {base_commit: {"tree": "t0"}}
        self.refs: dict[str, str] = {}
        self.pulls: list[dict[str, Any]] = []

    def handle(self, method: str, url: str, body: str, auth: str) -> tuple[int, Any]:
        u = urlsplit(url)
        path = unquote(u.path)
        self.requests.append((method, path, auth))
        self.bodies.append(body)
        if method == "GET" and path in self.issues:
            return 200, self.issues[path]
        parts = path.split("/")
        if len(parts) < 4 or parts[1] != "repos":
            return NOT_FOUND
        owner, rest = parts[2], "/".join(parts[4:])
        data = json.loads(body) if body else {}
        if method == "GET":
            return self._get(owner, rest, parse_qs(u.query))
        if method == "POST":
            return self._post(owner, rest, data)
        return 405, {"message": "this fake allows no update or delete"}

    def _get(self, owner: str, rest: str, query: dict[str, list[str]]) -> tuple[int, Any]:
        if rest == "":
            return 200, {"default_branch": "main"}
        if rest == "pulls":
            head = query["head"][0]
            return 200, [p for p in self.pulls if f"{owner}:{p['head']}" == head]
        if rest.startswith("git/ref/heads/"):
            ref = "refs/heads/" + rest.removeprefix("git/ref/heads/")
            if ref in self.refs:
                return 200, {"object": {"sha": self.refs[ref]}}
        if rest.startswith("git/commits/") and (c := self.commits.get(rest.split("/")[-1])):
            return 200, {"tree": {"sha": c["tree"]}}
        if rest == "contents/.github/workflows" and self.workflows:
            return 200, [{"name": n} for n in self.workflows]
        if rest.startswith("contents/.github/workflows/"):
            text = self.workflows.get(rest.split("/")[-1])
            if text is not None:
                content = base64.b64encode(text.encode()).decode()
                return 200, {"type": "file", "encoding": "base64", "content": content}
        return NOT_FOUND

    def _post(self, owner: str, rest: str, data: dict[str, Any]) -> tuple[int, Any]:
        if rest == "git/blobs":
            raw = base64.b64decode(data["content"])
            sha = hashlib.sha1(b"blob %d\0" % len(raw) + raw, usedforsecurity=False).hexdigest()
            self.blobs[sha] = raw
            return 201, {"sha": sha}
        if rest == "git/trees":
            tree = dict(self.trees[data["base_tree"]])
            for e in data["tree"]:
                if e["sha"] is None:
                    tree.pop(e["path"], None)
                else:
                    assert e["sha"] in self.blobs
                    tree[e["path"]] = (e["mode"], e["sha"])
            sha = _sha(tree)
            self.trees[sha] = tree
            return 201, {"sha": sha}
        if rest == "git/commits":
            sha = _sha(data)
            self.commits[sha] = data
            return 201, {"sha": sha}
        if rest == "git/refs":
            if data["ref"] in self.refs:
                return 422, {"message": "Reference already exists"}
            self.refs[data["ref"]] = data["sha"]
            return 201, {}
        if rest == "pulls":
            if any(p["head"] == data["head"] for p in self.pulls):
                return 422, {"message": "A pull request already exists"}
            url = f"https://github.com/{owner}/demo/pull/{len(self.pulls) + 1}"
            self.pulls.append({**data, "html_url": url})
            return 201, self.pulls[-1]
        return NOT_FOUND

    def transport(self) -> httpx.MockTransport:
        def send(request: httpx.Request) -> httpx.Response:
            status, out = self.handle(
                request.method,
                str(request.url),
                request.content.decode(),
                request.headers.get("authorization", ""),
            )
            return httpx.Response(status, json=out)

        return httpx.MockTransport(send)


@contextmanager
def fake_github() -> Iterator[FakeGitHub]:
    state = FakeGitHub()

    class Handler(BaseHTTPRequestHandler):
        def _serve(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
            auth = self.headers.get("Authorization", "")
            status, out = state.handle(self.command, self.path, body, auth)
            data = json.dumps(out).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = _serve

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state.url = f"http://127.0.0.1:{server.server_port}"
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
