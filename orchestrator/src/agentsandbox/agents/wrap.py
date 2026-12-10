"""Wrap untrusted text (issue text, tool output) as tagged data, never as instructions.

A closing tag inside the content is neutralised, so the content can't end its own block
and pose as text from the orchestrator (SPEC §10).
"""

from __future__ import annotations

import re


def _attr(value: str) -> str:
    return value.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")


def wrap(tag: str, content: str, **attrs: str) -> str:
    # Case-insensitive, and tolerant of spaces: `</ISSUE>` and `</ issue>` are caught too.
    closing = re.compile(rf"<\s*/\s*{re.escape(tag)}", re.IGNORECASE)
    safe = closing.sub(lambda m: "<\\/" + m.group(0).split("/", 1)[1].lstrip(), content)
    attr = "".join(f' {k}="{_attr(v)}"' for k, v in attrs.items())
    return f"<{tag}{attr}>\n{safe}\n</{tag}>"


def issue_message(issue: str) -> str:
    return (
        f"{wrap('issue', issue.strip())}\n\n"
        "The repository is checked out at /workspace. Fix the issue, then call submit."
    )


def tool_result(tool: str, content: str) -> str:
    return wrap("tool_result", content, tool=tool)
