"""Where an issue comes from. GitHub is the source in use; Jira follows in M12c."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Protocol

from agentsandbox.fix import FixError
from agentsandbox.fix.github import GitHub

_URL = re.compile(
    r"https://github\.com/([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/([A-Za-z0-9._-]{1,100})"
    r"/issues/([1-9][0-9]{0,8})/?"
)
MAX_TEXT = 64 * 1024


@dataclass(frozen=True)
class Issue:
    repo: str  # owner/name
    number: int
    title: str
    body: str
    url: str

    @property
    def text(self) -> str:
        """What the agents see: title and body, no comments."""
        return f"{self.title}\n\n{self.body}".strip()


class IssueSource(Protocol):
    def fetch(self, ref: str) -> Issue: ...


def parse_issue_url(url: str) -> tuple[str, int]:
    m = _URL.fullmatch(url)
    if m is None or m.group(2) in (".", ".."):
        raise FixError("expected an issue URL: https://github.com/<owner>/<repo>/issues/<number>")
    return f"{m.group(1)}/{m.group(2)}", int(m.group(3))


class GitHubSource:
    def __init__(self, github: GitHub) -> None:
        self.github = github

    def fetch(self, ref: str) -> Issue:
        repo, number = parse_issue_url(ref)
        data = self.github.request("GET", f"/repos/{repo}/issues/{number}")
        if "pull_request" in data:
            raise FixError(f"{ref} is a pull request, not an issue")
        if data.get("state") != "open":
            raise FixError(f"{ref} isn't open")
        title, body = str(data.get("title") or ""), str(data.get("body") or "")
        if not title.strip():
            raise FixError(f"{ref} has no title")
        if len(title) + len(body) > MAX_TEXT:
            raise FixError(f"{ref} is longer than {MAX_TEXT} characters")
        return Issue(repo, number, title, body, ref.rstrip("/"))
