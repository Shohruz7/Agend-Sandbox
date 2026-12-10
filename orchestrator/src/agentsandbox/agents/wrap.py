"""Wrap untrusted text (issue text, tool output) as tagged data, never as instructions.

A closing tag inside the content is neutralised, so the content can't end its own block
and pose as text from the orchestrator (SPEC §10).
"""

from __future__ import annotations


def wrap(tag: str, content: str, **attrs: str) -> str:
    safe = content.replace(f"</{tag}", f"<\\/{tag}")
    attr = "".join(f' {k}="{v}"' for k, v in attrs.items())
    return f"<{tag}{attr}>\n{safe}\n</{tag}>"


def issue_message(issue: str) -> str:
    return (
        f"{wrap('issue', issue.strip())}\n\n"
        "The repository is checked out at /workspace. Fix the issue, then call submit."
    )


def tool_result(tool: str, content: str) -> str:
    return wrap("tool_result", content, tool=tool)
