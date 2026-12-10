"""Tool schemas, and a validator for the small JSON-schema subset they use.

Each schema is what the model sees and what arguments are checked against, so the two
can't drift apart. Supported: object with properties, required, additionalProperties:
false; property types string, integer, boolean, with minimum/maximum and minLength.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

_PATH = "Path relative to /workspace (the repository root)."

SCHEMAS: Mapping[str, tuple[str, dict[str, Any]]] = {
    "read_file": (
        "Read a text file. Returns numbered lines; use start_line/end_line for big files.",
        {
            "type": "object",
            "properties": {
                "path": {"type": "string", "minLength": 1, "description": _PATH},
                "start_line": {"type": "integer", "minimum": 1},
                "end_line": {"type": "integer", "minimum": 1},
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    ),
    "write_file": (
        "Create or overwrite a file with the given content (parent directories are created).",
        {
            "type": "object",
            "properties": {
                "path": {"type": "string", "minLength": 1, "description": _PATH},
                "content": {"type": "string"},
            },
            "required": ["path", "content"],
            "additionalProperties": False,
        },
    ),
    "apply_patch": (
        "Apply a unified diff (git style, paths prefixed a/ and b/, relative to /workspace).",
        {
            "type": "object",
            "properties": {"patch": {"type": "string", "minLength": 1}},
            "required": ["patch"],
            "additionalProperties": False,
        },
    ),
    "run": (
        "Run a shell command in /workspace (no network). Returns the exit code and output.",
        {
            "type": "object",
            "properties": {
                "command": {"type": "string", "minLength": 1},
                "timeout_s": {"type": "integer", "minimum": 1, "maximum": 600},
            },
            "required": ["command"],
            "additionalProperties": False,
        },
    ),
    "search": (
        "Search file contents with ripgrep. Returns matching lines as path:line:text.",
        {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "minLength": 1, "description": "A regex."},
                "path": {"type": "string", "minLength": 1, "description": _PATH},
                "glob": {"type": "string", "minLength": 1, "description": "e.g. *.py"},
                "fixed_strings": {"type": "boolean", "description": "Match literally."},
            },
            "required": ["pattern"],
            "additionalProperties": False,
        },
    ),
    "list_dir": (
        "List files and directories (directories end with /).",
        {
            "type": "object",
            "properties": {
                "path": {"type": "string", "minLength": 1, "description": _PATH},
                "depth": {"type": "integer", "minimum": 1, "maximum": 3},
            },
            "required": [],
            "additionalProperties": False,
        },
    ),
    "submit": (
        "Finish: your changes in /workspace are submitted as the fix. Call once, at the end.",
        {
            "type": "object",
            "properties": {
                "summary": {"type": "string", "description": "What you changed and why."}
            },
            "required": [],
            "additionalProperties": False,
        },
    ),
}

_TYPES: Mapping[str, tuple[type, ...]] = {"string": (str,), "integer": (int,), "boolean": (bool,)}


def validate(args: Mapping[str, Any], schema: Mapping[str, Any]) -> str | None:
    """None if `args` match `schema`, else a message for the model."""
    props: Mapping[str, Any] = schema.get("properties", {})
    missing = [k for k in schema.get("required", []) if k not in args]
    if missing:
        return f"missing required argument(s): {', '.join(missing)}"
    if schema.get("additionalProperties") is False:
        extra = sorted(set(args) - set(props))
        if extra:
            return f"unknown argument(s): {', '.join(extra)}; allowed: {', '.join(props)}"
    for key, value in args.items():
        spec = props.get(key)
        if spec is None:
            continue
        kind = spec["type"]
        ok = isinstance(value, _TYPES[kind]) and not (kind == "integer" and isinstance(value, bool))
        if not ok:
            return f"argument {key!r} must be {'an' if kind == 'integer' else 'a'} {kind}"
        if kind == "integer":
            if "minimum" in spec and value < spec["minimum"]:
                return f"argument {key!r} must be at least {spec['minimum']}"
            if "maximum" in spec and value > spec["maximum"]:
                return f"argument {key!r} must be at most {spec['maximum']}"
        if kind == "string" and len(value) < spec.get("minLength", 0):
            return f"argument {key!r} must not be empty"
    return None
