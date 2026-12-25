"""The repo at one commit, on the host. Its content is untrusted: git runs with no config,
no hooks, no submodules and no token, and only files git tracks are read, never through a
link.
"""

from __future__ import annotations

import os
import stat
import subprocess
import unicodedata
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
    submodules: tuple[str, ...] = ()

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


def _check_spelling(spelled: dict[str, str], name: str) -> None:
    """Two names that differ only in case or Unicode form are one file on macOS: there a
    link could take a folder's place and point out of the checkout."""
    parts = name.split("/")
    for i in range(1, len(parts) + 1):
        prefix = "/".join(parts[:i])
        key = unicodedata.normalize("NFD", prefix).casefold()
        if spelled.setdefault(key, prefix) != prefix:
            raise FixError(f"the repo has names that differ only in case: {prefix[:200]!r}")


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
    submodules: list[str] = []
    size = 0
    spelled: dict[str, str] = {}  # as macOS would compare names -> as the repo spells them
    root = path.resolve()
    entries: list[tuple[str, str]] = []
    for entry in _git("ls-files", "-s", "-z", cwd=path).split("\0"):
        if entry:
            meta, name = entry.split("\t", 1)
            entries.append((meta.split()[0], name))
    for _, name in entries:  # all of them, before any file is touched
        _check_spelling(spelled, name)
    for mode, name in entries:
        if mode not in (*_FILE_MODES, _LINK):
            submodules.append(name)
            continue
        try:
            name.encode()
        except UnicodeEncodeError as e:
            raise FixError("the repo has a file name that isn't UTF-8") from e
        # Nothing is read through a link: each file's folders are folders of the checkout.
        if (path / name).parent.resolve() != (root / name).parent:
            raise FixError(f"the repo puts {name[:200]!r} behind a link")
        tracked.append(name)
        if mode != _LINK:
            info = (path / name).lstat()
            if not stat.S_ISREG(info.st_mode):
                raise FixError(f"{name[:200]!r} is not the plain file git recorded")
            regular.append(name)
            size += info.st_size
        if len(tracked) > MAX_FILES or size > MAX_BYTES:
            raise FixError(f"the repo is too big ({MAX_FILES} files, {MAX_BYTES >> 20} MB)")
    return Checkout(path, head, tuple(tracked), tuple(regular), tuple(submodules))
