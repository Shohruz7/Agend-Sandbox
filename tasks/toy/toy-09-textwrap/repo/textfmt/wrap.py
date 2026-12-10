"""Word wrapping and padding for fixed-width text output."""

from __future__ import annotations


def _width(s: str) -> int:
    return len(s.encode("utf-8"))


def wrap(text: str, width: int) -> list[str]:
    """Greedy word wrap; a word longer than `width` gets a line of its own."""
    if width < 1:
        raise ValueError("width must be at least 1")
    lines: list[str] = []
    current = ""
    for word in text.split():
        candidate = word if not current else f"{current} {word}"
        if _width(candidate) <= width:
            current = candidate
        else:
            if current:
                lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines


def pad(s: str, width: int) -> str:
    """Left-align `s` in a field of `width` characters."""
    return s + " " * max(0, width - _width(s))
