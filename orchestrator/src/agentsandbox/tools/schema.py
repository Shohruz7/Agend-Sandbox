"""Tool schemas, and a validator for the small JSON-schema subset they use.

Each schema is what the model sees and what arguments are checked against, so the two
can't drift apart. Supported: object with properties, required, additionalProperties:
false; types string (minLength, enum), integer (minimum/maximum), boolean, array (minItems/
maxItems, items) and nested objects.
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
    # How the planner, tester and reviewer hand in their result (ADR 0006).
    "submit_plan": (
        "Finish: hand in the plan. Call once, at the end.",
        {
            "type": "object",
            "properties": {
                "suspected_files": {
                    "type": "array",
                    "maxItems": 20,
                    "items": {"type": "string", "minLength": 1},
                    "description": "Files that probably need to change, most likely first.",
                },
                "root_cause": {
                    "type": "string",
                    "minLength": 1,
                    "description": "What you think causes the problem, and where.",
                },
                "steps": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 20,
                    "items": {"type": "string", "minLength": 1},
                    "description": "The change, as short steps in order.",
                },
                "test_strategy": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Which behaviour tests should check, edge cases included.",
                },
            },
            "required": ["suspected_files", "root_cause", "steps", "test_strategy"],
            "additionalProperties": False,
        },
    ),
    "submit_tests": (
        "Finish: the new test files you wrote in /workspace are handed in. Call once, at the end.",
        {
            "type": "object",
            "properties": {
                "summary": {"type": "string", "description": "What the new tests check."}
            },
            "required": [],
            "additionalProperties": False,
        },
    ),
    "submit_review": (
        "Finish: hand in the verdict. Call once, at the end.",
        {
            "type": "object",
            "properties": {
                "verdict": {"type": "string", "enum": ["approve", "request_changes"]},
                "reasons": {
                    "type": "array",
                    "maxItems": 10,
                    "items": {
                        "type": "object",
                        "properties": {
                            "file": {"type": "string", "minLength": 1, "description": _PATH},
                            "line": {"type": "integer", "minimum": 1},
                            "reason": {"type": "string", "minLength": 1},
                        },
                        "required": ["file", "reason"],
                        "additionalProperties": False,
                    },
                    "description": "What must change and why. Required for request_changes.",
                },
            },
            "required": ["verdict", "reasons"],
            "additionalProperties": False,
        },
    ),
}

_TYPES: Mapping[str, tuple[type, ...]] = {
    "string": (str,),
    "integer": (int,),
    "boolean": (bool,),
    "array": (list,),
    "object": (dict,),
}


def validate(args: Mapping[str, Any], schema: Mapping[str, Any]) -> str | None:
    """None if `args` match `schema`, else a message for the model."""
    return _object(args, schema, "")


def _object(args: Mapping[str, Any], schema: Mapping[str, Any], where: str) -> str | None:
    props: Mapping[str, Any] = schema.get("properties", {})
    at = f"{where}: " if where else ""
    missing = [k for k in schema.get("required", []) if k not in args]
    if missing:
        return f"{at}missing required argument(s): {', '.join(missing)}"
    if schema.get("additionalProperties") is False:
        extra = sorted(set(args) - set(props))
        if extra:
            return f"{at}unknown argument(s): {', '.join(extra)}; allowed: {', '.join(props)}"
    for key, value in args.items():
        if key in props:
            problem = _value(value, props[key], f"{where}.{key}" if where else key)
            if problem:
                return problem
    return None


def _value(value: Any, spec: Mapping[str, Any], name: str) -> str | None:
    kind = spec["type"]
    match = isinstance(value, _TYPES[kind]) and not (kind == "integer" and isinstance(value, bool))
    if not match:
        return f"argument {name!r} must be {'an' if kind[0] in 'aio' else 'a'} {kind}"
    problem = None
    if kind == "integer":
        if value < spec.get("minimum", value):
            problem = f"must be at least {spec['minimum']}"
        elif value > spec.get("maximum", value):
            problem = f"must be at most {spec['maximum']}"
    elif kind == "string":
        if len(value) < spec.get("minLength", 0):
            problem = "must not be empty"
        elif "enum" in spec and value not in spec["enum"]:
            problem = f"must be one of: {', '.join(spec['enum'])}"
    elif kind == "array":
        if len(value) < spec.get("minItems", 0):
            problem = f"must have at least {spec['minItems']} item(s)"
        elif len(value) > spec.get("maxItems", len(value)):
            problem = f"must have at most {spec['maxItems']} items"
        else:
            checks = (_value(x, spec["items"], f"{name}[{i}]") for i, x in enumerate(value))
            return next((p for p in checks if p), None)
    elif kind == "object":
        return _object(value, spec, name)
    return f"argument {name!r} {problem}" if problem else None
