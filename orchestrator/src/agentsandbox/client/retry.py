"""When sandboxd is unreachable or full: wait and retry (ADR 0007), opt-in per client.

A client with `retry = RetryPolicy(...)` retries:
- **connection errors** (the request never reached sandboxd: it's down or restarting),
  for any call, until `window_s` has passed since the first failure;
- **errors mid-request** (sent, but no answer) only for calls that are safe to send
  twice: GET, PUT, DELETE, a create carrying its idempotency key, a lease renewal, a
  snapshot. An `exec` cut off mid-request is never resent: it could run twice;
- **`capacity`** on create, without limit (SPEC §6.5: the orchestrator queues).

Backoff is full jitter: a random wait up to 0.5 s, doubling, capped at 5 s. `on_wait`
is told when waiting starts and ends, so the task's active-time budget can leave the
wait out. Without a policy the client fails at once, as before.
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

import httpx

WaitHook = Callable[[bool, str], None]  # (waiting, reason): True when a wait starts


@dataclass
class RetryPolicy:
    window_s: float = 120.0
    base_s: float = 0.5
    cap_s: float = 5.0
    on_wait: WaitHook | None = None
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    clock: Callable[[], float] = time.monotonic
    rng: random.Random = field(default_factory=random.Random)

    def delay(self, attempt: int) -> float:
        return self.rng.uniform(0, min(self.cap_s, self.base_s * 2**attempt))


def never_sent(e: httpx.TransportError) -> bool:
    """The request certainly didn't reach sandboxd (refused, no socket, connect timeout)."""
    return isinstance(e, httpx.ConnectError | httpx.ConnectTimeout)


def resendable(method: str, url: str, headers: Mapping[str, str] | None) -> bool:
    """Safe to send twice: sending it again can't do the work twice."""
    if method in ("GET", "PUT", "DELETE"):
        return True
    if method != "POST":
        return False
    if url == "/v1/sandboxes":
        return any(k.lower() == "idempotency-key" for k in (headers or {}))
    return url.endswith(("/lease", "/snapshot"))


def is_create(method: str, url: str) -> bool:
    return method == "POST" and url == "/v1/sandboxes"


def headers_of(kwargs: Mapping[str, Any]) -> Mapping[str, str] | None:
    h = kwargs.get("headers")
    return h if isinstance(h, Mapping) else None


__all__ = ["RetryPolicy", "WaitHook", "headers_of", "is_create", "never_sent", "resendable"]
