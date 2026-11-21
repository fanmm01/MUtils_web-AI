"""Translate retryable HTTP failures without exposing upstream response bodies."""

from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx

from qa_contracts.errors import ProviderUnavailable, TransientProviderError

_RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}


def provider_response_error(
    response: httpx.Response, provider: str, *, upstream_failure: bool = False,
) -> ProviderUnavailable:
    reason = f"{provider} returned HTTP {response.status_code}"
    if not upstream_failure and response.status_code not in _RETRYABLE_STATUS:
        return ProviderUnavailable(reason)
    retry_after = response.headers.get("Retry-After", "").strip()
    if retry_after.isascii() and retry_after.isdecimal():
        delay = float(retry_after)
    else:
        try:
            requested = parsedate_to_datetime(retry_after)
            requested = requested.replace(tzinfo=requested.tzinfo or UTC)
            delay = max(0.0, (requested - datetime.now(UTC)).total_seconds())
        except (ValueError, TypeError, OverflowError):
            delay = None
    return TransientProviderError(reason, retry_after=delay)


def provider_transport_error(error: httpx.HTTPError, reason: str) -> ProviderUnavailable:
    if isinstance(error, (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)):
        return TransientProviderError(reason)
    return ProviderUnavailable(reason)
