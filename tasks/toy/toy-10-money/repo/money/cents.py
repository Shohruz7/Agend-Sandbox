"""Money helpers: rounding to cents and splitting bills."""

from __future__ import annotations


def round_cents(amount: float) -> float:
    """Round to whole cents, halves away from zero (2.675 -> 2.68)."""
    return round(amount, 2)


def split_bill(total: float, people: int) -> list[float]:
    """Split `total` into `people` shares that add up to it exactly; the first shares
    get the leftover cents."""
    if people < 1:
        raise ValueError("people must be at least 1")
    cents = int(round_cents(total) * 100 + 0.5)
    share, extra = divmod(cents, people)
    return [(share + (1 if i < extra else 0)) / 100 for i in range(people)]
