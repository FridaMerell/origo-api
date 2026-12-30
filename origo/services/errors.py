"""Errors shared by the clients for external services.

A client subclasses these with its own names, so a view can catch either one
service's errors or every service's.
"""

from typing import Any


class ExternalServiceConfigurationError(RuntimeError):
    """Raised when an integration lacks the settings it needs."""


class ExternalServiceError(RuntimeError):
    """Raised when an external service cannot serve a complete, valid answer."""


class ExternalServiceTooLargeError(ExternalServiceError):
    """Raised when a request would produce an unsafe amount of data."""


class ExternalServiceRateLimitedError(ExternalServiceError):
    """Raised when an external service throttles requests (HTTP 429)."""

    def __init__(self, message: str, retry_after: int | None = None):
        super().__init__(message)
        self.retry_after = retry_after


def retry_after_seconds(response: Any) -> int | None:
    """The ``Retry-After`` header in whole seconds, if it is a number."""
    header_value = response.headers.get("Retry-After")
    if header_value is None:
        return None
    try:
        return int(float(header_value))
    except ValueError:
        return None


def raise_for_status(
    response: Any,
    service_name: str,
    *,
    error: type[ExternalServiceError] = ExternalServiceError,
    rate_limited_error: type[ExternalServiceRateLimitedError] = ExternalServiceRateLimitedError,
) -> None:
    """Translate a non-OK response, honouring 429 Retry-After."""
    if response.ok:
        return
    if response.status_code == 429:
        raise rate_limited_error(
            f"{service_name} is rate limiting requests.",
            retry_after=retry_after_seconds(response),
        )
    raise error(f"{service_name} returned HTTP {response.status_code}.")
