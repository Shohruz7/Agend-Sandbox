"""Split a sequence of items into numbered pages."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Generic, TypeVar

T = TypeVar("T")


@dataclass(frozen=True)
class Page(Generic[T]):
    number: int
    items: list[T]
    total_pages: int

    @property
    def has_next(self) -> bool:
        return self.number < self.total_pages

    @property
    def has_previous(self) -> bool:
        return self.number > 1


def page_count(total: int, per_page: int) -> int:
    """How many pages `total` items fill at `per_page` items per page."""
    if per_page <= 0:
        raise ValueError("per_page must be positive")
    if total < 0:
        raise ValueError("total must not be negative")
    return total // per_page


def paginate(items: Sequence[T], page: int, per_page: int = 10) -> Page[T]:
    """Return page `page` (1-based). An empty sequence has one empty page."""
    pages = page_count(len(items), per_page)
    if page < 1 or page > max(pages, 1):
        raise ValueError(f"page {page} out of range 1..{max(pages, 1)}")
    start = (page - 1) * per_page
    return Page(page, list(items[start : start + per_page]), pages)
