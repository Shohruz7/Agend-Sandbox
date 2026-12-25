"""The repo at one commit, on the host. Its content is untrusted: git runs with no config,
no hooks, no submodules and no token, and only files git tracks are read, never through a
link.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from agentsandbox.fix import FixError
from agentsandbox.fix.config import CONFIG_FILE, Config, parse_config

MAX_FILES = 20_000
MAX_BYTES = 200 * 1024 * 1024
_FILE_MODES = ("100644", "100755")
_LINK = "120000"


@dataclass(frozen=True)
class Checkout:
    path: Path
    commit: str
    tracked: tuple[str, ...]  # every file and link; no submodules
    regular: tuple[str, ...]  # the plain files among them

    def files(self) -> dict[str, bytes]:
        return {p: (self.path / p).read_bytes() for p in self.regular}

    def config(self) -> Config:
        if CONFIG_FILE not in self.regular:
            raise FixError(f"the repo has no {CONFIG_FILE} (a plain file at its root)")
        return parse_config((self.path / CONFIG_FILE).read_bytes())


def _git(*args: str, cwd: Path | None = None) -> str:
    # An environment of its own: no user or system config, so no filter, hook or credential
    # helper runs, and no token is in reach.
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
    }
    try:
        r = subprocess.run(  # noqa: S603
            ["git", "-c", "core.hooksPath=/dev/null", *args],  # noqa: S607
            cwd=cwd,
            env=env,
            capture_output=True,
            check=False,
            timeout=600,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise FixError(f"git failed: {type(e).__name__}") from e
    if r.returncode != 0:
        raise FixError(f"git failed: {r.stderr.decode(errors='replace').strip()[-400:]}")
    return r.stdout.decode(errors="surrogateescape")


def clone(url: str, dest: Path) -> Checkout:
    """A shallow clone of the default branch. `url` is https, or a local path in tests."""
    protocol = "https" if url.startswith("https://") else "file"
    if protocol == "file":
        url = Path(url).resolve().as_uri()
    _git(
        *("-c", "protocol.allow=never", "-c", f"protocol.{protocol}.allow=always"),
        *("clone", "-q", "--depth", "1", "--no-tags", "--no-recurse-submodules", "--", url),
        str(dest),
    )
    return load(dest)


def load(path: Path, commit: str | None = None) -> Checkout:
    """An existing clone; `commit`: the one a resumed run recorded."""
    head = _git("rev-parse", "HEAD", cwd=path).strip()
    if commit and head != commit:
        raise FixError(f"the clone is at {head}, not the run's commit {commit}")
    tracked: list[str] = []
    regular: list[str] = []
    size = 0
    for entry in _git("ls-files", "-s", "-z", cwd=path).split("\0"):
        if not entry:
            continue
        meta, name = entry.split("\t", 1)
        mode = meta.split()[0]
        if mode not in (*_FILE_MODES, _LINK):
            continue  # a submodule
        try:
            name.encode()
        except UnicodeEncodeError as e:
            raise FixError("the repo has a file name that isn't UTF-8") from e
        tracked.append(name)
        if mode != _LINK:
            regular.append(name)
            size += (path / name).lstat().st_size
        if len(tracked) > MAX_FILES or size > MAX_BYTES:
            raise FixError(f"the repo is too big ({MAX_FILES} files, {MAX_BYTES >> 20} MB)")
    return Checkout(path, head, tuple(tracked), tuple(regular))
