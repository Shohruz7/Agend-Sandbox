import os
import subprocess
from pathlib import Path

import pytest

from agentsandbox.fix import FixError
from agentsandbox.fix.repo import clone, load

CONFIG = 'python = "3.12"\ninstall = "pip install -e ."\ntest = "python -m pytest"\n'


def make_repo(path: Path, files: dict[str, str], links: dict[str, str] | None = None) -> Path:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    for name, text in files.items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(text)
    for name, target in (links or {}).items():
        (path / name).symlink_to(target)
    for cmd in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "base"]):
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *cmd],
            cwd=path, env=env, check=True,
        )  # fmt: skip
    return path


def test_clone_and_config(tmp_path: Path) -> None:
    origin = make_repo(tmp_path / "o", {".agentsandbox.toml": CONFIG, "a/b.py": "x = 1\n"})
    co = clone(str(origin), tmp_path / "c")
    assert co.tracked == (".agentsandbox.toml", "a/b.py") and co.regular == co.tracked
    assert co.config().python == "3.12" and co.files()["a/b.py"] == b"x = 1\n"
    assert load(co.path, co.commit) == co
    with pytest.raises(FixError, match="not the run's commit"):
        load(co.path, "0" * 40)


def test_links_are_listed_but_never_followed(tmp_path: Path) -> None:
    secret = tmp_path / "secret"
    secret.write_text(CONFIG)
    origin = make_repo(
        tmp_path / "o", {"a.py": ""}, {".agentsandbox.toml": str(secret), "l": str(secret)}
    )
    co = clone(str(origin), tmp_path / "c")
    assert set(co.tracked) == {"a.py", "l", ".agentsandbox.toml"} and co.regular == ("a.py",)
    assert list(co.files()) == ["a.py"]
    with pytest.raises(FixError, match="no .agentsandbox.toml"):
        co.config()


def test_git_takes_no_settings_from_the_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran = tmp_path / "ran"
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    (hooks / "post-checkout").write_text(f"#!/bin/sh\ntouch {ran}\n")
    (hooks / "post-checkout").chmod(0o755)
    config = tmp_path / "gitconfig"
    config.write_text(f"[core]\n\thooksPath = {hooks}\n")
    origin = make_repo(tmp_path / "o", {"a.py": ""})
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    clone(str(origin), tmp_path / "c")
    assert not ran.exists()


def test_a_missing_repo_gives_a_reason(tmp_path: Path) -> None:
    with pytest.raises(FixError, match="git failed"):
        clone(str(tmp_path / "nothing"), tmp_path / "c")


def test_a_repo_that_is_too_big(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    origin = make_repo(tmp_path / "o", {"a.py": "x" * 100, "b.py": ""})
    monkeypatch.setattr("agentsandbox.fix.repo.MAX_BYTES", 10)
    with pytest.raises(FixError, match="too big"):
        clone(str(origin), tmp_path / "c")


@pytest.mark.parametrize("other", ["Dir", "DIR"])
def test_names_that_are_one_file_on_macos_are_refused(tmp_path: Path, other: str) -> None:
    # Made in the index, so the test works on a case-insensitive disk too.
    origin = make_repo(tmp_path / "o", {"dir": "x"})
    blob = subprocess.run(
        ["git", "rev-parse", "HEAD:dir"], cwd=origin, capture_output=True, text=True, check=True
    ).stdout.strip()
    for cmd in (
        ["update-index", "--add", "--cacheinfo", f"100644,{blob},{other}/id_rsa"],
        ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"],
    ):
        subprocess.run(["git", *cmd], cwd=origin, check=True)
    with pytest.raises(FixError, match="differ only in case|git failed|not the plain file"):
        clone(str(origin), tmp_path / "c")


def test_a_file_behind_a_link_is_never_read(tmp_path: Path) -> None:
    origin = make_repo(tmp_path / "o", {"d/secret": "x"})
    co = clone(str(origin), tmp_path / "c")
    outside = tmp_path / "outside"
    (co.path / "d").rename(outside)
    (co.path / "d").symlink_to(outside)
    with pytest.raises(FixError, match="behind a link"):
        load(co.path)
