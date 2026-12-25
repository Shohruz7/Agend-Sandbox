"""GitHub's REST API over httpx. The one place the token is used (ADR 0015).

Redirects are never followed, so the token can't be carried elsewhere, and errors quote
only GitHub's message, never the request.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

import httpx

from agentsandbox.fix import FixError

API = "https://api.github.com"


class GitHubError(FixError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status  # 0: no answer


class GitHub:
    def __init__(
        self, token: str = "", api: str = API, transport: httpx.BaseTransport | None = None
    ) -> None:
        check_url(api)
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "agentsandbox",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._http = httpx.Client(
            base_url=api, headers=headers, timeout=30, transport=transport, trust_env=False
        )

    def request(self, method: str, path: str, **kw: Any) -> Any:
        try:
            r = self._http.request(method, path, **kw)
        except httpx.HTTPError as e:
            raise GitHubError(0, f"GitHub didn't answer {method} {path}: {type(e).__name__}") from e
        if r.is_success:
            try:
                return r.json()
            except ValueError as e:
                raise GitHubError(r.status_code, f"GitHub's answer to {path} isn't JSON") from e
        why = f"GitHub said {r.status_code} to {method} {path}"
        if r.status_code == 429 or r.headers.get("x-ratelimit-remaining") == "0":
            why += " (rate limit; try again later)"
        elif r.status_code in (401, 403, 404):
            why += " (check the URL, and that the token allows this repo)"
        try:
            why += f": {str(r.json()['message'])[:300]}"
        except (ValueError, KeyError, TypeError):
            pass
        raise GitHubError(r.status_code, why)

    def close(self) -> None:
        self._http.close()


def check_url(url: str) -> None:
    """https, or plain http to this machine only (the fake GitHub of the tests)."""
    u = urlsplit(url)
    if u.scheme != "https" and not (
        u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost")
    ):
        raise FixError(f"refusing a non-https address: {url}")
