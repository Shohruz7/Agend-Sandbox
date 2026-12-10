"""Typed model errors (ADR 0008).

Messages never contain an API key or request headers: they're built from the
status code, the provider's error body and our own text only.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agentsandbox.models.types import Attempt


class ModelError(Exception):
    """Base class for everything the model layer raises.

    `attempts` holds every HTTP attempt the failed call made (empty if it made none),
    so traces can record retries and spend even when the call fails.
    """

    attempts: tuple[Attempt, ...] = ()


class ModelRequestError(ModelError):
    """The provider rejected the request (400, 422). Retrying won't help."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class ModelAuthError(ModelRequestError):
    """401: the key is wrong or missing on the provider's side."""


class ModelBalanceError(ModelRequestError):
    """402: the provider account is out of balance."""


class ModelUnavailableError(ModelError):
    """Every attempt failed with a retryable error."""

    def __init__(self, message: str, *, attempts: Sequence[Attempt] = ()) -> None:
        super().__init__(message)
        self.attempts = tuple(attempts)


class ModelResponseError(ModelError):
    """A 200 response whose body we can't use."""


class MissingApiKey(ModelError):
    """The environment variable holding the key is unset or empty."""

    def __init__(self, env_var: str) -> None:
        super().__init__(f"environment variable {env_var} is not set; the adapter needs it")
        self.env_var = env_var


class UnknownModelPrice(ModelError):
    """No entry in the price table for this model: cost is never assumed to be $0."""


class PriceTableError(ModelError):
    """The price table file is malformed."""
