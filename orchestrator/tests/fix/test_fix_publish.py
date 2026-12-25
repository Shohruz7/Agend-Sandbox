from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fake_github import FakeGitHub
from test_fix_report import _result

from agentsandbox.fix import FixError, publish
from agentsandbox.fix.github import GitHub, GitHubError
from agentsandbox.fix.publish import FileChange
from agentsandbox.fix.repo import Checkout
from agentsandbox.fix.source import Issue

ISSUE = Issue("me/demo", 1, "@admin it breaks", "body", "https://github.com/me/demo/issues/1")
CHANGES = [
    FileChange("a.py", "100755", b"x = 2\n"),
    FileChange("old.py", "100644", None),
]


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr("time.sleep", lambda s: None)
    yield


def _publish(fake: FakeGitHub, transport: httpx.BaseTransport | None = None, **kw: Any) -> str:
    github = GitHub("the-token", transport=transport or fake.transport())
    args: dict[str, Any] = {"changes": CHANGES, "r": _result(), **kw}
    return publish.publish(
        github, ISSUE, args["r"], args["changes"], 1_800_000_000, secrets=("the-token",)
    )


def _one_of_each(fake: FakeGitHub) -> None:
    assert len(fake.refs) == 1 and len(fake.pulls) == 1
    pr = fake.pulls[0]
    assert pr["draft"] is True and pr["base"] == "main"
    assert list(fake.refs) == [f"refs/heads/{pr['head']}"]


def test_a_draft_pull_request_on_a_new_branch() -> None:
    fake = FakeGitHub()
    fake.trees["t0"] = {"old.py": ("100644", "x")}
    url = _publish(fake)
    assert url == "https://github.com/me/demo/pull/1"
    _one_of_each(fake)
    pr = fake.pulls[0]
    assert pr["head"] == "agentsandbox/issue-1-fix-1"
    assert pr["title"] == "Fix #1: @\u200badmin it breaks"
    for want in ("#1", "no hidden tests", "[skip ci]", "squash", "tests/test_a.py::test_a"):
        assert want in pr["body"]
    assert "/runs/" not in pr["body"]  # the trace stays on this machine
    tip = fake.commits[fake.refs[f"refs/heads/{pr['head']}"]]
    first = fake.commits[tip["parents"][0]]
    assert first["parents"] == ["c" * 40] and "[skip ci]" not in first["message"]
    assert tip["message"].endswith("[skip ci]")
    assert set(fake.trees[first["tree"]]) == {"a.py"}
    assert fake.trees[first["tree"]]["a.py"][0] == "100755"
    assert set(fake.trees[tip["tree"]]) == {"a.py", "tests/test_a.py"}
    assert {m for m, _, _ in fake.requests} == {"GET", "POST"}
    assert _publish(fake) == url
    _one_of_each(fake)


def _calls() -> int:
    fake = FakeGitHub()
    _publish(fake)
    return len(fake.requests)


class Crash(BaseException):
    pass


def _failing_at(fake: FakeGitHub, n: int, after: bool, error: BaseException) -> httpx.MockTransport:
    """Call `n` fails: before GitHub sees it, or after it has worked."""
    inner, seen = fake.transport(), [0]

    def send(request: httpx.Request) -> httpx.Response:
        seen[0] += 1
        if seen[0] == n and not after:
            raise error
        response = inner.handle_request(request)
        if seen[0] == n:
            raise error
        return response

    return httpx.MockTransport(send)


@pytest.mark.parametrize("after", [False, True])
def test_a_crash_at_any_call_still_gives_one_branch_and_one_pull_request(after: bool) -> None:
    for n in range(1, _calls() + 1):
        fake = FakeGitHub()
        with pytest.raises(Crash):
            _publish(fake, _failing_at(fake, n, after, Crash()))
        _publish(fake)
        _one_of_each(fake)


@pytest.mark.parametrize("after", [False, True])
def test_a_call_that_times_out_is_retried_without_a_second_anything(after: bool) -> None:
    for n in range(1, _calls() + 1):
        fake = FakeGitHub()
        _publish(fake, _failing_at(fake, n, after, httpx.ReadTimeout("slow")))
        _one_of_each(fake)


@pytest.mark.parametrize("status", [401, 403, 404, 422])
def test_a_refusal_from_github_is_not_hammered(status: int) -> None:
    seen: list[str] = []

    def send(request: httpx.Request) -> httpx.Response:
        seen.append(request.method)
        return httpx.Response(status, json={"message": "no"})

    with pytest.raises(GitHubError):
        _publish(FakeGitHub(), httpx.MockTransport(send))
    assert len(seen) == (3 if status == 422 else 1)


@pytest.mark.parametrize(
    "workflow",
    [
        "on: pull_request_target\n",
        "on:\n  pull_request_target:\n    types: [opened]\n",
        "on: [push, create]\n",
        "on:\n  - create\n",
        "on:\n  create:\n",
        '"on": create\n',
        "on:\n  create: {}\n",
        "on:\n  create: ~\n",
        "on: [push,\n  create]\n",
        "on: [push,\ncreate, delete]\n",
        "{on: create}\n",
        "on:\n  ? create\n",
        "\ufeffon: create\n",
        "on:\n- create\n",
        "x: &e create\non: *e\n",
        "on: pull_request_review\n",
        "on:\n  pull_request_review_comment:\n",
    ],
)
def test_no_pull_request_where_skip_ci_is_not_enough(workflow: str) -> None:
    fake = FakeGitHub()
    fake.workflows["ci.yml"] = workflow
    with pytest.raises(FixError, match="unreviewed code"):
        _publish(fake)
    assert fake.refs == {} and fake.pulls == [] and fake.blobs == {}


def test_ordinary_workflows_are_fine() -> None:
    fake = FakeGitHub()
    fake.workflows["ci.yml"] = (
        "name: create\n# not pull_request_target\non:\n  push:\n    branches: ['**', 'v*']\n"
        "  pull_request:\njobs:\n  create:\n    steps:\n      - run: gh release create v1\n"
    )
    _publish(fake)
    _one_of_each(fake)


def test_a_workflow_that_cannot_be_read_refuses() -> None:
    fake = FakeGitHub()
    fake.workflows["ci.yml"] = "on: push\n"
    inner = fake.transport()

    def send(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("ci.yml"):
            return httpx.Response(200, json={"type": "file", "encoding": "none", "content": ""})
        return inner.handle_request(request)

    with pytest.raises(FixError, match="can't be read"):
        _publish(fake, httpx.MockTransport(send))


def test_another_branch_of_the_same_name_is_left_alone() -> None:
    fake = FakeGitHub()
    fake.refs["refs/heads/agentsandbox/issue-1-fix-1"] = "d" * 40
    with pytest.raises(FixError, match="left alone"):
        _publish(fake)
    assert list(fake.refs.values()) == ["d" * 40] and fake.pulls == []


@pytest.mark.parametrize(
    "kw",
    [
        {"changes": [FileChange("a.py", "100644", b"k = 'the-token'")]},
        {"r": _result(patch="+k = 'sk-" + "a" * 32 + "'\n")},
        {"r": _result(test_files={"tests/test_a.py": "T='ghp_" + "a" * 36 + "'"})},
        {"changes": [FileChange(".GitHub/workflows/x.yml", "100644", b"")]},
        {"r": _result(policy_case="best_evidence")},
        {"r": _result(patch="diff --git a/x b/x\nGIT binary patch\n")},
    ],
)
def test_nothing_is_sent_for_a_secret_or_a_forbidden_change(kw: dict[str, Any]) -> None:
    fake = FakeGitHub()
    with pytest.raises(FixError):
        _publish(fake, **kw)
    assert fake.requests == []


def test_workflows_that_cannot_be_listed_refuse() -> None:
    fake = FakeGitHub()
    inner = fake.transport()

    def send(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/workflows"):
            return httpx.Response(200, json={"type": "symlink"})
        return inner.handle_request(request)

    with pytest.raises(FixError, match="isn't a folder"):
        _publish(fake, httpx.MockTransport(send))


@pytest.mark.parametrize("path", ["link", "sub", "sub/new.py"])
def test_links_and_submodules_of_the_base_are_left_alone(path: str) -> None:
    checkout = Checkout(Path("."), "c" * 40, ("a.py", "link"), ("a.py",), ("sub",))
    publish.check_against(checkout, [FileChange("a.py", "100644", b"")])
    with pytest.raises(FixError, match="link or a submodule"):
        publish.check_against(checkout, [FileChange(path, "100644", None)])
