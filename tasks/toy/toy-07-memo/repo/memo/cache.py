"""A small memoisation decorator."""

from __future__ import annotations

import functools
from collections.abc import Callable
from typing import Any


def memoize(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Cache results by arguments. Arguments must be hashable."""
    cache: dict[Any, Any] = {}

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        key = args
        if key not in cache:
            cache[key] = fn(*args, **kwargs)
        return cache[key]

    wrapper.cache_clear = cache.clear  # type: ignore[attr-defined]
    wrapper.cache_size = lambda: len(cache)  # type: ignore[attr-defined]
    return wrapper
