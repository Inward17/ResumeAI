"""
Retries for calls to third-party services (Gemini, Groq, GitHub, Firecrawl, DuckDuckGo).

Transient failures (HTTP 429/5xx, timeouts, dropped connections) are retried with
exponential backoff plus jitter, so parallel workers don't retry in lockstep. A
Retry-After header is honoured; when it asks for longer than RETRY_MAX_WAIT_SECONDS
we stop instead of holding a worker, and the caller reports the service as busy.

``source_status`` turns a failure into the per-source status shown in the dossier.
"""
import asyncio
import os
import random
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Awaitable, Callable, Optional

import httpx

RETRY_STATUSES = {429, 500, 502, 503, 504}
RETRY_MAX_WAIT_SECONDS = float(os.getenv("RETRY_MAX_WAIT_SECONDS", "20"))

_sleep = asyncio.sleep  # tests replace this


def is_transient(exc: Exception) -> bool:
    return isinstance(exc, (httpx.TransportError, asyncio.TimeoutError))  # TransportError covers timeouts


def backoff(attempt: int, base: float = 1.0) -> float:
    """Delay before retry ``attempt`` (0-based): exponential, half of it random."""
    delay = min(RETRY_MAX_WAIT_SECONDS, base * 2 ** attempt)
    return delay / 2 + random.uniform(0, delay / 2)


def retry_after(resp) -> Optional[float]:
    """Seconds from a Retry-After header (number or HTTP date), or None."""
    value = (getattr(resp, "headers", None) or {}).get("retry-after")
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        return max(0.0, (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError):
        return None


async def with_retry(call: Callable[[], Awaitable], *, attempts: int = 3, base: float = 1.0,
                     retry_on: Callable[[Exception], bool] = is_transient):
    """Await ``call()`` up to ``attempts`` times.

    An HTTP response with a transient status is retried and, once attempts run out,
    returned as is (the caller checks the status). Exceptions are retried when
    ``retry_on`` says so, else (or on the last attempt) raised.
    """
    for attempt in range(attempts):
        last = attempt == attempts - 1
        try:
            result = await call()
        except Exception as exc:
            if last or not retry_on(exc):
                raise
            delay = backoff(attempt, base)
        else:
            if last or getattr(result, "status_code", None) not in RETRY_STATUSES:
                return result
            wait = retry_after(result)
            if wait is not None and wait > RETRY_MAX_WAIT_SECONDS:
                return result  # asked to wait too long: give up now, the caller says "busy"
            delay = wait if wait is not None else backoff(attempt, base)
        await _sleep(delay)


class SourceUnavailable(Exception):
    """A verification source couldn't be checked; ``status`` is rate_limited / unavailable / failed."""

    def __init__(self, message: str, status: str = "unavailable"):
        super().__init__(message)
        self.status = status


def source_status(exc: Exception) -> str:
    """rate_limited, unavailable or failed for an exception from a source check."""
    if isinstance(exc, SourceUnavailable):
        return exc.status
    code = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    if code == 429:
        return "rate_limited"
    if (isinstance(code, int) and code >= 500) or is_transient(exc):
        return "unavailable"
    return "failed"
