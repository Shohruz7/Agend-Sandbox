"""Put a repository into a sandbox's workspace as a git repo, and read the patch back.

Shared by the coder (the agent's sandbox) and the grader (a fresh sandbox per grade).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from agentsandbox.client import AsyncSandboxdClient, ExecResult

# Every exec in a toy workspace gets this environment (on top of sandboxd's PATH,
# HOME=/tmp and LANG). Nothing from the orchestrator's own environment is passed.
WORKSPACE_ENV: Mapping[str, str] = {
    "PYTHONDONTWRITEBYTECODE": "1",
    # Fixed hash seed: a command that prints a set or dict-of-sets gives the same output
    # every run, so recorded model requests replay (ADR 0008 cassettes).
    "PYTHONHASHSEED": "0",
    "PYTEST_ADDOPTS": "-p no:cacheprovider",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_AUTHOR_NAME": "agent",
    "GIT_AUTHOR_EMAIL": "agent@sandbox.invalid",
    "GIT_COMMITTER_NAME": "agent",
    "GIT_COMMITTER_EMAIL": "agent@sandbox.invalid",
}
MAX_PATCH_BYTES = 1024 * 1024
_EXCLUDE = "__pycache__/\n*.pyc\n.pytest_cache/\n"
_SETUP = (
    "set -e; git init -q; printf '%s' \"$1\" > .git/info/exclude; git add -A; "
    "git commit -qm base; git rev-parse HEAD"
)


# Stages the working tree into a throwaway index and object directory, so reading the
# diff changes nothing the agent can see (its index, its `.git/objects`) and works even
# if the agent left a stale `index.lock`. The repo's objects stay readable as alternates.
# `cp -p` keeps the index's mtime: git's "racily clean" check compares file mtimes with
# it, and a fresh mtime would hide a same-size edit made in the second of the commit.
STAGE_ASIDE = (
    'set -e; t=$(mktemp -d); trap \'rm -rf "$t"\' EXIT; mkdir "$t/objects"; '
    '[ ! -f .git/index ] || cp -p .git/index "$t/index"; '
    'export GIT_INDEX_FILE="$t/index" GIT_OBJECT_DIRECTORY="$t/objects" '
    'GIT_ALTERNATE_OBJECT_DIRECTORIES="$PWD/.git/objects"; git add -A; '
)


class WorkspaceError(RuntimeError):
    """Setting up the workspace or reading the patch failed (an infrastructure problem)."""


@dataclass(frozen=True)
class Patch:
    text: str
    truncated: bool  # longer than MAX_PATCH_BYTES: unusable, and recorded as such

    @property
    def empty(self) -> bool:
        return not self.text.strip()


async def setup_repo(
    client: AsyncSandboxdClient, sandbox_id: str, files: Mapping[str, bytes]
) -> str:
    """Write `files` into /workspace and commit them; returns the base commit sha."""
    for path, data in files.items():
        await client.write_file(sandbox_id, path, data)
    r = await client.exec(
        sandbox_id, ["sh", "-c", _SETUP, "sh", _EXCLUDE], env=WORKSPACE_ENV, timeout_s=60
    )
    if not r.ok:
        raise WorkspaceError(f"git setup failed (exit {r.exit_code}): {r.stderr.strip()[:500]}")
    return r.stdout.strip()


# Without `.git`: upstream history is not for the agent. `-f` commits ignored build products
# (compiled extensions) too, so they never look like the agent's changes. Those also get
# `skip-worktree`: rebuilt ones stay out of the patch, which `git add -A` reads.
_COPY = (
    "set -e; { tar -cf - -C \"$2\" --exclude=.git --exclude=__pycache__ --exclude='*.pyc' . "
    "|| : > /tmp/copy-failed; } | tar -xf - -C .; test ! -e /tmp/copy-failed; "
    "git init -q; printf '%s' \"$1\" > .git/info/exclude; git add -A -f; git commit -qm base; "
    'git ls-files -z | sort -z > /tmp/all; sort -z "$3" | comm -z -23 /tmp/all - '
    "| git update-index -z --skip-worktree --stdin; git rev-parse HEAD"
)


async def copy_repo(
    client: AsyncSandboxdClient, sandbox_id: str, repo_dir: str, tracked: str
) -> str:
    """Copy the image's repo into /workspace and commit it; returns the base commit sha.
    `tracked`: the image's NUL-separated list of the files upstream tracks."""
    cmd = ["sh", "-c", _COPY, "sh", _EXCLUDE, repo_dir, tracked]
    r = await client.exec(sandbox_id, cmd, env=WORKSPACE_ENV, timeout_s=300)
    if not r.ok:
        raise WorkspaceError(f"copying the repo failed (exit {r.exit_code}): {r.stderr[:500]}")
    return r.stdout.strip()


async def apply_patch(client: AsyncSandboxdClient, sandbox_id: str, patch: str) -> ExecResult:
    return await client.exec(
        sandbox_id,
        ["git", "apply", "--recount", "--whitespace=nowarn", "-"],
        stdin=patch,
        env=WORKSPACE_ENV,
        timeout_s=60,
    )


async def capture_patch(client: AsyncSandboxdClient, sandbox_id: str, base: str) -> Patch:
    """Everything changed since the base commit, new files included (even if the agent
    committed in between)."""
    r = await client.exec(
        sandbox_id,
        [
            "sh",
            "-c",
            STAGE_ASIDE + 'git diff --cached --binary --no-color --no-ext-diff "$1"',
            "sh",
            base,
        ],
        env=WORKSPACE_ENV,
        timeout_s=60,
        max_output_bytes=MAX_PATCH_BYTES,
    )
    if not r.ok:
        raise WorkspaceError(f"git diff failed (exit {r.exit_code}): {r.stderr.strip()[:500]}")
    return Patch(r.stdout, r.truncated)
