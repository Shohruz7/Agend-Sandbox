"""Versioned prompts: `prompts/<name>.md` starts with `version: <v>` and a `---` line.

`prompts/VERSIONS.toml` pins each version to the sha256 of its body. Loading a prompt whose
body no longer matches its version's hash is an error, so a prompt can't change without a
new version string (AGENTS.md: prompts are versioned).
"""

from __future__ import annotations

import hashlib
import tomllib
from dataclasses import dataclass
from pathlib import Path

PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"


class PromptVersionError(RuntimeError):
    pass


@dataclass(frozen=True)
class Prompt:
    name: str
    version: str
    text: str


def load_prompt(name: str, directory: Path = PROMPTS_DIR) -> Prompt:
    raw = (directory / f"{name}.md").read_text(encoding="utf-8")
    head, sep, body = raw.partition("\n---\n")
    if not sep or not head.startswith("version: "):
        raise PromptVersionError(f"{name}.md must start with 'version: <v>' and a '---' line")
    version = head.removeprefix("version: ").strip()
    pinned = tomllib.loads((directory / "VERSIONS.toml").read_text()).get(name, {})
    digest = hashlib.sha256(body.encode()).hexdigest()
    if version not in pinned:
        raise PromptVersionError(f"{name}: version {version!r} is not in VERSIONS.toml")
    if pinned[version] != digest:
        raise PromptVersionError(
            f"{name}: the text of {version!r} changed; give it a new version and pin its "
            f"sha256 ({digest}) in VERSIONS.toml"
        )
    return Prompt(name, version, body.strip())
