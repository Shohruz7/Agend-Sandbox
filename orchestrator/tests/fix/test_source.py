import json

import httpx
import pytest

from agentsandbox.fix import FixError
from agentsandbox.fix.github import GitHub, GitHubError
from agentsandbox.fix.source import GitHubSource, Issue, parse_issue_url

URL = "https://github.com/me/demo/issues/7"
ISSUE = {"title": "f is wrong", "body": "It returns 1.", "state": "open"}


def _source(status: int = 200, body: object = ISSUE, seen: list[httpx.Request] | None = None,
            headers: dict[str, str] | None = None) -> GitHubSource:  # fmt: skip
    def handle(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return httpx.Response(status, content=json.dumps(body), headers=headers)

    return GitHubSource(GitHub("sekret", transport=httpx.MockTransport(handle)))


def test_reads_title_and_body() -> None:
    seen: list[httpx.Request] = []
    issue = _source(seen=seen).fetch(URL)
    assert issue == Issue("me/demo", 7, "f is wrong", "It returns 1.", URL)
    assert issue.text == "f is wrong\n\nIt returns 1."
    assert str(seen[0].url) == "https://api.github.com/repos/me/demo/issues/7"
    assert seen[0].headers["authorization"] == "Bearer sekret"


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/me/demo/issues/7",
        "https://github.com.evil.test/me/demo/issues/7",
        "https://github.com/me/demo/pull/7",
        "https://github.com/me/../issues/7",
        "https://github.com/me/demo/issues/0",
        "https://github.com/me/demo/issues/7?x=1",
        "https://user@github.com/me/demo/issues/7",
    ],
)
def test_only_an_issue_url(url: str) -> None:
    with pytest.raises(FixError, match="issue URL"):
        parse_issue_url(url)


@pytest.mark.parametrize(
    ("body", "why"),
    [
        ({**ISSUE, "pull_request": {}}, "is a pull request"),
        ({**ISSUE, "state": "closed"}, "isn't open"),
        ({**ISSUE, "title": " "}, "no title"),
        ({**ISSUE, "body": "x" * 70_000}, "longer than"),
    ],
)
def test_refused_issues(body: object, why: str) -> None:
    with pytest.raises(FixError, match=why):
        _source(body=body).fetch(URL)


@pytest.mark.parametrize(
    ("status", "headers", "why"),
    [
        (401, None, "token"),
        (403, {"x-ratelimit-remaining": "0"}, "rate limit"),
        (404, None, "404"),
        (429, None, "rate limit"),
        (500, None, "500"),
        (302, {"location": "https://evil.test/"}, "302"),
    ],
)
def test_errors_say_why_without_the_token(
    status: int, headers: dict[str, str] | None, why: str
) -> None:
    seen: list[httpx.Request] = []
    with pytest.raises(GitHubError, match=why) as e:
        _source(status, {"message": "no"}, seen, headers).fetch(URL)
    assert "sekret" not in str(e.value) and len(seen) == 1 and e.value.status == status


def test_a_timeout_is_an_error_with_status_zero() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow")

    with pytest.raises(GitHubError) as e:
        GitHubSource(GitHub(transport=httpx.MockTransport(handle))).fetch(URL)
    assert e.value.status == 0


@pytest.mark.parametrize("api", ["http://api.github.com", "ftp://x", "http://127.0.0.1.evil/"])
def test_the_token_is_never_sent_in_the_clear(api: str) -> None:
    with pytest.raises(FixError, match="non-https"):
        GitHub("sekret", api)
