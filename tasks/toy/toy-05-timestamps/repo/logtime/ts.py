"""Parse and format log timestamps like `2024-03-05 09:30`."""

from __future__ import annotations

from datetime import datetime

FORMAT = "%Y-%m-%d %I:%M"


def parse_ts(text: str) -> datetime:
    return datetime.strptime(text.strip(), FORMAT)


def format_ts(when: datetime) -> str:
    return when.strftime(FORMAT)


def minutes_between(a: str, b: str) -> int:
    return int((parse_ts(b) - parse_ts(a)).total_seconds() // 60)
