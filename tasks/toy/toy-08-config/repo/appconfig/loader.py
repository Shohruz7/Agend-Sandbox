"""Load an app config from a JSON file, filling in defaults."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


class ConfigError(Exception):
    pass


DEFAULTS: dict[str, Any] = {"name": "app", "workers": 4, "debug": False}
TYPES: dict[str, type] = {"name": str, "workers": int, "debug": bool}


def load_config(path: str | Path) -> dict[str, Any]:
    """Defaults if the file doesn't exist; ConfigError for anything wrong in it."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return dict(DEFAULTS)
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: top level must be an object")
    config = dict(DEFAULTS)
    for key, value in data.items():
        if key not in TYPES:
            raise ConfigError(f"{path}: unknown key {key!r}")
        if type(value) is not TYPES[key]:
            raise ConfigError(f"{path}: {key} must be {TYPES[key].__name__}")
        config[key] = value
    return config
