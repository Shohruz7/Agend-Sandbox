"""Model layer (SPEC §6.7, ADR 0008): one protocol, a price table, adapters, a fake model."""

from agentsandbox.models.base import Model
from agentsandbox.models.errors import (
    MissingApiKey,
    ModelAuthError,
    ModelBalanceError,
    ModelError,
    ModelRequestError,
    ModelResponseError,
    ModelUnavailableError,
    PriceTableError,
    UnknownModelPrice,
)
from agentsandbox.models.prices import PriceTable
from agentsandbox.models.types import (
    AssistantMessage,
    Attempt,
    Message,
    Params,
    Response,
    StopReason,
    SystemMessage,
    ToolCall,
    ToolResultMessage,
    ToolSpec,
    Usage,
    UserMessage,
)

__all__ = [
    "AssistantMessage",
    "Attempt",
    "Message",
    "MissingApiKey",
    "Model",
    "ModelAuthError",
    "ModelBalanceError",
    "ModelError",
    "ModelRequestError",
    "ModelResponseError",
    "ModelUnavailableError",
    "Params",
    "PriceTable",
    "PriceTableError",
    "Response",
    "StopReason",
    "SystemMessage",
    "ToolCall",
    "ToolResultMessage",
    "ToolSpec",
    "UnknownModelPrice",
    "Usage",
    "UserMessage",
]
