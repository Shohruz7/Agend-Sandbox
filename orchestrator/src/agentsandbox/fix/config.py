"""The repo's `.agentsandbox.toml`. Untrusted: the two commands only ever run in a sandbox."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass

from agentsandbox.fix import FixError

CONFIG_FILE = ".agentsandbox.toml"
# Multi-arch index digests of python:<version>-slim; all Debian trixie (Dockerfile.base).
PYTHONS = {
    "3.10": "sha256:6ff506466f8b1e981719b468cc0023b8ef000b983cdec0eafe119d01f379e31d",
    "3.11": "sha256:460ebf263e489b10d56154d7e3f4380623a3dbbb28c1c71d49a0a9766864801d",
    "3.12": "sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016",
    "3.13": "sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f",
}
_MAX_COMMAND = 2000


@dataclass(frozen=True)
class Config:
    python: str
    install: str
    test: str


def parse_config(data: bytes) -> Config:
    try:
        doc = tomllib.loads(data.decode())
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise FixError(f"{CONFIG_FILE} is not valid TOML: {e}") from e
    want = ("python", "install", "test")
    if unknown := sorted(set(doc) - set(want)):
        raise FixError(f"{CONFIG_FILE} has unknown keys: {', '.join(unknown)[:200]}")
    for key in want:
        v = doc.get(key)
        if not isinstance(v, str) or not v.strip() or len(v) > _MAX_COMMAND or "\0" in v:
            raise FixError(f"{CONFIG_FILE} needs `{key}`: a non-empty string")
    if doc["python"] not in PYTHONS:
        raise FixError(f"{CONFIG_FILE}: python must be one of {', '.join(PYTHONS)}")
    return Config(doc["python"], doc["install"], doc["test"])
