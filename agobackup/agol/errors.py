"""Exception types for ArcGIS portal interaction."""

from __future__ import annotations


class AgolError(RuntimeError):
    """Base class for all ArcGIS portal failures."""

    def __init__(self, message: str, code: int | None = None, details: list[str] | None = None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.details = details or []

    def __str__(self) -> str:
        parts = [self.message]
        if self.code is not None:
            parts.append(f"(code {self.code})")
        if self.details:
            parts.append("; ".join(self.details))
        return " ".join(parts)


class AuthenticationError(AgolError):
    """Bad credentials, or a token that could not be obtained."""


class TokenExpiredError(AgolError):
    """Token rejected (498/499). The client refreshes and retries."""


class QuotaExceededError(AgolError):
    """Org-wide API call quota tripped (codes 10007 / 6984).

    ArcGIS Online's quota is undocumented and shared across *all* traffic to
    the org, including anonymous hits on public layers. Backing off is the
    only correct response.
    """


class ExportNotSupportedError(AgolError):
    """Item cannot be exported (view layers, non-exportable types)."""


class PermissionError_(AgolError):
    """Caller lacks privileges — most often the owner-or-admin restriction
    on the portal ``export`` operation."""
