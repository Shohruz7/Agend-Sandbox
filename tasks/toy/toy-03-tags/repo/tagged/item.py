"""Items with tags."""

from __future__ import annotations


class Item:
    def __init__(self, name: str, tags: list[str] = []) -> None:
        self.name = name
        self.tags = tags

    def add_tag(self, tag: str) -> None:
        tag = tag.strip().lower()
        if not tag:
            raise ValueError("empty tag")
        if tag not in self.tags:
            self.tags.append(tag)

    def has_tag(self, tag: str) -> bool:
        return tag.strip().lower() in self.tags

    def __repr__(self) -> str:
        return f"Item({self.name!r}, tags={self.tags!r})"
