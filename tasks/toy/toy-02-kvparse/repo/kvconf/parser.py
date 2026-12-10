"""Parse simple `key = value` config text."""

from __future__ import annotations


class ParseError(ValueError):
    pass


def parse_line(line: str) -> tuple[str, str] | None:
    """One line: blank lines and `#` comments give None."""
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    if "=" not in line:
        raise ParseError(f"missing '=' in {line!r}")
    key, value = line.split("=")
    key = key.strip()
    if not key:
        raise ParseError("empty key")
    return key, value.strip()


def parse(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for n, line in enumerate(text.splitlines(), start=1):
        try:
            item = parse_line(line)
        except ParseError as e:
            raise ParseError(f"line {n}: {e}") from None
        if item is not None:
            out[item[0]] = item[1]
    return out
