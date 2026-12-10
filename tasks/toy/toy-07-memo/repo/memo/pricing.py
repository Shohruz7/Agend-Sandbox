"""Prices with optional discounts."""

from __future__ import annotations

from memo.cache import memoize


@memoize
def price(base: float, *, discount: float = 0.0, tax: float = 0.0) -> float:
    if not 0 <= discount < 1:
        raise ValueError("discount must be in [0, 1)")
    return round(base * (1 - discount) * (1 + tax), 2)
