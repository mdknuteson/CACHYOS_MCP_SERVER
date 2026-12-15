"""Typed failures. Tools raise these; the transport maps them to JSON-RPC."""
from __future__ import annotations


class AiosError(Exception):
    code = -32603

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint


class ValidationError(AiosError):
    """Caller supplied bad arguments."""
    code = -32602


class NotFound(AiosError):
    code = -32602


class UpstreamError(AiosError):
    """A loopback service or provider failed."""
    code = -32603


class BudgetError(AiosError):
    """Paid route required but disallowed."""
    code = -32603
