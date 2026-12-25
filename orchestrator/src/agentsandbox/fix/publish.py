"""Open the draft pull request (ADR 0015), through GitHub's API only.

Safe to repeat at any point: blobs, trees and commits are named by their content and have a
fixed author and date, and the branch and the pull request are looked up before they are
created. It never updates, deletes or merges anything.
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from agentsandbox.client import AsyncSandboxdClient
from agentsandbox.fix import FixError, report
from agentsandbox.fix.github import GitHub, GitHubError
from agentsandbox.fix.source import Issue
from agentsandbox.fix.suite import FixSuite
from agentsandbox.workflow.ops import INFRA_ERRORS, AgentWorkspaceError

SKIP_CI = "[skip ci]"
TRIES = 3
_SANDBOX_ERRORS: tuple[type[BaseException], ...] = (*INFRA_ERRORS, AgentWorkspaceError)
_AUTHOR = {"name": "agentsandbox", "email": "agent@sandbox.invalid"}
# Triggers that run a repo's workflows, with its secrets, despite [skip ci].
_UNSKIPPABLE = re.compile(
    r"pull_request_target"
    r"|^\s*(?:-\s+)?[\"']?create[\"']?\s*:?\s*$"
    r"|^[\"']?on[\"']?\s*:.*\bcreate\b",
    re.MULTILINE,
)


@dataclass(frozen=True)
class FileChange:
    path: str
    mode: str
    content: bytes | None  # None: deleted


async def file_changes(socket: str, image: str, run_dir: Path, patch: str) -> list[FileChange]:
    """What the patch does to each file, read back from a sandbox: nothing on the host
    applies it."""
    try:
        async with AsyncSandboxdClient(socket, default_exec_timeout_s=120) as client:
            ops = FixSuite(run_dir).ops(client, image, labels={"role": "publish"})
            ws = await ops.create(from_snapshot=None, key=f"publish-{run_dir.name}-{os.getpid()}")
            try:
                base = await ops.setup(ws, {})
                if error := await ws.apply_patch(patch):
                    raise FixError(f"the patch no longer applies: {error}")
                out: list[FileChange] = []
                for c in await ws.changes(base):
                    if c.status == "D":
                        out.append(FileChange(c.path, "100644", None))
                        continue
                    if not c.regular:
                        raise FixError(f"{c.path!r} is a link or a submodule, not a plain file")
                    data = await ws.read_file(c.path)
                    if _blob_id(data) != c.blob:
                        raise FixError(f"{c.path!r} read back differently than git recorded it")
                    out.append(FileChange(c.path, c.mode, data))
                return out
            finally:
                await ops.destroy(ws.id)
                await ops.close()
    except _SANDBOX_ERRORS as e:
        raise FixError(f"reading the changed files failed: {e}") from e


def _blob_id(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


def branch_name(issue: Issue, run_id: str) -> str:
    return f"agentsandbox/issue-{issue.number}-{run_id}"


def pull_request_text(issue: Issue, r: report.Result) -> tuple[str, str]:
    # A zero-width space: the issue's author can't make us notify anyone.
    title = " ".join(issue.title.split()).replace("@", "@\u200b")[:100]
    body = "\n\n".join(
        [
            f"Proposed fix for #{issue.number}, written by AI agents.",
            report.facts(r),
            report.NO_HIDDEN_TESTS,
            "## Evidence\n\nThe new tests, run before and after the change:",
            report.evidence(r),
            f"**CI has not run.** The last commit says `{SKIP_CI}`, so that no workflow runs this "
            "code before a person has read it. To start CI, push a commit after reviewing. **If "
            f"you squash-merge, remove `{SKIP_CI}` from the message,** or CI is skipped on the "
            "base branch too.",
        ]
    )
    return f"Fix #{issue.number}: {title}", body


def publish(
    github: GitHub,
    issue: Issue,
    r: report.Result,
    changes: Sequence[FileChange],
    started: int,
    secrets: Sequence[str],
) -> str:
    """The pull request's URL: the one opened now, or the one an earlier try opened."""
    if why := report.refusal(r):
        raise FixError(why)
    for c in changes:
        if c.path.casefold().split("/")[0] == ".github":
            raise FixError("the change touches .github/, which could change what CI runs")
    title, body = pull_request_text(issue, r)
    outgoing = [r.patch, *r.test_files.values(), title, body]
    if report.secrets_in("\n".join(outgoing), *secrets) or any(
        s and s.encode() in (c.content or b"") for c in changes for s in secrets
    ):
        raise FixError("something shaped like a secret is in the change; nothing was sent")
    for left in range(TRIES - 1, -1, -1):
        try:
            return _publish(github, issue, r, changes, started, title, body)
        except GitHubError as e:
            # No answer, or a server error: it may have worked. Every try looks first.
            if not left or 0 < e.status < 500 and e.status != 422:
                raise
            time.sleep(1)
    raise AssertionError("unreachable")


def _publish(
    github: GitHub,
    issue: Issue,
    r: report.Result,
    changes: Sequence[FileChange],
    started: int,
    title: str,
    body: str,
) -> str:
    repo = f"/repos/{issue.repo}"
    branch = branch_name(issue, r.run_id)
    owner = issue.repo.split("/")[0]
    head = {"head": f"{owner}:{branch}", "state": "all"}
    if found := github.request("GET", f"{repo}/pulls", params=head):
        return str(found[0]["html_url"])  # open, or closed by a person: never a second one
    default = str(github.request("GET", repo)["default_branch"])
    _check_workflows(github, repo, default)

    tip = _commit(github, repo, r.commit, changes, f"Fix #{issue.number}", started)
    tests = [FileChange(p, "100644", t.encode()) for p, t in sorted(r.test_files.items())]
    tip = _commit(github, repo, tip, tests, f"Add tests for #{issue.number}\n\n{SKIP_CI}", started)

    try:
        ref = github.request("GET", f"{repo}/git/ref/heads/{branch}")
    except GitHubError as e:
        if e.status != 404:
            raise
        github.request("POST", f"{repo}/git/refs", json={"ref": f"refs/heads/{branch}", "sha": tip})
    else:
        if ref["object"]["sha"] != tip:
            raise FixError(f"the branch {branch} exists and is not this run's; it is left alone")
    pr = github.request(
        "POST",
        f"{repo}/pulls",
        json={"title": title, "body": body, "head": branch, "base": default, "draft": True},
    )
    return str(pr["html_url"])


def _commit(
    github: GitHub,
    repo: str,
    parent: str,
    changes: Sequence[FileChange],
    message: str,
    started: int,
) -> str:
    entries: list[dict[str, Any]] = []
    for c in changes:
        sha = None
        if c.content is not None:
            data: Mapping[str, str] = {
                "content": base64.b64encode(c.content).decode(),
                "encoding": "base64",
            }
            sha = github.request("POST", f"{repo}/git/blobs", json=data)["sha"]
        entries.append({"path": c.path, "mode": c.mode, "type": "blob", "sha": sha})
    base_tree = github.request("GET", f"{repo}/git/commits/{parent}")["tree"]["sha"]
    tree = github.request(
        "POST", f"{repo}/git/trees", json={"base_tree": base_tree, "tree": entries}
    )["sha"]
    who = {**_AUTHOR, "date": datetime.fromtimestamp(started, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}
    commit = {
        "message": message,
        "tree": tree,
        "parents": [parent],
        "author": who,
        "committer": who,
    }
    return str(github.request("POST", f"{repo}/git/commits", json=commit)["sha"])


def _check_workflows(github: GitHub, repo: str, ref: str) -> None:
    """Refuse a repo where a new branch or pull request runs code `[skip ci]` can't stop."""
    try:
        listing = github.request("GET", f"{repo}/contents/.github/workflows", params={"ref": ref})
    except GitHubError as e:
        if e.status == 404:
            return
        raise
    for entry in listing:
        name = str(entry["name"])
        if not name.endswith((".yml", ".yaml")):
            continue
        data = github.request(
            "GET", f"{repo}/contents/.github/workflows/{quote(name)}", params={"ref": ref}
        )
        # A link, or a file too big to be sent, can't be checked.
        if data.get("type") != "file" or data.get("encoding") != "base64":
            raise FixError(f"the workflow {name!r} can't be read, so it can't be checked")
        text = base64.b64decode(data["content"]).decode(errors="replace")
        if _UNSKIPPABLE.search(re.sub(r"(?m)(^|\s)#.*$", "", text)):
            raise FixError(
                f"the workflow {name!r} runs on `pull_request_target` or `create`, which "
                f"{SKIP_CI} doesn't stop: pushing would run unreviewed code with its secrets"
            )
